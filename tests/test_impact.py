"""Tests for the weekly impact check (seo/impact.py) and the pieces it drives: title rewrites with a new angle,
priority article topics, the drafting pause and the Telegram message."""
import json

import pytest
import yaml

from seo import content, impact, notify, store
from seo import overrides as ov

CFG = yaml.safe_load(open("config.yaml"))
S = impact.settings(CFG)


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    monkeypatch.setattr(impact, "DATA", tmp_path)
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SITE_REPO_TOKEN", "GSC_SERVICE_ACCOUNT_JSON"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def gsc(clicks, imp, pos=8.0):
    return {"clicks": clicks, "impressions": imp, "ctr_pct": round(100 * clicks / imp, 2) if imp else 0,
            "avg_position": pos}


def test_change_log_finds_go_live_date():
    ovs = {"shambhavewellness.org": {"/about-us": {"title": "New title", "title_added": "2026-11-24",
                                                    "description": "D", "description_added": "2026-12-01"},
                                     "/x": {"canonical": "https://shambhavewellness.org/y"}}}
    dep = {"history": [{"at": "2026-11-23T14:20:24+00:00", "uploaded": ["resources/seo/overrides.json"]},
                       {"at": "2026-11-25T11:25:18+00:00", "uploaded": ["resources/seo/overrides.json"]},
                       {"at": "2026-12-03T07:38:44+00:00", "uploaded": ["routes/web.php"]}]}
    log = {c["field"]: c for c in impact.change_log(ovs, dep)}
    assert log["title"]["live"] == "2026-11-25"          # first deploy of the overrides file after it was written
    assert log["description"]["live"] is None            # written after the last deploy that shipped overrides
    assert len(log) == 2                                  # canonicals are not judged on clicks


def test_verdict_rules():
    assert impact.verdict(gsc(10, 400), gsc(15, 420), S) == "improved"
    assert impact.verdict(gsc(10, 400), gsc(10, 410), S) == "no change"
    assert impact.verdict(gsc(20, 400), gsc(8, 380), S) == "worse"
    assert impact.verdict(gsc(1, 10), gsc(3, 12), S) == "too little data"
    b0, b1, a0, a1, ready = impact.windows("2026-11-25", S)
    assert (b1 - b0).days == 27 and (a1 - a0).days == 27 and str(a0) == "2026-12-02" and ready > a1


def _ov(attempt=1, text="Old angle | Shambhave Wellness"):
    return {"shambhavewellness.org": {"/service/x": {"title": text, "title_added": "2026-11-24",
                                                      "title_was": "Admin text", "title_attempt": attempt}}}


def _dep():
    return {"history": [{"at": "2026-11-25T10:00:00+00:00", "uploaded": ["resources/seo/overrides.json"]}]}


def test_no_change_queues_a_rewrite_then_stops(data):
    ovs, state = _ov(), {}
    changes = impact.change_log(ovs, _dep())
    flat = lambda prop, url, a, b: gsc(10, 400)
    assert impact.judge_changes(CFG, "2026-12-20", changes, state, flat) == []      # window not closed yet
    v = impact.judge_changes(CFG, "2027-01-05", changes, state, flat)
    assert [x["verdict"] for x in v] == ["no change"]
    acts = impact.act_on_verdicts(CFG, "2027-01-05", v, ovs)
    o = ovs["shambhavewellness.org"]["/service/x"]
    assert acts[0]["kind"] == "rewrite" and o["title_retry"]["previous"] == "Old angle | Shambhave Wellness"
    assert impact.judge_changes(CFG, "2027-01-12", changes, state, flat) == []      # judged once only
    ovs3 = _ov(attempt=3)
    v3 = impact.judge_changes(CFG, "2027-01-05", impact.change_log(ovs3, _dep()), {}, flat)
    assert impact.act_on_verdicts(CFG, "2027-01-05", v3, ovs3)[0]["kind"] == "keep"


def test_worse_after_retries_is_reverted(data):
    ovs = _ov(attempt=3)
    worse = lambda prop, url, a, b: gsc(20, 400) if str(a) < "2026-11-25" else gsc(8, 380)
    v = impact.judge_changes(CFG, "2027-01-05", impact.change_log(ovs, _dep()), {}, worse)
    acts = impact.act_on_verdicts(CFG, "2027-01-05", v, ovs)
    o = ovs["shambhavewellness.org"]["/service/x"]
    assert acts[0]["kind"] == "revert" and "title" not in o and o["title_reverted"] == "2027-01-05"
    assert "/service/x" not in ov.export(ovs).get("shambhavewellness.org", {})       # admin text comes back


def test_no_search_console_means_no_verdict(data):
    changes = impact.change_log(_ov(), _dep())
    assert impact.judge_changes(CFG, "2027-01-05", changes, {}, lambda *a: None) == []


class FakeAI:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def ask(self, purpose, model, system, user, **kw):
        self.prompts.append(user)
        return self.reply, None


def test_retry_gets_new_angle_and_keeps_original_text(data):
    url = "https://shambhavewellness.org/service/x"
    audit = {"sites": [{"site": "wellness", "issues": [], "pages": [
        {"url": url, "status": 200, "title": "Old angle | Shambhave Wellness", "h1": ["X Therapy"]}]}]}
    ovs = _ov()
    ovs["shambhavewellness.org"]["/service/x"]["title_retry"] = {"since": "2027-01-05", "verdict": "no change",
                                                                 "previous": "Old angle | Shambhave Wellness",
                                                                 "result": "clicks 10 to 10"}
    new = "X Therapy in Gurugram and Online | Shambhave Wellness"
    ai = FakeAI(json.dumps([{"url": url, "title": new}]))
    queued, rejected, note = ov.propose_copy(CFG, audit, ovs, "2027-01-06", ai)
    o = ovs["shambhavewellness.org"]["/service/x"]
    assert [q["new"] for q in queued] == [new] and not rejected and note is None
    assert "previous_attempt_did_not_work" in ai.prompts[0]
    assert o["title"] == new and o["title_attempt"] == 2 and "title_retry" not in o
    assert o["title_was"] == "Admin text" and o["title_added"] == "2027-01-06"


def test_reverted_field_is_not_rewritten_by_daily_rules(data):
    url = "https://shambhavewellness.org/service/x"
    audit = {"sites": [{"site": "wellness", "pages": [{"url": url, "status": 200, "title": "T"}],
                        "issues": [{"rule": "title_length", "severity": "low", "url": url, "detail": "short"}]}]}
    ovs = {"shambhavewellness.org": {"/service/x": {"title_reverted": "2027-01-05"}}}
    todo, _ = ov.pick_pages(audit, ovs, 8)
    assert todo == []


def _audit(day, ids):
    return {"run_at": day, "sites": [{"site": "wellness", "name": "Shambhave Wellness", "page_count": 1, "pages": [],
                                      "issues": [{"id": i, "site": "wellness", "rule": i.split("|")[1],
                                                  "severity": "critical", "url": i.split("|")[2], "detail": "d"}
                                                 for i in ids]}]}


def test_issue_ages_and_daily_nag(data):
    a, b = "wellness|schema_php_leak_0|https://s/", "wellness|schema_php_leak_1|https://s/about"
    store.write_json("audits/2026-12-01.json", _audit("2026-12-01", [a]))
    store.write_json("audits/2026-12-02.json", _audit("2026-12-02", [b]))
    store.write_json("audits/2026-12-03.json", _audit("2026-12-03", [a, b]))
    store.write_json("audits/2026-12-06.json", _audit("2026-12-06", [a, b]))
    ages = impact.issue_ages("2026-12-06")
    assert ages[b]["since"] == "2026-12-02" and ages[b]["days_open"] == 4
    assert ages[a]["since"] == "2026-12-03"               # its earlier run was broken on 2 Dec
    msg = impact.nag_text(CFG, "2026-12-06", ages)
    assert "2 critical" in msg and "4 days" in msg
    assert impact.nag_text(CFG, "2026-12-03", impact.issue_ages("2026-12-03")) is None


def test_geo_streak_promotes_topic_once(data):
    q = "online therapy for NRIs with an Indian psychologist"
    hist = [(f"2026-11-{d}", {"geo": [{"query": q, "cited": False, "in_results": False}]}) for d in (16, 23, 30)]
    now = [{"query": q, "cited": None, "in_results": False}, {"query": "other", "cited": None, "in_results": True}]
    st = impact.geo_streaks(hist, now)
    assert st == {q: 4, "other": 0}      # being among the sources counts as found, even when citations are not measured
    added = impact.promote_topics(CFG, st, "2026-12-07")
    assert [t["topic"] for t in added] == [q]
    assert impact.promote_topics(CFG, st, "2026-12-14") == []
    assert content.pick_topics(CFG)[0]["topic"] == q      # priority topics are drafted first


def test_topic_promotion_skips_brand_searches_caps_and_routes(data):
    st = {"Dr Amita Puri psychologist": 6, "mental health NGO in Gurugram for abuse survivors": 6,
          "online therapy for NRIs with an Indian psychologist": 5, "what is Boundary Enhancement Therapy": 5,
          "hypnotherapist in Gurgaon": 9}     # has its own service page, so it goes to that page's FAQs
    added = impact.promote_topics(CFG, st, "2026-12-14")
    assert [t["topic"] for t in added] == ["mental health NGO in Gurugram for abuse survivors",
                                          "online therapy for NRIs with an Indian psychologist"]
    assert added[0]["site"] == "foundation" and added[1]["site"] == "wellness"
    assert [t["topic"] for t in impact.promote_topics(CFG, st, "2026-12-21")] == ["what is Boundary Enhancement Therapy"]


def test_new_critical_issues_outweigh_small_gains(data):
    row = lambda crit: [{"site": "Shambhave Wellness", "critical": crit, "high": 0, "medium": 100, "low": 0,
                         "pages": 50, "score": 0}]
    geo = lambda n: [{"query": f"q{i}", "cited": False, "in_results": i < n} for i in range(8)]
    hist = [("2026-11-09", {"sites": row(0), "geo": geo(1)})]
    t = impact.site_trend(CFG, "2026-12-07", row(7), {}, geo(4), hist)[0]
    assert t["status"] == "mixed" and t["stalled"]
    t = impact.site_trend(CFG, "2026-12-07", row(0), {}, geo(2), hist)[0]
    assert t["status"] == "no improvement"                 # one more question among sources is noise


def test_drafting_pauses_while_drafts_wait(data):
    for i in range(3):
        store.write_text(f"content/2026-11-2{i}-topic-{i}.md", f"TITLE: t\nSLUG: topic-{i}\n---\nbody")
    store.write_json("audits/2026-12-01.json", {"run_at": "x", "sites": [
        {"site": "wellness", "issues": [], "pages": [{"url": "https://shambhavewellness.org/blog/topic-0"}]}]})
    st = impact.drafts_status(store.read_json("audits/2026-12-01.json"))
    assert [d["published"] for d in st] == [True, False, False]
    store.write_text("content/2026-11-23-topic-3.md", "SLUG: topic-3\n")
    res = content.run_content(CFG, FakeAI("unused"))
    assert "paused" in res[0]["error"]


def test_trend_blockers_and_message(data):
    rows = lambda crit, med: [{"site": "Shambhave Wellness", "critical": crit, "high": 0, "medium": med, "low": 0,
                               "pages": 50, "score": 0}]
    hist = [("2026-11-09", {"sites": rows(7, 100), "geo": [{"query": "q", "cited": False, "in_results": True}]})]
    trend = impact.site_trend(CFG, "2026-12-07", rows(7, 100), {"skipped": "x"},
                              [{"query": "q", "cited": False, "in_results": True}], hist)
    assert trend[0]["stalled"] and trend[0]["since"] == "2026-11-09"
    ages = {"i": {"severity": "critical", "days_open": 15, "rule": "schema_php_leak_0", "url": "https://s/"}}
    block = impact.blockers(CFG, "2026-12-07", ages, [{"written": "2026-11-20", "published": False}],
                            [{"number": 7, "url": "u", "opened": "2026-12-01"}], {"skipped": "x"},
                            [{"error": "HTTPError: 429 Client Error"}])
    who = [b["who"] for b in block]
    assert who == ["developer", "you", "clinic", "Sachin", "Sachin"]
    rep = {"day": "2026-12-07", "trend": trend, "verdicts": [], "actions": [], "new_topics": [], "blockers": block,
           "changes_waiting_for_results": 3, "changes_waiting_to_go_live": 0}
    msg = impact.chat_text(CFG, rep)
    assert "NO IMPROVEMENT" in msg and "this is why nothing moved" in msg and "schema_php_leak" in msg
    assert "—" not in msg and "–" not in msg


def test_send_chat_without_telegram_saves_to_outbox(data):
    out = notify.send_chat("hello", "impact-test")
    assert "not configured" in out and (data / "outbox/impact-test.txt").read_text(encoding="utf-8") == "hello"
    long = "line\n" * 2000
    notify.send_chat(long, "long")
    assert len((data / "outbox/long.txt").read_text(encoding="utf-8")) <= notify.TELEGRAM_LIMIT


def test_questions_with_a_service_page_go_to_its_faqs(data):
    t = impact.faq_targets(CFG, {"hypnotherapist in Gurgaon": 5, "what is Boundary Enhancement Therapy": 5,
                                 "narcissistic abuse recovery therapist in India": 2})
    assert t == {"/service/hypnotherapy-subconscious-mind-therapy": ["hypnotherapist in Gurgaon"]}


def test_trend_is_judged_per_page_and_ignores_unmeasured_citations(data):
    row = lambda pages, med: [{"site": "Shambhave Wellness", "critical": 0, "high": 0, "medium": med, "low": 0,
                               "pages": pages, "score": 0}]
    geo = lambda cited, ok: [{"query": "q", "cited": cited, "in_results": True, **({"citations_measured": True} if ok else {})}]
    # Fewer issues only because there are fewer pages: not an improvement.
    hist = [("2026-11-09", {"sites": row(60, 240), "geo": geo(False, False)})]
    t = impact.site_trend(CFG, "2026-12-07", row(15, 60), {}, geo(True, True), hist)[0]
    assert not t["improved"] and "4.0 to 4.0 per page" in t["flat"][0]
    # Last month's check measured no citations, so this month's first real number is not a gain.
    assert "cited" not in t["flat"][1]


def test_reminder_lists_waiting_pull_requests(data):
    prs = [{"number": 8, "url": "https://example.test/pull/8", "opened": "2026-12-11"}]
    assert "pull/8" in impact.nag_text(CFG, "2026-12-15", {}, prs)
    assert impact.nag_text(CFG, "2026-12-12", {}, prs) is None


def test_reminder_is_emailed_every_few_days_without_telegram(data, monkeypatch):
    from seo import notify
    sent = []
    monkeypatch.setattr(notify, "send_email", lambda subject, page, text, tag: sent.append((tag, page)) or "Sent to 1 recipient(s)")
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    for day in ("2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"):
        notify.send_reminder("s", "open <b>issue</b>", day)
    assert [t for t, _ in sent] == ["nag-2026-12-15", "nag-2026-12-18"]
    assert "&lt;b&gt;" in sent[0][1]
