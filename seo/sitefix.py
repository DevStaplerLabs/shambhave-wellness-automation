"""Turn today's findings into small, safe code changes in the website repo, on a branch, as a pull request.

Rules:
- Only fixes listed here are ever made. Each is deterministic, idempotent and small.
- PHP files are syntax-checked with `php -l`; a fix that fails the check is dropped.
- Nothing is merged or deployed here. Merging the PR is the human approval step.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

MARK = "StaplerLabs SEO bot"

LLMS_ROUTE = """
// llms.txt per domain ({mark})
Route::get('/llms.txt', function () {{
    $site = (function_exists('is_foundation_site') && is_foundation_site()) ? 'foundation' : 'wellness';
    $file = resource_path('llms/' . $site . '.txt');
    abort_unless(is_file($file), 404);
    return response(file_get_contents($file), 200)->header('Content-Type', 'text/plain; charset=UTF-8');
}});
""".format(mark=MARK)

HTACCESS_BLOCK = (f"    # Block build and documentation files ({MARK})\n"
                  "    RewriteRule ^(composer\\.(json|lock|phar)|Dockerfile|docker-compose\\.yml|README\\.md|"
                  "security\\.conf|package(-lock)?\\.json|vite\\.config\\.js|artisan|phpunit\\.xml)$ - [F,L,NC]\n")


HOST_MARK = f"Canonical host: https, no www ({MARK})"
HOST_BLOCK = (f"    # {HOST_MARK}\n"
              "    RewriteCond %{REQUEST_URI} !^/\\.well-known/ [NC]\n"
              "    RewriteCond %{HTTP_HOST} ^www\\.(.+)$ [NC]\n"
              "    RewriteRule ^ https://%1%{REQUEST_URI} [L,R=301]\n"
              "    RewriteCond %{REQUEST_URI} !^/\\.well-known/ [NC]\n"
              "    RewriteCond %{HTTPS} !=on\n"
              "    RewriteCond %{HTTP:X-Forwarded-Proto} !=https\n"
              "    RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [L,R=301]\n\n")

OVERRIDES_PATH = "resources/seo/overrides.json"
HEAD_HOOK = ("{!! function_exists('seo_head') ? seo_head($__env->yieldContent('headtags')) "
             ": $__env->yieldContent('headtags') !!}")

# Appended once to app/helpers.php. Reads resources/seo/overrides.json and swaps the page's title, description
# and canonical for listed paths. Any error returns the page head unchanged.
SEO_HEAD_PHP = r"""

if (!function_exists('seo_head')) {
    /**
     * Per-page SEO overrides (StaplerLabs SEO bot). Paths listed in resources/seo/overrides.json get the
     * title, meta description and canonical given there; everything else is left exactly as it was.
     * Delete a path from the JSON file to go back to the text set in the admin panel.
     */
    function seo_head(string $html): string
    {
        try {
            static $all = null;
            if ($all === null) {
                $file = resource_path('seo/overrides.json');
                $all = is_file($file) ? (json_decode((string) file_get_contents($file), true) ?: []) : [];
            }
            $host = preg_replace('/^www\./', '', strtolower((string) request()->getHost()));
            $path = '/' . trim((string) request()->path(), '/');
            $o = $all[$host][$path] ?? null;
            if (!is_array($o)) {
                return $html;
            }
            $esc = function ($s) {
                return htmlspecialchars((string) $s, ENT_QUOTES, 'UTF-8');
            };
            $put = function ($pattern, $value, $html) {
                return preg_replace_callback($pattern, function ($m) use ($value) {
                    return $m[1] . $value . $m[2];
                }, $html);
            };
            if (!empty($o['title'])) {
                $t = $esc($o['title']);
                $n = 0;
                $html = preg_replace_callback('~<title>.*?</title>~is', function () use ($t) {
                    return '<title>' . $t . '</title>';
                }, $html, 1, $n);
                if (!$n) {
                    $html = '<title>' . $t . "</title>\n" . $html;
                }
                $html = $put('~(<meta\s+(?:property|name)="(?:og|twitter):title"\s+content=")[^"]*(")~i', $t, $html);
            }
            if (!empty($o['description'])) {
                $d = $esc($o['description']);
                $n = 0;
                $html = preg_replace_callback('~(<meta\s+name="description"\s+content=")[^"]*(")~i', function ($m) use ($d) {
                    return $m[1] . $d . $m[2];
                }, $html, -1, $n);
                if (!$n) {
                    $html = '<meta name="description" content="' . $d . "\" />\n" . $html;
                }
                $html = $put('~(<meta\s+(?:property|name)="(?:og|twitter):description"\s+content=")[^"]*(")~i', $d, $html);
            }
            if (!empty($o['canonical'])) {
                $c = $esc($o['canonical']);
                $n = 0;
                $html = preg_replace_callback('~(<link\s+rel="canonical"\s+href=")[^"]*(")~i', function ($m) use ($c) {
                    return $m[1] . $c . $m[2];
                }, $html, -1, $n);
                if (!$n) {
                    $html = '<link rel="canonical" href="' . $c . "\" />\n" . $html;
                }
            }
            return $html;
        } catch (\Throwable $e) {
            return $html;
        }
    }
}
"""


def _rules(issues):
    return {re.sub(r"_\d+$", "", i["rule"]) for i in issues}


def _php_ok(path):
    if not shutil.which("php"):
        return True
    r = subprocess.run(["php", "-l", str(path)], capture_output=True, text=True)
    return r.returncode == 0


def fix_static_sitemap_robots(repo, rules):
    """Static sitemap.xml/robots.txt in the web root override the per-domain routes. Remove them."""
    if not rules & {"sitemap_wrong_host", "robots_sitemap_wrong_host"}:
        return None
    web = (repo / "routes/web.php").read_text(encoding="utf-8")
    if "Route::get('/sitemap.xml'" not in web or "Route::get('/robots.txt'" not in web:
        return None  # only safe if the dynamic routes exist
    removed = [f for f in ("sitemap.xml", "robots.txt") if (repo / f).exists()]
    for f in removed:
        (repo / f).unlink()
    if not removed:
        return None
    return {"id": "static_sitemap_robots", "files": removed, "deleted": removed,
            "title": "Remove static sitemap.xml and robots.txt so each domain gets its own",
            "why": "Apache serves real files before Laravel routes, so both domains were serving the old main-site "
                   "sitemap (www URLs, 45 pages). The foundation's own pages were not submitted to Google."}


def fix_llms(repo, rules, generated_dir):
    """Per-domain llms.txt served by a small route (both domains share one web root)."""
    srcs = {k: Path(generated_dir) / k / "llms.txt" for k in ("wellness", "foundation")}
    if not all(p.exists() for p in srcs.values()):
        return None
    changed = []
    dest = repo / "resources/llms"
    dest.mkdir(parents=True, exist_ok=True)
    for k, src in srcs.items():
        new = src.read_text(encoding="utf-8")
        target = dest / f"{k}.txt"
        if not target.exists() or target.read_text(encoding="utf-8") != new:
            target.write_text(new, encoding="utf-8")
            changed.append(f"resources/llms/{k}.txt")
    web_p = repo / "routes/web.php"
    web = web_p.read_text(encoding="utf-8")
    if "Route::get('/llms.txt'" not in web:
        anchor = "Route::get('/robots.txt', [SitemapController::class, 'robots']);"
        if anchor not in web:
            return None
        backup = web
        web_p.write_text(web.replace(anchor, anchor + "\n" + LLMS_ROUTE, 1), encoding="utf-8")
        if not _php_ok(web_p):
            web_p.write_text(backup, encoding="utf-8")
            return None
        changed.append("routes/web.php")
    if not changed:
        return None
    return {"id": "llms_txt", "files": changed, "deleted": [],
            "title": "Add llms.txt for both domains",
            "why": "Gives AI assistants a clean summary of each site and its key pages. Rebuilt from live pages daily."}


def fix_htaccess_block(repo, rules):
    if "exposed_file" not in rules:
        return None
    p = repo / ".htaccess"
    if not p.exists():
        return None
    txt = p.read_text(encoding="utf-8")
    if "Block build and documentation files" in txt:
        return None
    lines = txt.splitlines(keepends=True)
    idx = next((i for i, l in enumerate(lines) if "RewriteRule ^scratch" in l), None)
    if idx is None:
        idx = next((i for i, l in enumerate(lines) if l.strip().lower() == "rewriteengine on"), None)
    if idx is None:
        return None
    lines.insert(idx + 1, HTACCESS_BLOCK)
    p.write_text("".join(lines), encoding="utf-8")
    return {"id": "htaccess_block", "files": [".htaccess"], "deleted": [],
            "title": "Block public access to build files (composer.lock, Dockerfile, README.md and similar)",
            "why": "These files reveal package versions and server setup. They are never needed by visitors."}


def fix_host_redirects(repo, rules):
    """www and http copies of both sites load with 200. One 301 to https without www, right after RewriteEngine On.
    Works for both domains because it keeps the requested host. /.well-known/ is left alone for SSL renewals."""
    if not rules & {"host_duplicate", "host_redirect_wrong"}:
        return None
    p = repo / ".htaccess"
    if not p.exists():
        return None
    txt = p.read_text(encoding="utf-8")
    if HOST_MARK in txt:
        return None
    lines = txt.splitlines(keepends=True)
    idx = next((i for i, l in enumerate(lines) if l.strip().lower() == "rewriteengine on"), None)
    if idx is None:
        return None
    lines.insert(idx + 1, "\n" + HOST_BLOCK)
    p.write_text("".join(lines), encoding="utf-8")
    return {"id": "host_redirects", "files": [".htaccess"], "deleted": [],
            "title": "301 www and http to https without www, on both domains",
            "why": "Today every page loads four ways (http/https, with/without www), and the www copy even sets "
                   "its own canonical. Google splits signals between the copies. The deploy's live check "
                   "follows redirects, so a redirect loop would fail it and roll back."}


def follow_redirects(overrides, web):
    """When the site now redirects a path (Route::redirect('/project', '/projects', 301)), its text moves with it.
    If the new path already has text of its own, that wins field by field and the old path fills the gaps, so a
    newer title never costs the page its description."""
    out = {h: dict(paths) for h, paths in overrides.items()}
    for old, new in re.findall(r"^Route::redirect\('(/[^'{]+)', '(/[^'{]+)', 301\);", web, re.M):
        for paths in out.values():
            if old in paths:
                paths[new] = {**paths.pop(old), **paths.get(new, {})}
    return out


def fix_seo_overrides(repo, overrides):
    """Install the overrides helper (once) and sync resources/seo/overrides.json with data/overrides.json."""
    if not overrides:
        return None
    changed, notes = [], []
    helpers = repo / "app/helpers.php"
    layout = repo / "resources/views/layouts/frontMaster.blade.php"
    if not helpers.exists() or not layout.exists():
        return None
    h = helpers.read_text(encoding="utf-8")
    if "function seo_head(" not in h:
        helpers.write_text(h.rstrip() + "\n" + SEO_HEAD_PHP, encoding="utf-8")
        if not _php_ok(helpers):
            helpers.write_text(h, encoding="utf-8")
            return None
        changed.append("app/helpers.php")
        notes.append("adds `seo_head()` to app/helpers.php")
    lt = layout.read_text(encoding="utf-8")
    if "seo_head(" not in lt:
        if lt.count("@yield('headtags')") != 1:
            return None
        layout.write_text(lt.replace("@yield('headtags')", HEAD_HOOK, 1), encoding="utf-8")
        changed.append("resources/views/layouts/frontMaster.blade.php")
        notes.append("frontMaster passes the page head through `seo_head()`")
    routes = repo / "routes/web.php"
    if routes.exists():
        overrides = follow_redirects(overrides, routes.read_text(encoding="utf-8"))
    target = repo / OVERRIDES_PATH
    new = json.dumps(overrides, indent=1, ensure_ascii=False, sort_keys=True) + "\n"
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    if new != old:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new, encoding="utf-8")
        changed.append(OVERRIDES_PATH)
    if not changed:
        return None
    before = json.loads(old) if old.strip() else {}
    lines = []
    for host, paths in overrides.items():
        for path, o in paths.items():
            was = before.get(host, {}).get(path, {})
            for k in ("title", "description", "canonical"):
                if o.get(k) and o.get(k) != was.get(k):
                    lines.append(f"- `{host}{path}` {k}: {o[k]}")
    detail = ("\n\nChanged entries:\n" + "\n".join(lines[:80]) + ("\n- ..." if len(lines) > 80 else "")) if lines else ""
    return {"id": "seo_overrides", "files": changed, "deleted": [],
            "title": f"Page titles, descriptions and canonicals ({len(lines)} changes)",
            "why": "Titles and descriptions live in the admin panel database, which the bot never touches. "
                   "These overrides sit in one JSON file and win over the database text for the listed paths only. "
                   "Foundation copies of clinic pages point their canonical to the clinic site. "
                   "Remove a path from the file to undo it." + (" Setup: " + "; ".join(notes) + "." if notes else "")
                   + detail}


def fix_twitter_card(repo, rules):
    if "twitter_card_missing" not in rules:
        return None
    p = repo / "resources/views/layouts/frontMaster.blade.php"
    if not p.exists():
        return None
    txt = p.read_text(encoding="utf-8")
    if "twitter:card" in txt:
        return None
    m = re.search(r"^([ \t]*)<meta property=\"og:image:alt\"[^\n]*\n", txt, re.M) or \
        re.search(r"^([ \t]*)<meta property=\"og:image\"[^\n]*\n", txt, re.M)
    if not m:
        return None
    tag = f'{m.group(1)}<meta name="twitter:card" content="summary_large_image" />\n'
    p.write_text(txt[: m.end()] + tag + txt[m.end():], encoding="utf-8")
    return {"id": "twitter_card", "files": ["resources/views/layouts/frontMaster.blade.php"], "deleted": [],
            "title": "Add twitter:card so shared links show a large preview",
            "why": "X/Twitter, Slack and some messaging apps use it; it falls back to the existing og: tags."}


# ---------- fixes in the page templates ----------

# Parts of a Blade file where "@context" is already safe: Laravel does not read directives inside these.
BLADE_SAFE = re.compile(r"@verbatim\b.*?@endverbatim\b|@php\b(?!\s*\().*?@endphp\b|<\?php.*?(?:\?>|\Z)|\{\{--.*?--\}\}", re.S)


def escape_context(text):
    """"@context" is also a Laravel directive, so a plain one in a template prints PHP code into the page.
    "@@context" prints as "@context"."""
    out, pos = [], 0
    esc = lambda t: re.sub(r"(?<![@\w])@context\b", "@@context", t)
    for m in BLADE_SAFE.finditer(text):
        out += [esc(text[pos:m.start()]), m.group(0)]
        pos = m.end()
    return "".join(out + [esc(text[pos:])])


def _edit(path, fn):
    """Apply fn to a file's text without changing its line endings. Returns True when it changed."""
    old = path.read_bytes().decode("utf-8")
    new = fn(old)
    if new == old:
        return False
    path.write_bytes(new.encode("utf-8"))
    return True


def _public_views(repo):
    return [p for d in ("FrontEndPanel", "layouts") for p in sorted((repo / "resources/views" / d).rglob("*.blade.php"))]


def fix_schema_leak(repo, rules):
    if "schema_php_leak" not in rules:
        return None
    files = [p.relative_to(repo).as_posix() for p in _public_views(repo) if _edit(p, escape_context)]
    if not files:
        return None
    return {"id": "schema_php_leak", "files": files, "deleted": [],
            "title": f"Make the schema readable again ({len(files)} templates)",
            "why": "Laravel reads `@context` in a template as its own command and prints PHP code into the schema, so "
                   "Google and AI assistants cannot read it. `@@context` prints the right text."}


SERVICE_ROUTE_OLD = "Route::get('/{ServiceNameURL}', [ServiceController::class, 'BindServiceDataForFrontEnd']);"
SERVICE_ROUTE_NEW = """Route::get('/{{ServiceNameURL}}', function ($slug) {{
    // One address per service: /aba-therapy goes to /service/aba-therapy ({mark})
    try {{
        $service = \\App\\Models\\ServiceModel::where('ServiceNameURL', $slug)->value('ServiceNameURL');
    }} catch (\\Throwable $e) {{
        $service = null;
    }}
    if ($service) {{
        $query = request()->getQueryString();
        return redirect('/service/' . rawurlencode($service) . ($query ? '?' . $query : ''), 301);
    }}
    return app()->make(ServiceController::class)->BindServiceDataForFrontEnd($slug);
}});""".format(mark=MARK)


def service_links(text):
    """Links built as /{slug} become /service/{slug}, the address in the sitemap and the canonical tag."""
    text = re.sub(r"""(["'])/(\{\{\s*\$\w+->ServiceNameURL\s*\}\})""", r"\1/service/\2", text)
    return re.sub(r"url\('/' \. (\$\w+->ServiceNameURL)\)", r"url('/service/' . \1)", text)


def fix_service_urls(repo, rules):
    """Each service loads at two addresses, and the site links to the one that is not in the sitemap."""
    if not rules & {"duplicate_url", "orphan_page"}:
        return None
    web = repo / "routes/web.php"
    old = web.read_bytes()
    if SERVICE_ROUTE_OLD.encode() not in old and SERVICE_ROUTE_NEW.encode() not in old.replace(b"\r\n", b"\n"):
        return None  # the route was rewritten by hand; leave the links alone too
    changed = []
    if _edit(web, lambda t: t.replace(SERVICE_ROUTE_OLD, SERVICE_ROUTE_NEW.replace("\n", "\r\n" if "\r\n" in t else "\n"), 1)):
        if not _php_ok(web):
            web.write_bytes(old)
            return None
        changed.append("routes/web.php")
    changed += [p.relative_to(repo).as_posix() for p in _public_views(repo) if _edit(p, service_links)]
    if not changed:
        return None
    return {"id": "service_urls", "files": changed, "deleted": [],
            "title": "One address per service page, with the site's own links pointing at it",
            "why": "Every service opens at both `/aba-therapy` and `/service/aba-therapy`. The sitemap lists the second, "
                   "but the cards and menus link to the first, so Google sees duplicates and 21 pages nothing links to. "
                   "Links now use `/service/...` and the short address redirects (301) to it. Old links keep working."}


def fix_preloader_alt(repo, rules):
    if "preloader_text" not in rules:
        return None
    p = repo / "resources/views/layouts/frontMaster.blade.php"
    if not p.exists() or not _edit(p, lambda t: re.sub(r'(<img\b[^>]*?\balt=")[^"]*Please wait[^"]*(")', r"\1\2", t, flags=re.I)):
        return None
    return {"id": "preloader_text", "files": ["resources/views/layouts/frontMaster.blade.php"], "deleted": [],
            "title": "Stop every page starting with \"Please wait...\"",
            "why": "The loading logo's alt text is the first text on every page, so search and AI tools read it before the "
                   "content. The image is decoration, so an empty alt is correct."}


FAQS_PATH = "resources/seo/faqs.json"
FAQ_PARTIAL_PATH = "resources/views/layouts/SeoFaqs.blade.php"
FAQ_INCLUDE = "@include('layouts.SeoFaqs')"
FAQ_PARTIAL = r"""{{-- FAQs approved by the clinic, from resources/seo/faqs.json (StaplerLabs SEO bot). Shows nothing for other pages. --}}
@php
    $seoFaqs = [];
    try {
        $seoFaqFile = resource_path('seo/faqs.json');
        $seoFaqAll = is_file($seoFaqFile) ? (json_decode((string) file_get_contents($seoFaqFile), true) ?: []) : [];
        $seoFaqHost = preg_replace('/^www\./', '', strtolower((string) request()->getHost()));
        $seoFaqs = $seoFaqAll[$seoFaqHost]['/' . trim((string) request()->path(), '/')] ?? [];
    } catch (\Throwable $e) {
        $seoFaqs = [];
    }
    $seoFaqSchema = [
        '@' . 'context' => 'https://schema.org',
        '@' . 'type' => 'FAQPage',
        'mainEntity' => array_map(function ($f) {
            return ['@' . 'type' => 'Question', 'name' => $f['q'],
                'acceptedAnswer' => ['@' . 'type' => 'Answer', 'text' => $f['a']]];
        }, $seoFaqs),
    ];
@endphp
@if (count($seoFaqs))
    <section class="seo-faqs" style="padding: 50px 0;">
        <div class="container">
            <div class="heading">
                <h2>Frequently asked questions</h2>
            </div>
            <div style="max-width: 860px; margin: 24px auto 0;">
                @foreach ($seoFaqs as $f)
                    <details style="border-bottom: 1px solid #DCE6DE; padding: 16px 4px;" @if ($loop->first) open @endif>
                        <summary style="cursor: pointer; font-weight: 600; color: #3C6745;">{{ $f['q'] }}</summary>
                        <p style="margin: 10px 0 0;">{{ $f['a'] }}</p>
                    </details>
                @endforeach
            </div>
        </div>
    </section>
    <script type="application/ld+json">{!! json_encode($seoFaqSchema, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_HEX_TAG) !!}</script>
@endif
"""


def fix_faqs(repo, faqs):
    """Show approved FAQs on service pages with matching schema. `faqs` comes from seo/faqs.py export()."""
    page = repo / "resources/views/FrontEndPanel/ServiceDetail.blade.php"
    target, partial = repo / FAQS_PATH, repo / FAQ_PARTIAL_PATH
    if not page.exists() or (not faqs and not target.exists()):
        return None
    changed = []
    text = page.read_bytes().decode("utf-8")
    if FAQ_INCLUDE not in text:
        start = text.find("@section('content')")
        end = text.find("@endsection", start)
        if start < 0 or end < 0:
            return None
        nl = "\r\n" if "\r\n" in text else "\n"
        page.write_bytes((text[:end] + "    " + FAQ_INCLUDE + nl + text[end:]).encode("utf-8"))
        changed.append("resources/views/FrontEndPanel/ServiceDetail.blade.php")
    for path, new in ((partial, FAQ_PARTIAL), (target, json.dumps(faqs, indent=1, ensure_ascii=False, sort_keys=True) + "\n")):
        if not path.exists() or path.read_bytes().decode("utf-8").replace("\r\n", "\n") != new:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(new.encode("utf-8"))
            changed.append(path.relative_to(repo).as_posix())
    if not changed:
        return None
    pages = [f"- `{h}{p}`: {len(f)} questions" for h, ps in faqs.items() for p, f in ps.items()]
    return {"id": "service_faqs", "files": changed, "deleted": [],
            "title": f"FAQs approved by the clinic ({len(pages)} pages)",
            "why": "Questions and answers shown on the page, with matching FAQPage schema. Only wording the clinic has "
                   "approved is included (data/faqs.json in the automation repo).\n\n" + "\n".join(pages)}


def apply_fixes(repo_dir, issues, generated_dir, overrides=None, faqs=None):
    repo = Path(repo_dir)
    rules = _rules(issues)
    out = []
    for fn in (lambda: fix_static_sitemap_robots(repo, rules), lambda: fix_host_redirects(repo, rules),
               lambda: fix_htaccess_block(repo, rules), lambda: fix_twitter_card(repo, rules),
               lambda: fix_schema_leak(repo, rules), lambda: fix_service_urls(repo, rules),
               lambda: fix_preloader_alt(repo, rules), lambda: fix_faqs(repo, faqs or {}),
               lambda: fix_llms(repo, rules, generated_dir), lambda: fix_seo_overrides(repo, overrides)):
        try:
            r = fn()
        except Exception as e:  # one bad fix must not block the others
            r = None
            print(f"fix skipped: {type(e).__name__}: {e}")
        if r:
            out.append(r)
    return out


def pr_body(fixes, day):
    parts = [f"Automated SEO fixes found by the daily check on {day}.\n",
             "**Merging this PR deploys the changed files to the live sites by FTP** (backup first, live check after, "
             "automatic rollback if either site fails to load).\n"]
    for f in fixes:
        parts.append(f"### {f['title']}\n{f['why']}\n\nFiles: " + ", ".join(f"`{x}`" for x in f["files"])
                     + (" (deleted)" if f["deleted"] else "") + "\n")
    parts.append("\n_Generated by the StaplerLabs SEO automation. Review the diff before merging._")
    return "\n".join(parts)


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
