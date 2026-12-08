from __future__ import annotations

import json
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.config import Settings, parse_providers
from tests.fakebrain import FakeBrain, ITEMS, item_page

SITE = Path(__file__).parent / "site"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------------ fixture site + FakeWebChat backend
@pytest.fixture(scope="session")
def brain() -> FakeBrain:
    return FakeBrain()


@pytest.fixture(scope="session")
def site(brain):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(SITE), **kw)

        def log_message(self, *a):  # quiet
            pass

        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0].split("#")[0]
            if path.startswith("/item/") and path.endswith(".html"):
                try:
                    n = int(path[len("/item/"):-len(".html")])
                except ValueError:
                    n = -1
                if n in ITEMS:
                    return self._send(200, item_page(n), "text/html; charset=utf-8")
            if path in ("/", "/about.html", "/privacy.html"):
                return self._send(200, "<html><body><h1>Инфо</h1><p>Страница</p></body></html>",
                                  "text/html; charset=utf-8")
            return super().do_GET()

        def do_POST(self):  # noqa: N802
            if self.path != "/reply":
                return self._send(404, "nope", "text/plain")
            n = int(self.headers.get("content-length", 0))
            prompt = self.rfile.read(n).decode("utf-8")
            return self._send(200, brain.reply(prompt), "text/plain; charset=utf-8")

        def _send(self, code: int, body: str, ctype: str):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# ------------------------------------------------------------------ AI browser (C) stand-in with CDP port
@pytest.fixture(scope="session")
def cdp_url():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = p.chromium.executable_path
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="bp-cdp-")
    proc = subprocess.Popen(
        [exe, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
         "--no-first-run", "--no-default-browser-check", "--disable-background-timer-throttling",
         "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url + "/json/version", timeout=1).read()
            break
        except Exception:
            time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("test Chromium with CDP did not start")
    yield url
    proc.kill()
    proc.wait(timeout=10)
    shutil.rmtree(profile, ignore_errors=True)


FAKE_PROVIDERS = {
    "defaults": {
        "timeouts": {"new_chat_ms": 10000, "input_ms": 5000, "response_start_ms": 10000,
                     "response_total_ms": 30000, "stable_ms": 600, "block_wait_ms": 8000, "poll_ms": 100},
        "blocked": {"captcha": ["#captcha"]},
    },
    "providers": {
        "fake": {
            "title": "FakeChat",
            "hosts": ["127.0.0.1"],
            "new_chat": [{"action": "goto", "url": "{origin}/fakechat/ta.html"}],
            "input": {"selectors": ["#chat-input"]},
            "send": {"selectors": ["#send"], "fallback_key": "Enter"},
            "stop_generating": {"selectors": ["#stop"]},
            "last_response": {"selectors": [".msg.assistant .md"], "code_selectors": ["pre"]},
            "error_texts": ["FAKE RATE LIMIT"],
            "account": {"guest": ["#signin"], "domains": ["127.0.0.1"]},
        },
    },
}


@pytest.fixture
def fake_providers():
    return parse_providers(json.loads(json.dumps(FAKE_PROVIDERS)))


@pytest.fixture
def providers_file(tmp_path):
    p = tmp_path / "chat_providers.json"
    p.write_text(json.dumps(FAKE_PROVIDERS), encoding="utf-8")
    return p


@pytest.fixture
def test_settings(cdp_url, providers_file, tmp_path):
    return Settings(_env_file=None, cdp_url=cdp_url, chat_providers_file=str(providers_file),
                    history_dir=str(tmp_path / "history"), presets_user_file=str(tmp_path / "presets.user.json"),
                    router_providers="fake", worker_providers="fake", critic_providers="fake",
                    writer_providers="fake",
                    page_timeout_ms=15000, worker_concurrency=4, browser_concurrency=3)
