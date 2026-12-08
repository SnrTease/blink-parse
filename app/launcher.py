"""Start uvicorn in the main thread/loop and open the UI as a chromeless --app window."""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import uvicorn

UI_PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BlinkParse" / "ui-profile"  # parent: ui-<kind>


def free_port(preferred: int = 8000) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port")


def find_browser() -> tuple[str, str] | None:
    """(exe, kind). Chrome first: Edge with a fresh profile may ignore --app (first-run page, MSN consent,
    implicit Microsoft-account sign-in). Edge, then Playwright's Chromium are fallbacks."""
    found: dict[str, list[str]] = {"chrome": [], "edge": []}
    if sys.platform == "win32":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
            if base:
                found["chrome"].append(rf"{base}\Google\Chrome\Application\chrome.exe")
                found["edge"].append(rf"{base}\Microsoft\Edge\Application\msedge.exe")
    elif sys.platform == "darwin":
        found["chrome"].append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        found["edge"].append("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    for kind, names in (("chrome", ("google-chrome", "chrome")), ("edge", ("msedge", "microsoft-edge"))):
        for name in names:
            if p := shutil.which(name):
                found[kind].append(p)
    for kind in ("chrome", "edge"):
        for c in found[kind]:
            if Path(c).exists():
                return c, kind
    try:  # Playwright's bundled Chromium as last resort
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
            if exe and Path(exe).exists():
                return exe, "chromium"
    except Exception:
        pass
    for name in ("chromium", "chromium-browser"):
        if p := shutil.which(name):
            return p, "chromium"
    return None


def open_app_window(url: str) -> subprocess.Popen | None:
    found = find_browser()
    if not found:
        webbrowser.open(url)
        return None
    exe, kind = found
    profile = UI_PROFILE.parent / f"ui-{kind}"   # own profile per browser: Chrome and Edge never share a dir
    profile.mkdir(parents=True, exist_ok=True)
    args = [exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1200,820",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-features=Translate"]
    print(f"BlinkParse: UI window via {kind} ({exe})")
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def serve(port: int, mode: str) -> None:
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=port, loop="none",
                            log_level="info", access_log=False)
    server = uvicorn.Server(config)
    url = f"http://127.0.0.1:{port}"

    async def watch_window() -> None:
        while not server.started:
            if server.should_exit:
                return
            await asyncio.sleep(0.1)
        print(f"BlinkParse: {url}")
        if mode == "web":
            webbrowser.open(url)
            return
        if mode != "app":
            return
        proc = await asyncio.to_thread(open_app_window, url)  # sync Playwright lookup can't run in the loop
        if proc is None:
            return
        t0 = time.monotonic()
        while proc.poll() is None:
            await asyncio.sleep(0.5)
        if time.monotonic() - t0 < 3:
            print("UI window handed off to an already running browser — server keeps running (Ctrl+C to stop).")
            return
        print("UI window closed — shutting down.")
        server.should_exit = True

    await asyncio.gather(server.serve(), watch_window())


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="blinkparse", description="BlinkParse — smart multi-LLM scraper")
    ap.add_argument("--mode", choices=["app", "web", "none"], default="app",
                    help="app: chromeless window (default); web: normal tab; none: server only")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--desktop", type=int, default=2,
                    help="virtual desktop for the AI browser windows (1-based); 0 = current")
    ap.add_argument("--no-ai-browser", action="store_true", help="do not start the AI browser")
    ap.add_argument("--keep-ai-browser", action="store_true",
                    help="leave the AI browser and its desktop open on exit (default: AI_BROWSER_ON_EXIT)")
    args = ap.parse_args(argv)
    if not args.no_ai_browser:
        from .ai_browser import ensure
        if not ensure(args.desktop):
            print("Работаю без ИИ-браузера: запустите его кнопкой в интерфейсе (панель «Аккаунты»).")
    port = free_port(args.port)
    # Default Windows policy (Proactor) is required by Playwright; never switch to Selector / --reload.
    try:
        asyncio.run(serve(port, args.mode))
    except KeyboardInterrupt:
        pass
    finally:
        from .config import get_settings
        if not args.no_ai_browser and not args.keep_ai_browser and get_settings().ai_browser_on_exit == "close":
            from .ai_browser import shutdown
            try:
                shutdown(args.desktop)
            except KeyboardInterrupt:
                pass
