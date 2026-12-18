"""Keep one pull request in the website repo with the safe code fixes found so far.

If a bot pull request is already open, new fixes are added to its branch. Before, the bot stopped there, so one
unmerged pull request held back every later fix.

Needs SITE_REPO_TOKEN: a fine-grained GitHub token limited to the website repo with
Contents: read/write and Pull requests: read/write. Without it, this step is skipped.
"""
import os
import sys
import tempfile

import requests

from seo.faqs import export as export_faqs
from seo.faqs import load as load_faqs
from seo.overrides import export
from seo.overrides import load as load_overrides
from seo.sitefix import apply_fixes, git, pr_body
from seo.store import DATA, audit_on_or_before, read_json, today, write_json

REPO = os.environ.get("SITE_REPO", "DevStaplerLabs/shambhave-wellness-backend")
BASE = os.environ.get("SITE_BRANCH", "main")
API = "https://api.github.com"
BOT_EMAIL = "seo-bot@users.noreply.github.com"
ID = ("-c", "user.name=StaplerLabs SEO Bot", "-c", f"user.email={BOT_EMAIL}")


def gh(method, path, token, **kw):
    r = requests.request(method, API + path, timeout=60, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"}, **kw)
    r.raise_for_status()
    return r.json()


def update_branch(repo, branch):
    """Check out the open bot branch and bring the base branch into it. False when they conflict."""
    git(repo, "checkout", "-q", "-B", branch, f"origin/{branch}")
    if git(repo, *ID, "merge", "-q", "--no-edit", f"origin/{BASE}", check=False).returncode:
        git(repo, "merge", "--abort", check=False)
        return False
    return True


def only_bot_commits(repo, branch):
    """True when every commit on the branch that is not in the base was made by this bot."""
    emails = git(repo, "log", "--format=%ae", f"origin/{BASE}..origin/{branch}").stdout.split()
    return bool(emails) and set(emails) == {BOT_EMAIL}


def combined_fixes(day, branch, fixes):
    """Fixes already in this pull request plus today's, newest version of each, for the pull request text."""
    old = {}
    for p in sorted((DATA / "sitefix").glob("*.json")):
        r = read_json(f"sitefix/{p.name}", {})
        if r.get("branch", f"seo-bot/{p.stem}") == branch:
            old.update({f["id"]: f for f in r.get("fixes", [])})
    for f in fixes:
        files = sorted(set(f["files"]) | set(old.get(f["id"], {}).get("files", [])))
        old[f["id"]] = {**f, "files": files}
    return list(old.values())


def main():
    token = os.environ.get("SITE_REPO_TOKEN")
    url = os.environ.get("SITE_REPO_URL") or (f"https://x-access-token:{token}@github.com/{REPO}.git" if token else None)
    if not url:
        print("SITE_REPO_TOKEN not set: site fixer skipped")
        return
    day = today()
    audit = audit_on_or_before(day)
    if not audit:
        print("No audit yet")
        return
    issues = [i for s in audit["sites"] for i in s["issues"]]

    current = None
    if token and not os.environ.get("SITE_REPO_URL"):
        open_prs = gh("GET", f"/repos/{REPO}/pulls?state=open&per_page=50", token)
        current = next((p for p in open_prs if p["head"]["ref"].startswith("seo-bot/")
                        and (p["head"].get("repo") or {}).get("full_name") == REPO), None)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = os.path.join(tmp, "site")
        r = git(tmp, "clone", "-q", "--branch", BASE, url, repo, check=False)
        if r.returncode:
            print("Clone failed:", r.stderr.replace(token or "~~", "***")[:300])
            sys.exit(1)
        branch = current["head"]["ref"] if current else f"seo-bot/{day}"
        if not current:
            git(repo, "checkout", "-q", "-b", branch)
        rebuilt = old = False
        if current and not update_branch(repo, branch):
            if not only_bot_commits(repo, branch):
                print(f"{current['html_url']} conflicts with {BASE} and has commits by people. "
                      "A person needs to resolve or close it.")
                return
            # Only the bot wrote this branch, and every fix is worked out again from today's audit, so starting
            # again from the base loses nothing. Before, a conflict here stopped all fixes until a person stepped in.
            old = git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
            git(repo, "checkout", "-q", "-B", branch, f"origin/{BASE}")
            rebuilt = True
            print(f"{current['html_url']} conflicted with {BASE}: rebuilt from {BASE}")
        fixes = apply_fixes(repo, issues, DATA / "generated", overrides=export(load_overrides()),
                            faqs=export_faqs(load_faqs()))
        if not git(repo, "status", "--porcelain").stdout.strip():
            print("Nothing to fix in code today")
            return
        git(repo, "add", "-A")
        git(repo, *ID, "commit", "-q", "-m", "SEO fixes: " + "; ".join(f["title"] for f in fixes))
        push = ("push", "-q", f"--force-with-lease={branch}:{old}") if rebuilt else ("push", "-q")
        p = git(repo, *push, "origin", branch, check=False)
        if p.returncode:
            print("Push failed:", p.stderr.replace(token or "~~", "***")[:300])
            sys.exit(1)
        shown = fixes if rebuilt else combined_fixes(day, branch, fixes)
        title = f"SEO fixes {day}: " + ", ".join(f["id"] for f in shown)
        if current:
            gh("PATCH", f"/repos/{REPO}/pulls/{current['number']}", token, json={"title": title, "body": pr_body(shown, day)})
            link = current["html_url"]
            print("Added today's fixes to", link)
        elif token and not os.environ.get("SITE_REPO_URL"):
            pr = gh("POST", f"/repos/{REPO}/pulls", token,
                    json={"title": title, "head": branch, "base": BASE, "body": pr_body(fixes, day)})
            print("Opened", pr["html_url"])
            link = pr["html_url"]
        else:
            print("Pushed", branch)
            link = branch
        write_json(f"sitefix/{day}.json", {"pr": link, "branch": branch, "fixes": fixes})


if __name__ == "__main__":
    main()
