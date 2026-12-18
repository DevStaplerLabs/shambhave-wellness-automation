"""The template fixes: schema, service addresses, loading text and approved FAQs."""
import json
import shutil

import pytest

from seo import sitefix
from seo.sitefix import apply_fixes, escape_context, service_links

ISSUES = [{"rule": r} for r in ("schema_php_leak_0", "duplicate_url", "orphan_page", "preloader_text")]
FAQS = {"shambhavewellness.org": {"/service/a": [{"q": f"Q{i}?", "a": "Answer"} for i in range(3)]}}


@pytest.fixture
def repo(tmp_path):
    v = tmp_path / "resources/views"
    (v / "FrontEndPanel").mkdir(parents=True)
    (v / "layouts").mkdir()
    (v / "BackEndPanel").mkdir()
    (tmp_path / "routes").mkdir()
    (tmp_path / "routes/web.php").write_bytes(("<?php\r\n\r\n" + sitefix.SERVICE_ROUTE_OLD + "\r\n").encode())
    (v / "layouts/frontMaster.blade.php").write_text(
        "<img src=\"{{ asset('l.svg') }}\" alt=\"{{ $f ? 'A, Please wait...' : 'B, Please wait...' }}\" />\n<img alt=\"Team\" />\n")
    (v / "FrontEndPanel/ServiceDetail.blade.php").write_text(
        "@section('headtags')\n@endsection\n@section('content')\n"
        "<a href=\"/{{ $data->ServiceNameURL }}\">x</a>\n@endsection\n@section('script')\n@endsection\n")
    (v / "FrontEndPanel/index.blade.php").write_text("{!! json_encode(['@context' => 'x']) !!}\nreturn url('/' . $s->ServiceNameURL);\n")
    (v / "BackEndPanel/Manage.blade.php").write_text("<a href=\"/{{ $data->ServiceNameURL }}\">x</a>\n")
    return tmp_path


def test_escape_context_only_where_laravel_would_read_it():
    assert escape_context('{"@context": "x"}') == '{"@@context": "x"}'
    for safe in ('{"@@context": 1}', "@verbatim\n@context\n@endverbatim", "@php\n$a = ['@context' => 1];\n@endphp",
                 "<?php $a = '@context'; ?>", "{{-- @context --}}", "info@context.in", "@contextual"):
        assert escape_context(safe) == safe
    assert escape_context("@php($x = 1) '@context'") == "@php($x = 1) '@@context'"


def test_service_links():
    assert service_links("go('/{{ $d->ServiceNameURL }}')") == "go('/service/{{ $d->ServiceNameURL }}')"
    for same in ("/service/{{ $d->ServiceNameURL }}", "\"/{{ $d->CourseNameURL }}\"", "url('/service/' . $s->ServiceNameURL)"):
        assert service_links(same) == same


def test_all_template_fixes_once(repo):
    fixes = apply_fixes(repo, ISSUES, repo / "none", None, FAQS)
    assert [f["id"] for f in fixes] == ["schema_php_leak", "service_urls", "preloader_text", "service_faqs"]
    v = repo / "resources/views"
    web = (repo / "routes/web.php").read_bytes()
    assert b"301" in web and web.count(b"\n") == web.count(b"\r\n")        # line endings kept
    master = (v / "layouts/frontMaster.blade.php").read_text()
    assert 'alt=""' in master and 'alt="Team"' in master
    detail = (v / "FrontEndPanel/ServiceDetail.blade.php").read_text()
    assert detail.index("SeoFaqs") < detail.index("@section('script')") and detail.index("SeoFaqs") > detail.index("@section('content')")
    assert "/service/" not in (v / "BackEndPanel/Manage.blade.php").read_text()   # admin panel is never touched
    assert json.loads((repo / "resources/seo/faqs.json").read_text()) == FAQS
    assert apply_fixes(repo, ISSUES, repo / "none", None, FAQS) == []


def test_links_stay_when_the_route_was_changed_by_hand(repo):
    (repo / "routes/web.php").write_text("<?php\n// rewritten\n")
    assert sitefix.fix_service_urls(repo, {"duplicate_url"}) is None
    assert "/service/" not in (repo / "resources/views/FrontEndPanel/ServiceDetail.blade.php").read_text()


def test_nothing_without_approved_faqs_or_issues(repo):
    assert apply_fixes(repo, [], repo / "none", None, {}) == []


@pytest.mark.skipif(not shutil.which("php"), reason="php not installed")
def test_route_is_valid_php(repo):
    apply_fixes(repo, ISSUES, repo / "none")
    assert sitefix._php_ok(repo / "routes/web.php")


def test_titles_follow_a_redirect():
    web = "Route::redirect('/project', '/projects', 301);\nRoute::redirect('/services', '/service', 301);\n"
    o = {"h": {"/project": {"title": "A"}, "/project/x": {"title": "B"}, "/services": {"title": "C"}, "/service": {"title": "D"}}}
    out = sitefix.follow_redirects(o, web)
    assert out["h"]["/projects"] == {"title": "A"} and "/project" not in out["h"] and out["h"]["/project/x"]
    assert out["h"]["/service"] == {"title": "D"}                  # text already set for the new address wins
    assert "/project" in o["h"]                                    # the saved data is not changed


def test_redirect_keeps_old_description_when_new_path_has_a_title():
    o = {"f.org": {"/project": {"title": "Old", "description": "Kept"}, "/projects": {"title": "New"}}}
    out = sitefix.follow_redirects(o, "Route::redirect('/project', '/projects', 301);\n")
    assert out == {"f.org": {"/projects": {"title": "New", "description": "Kept"}}}
