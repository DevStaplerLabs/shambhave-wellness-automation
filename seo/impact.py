"""Weekly impact check: what improved, what did not, why, and what the automation changes when nothing moves.

Runs inside run_weekly.py. Four parts:

1. Changes judged on results. Every title or description the bot put live is compared in Search Console:
   28 days before it went live against 28 days starting a week after (Google needs time to re-crawl).
   Improved: kept. No change or worse: the page is queued for a rewrite with a different angle
   (seo/overrides.py picks it up in the next daily run, a human merges the PR as usual). After
   `max_retries` rewrites, a change that made things worse is removed, so the admin panel's text returns.
2. Site trend over `stall_weeks`: issues, Search Console clicks and impressions, AI-search visibility.
   If nothing improved, the site is "stalled".
3. Blockers: things only a person can unblock (critical issues left open, a bot PR waiting for review,
   article drafts not published, Search Console or PageSpeed not connected). When a site is stalled because
   of a blocker, the message says so instead of pretending a new tactic will help.
4. New tactics when a question in AI search has not found us for `stall_weeks` weeks: the question becomes a
   priority article topic. Article drafting pauses while too many drafts wait to be published.

Nothing here touches the live website. All numbers are computed in code; no AI calls.
"""
import os
import re
from datetime import date, timedelta

import requests

from . import overrides as ov
from .faqs import load as faqs_load
from .faqs import waiting as faqs_waiting
from .store import DATA, audit_on_or_before, list_dated, read_json, write_json

DEFAULTS = {"settle_days": 7, "window_days": 28, "min_change_pct": 10, "min_impressions": 30,
            "stall_weeks": 4, "max_retries": 2, "critical_nag_days": 3, "pr_wait_days": 3,
            "max_new_topics_per_week": 2, "nag_email_every_days": 3}
GSC_LAG_DAYS = 3
FIELDS = ("title", "description")
STATE = "impact/state.json"


def settings(cfg):
    return {**DEFAULTS, **(cfg.get("impact") or {})}


def _d(s):
    return date.fromisoformat(str(s)[:10])


# ---------- 1. changes and their results ----------

def change_log(overrides, deploy_state):
    """Every bot-written title/description with the date it went live (first deploy that shipped the
    overrides file on or after the day it was written). Not yet deployed: live is None."""
    deploys = sorted((h["at"][:10] for h in (deploy_state or {}).get("history", [])
                      if "resources/seo/overrides.json" in h.get("uploaded", [])))
    out = []
    for host, paths in sorted((overrides or {}).items()):
        for path, o in sorted(paths.items()):
            for f in FIELDS:
                if not o.get(f) or not o.get(f"{f}_added"):
                    continue
                added = o[f"{f}_added"]
                live = next((d for d in deploys if d >= added), None)
                out.append({"key": f"{host}{path}|{f}|{added}", "host": host, "path": path,
                            "url": f"https://{host}{path}", "field": f, "text": o[f], "added": added,
                            "live": live, "attempt": o.get(f"{f}_attempt", 1)})
    return out


def windows(live, s):
    """(before_start, before_end, after_start, after_end, ready_on) for a change that went live on `live`."""
    live = _d(live)
    b_end, a_start = live - timedelta(days=1), live + timedelta(days=s["settle_days"])
    a_end = a_start + timedelta(days=s["window_days"] - 1)
    return (b_end - timedelta(days=s["window_days"] - 1), b_end, a_start, a_end,
            a_end + timedelta(days=GSC_LAG_DAYS))


def verdict(before, after, s):
    """improved / no change / worse / too little data, from Search Console totals for one page."""
    if (before.get("impressions") or 0) + (after.get("impressions") or 0) < s["min_impressions"]:
        return "too little data"
    pct = s["min_change_pct"] / 100

    def rel(a, b):
        a, b = a or 0, b or 0
        return (a - b) / b if b else (1.0 if a > 0 else 0.0)

    clicks, ctr = rel(after.get("clicks"), before.get("clicks")), rel(after.get("ctr_pct"), before.get("ctr_pct"))
    imp = rel(after.get("impressions"), before.get("impressions"))
    if clicks >= pct or (ctr >= pct and imp > -pct):
        return "improved"
    if clicks <= -pct and ctr <= -pct:
        return "worse"
    return "no change"


def _prop_for(cfg, host):
    for site in cfg["sites"]:
        if ov.host_of(site["base_url"]) == host:
            return site.get("gsc_property")
    return None


def judge_changes(cfg, day, changes, state, fetch):
    """Judge every change whose after-window has closed. `fetch(prop, url, start, end)` returns GSC totals
    or None when Search Console is not connected. Returns this week's verdicts."""
    s, today_d, judged = settings(cfg), _d(day), state.setdefault("judged", {})
    out = []
    for c in changes:
        if not c["live"] or c["key"] in judged:
            continue
        b0, b1, a0, a1, ready = windows(c["live"], s)
        if today_d < ready:
            continue
        prop = _prop_for(cfg, c["host"])
        before = fetch(prop, c["url"], b0, b1) if prop else None
        after = fetch(prop, c["url"], a0, a1) if prop else None
        if before is None or after is None:
            continue  # Search Console not connected: keep waiting, nothing to judge on
        v = verdict(before, after, s)
        if v == "too little data" and (today_d - _d(c["live"])).days < 90:
            continue  # try again next week with more data
        row = {**c, "verdict": v, "before": before, "after": after, "judged_on": day}
        judged[c["key"]] = {k: row[k] for k in ("verdict", "before", "after", "judged_on", "url", "field", "text")}
        out.append(row)
    return out


def act_on_verdicts(cfg, day, verdicts, overrides):
    """No change: rewrite with a new angle. Worse: rewrite, and after max_retries remove the override."""
    s, actions = settings(cfg), []
    for v in verdicts:
        o = overrides.get(v["host"], {}).get(v["path"])
        if not o or o.get(v["field"]) != v["text"] or v["verdict"] not in ("no change", "worse"):
            continue
        f, attempt = v["field"], o.get(f"{v['field']}_attempt", 1)
        result = (f"clicks {v['before']['clicks']} to {v['after']['clicks']}, CTR {v['before']['ctr_pct']}% to "
                  f"{v['after']['ctr_pct']}%, position {v['before']['avg_position']} to {v['after']['avg_position']}")
        if attempt <= s["max_retries"]:
            o[f"{f}_retry"] = {"since": day, "verdict": v["verdict"], "previous": v["text"], "result": result}
            actions.append({"kind": "rewrite", "url": v["url"], "field": f, "why": f"{v['verdict']} ({result})"})
        elif v["verdict"] == "worse":
            for k in (f, f"{f}_added", f"{f}_attempt", f"{f}_retry"):
                o.pop(k, None)
            o[f"{f}_reverted"] = day
            actions.append({"kind": "revert", "url": v["url"], "field": f,
                            "why": f"still worse after {attempt} versions ({result}); admin panel text restored"})
        else:
            o[f"{f}_settled"] = day
            actions.append({"kind": "keep", "url": v["url"], "field": f,
                            "why": f"no change after {attempt} versions; left as is"})
    for host in list(overrides):
        overrides[host] = {k: v for k, v in overrides[host].items() if v}
    return actions


# ---------- 2. issue ages and site trend ----------

def issue_ages(day, severities=("critical", "high")):
    """For each open issue of these severities: the first day of its current unbroken run in the audits."""
    days = [d for d in list_dated("audits") if d <= day]
    if not days:
        return {}
    latest = read_json(f"audits/{days[-1]}.json")
    open_ = {i["id"]: i for s in latest["sites"] for i in s["issues"] if i["severity"] in severities}
    first = {k: days[-1] for k in open_}
    alive = set(open_)
    for d in reversed(days[:-1]):
        if not alive:
            break
        ids = {i["id"] for s in read_json(f"audits/{d}.json")["sites"] for i in s["issues"]}
        for k in list(alive):
            if k in ids:
                first[k] = d
            else:
                alive.discard(k)
    return {k: {**open_[k], "since": first[k], "days_open": (_d(day) - _d(first[k])).days} for k in open_}


def weekly_history():
    """Saved weekly reports, oldest first, as (day, facts)."""
    return [(d, read_json(f"weekly/{d}.json", {})) for d in list_dated("weekly") if d != "last"]


def _geo_counts(geo, site_key, first_site_key):
    rows = [g for g in geo or [] if "error" not in g]
    if site_key != first_site_key:
        return None  # AI-search questions target the main site's domain only
    measured = any(g.get("citations_measured") or g.get("cited") for g in rows)
    return {"cited": sum(bool(g.get("cited")) for g in rows) if measured else None,
            "in_results": sum(bool(g.get("in_results")) for g in rows), "asked": len(rows)}


def site_trend(cfg, day, sites_now, gsc, geo, history):
    """Per site: what improved, got worse or stayed flat over the last `stall_weeks`, and whether it stalled."""
    s = settings(cfg)
    cutoff = (_d(day) - timedelta(days=7 * s["stall_weeks"])).isoformat()
    older = [h for h in history if h[0] <= cutoff] or history[:1]
    then_day, then = older[-1] if older else (None, {})
    then_sites = {r["site"]: r for r in then.get("sites", [])}
    pct = s["min_change_pct"] / 100
    first_key = cfg["sites"][0]["key"]
    names = {c["name"]: c["key"] for c in cfg["sites"]}
    out = []
    for r in sites_now:
        key = names.get(r["site"], r["site"])
        t = then_sites.get(r["site"])
        row = {"site": r["site"], "since": then_day, "improved": [], "worse": [], "flat": []}
        if not t or then_day == day:
            row["note"] = "not enough history yet"
            out.append(row)
            continue
        tot_now = sum(r[k] for k in ("critical", "high", "medium", "low"))
        tot_then = sum(t[k] for k in ("critical", "high", "medium", "low"))
        if r["critical"] < t["critical"]:
            row["improved"].append(f"critical issues {t['critical']} to {r['critical']}")
        elif r["critical"] > t["critical"]:
            row["worse"].append(f"critical issues {t['critical']} to {r['critical']}")
        # Judged per page: a site that drops from 69 pages to 14 has fewer issues without anything being fixed.
        pp_now, pp_then = tot_now / max(r.get("pages") or 1, 1), tot_then / max(t.get("pages") or 1, 1)
        txt = f"issues {tot_then} to {tot_now} ({pp_then:.1f} to {pp_now:.1f} per page)"
        change = (pp_now - pp_then) / pp_then if pp_then else (1.0 if pp_now else 0.0)
        row["improved" if change <= -0.05 else "worse" if change >= 0.05 else "flat"].append(txt)
        g = ((gsc or {}).get("sites") or {}).get(key) or {}
        if g.get("now") and g.get("before"):
            for m in ("clicks", "impressions"):
                a, b = g["now"][m], g["before"][m]
                ch = (a - b) / b if b else (1.0 if a else 0.0)
                (row["improved"] if ch >= pct else row["worse"] if ch <= -pct else row["flat"]).append(
                    f"Google {m} {b} to {a} (28 days)")
        now_geo, then_geo = _geo_counts(geo, key, first_key), _geo_counts(then.get("geo"), key, first_key)
        if now_geo and then_geo and now_geo["asked"]:
            # A citation counts 2, being among the sources 1. A move of 1 point is normal week-to-week noise.
            # Citations count only when both weeks measured them; otherwise a repaired check would look like a gain.
            both = now_geo["cited"] is not None and then_geo["cited"] is not None
            a = (now_geo["cited"] * 2 if both else 0) + now_geo["in_results"]
            b = (then_geo["cited"] * 2 if both else 0) + then_geo["in_results"]
            txt = ("AI search: " + (f"cited in {then_geo['cited']} to {now_geo['cited']}, " if both else "")
                   + f"in sources for {then_geo['in_results']} to {now_geo['in_results']} of {now_geo['asked']} questions")
            (row["improved"] if a - b >= 2 else row["worse"] if b - a >= 2 else row["flat"]).append(txt)
        critical_up = r["critical"] > t["critical"]
        row["status"] = ("getting worse" if row["worse"] and not row["improved"] else
                         "mixed" if row["worse"] and row["improved"] else
                         "improving" if row["improved"] else "no improvement")
        # New critical problems outweigh small gains elsewhere.
        row["stalled"] = not row["improved"] or critical_up
        out.append(row)
    return out


# ---------- 3. blockers only a person can clear ----------

def open_by_rule(audit):
    """Open issues grouped by rule, biggest first, so an old problem stays in view every week."""
    out = {}
    for s in (audit or {}).get("sites", []):
        n = {}
        for i in s["issues"]:
            r = re.sub(r"_\d+$", "", i["rule"])
            n[r] = n.get(r, 0) + 1
        out[s["name"]] = dict(sorted(n.items(), key=lambda x: (-x[1], x[0])))
    return out


def drafts_status(audit):
    """Article drafts in data/content/ and whether each is live on the site (matched by slug)."""
    live_urls = [p["url"] for s in (audit or {}).get("sites", []) for p in s.get("pages", [])]
    out = []
    for p in sorted((DATA / "content").glob("*.md")):
        text = p.read_text(encoding="utf-8")
        m = re.search(r"^SLUG:\s*(\S+)", text, re.M)
        slug = (m.group(1) if m else p.stem[11:]).strip("/").split("/")[-1]
        out.append({"file": p.name, "written": p.name[:10], "slug": slug,
                    "published": any(u.rstrip("/").endswith("/" + slug) for u in live_urls)})
    return out


def open_bot_prs():
    """Open seo-bot pull requests in the website repo, or None when the token is not available here."""
    token = os.environ.get("SITE_REPO_TOKEN")
    if not token:
        return None
    repo = os.environ.get("SITE_REPO", "DevStaplerLabs/shambhave-wellness-backend")
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/pulls?state=open&per_page=50", timeout=30,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        r.raise_for_status()
    except requests.RequestException:
        return None
    return [{"number": p["number"], "url": p["html_url"], "opened": p["created_at"][:10]}
            for p in r.json() if p["head"]["ref"].startswith("seo-bot/")]


def blockers(cfg, day, ages, drafts, prs, gsc, psi):
    s, out = settings(cfg), []
    crit = sorted((a for a in ages.values() if a["severity"] == "critical" and a["days_open"] >= s["critical_nag_days"]),
                  key=lambda a: -a["days_open"])
    if crit:
        rules = sorted({re.sub(r"_\d+$", "", a["rule"]) for a in crit})
        out.append({"who": "developer", "what": f"{len(crit)} critical issue(s) open for up to {crit[0]['days_open']} days "
                    f"({', '.join(rules)}), for example {crit[0]['url']}"})
    for p in prs or []:
        wait = (_d(day) - _d(p["opened"])).days
        if wait >= s["pr_wait_days"]:
            out.append({"who": "you", "what": f"Bot pull request #{p['number']} waiting for review for {wait} days: {p['url']}"})
    waiting = [d for d in drafts if not d["published"] and (_d(day) - _d(d["written"])).days >= 7]
    if waiting:
        out.append({"who": "clinic", "what": f"{len(waiting)} article draft(s) written but not published "
                    f"(oldest {waiting[0]['written']}). Drafting pauses at {max_unpublished(cfg)}."})
    faqs = faqs_waiting(faqs_load())
    if faqs:
        out.append({"who": "clinic", "what": f"{len(faqs)} service page FAQ set(s) waiting for approval. Send "
                    "data/faq-review.md, then record the answer with run_faqs.py"})
    if (gsc or {}).get("skipped") or (gsc or {}).get("error"):
        out.append({"who": "Sachin", "what": "Search Console not connected, so clicks and rankings cannot be judged "
                    "(GSC_SERVICE_ACCOUNT_JSON secret)"})
    if any("429" in str(p.get("error", "")) for p in psi or []):
        out.append({"who": "Sachin", "what": "PageSpeed hit Google's free limit (add the free PSI_API_KEY secret)"})
    return out


def max_unpublished(cfg):
    return (cfg.get("content") or {}).get("max_unpublished_drafts", 3)


# ---------- 4. new tactics for AI search ----------

def geo_streaks(history, geo_now):
    """Weeks in a row, up to now, that each question did not find us: not cited and not among the sources."""
    weeks = [h.get("geo") or [] for _, h in history] + [geo_now or []]
    streak = {}
    for q in {g["query"] for g in geo_now or [] if "error" not in g}:
        n = 0
        for w in reversed(weeks):
            row = next((g for g in w if g.get("query") == q and "error" not in g), None)
            if row is None:
                continue  # no data that week (skipped or failed): does not break the run
            if row.get("cited") or row.get("in_results"):
                break
            n += 1
        streak[q] = n
    return streak


def _query_site(cfg, q):
    """Which site an AI-search question belongs to: the first site whose name words appear, else the main site."""
    ql = q.lower()
    for site in cfg["sites"][1:]:
        words = [w.lower() for w in site.get("topic_words", [])]
        if any(w in ql for w in words):
            return site["key"]
    return cfg["sites"][0]["key"]


def _service_page(cfg, q):
    return ((cfg.get("geo") or {}).get("service_pages") or {}).get(q)


def faq_targets(cfg, streaks):
    """{service page path: questions that did not find us}. seo/faqs.py answers these first when it drafts FAQs."""
    out = {}
    for q, n in sorted(streaks.items()):
        if n >= settings(cfg)["stall_weeks"] and _service_page(cfg, q):
            out.setdefault(_service_page(cfg, q), []).append(q)
    write_json("content/faq_targets.json", out)
    return out


def promote_topics(cfg, streaks, day):
    """Questions that did not find us for stall_weeks weeks become priority article topics (once each, a few a week).
    A question that already has its own service page (geo.service_pages in config.yaml) goes to that page's FAQs
    instead, see faq_targets(): a second page on the same subject would compete with it.
    Searches for the clinic's own name are left out: an article does not fix those (the About page,
    schema and directory listings do), so they stay in the report instead."""
    s = settings(cfg)
    brands = [b.lower() for site in cfg["sites"] for b in site.get("brand_terms", [])]
    pri = read_json("content/priority.json", [])
    done = read_json("content/done.json", {})
    have = {p["topic"].lower() for p in pri} | {t.lower() for t in done}
    added = []
    for q, n in sorted(streaks.items(), key=lambda x: (-x[1], x[0])):
        if len(added) >= s["max_new_topics_per_week"]:
            break
        if n < s["stall_weeks"] or q.lower() in have or any(b in q.lower() for b in brands) or _service_page(cfg, q):
            continue
        item = {"site": _query_site(cfg, q), "topic": q, "added": day,
                "source": f"AI search: did not find us for {n} weeks"}
        pri.append(item)
        added.append(item)
    if added:
        write_json("content/priority.json", pri)
    return added


# ---------- run and message ----------

def run_impact(cfg, day, sites_now, gsc, geo, psi, fetch=None):
    """Everything above, in order. Saves data/impact/<day>.json and returns it."""
    state = read_json(STATE, {})
    overrides = ov.load()
    changes = change_log(overrides, read_json("deploy/state.json", {}))
    if fetch is None:
        fetch = _gsc_fetcher()
    verdicts = judge_changes(cfg, day, changes, state, fetch)
    actions = act_on_verdicts(cfg, day, verdicts, overrides)
    if actions:
        ov.save(overrides)
    history = [h for h in weekly_history() if h[0] < day]
    trend = site_trend(cfg, day, sites_now, gsc, geo, history)
    streaks = geo_streaks(history, geo)
    topics = promote_topics(cfg, streaks, day)
    targets = faq_targets(cfg, streaks)
    audit = audit_on_or_before(day)
    drafts = drafts_status(audit)
    ages = issue_ages(day)
    block = blockers(cfg, day, ages, drafts, open_bot_prs(), gsc, psi)
    waiting_live = [c for c in changes if not c["live"]]
    pending = [c for c in changes if c["live"] and c["key"] not in state.get("judged", {})]
    report = {"day": day, "verdicts": [{k: v[k] for k in ("url", "field", "verdict", "before", "after")} for v in verdicts],
              "actions": actions, "trend": trend, "blockers": block, "new_topics": topics,
              "geo_not_found_weeks": streaks, "faq_targets": targets, "open_by_rule": open_by_rule(audit), "changes_waiting_to_go_live": len(waiting_live),
              "changes_waiting_for_results": len(pending),
              "search_console_connected": bool((gsc or {}).get("sites")),
              "drafts": {"written": len(drafts), "published": sum(d["published"] for d in drafts)}}
    state["last_run"] = day
    write_json(STATE, state)
    write_json(f"impact/{day}.json", report)
    return report


def _gsc_fetcher():
    from .gsc import get_token, page_window
    try:
        token = get_token()
    except Exception:
        token = None
    if not token:
        return lambda *a: None

    def fetch(prop, url, start, end):
        try:
            return page_window(token, prop, url, start, end)
        except Exception:
            return None
    return fetch


def chat_text(cfg, rep):
    """The weekly Telegram message: short, plain text, most useful first."""
    name = cfg["sites"][0]["name"]
    lines = [f"{name} | SEO impact check | week ending {rep['day']}", ""]
    stalled = [t for t in rep["trend"] if t.get("stalled")]
    for t in rep["trend"]:
        if t.get("note"):
            lines.append(f"{t['site']}: {t['note']}")
            continue
        lines.append(f"{t['site']}: {t['status'].upper()} since {t['since']}")
        lines += [f"  + {x}" for x in t["improved"]] + [f"  - {x}" for x in t["worse"]] + [f"  = {x}" for x in t["flat"]]
    if rep["verdicts"]:
        lines += ["", "Changes judged this week (Google, 28 days before vs after):"]
        lines += [f"  {v['verdict']}: {v['field']} on {v['url']} (clicks {v['before']['clicks']} to {v['after']['clicks']})"
                  for v in rep["verdicts"][:10]]
    elif rep.get("search_console_connected", True):
        lines += ["", f"Changes waiting for results: {rep['changes_waiting_for_results']}"
                  f" (live), {rep['changes_waiting_to_go_live']} not live yet."]
    else:
        lines += ["", f"{rep['changes_waiting_for_results']} live title/description changes cannot be judged "
                      "until Search Console is connected."]
    did = [f"  Rewriting {a['field']} on {a['url']}: {a['why']}" if a["kind"] == "rewrite" else
           f"  Removed {a['field']} on {a['url']}: {a['why']}" if a["kind"] == "revert" else
           f"  Keeping {a['field']} on {a['url']}: {a['why']}" for a in rep["actions"]]
    did += [f"  New priority article: \"{t['topic']}\" ({t['source']})" for t in rep["new_topics"]]
    if did:
        lines += ["", "What the bot changed:"] + did[:12]
    if rep.get("open_by_rule"):
        lines += ["", "Still open, by type:"]
        lines += [f"  {site}: " + ", ".join(f"{r} {n}" for r, n in list(rules.items())[:6])
                  for site, rules in rep["open_by_rule"].items() if rules]
    if rep["blockers"]:
        lines += ["", "Waiting on people" + (" (this is why nothing moved):" if stalled else ":")]
        lines += [f"  [{b['who']}] {b['what']}" for b in rep["blockers"]]
    elif stalled:
        lines += ["", "Nothing is blocked on people, so the bot is trying new angles above. "
                      "If this repeats, the plan itself needs a rethink."]
    return "\n".join(lines)


def nag_text(cfg, day, ages, prs=None):
    """Reminder for critical issues left open too long, and for pull requests waiting to be merged. Or None."""
    s = settings(cfg)
    crit = sorted((a for a in ages.values() if a["severity"] == "critical" and a["days_open"] >= s["critical_nag_days"]),
                  key=lambda a: -a["days_open"])
    late = [p for p in prs or [] if (_d(day) - _d(p["opened"])).days >= s["pr_wait_days"]]
    if not crit and not late:
        return None
    lines = [f"{cfg['sites'][0]['name']} | {len(crit)} critical SEO issue(s) still open ({day})", ""]
    lines += [f"- Waiting {(_d(day) - _d(p['opened'])).days} days for a person to merge it: {p['url']}" for p in late]
    lines += [f"- {a['days_open']} days: {a['detail'][:140]} ({a['url']})" for a in crit[:8]]
    lines += ["", "Merge the open pull request first: it may already fix these. Anything left needs a developer; "
                  "see data/suggestions/ in the automation repo."]
    return "\n".join(lines)
