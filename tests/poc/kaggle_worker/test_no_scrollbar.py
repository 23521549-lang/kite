"""No scrollbar anywhere (Thuận's law, 27/11 + 29/11): the web app must never show a
scrollbar — native or Mantine's own ScrollArea thumb — while staying scrollable.

Regression test for lane C6 (30/11/2026): the Chat history column renders a Mantine
``ScrollArea`` (``web/src/pages/Chat.tsx:676``). Its native scrollbar is hidden by the
global ``* { scrollbar-width: none }`` rule, but Mantine draws its own thumb (a div,
``.mantine-ScrollArea-scrollbar`` / ``.mantine-ScrollArea-thumb``) on hover — a visible
scrollbar in a column, which the law forbids. The global rule in ``web/src/app.css``
must hide that thumb too; the history list must still scroll.

Runs only when asked: KITE_WEB_PAGES=1 (same gate as test_web_pages.py).
KITE_PAGES_BROWSER=/path/to/chrome uses a browser of your own instead of Playwright's.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")

ROOT = Path(__file__).resolve().parents[3]

# 30 fake sessions so the history list genuinely overflows (viewport 680px tall,
# ~30 rows x ~50px) — the thumb only exists when there is something to scroll.
SESSIONS = [{"id": f"ses_c6_{i:02d}", "title": f"Phiên kiểm thử C6 số {i}",
             "time": {"created": 1730000000 + i * 86400, "updated": 1730000000 + i * 86400}}
            for i in range(30)]


class _OpenCodeHandler(BaseHTTPRequestHandler):
    """Minimal fake OpenCode server (same shape as lane C3's probe5)."""

    def log_message(self, *a): pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _path(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/opencode"):
            path = path[len("/api/opencode"):]
        return path

    def do_GET(self):  # noqa: N802
        path = self._path()
        if path == "/api/info":
            self._json({"version": "2.4.0"})
        elif path == "/api/session":
            self._json({"data": SESSIONS})
        elif path.endswith(("/message", "/permission", "/form")) or path.startswith("/api/agent"):
            self._json({"data": []})
        elif path == "/api/event":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path.startswith("/api/session/"):
            self._json({"data": SESSIONS[0]})
        else:
            self._json({"error": "not faked"}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self._path() == "/api/session":
            self._json({"data": SESSIONS[0]})
        else:
            self._json({"error": "not faked"}, 404)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm run build"
    chat_dir = tmp_path / "kite-chat"
    chat_dir.mkdir()
    (chat_dir / "opencode.json").write_text("{}\n")
    oc_port = _free_port()
    oc = ThreadingHTTPServer(("127.0.0.1", oc_port), _OpenCodeHandler)
    threading.Thread(target=oc.serve_forever, daemon=True).start()
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist,
                     chat_dir=chat_dir, opencode_url=f"http://127.0.0.1:{oc_port}")
    port = _free_port()
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port,
                                        log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)),
           "password": PASSWORD}
    web.should_exit = True
    thread.join(10)
    oc.shutdown()


VISIBLE_THUMB_JS = """(() => {
  const out = [];
  for (const el of document.querySelectorAll('.mantine-ScrollArea-scrollbar, .mantine-ScrollArea-thumb')) {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (r.width > 0 && r.height > 0 && cs.display !== 'none' && parseFloat(cs.opacity) > 0) {
      out.push({ cls: String(el.className).slice(0, 80), w: Math.round(r.width * 10) / 10,
                 h: Math.round(r.height * 10) / 10, opacity: cs.opacity, display: cs.display });
    }
  }
  return out;
})()"""

HISTORY_SCROLL_JS = """(() => {
  const vp = document.querySelector('.chat-history-list .mantine-ScrollArea-viewport');
  if (!vp) return { found: false };
  const before = vp.scrollTop;
  vp.scrollTop = 120;
  const after = vp.scrollTop;
  vp.scrollTop = 0;
  return { found: true, before, after, changed: after !== before,
           scrollHeight: vp.scrollHeight, clientHeight: vp.clientHeight,
           scrollbarWidth: getComputedStyle(vp).scrollbarWidth };
})()"""


def test_chat_history_shows_no_scrollbar_but_still_scrolls(server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]}
                                               if own else {"args": ["--no-sandbox"]}))
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=15_000)
            page.goto(server["url"] + "/chat")
            page.locator(".chat-history-list").wait_for(timeout=15_000)
            page.wait_for_timeout(1500)
            # No native page scrollbar.
            assert page.evaluate("window.innerWidth - document.documentElement.clientWidth") == 0
            # No Mantine thumb at rest …
            assert page.evaluate(VISIBLE_THUMB_JS) == []
            # … and none appears when the user hovers the overflowing list.
            page.locator(".chat-history-list").first.hover(timeout=5_000)
            page.wait_for_timeout(1200)
            assert page.evaluate(VISIBLE_THUMB_JS) == [], "Mantine ScrollArea thumb visible on hover"
            # … while the list itself still scrolls.
            scrolled = page.evaluate(HISTORY_SCROLL_JS)
            assert scrolled["found"] and scrolled["scrollHeight"] > scrolled["clientHeight"]
            assert scrolled["changed"], f"history list does not scroll: {scrolled}"
        finally:
            browser.close()
