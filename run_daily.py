"""Daily run: crawl both sites, compare with yesterday, write fixes, alert on new critical problems.

Usage: python run_daily.py [--no-ai]
"""
import argparse
import html

from seo.ai import AI
from seo.crawl import diff, run_audit, score
from seo.faqs import draft_faqs
from seo.generate import write_generated
from seo.impact import issue_ages, nag_text, open_bot_prs, settings
from seo.notify import send_chat, send_email, send_reminder
from seo.overrides import handled_rules, run_overrides, summary_md
from seo.store import DATA, audit_on_or_before, load_config, today, write_json, write_text
from seo.suggest import run_suggestions


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-ai", action="store_true", help="skip all Claude calls")
    args = ap.parse_args()
    cfg, day = load_config(), today()

    audit = run_audit(cfg)
    prev = audit_on_or_before(day)  # read before saving, so a same-day re-run compares with the earlier run
    write_json(f"audits/{day}.json", audit)
    d = diff(prev, audit)

    write_generated(cfg, audit)
    ai = AI(cfg, enabled=not args.no_ai)
    ov = run_overrides(cfg, audit, day, ai)
    skip = handled_rules() if (cfg.get("overrides") or {}).get("enabled", True) else set()
    if (cfg.get("faqs") or {}).get("enabled", True):
        skip = skip | {"faq_schema_missing"}  # drafted into data/faqs.json for the clinic to approve
    faq = draft_faqs(cfg, audit, day, ai)
    md, n_static, n_ai = run_suggestions(cfg, audit, day, ai, skip_rules=skip)
    ov_md = summary_md(ov)
    if ov_md:
        head, _, rest = md.partition("\n")
        md = f"{head}\n\n{ov_md}\n{rest}"
    n_ov = len(ov["queued"]) + len(ov["canonicals"])
    # A second run on the same day must not wipe the fixes already written that morning.
    if n_static or n_ai or n_ov or not (DATA / f"suggestions/{day}.md").exists():
        write_text(f"suggestions/{day}.md", md)

    summary = ", ".join(f"{s['name']}: score {score(s)}, {len(s['issues'])} issues, {s['page_count']} pages"
                        for s in audit["sites"])
    print(f"[{day}] {summary}. New: {len(d['new'])}, resolved: {len(d['resolved'])}. "
          f"Fixes written: {n_static} rule based, {n_ai} by AI. Queued for the website: "
          f"{len(ov['queued'])} titles/descriptions, {len(ov['canonicals'])} canonicals "
          f"({len(ov['rejected'])} held back). "
          f"FAQ drafts for the clinic: {len(faq['drafted'])} new. AI spend this month: ${ai.spent()}")

    critical = [i for i in d["new"] if i["severity"] == "critical"]
    if critical:
        items = "".join(f"<li><b>{html.escape(i['rule'])}</b>: {html.escape(i['detail'])}<br>{html.escape(i['url'])}</li>"
                        for i in critical)
        text = "\n".join(f"- {i['rule']}: {i['detail']} ({i['url']})" for i in critical)
        print(send_email(f"ALERT: {len(critical)} new critical issue(s) on Shambhave sites",
                         f"<p>New today ({day}):</p><ul>{items}</ul>", text, f"alert-{day}"))
        print(send_chat("NEW critical SEO issue(s):\n" + text, f"alert-{day}"))

    # Critical issues and unmerged pull requests get a reminder until someone acts.
    try:
        nag = nag_text(cfg, day, issue_ages(day, severities=("critical",)), open_bot_prs())
    except Exception as e:
        nag = f"Critical-issue reminder failed: {type(e).__name__}"
    if nag:
        try:
            print(send_reminder(f"Shambhave SEO: waiting for a person ({day})", nag, day,
                                settings(cfg)["nag_email_every_days"]))
        except Exception as e:  # a mail problem must not stop the website fixes that run after this
            print(f"Reminder not sent: {type(e).__name__}")


if __name__ == "__main__":
    main()
