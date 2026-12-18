"""run_sitefix.py against a local git repository: one pull request that keeps growing."""
import json
import subprocess

import pytest

import run_sitefix
from seo import store


def g(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def setup(tmp_path, monkeypatch):
    data, origin, work = tmp_path / "data", tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    (work / "resources/views/layouts").mkdir(parents=True)
    (work / "resources/views/layouts/frontMaster.blade.php").write_text('<img src="l.svg" alt="Please wait..." />\n')
    (work / "routes").mkdir()
    (work / "routes/web.php").write_text("<?php\n")
    g(work, "add", "-A"); g(work, "commit", "-qm", "site"); g(work, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setattr(store, "DATA", data)
    monkeypatch.setattr(run_sitefix, "DATA", data)
    monkeypatch.setattr(run_sitefix, "today", lambda: "2026-12-16")
    monkeypatch.setattr(run_sitefix, "audit_on_or_before", lambda day: {"sites": [{"issues": [{"rule": "preloader_text"}]}]})
    monkeypatch.setenv("SITE_REPO_TOKEN", "x")
    monkeypatch.delenv("SITE_REPO_URL", raising=False)
    calls, prs = [], []

    def gh(method, path, token, **kw):
        calls.append((method, path, kw.get("json")))
        return prs if method == "GET" else {"html_url": "https://example.test/pull/1"}
    monkeypatch.setattr(run_sitefix, "gh", gh)
    real = run_sitefix.git
    monkeypatch.setattr(run_sitefix, "git", lambda repo, *a, **k: real(
        repo, *[str(origin) if str(x).startswith("https://x-access-token") else x for x in a], **k))
    return work, origin, data, calls, prs


def _bot_branch(work, prs, change, email="t@t"):
    g(work, "checkout", "-q", "-b", "seo-bot/2026-12-11")
    change()
    g(work, "add", "-A"); g(work, "-c", f"user.email={email}", "commit", "-qm", "bot")
    g(work, "push", "-q", "origin", "seo-bot/2026-12-11")
    g(work, "checkout", "-q", "main")
    prs.append({"number": 8, "html_url": "https://example.test/pull/8",
                "head": {"ref": "seo-bot/2026-12-11", "repo": {"full_name": run_sitefix.REPO}}})


def test_opens_a_pull_request(setup):
    _, origin, data, calls, _ = setup
    run_sitefix.main()
    assert calls[-1][0] == "POST" and "seo-bot/2026-12-16" in g(origin, "branch")


def test_adds_to_the_open_pull_request(setup):
    work, origin, data, calls, prs = setup
    _bot_branch(work, prs, lambda: (work / "titles.json").write_text("{}"))
    store.write_json("sitefix/2026-12-11.json", {"pr": "p", "fixes": [{"id": "seo_overrides", "title": "Titles", "why": "w",
                                                                      "files": ["titles.json"], "deleted": []}]})
    (work / "other.txt").write_text("merged by a person meanwhile")
    g(work, "add", "-A"); g(work, "commit", "-qm", "more"); g(work, "push", "-q", "origin", "main")
    run_sitefix.main()
    method, path, body = calls[-1]
    assert method == "PATCH" and path.endswith("/pulls/8")
    assert "Titles" in body["body"] and "Please wait" in body["body"]         # earlier fixes stay described
    files = g(origin, "ls-tree", "-r", "--name-only", "seo-bot/2026-12-11")
    assert "titles.json" in files and "other.txt" in files
    assert 'alt=""' in g(origin, "show", "seo-bot/2026-12-11:resources/views/layouts/frontMaster.blade.php")
    assert "Please wait" in g(origin, "show", "main:resources/views/layouts/frontMaster.blade.php")   # main untouched
    n = len(calls)
    run_sitefix.main()                                                        # nothing new: no second push or edit
    assert [c[0] for c in calls[n:]] == ["GET"]
    assert json.loads((data / "sitefix/2026-12-16.json").read_text())["branch"] == "seo-bot/2026-12-11"


def test_conflict_is_left_for_a_person(setup, capsys):
    work, origin, _, calls, prs = setup
    _bot_branch(work, prs, lambda: (work / "routes/web.php").write_text("<?php // bot\n"))
    (work / "routes/web.php").write_text("<?php // person\n")
    g(work, "commit", "-qam", "p"); g(work, "push", "-q", "origin", "main")
    before = g(origin, "rev-parse", "seo-bot/2026-12-11")
    run_sitefix.main()
    assert "conflicts" in capsys.readouterr().out and g(origin, "rev-parse", "seo-bot/2026-12-11") == before
    assert [c[0] for c in calls] == ["GET"]


def test_conflicted_bot_branch_is_rebuilt(setup, capsys):
    work, origin, _, calls, prs = setup
    _bot_branch(work, prs, lambda: (work / "routes/web.php").write_text("<?php // bot\n"), email=run_sitefix.BOT_EMAIL)
    (work / "routes/web.php").write_text("<?php // person\n")
    g(work, "commit", "-qam", "p"); g(work, "push", "-q", "origin", "main")
    run_sitefix.main()
    assert "rebuilt" in capsys.readouterr().out
    b = "seo-bot/2026-12-11"
    assert g(origin, "merge-base", "main", b).strip() == g(origin, "rev-parse", "main").strip()   # now on top of main
    assert "person" in g(origin, "show", f"{b}:routes/web.php")                                      # base kept
    assert 'alt=""' in g(origin, "show", f"{b}:resources/views/layouts/frontMaster.blade.php")       # fix applied again
    assert [c[0] for c in calls] == ["GET", "PATCH"]
