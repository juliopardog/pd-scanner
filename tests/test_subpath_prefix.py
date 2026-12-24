"""The dashboard works behind a reverse proxy under a path prefix.

Production serves it at https://<host>/scanner/app/ through nginx, which strips
"/scanner" before the request reaches the API container. Root-absolute URLs such
as /app/css/app.css or /auth/me then miss the prefix and 404 at the host: the page
showed only the "PD" mark and never the sign-in form. Everything the page loads
must be relative (HTML, manifest, service worker) or prefixed at runtime (API calls).
"""
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pytest
from fastapi.testclient import TestClient

from scanner import api as api_mod

STATIC = Path(__file__).resolve().parent.parent / "scanner" / "static"
JS = STATIC / "js"
PREFIX = "/scanner"
HOST = "https://testserver"


class _Refs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for key in ("href", "src"):
            if a.get(key):
                self.refs.append(a[key])


def _index_refs() -> list[str]:
    p = _Refs()
    p.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return p.refs


def _local(refs):
    return [r for r in refs if not urlparse(r).scheme and not r.startswith("//")]


def _sw_files() -> list[str]:
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    return re.findall(r'"([^"]+)"', sw.split("const FILES = [")[1].split("];")[0])


def _js_sources():
    return {str(f.relative_to(JS)): f.read_text(encoding="utf-8") for f in sorted(JS.rglob("*.js"))}


# ------------------------------------------------------------ static checks ---

def test_index_html_uses_relative_asset_urls():
    local = _local(_index_refs())
    assert local, "index.html should reference its CSS, JS and icons"
    assert not [r for r in local if r.startswith("/")], local


def test_manifest_urls_are_relative():
    m = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))
    urls = [m["id"], m["start_url"], m["scope"]] + [i["src"] for i in m["icons"]]
    assert not [u for u in urls if u.startswith("/")], urls
    # Resolved at /app/ they are what they always were, so an installed app keeps its identity.
    base = "/app/manifest.webmanifest"
    assert urljoin(base, m["id"]) == "/app/" and urljoin(base, m["scope"]) == "/app/"
    assert urljoin(base, m["start_url"]) == "/app/#/brief"


def test_service_worker_has_no_hardcoded_app_path():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert '"/app/' not in sw and "'/app/" not in sw
    assert not [f for f in _sw_files() if f.startswith("/")]
    assert "self.location" in sw          # scope derived from where the worker lives


def test_service_worker_registered_relative_to_the_module():
    app = (JS / "app.js").read_text(encoding="utf-8")
    assert 'register("/app/' not in app and 'scope: "/app/"' not in app
    assert "import.meta.url" in app


def test_api_calls_go_through_the_prefix():
    api = (JS / "api.js").read_text(encoding="utf-8")
    assert "fetch(apiUrl(path)" in api and "import.meta.url" in api
    for name, src in _js_sources().items():
        # Any direct fetch must build its URL with apiUrl (or go through api()).
        for m in re.finditer(r"\bfetch\(\s*([^,)]+)", src):
            arg = m.group(1).strip()
            assert arg.startswith("apiUrl("), f"{name}: fetch({arg}) bypasses the base prefix"
        # No root-absolute links in templates (#/ hash links and external URLs are fine).
        assert not re.search(r"""(?:href|src)=["']/(?!/)""", src), f"{name} has a root-absolute link"


@pytest.mark.skipif(not shutil.which("node"), reason="Node unavailable")
def test_api_js_prefixes_paths_with_its_base():
    """api.js derives the prefix from its own URL: <prefix>/app/js/api.js -> <prefix>."""
    subprocess.run(["node", "--input-type=module", "-e", """
        import assert from "node:assert/strict";
        globalThis.window = { dispatchEvent() {} };
        globalThis.CustomEvent = class { constructor(n) { this.type = n; } };
        const seen = [];
        globalThis.fetch = async (url) => { seen.push(url); return { status: 200, ok: true, json: async () => ({}) }; };
        const m = await import("./api.js");
        const expected = new URL("../../", import.meta.resolve("./api.js")).pathname.replace(/\\/+$/, "");
        assert.equal(m.BASE, expected);
        await m.api("/auth/me", { cache: false });
        assert.equal(seen[0], expected + "/auth/me");
        assert.equal(m.apiUrl("https://sam.gov/x"), "https://sam.gov/x");
        assert.equal(m.apiUrl("//evil.example/x"), "//evil.example/x");
        // The same rule, applied to the production and local URLs.
        const base = (u) => new URL("../../", u).pathname.replace(/\\/+$/, "");
        assert.equal(base("https://h.example/scanner/app/js/api.js"), "/scanner");
        assert.equal(base("http://127.0.0.1:8000/app/js/api.js"), "");
    """], cwd=JS, check=True)


# ------------------------------------------------------ served under a prefix ---

def _stripping_proxy(inner):
    """Like the production nginx: only /scanner/... is forwarded, with the prefix removed."""
    async def proxy(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if not (path == PREFIX or path.startswith(PREFIX + "/")):
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"text/html")]})
                await send({"type": "http.response.body", "body": b"<html>nginx 404</html>"})
                return
            new = path[len(PREFIX):] or "/"
            scope = dict(scope, path=new, raw_path=new.encode())
        await inner(scope, receive, send)
    return proxy


@pytest.fixture
def proxied():
    with TestClient(_stripping_proxy(api_mod.app), base_url=HOST) as c:
        yield c


def _js_imports(rel_url: str, src: str) -> list[str]:
    deps = re.findall(r'^\s*import\b[^;]*?from\s+"(\.{1,2}/[^"]+)"', src, re.M)
    deps += re.findall(r'import\(\s*"(\.{1,2}/[^"]+)"\s*\)', src)
    deps += re.findall(r':\s*"(\./views/[^"]+\.js)"', src)          # the VIEWS map in app.js
    return [urljoin(rel_url, d) for d in deps]


def test_every_asset_loads_under_the_prefix(proxied):
    page = f"{HOST}{PREFIX}/app/"
    r = proxied.get(page)
    assert r.status_code == 200 and "<title>" in r.text
    urls = {urljoin(page, ref) for ref in _local(_index_refs())}
    # Manifest icons resolve against the manifest's own URL.
    man_url = urljoin(page, "manifest.webmanifest")
    man = proxied.get(man_url)
    assert man.status_code == 200
    urls |= {urljoin(man_url, i["src"]) for i in man.json()["icons"]}
    urls.add(urljoin(man_url, man.json()["start_url"]).split("#")[0])
    # The service worker (registered at ../sw.js from js/app.js) and what it precaches.
    sw_url = urljoin(urljoin(page, "js/app.js"), "../sw.js")
    urls.add(sw_url)
    urls |= {urljoin(sw_url, f) for f in _sw_files()}
    # Every module the app imports.
    for name, src in _js_sources().items():
        urls |= set(_js_imports(f"{page}js/{name}", src))
    for u in sorted(urls):
        assert u.startswith(f"{HOST}{PREFIX}/app/"), u
        assert proxied.get(u).status_code == 200, u


def test_api_answers_under_the_prefix(proxied):
    # The login form only appears on a 401 from /auth/me; a 404 left the page blank.
    assert proxied.get("/auth/me").status_code == 404          # nginx, not the API
    r = proxied.get(f"{PREFIX}/auth/me")
    assert r.status_code == 401 and r.headers["content-type"].startswith("application/json")


def test_app_without_slash_redirects_relative(proxied):
    r = proxied.get(f"{PREFIX}/app", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "app/"
    r = proxied.get(f"{PREFIX}/app")
    assert r.status_code == 200 and str(r.url) == f"{HOST}{PREFIX}/app/"
    with TestClient(api_mod.app, base_url=HOST) as direct:      # still fine without a proxy
        r = direct.get("/app")
        assert r.status_code == 200 and str(r.url) == f"{HOST}/app/"
