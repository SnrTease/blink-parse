"""Start / arrange the AI browser (C): one window per chat provider, tiled, on a Windows virtual desktop.

    python -m app.ai_browser                  # windows on virtual desktop 2, then back to desktop 1
    python -m app.ai_browser --desktop 0      # current desktop, no switching
    python -m app.ai_browser --stay           # stay on desktop 2 afterwards
    python -m app.ai_browser --arrange        # only re-arrange an already running AI browser

New top-level windows appear on the active virtual desktop, so the script switches there first
(Win+Ctrl+Arrow / Win+Ctrl+D), opens and tiles the windows over CDP, then switches back.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from .config import ProviderConfig, get_settings, load_providers

PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BlinkParse" / "ai-browser"
CHROME_FLAGS = [
    "--no-first-run", "--no-default-browser-check", "--hide-crash-restore-bubble",
    "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
]
BLANK_PREFIXES = ("about:blank", "chrome://newtab", "chrome://new-tab-page", "edge://newtab", "chrome-search://")


# ------------------------------------------------------------------ Windows virtual desktops
class VirtualDesktops:
    """Minimal switcher: reads desktop list from the registry, switches with Win+Ctrl hotkeys."""

    VK_LWIN, VK_CONTROL, VK_LEFT, VK_RIGHT, VK_D = 0x5B, 0x11, 0x25, 0x27, 0x44
    KEYUP, EXTENDED = 0x0002, 0x0001

    def __init__(self) -> None:
        import ctypes
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32

    def state(self) -> tuple[int, int]:
        """(number of desktops, index of the current one)."""
        import ctypes
        import winreg
        base = r"Software\Microsoft\Windows\CurrentVersion\Explorer"
        ids, cur = b"", None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + r"\VirtualDesktops") as k:
                try:
                    ids = winreg.QueryValueEx(k, "VirtualDesktopIDs")[0] or b""
                except OSError:
                    pass
                try:
                    cur = winreg.QueryValueEx(k, "CurrentVirtualDesktop")[0]
                except OSError:
                    pass
        except OSError:
            return 1, 0
        if cur is None:  # Windows 10 keeps it per session
            sid = ctypes.c_ulong()
            self.kernel32.ProcessIdToSessionId(self.kernel32.GetCurrentProcessId(), ctypes.byref(sid))
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                    base + rf"\SessionInfo\{sid.value}\VirtualDesktops") as k:
                    cur = winreg.QueryValueEx(k, "CurrentVirtualDesktop")[0]
            except OSError:
                cur = None
        guids = [ids[i:i + 16] for i in range(0, len(ids), 16)] or [b""]
        idx = guids.index(cur) if cur in guids else 0
        return len(guids), idx

    def _combo(self, key: int, extended: bool = False) -> None:
        ext = self.EXTENDED if extended else 0
        self.user32.keybd_event(self.VK_LWIN, 0, 0, 0)
        self.user32.keybd_event(self.VK_CONTROL, 0, 0, 0)
        self.user32.keybd_event(key, 0, ext, 0)
        self.user32.keybd_event(key, 0, ext | self.KEYUP, 0)
        self.user32.keybd_event(self.VK_CONTROL, 0, self.KEYUP, 0)
        self.user32.keybd_event(self.VK_LWIN, 0, self.KEYUP, 0)
        time.sleep(0.7)  # switch animation

    def go_to(self, target: int) -> None:
        """Switch to desktop `target` (0-based), creating desktops if needed."""
        count, cur = self.state()
        while count <= target:
            self._combo(self.VK_D)  # creates a new desktop at the end and switches to it
            count, cur = count + 1, count
        step = self.VK_RIGHT if target > cur else self.VK_LEFT
        for _ in range(abs(target - cur)):
            self._combo(step, extended=True)


# ------------------------------------------------------------------ browser
def find_chrome() -> str | None:
    cands = []
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            cands.append(rf"{base}\Google\Chrome\Application\chrome.exe")
    for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES")):
        if base:
            cands.append(rf"{base}\Microsoft\Edge\Application\msedge.exe")
    return next((c for c in cands if Path(c).exists()), None)


def cdp_alive(cdp_url: str) -> bool:
    try:
        urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=1).read()
        return True
    except Exception:
        return False


def launch_chrome(exe: str, port: int, first_url: str) -> None:
    PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([exe, f"--remote-debugging-port={port}", f"--user-data-dir={PROFILE}", *CHROME_FLAGS,
                      "--new-window", first_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ------------------------------------------------------------------ layout planning (pure, tested)
@dataclass
class Target:
    target_id: str
    url: str


def provider_of(url: str, providers: list[ProviderConfig]) -> ProviderConfig | None:
    host = urlparse(url).hostname
    return next((p for p in providers if p.matches_host(host)), None)


def plan_tabs(targets: list[Target], providers: list[ProviderConfig]) -> tuple[dict[str, Target | None], list[Target]]:
    """For every provider: its first existing tab (or None = must be opened). Plus blank tabs to close."""
    chosen: dict[str, Target | None] = {p.id: None for p in providers}
    blanks: list[Target] = []
    for t in targets:
        p = provider_of(t.url, providers)
        if p is not None and chosen[p.id] is None:
            chosen[p.id] = t
        elif p is None and (not t.url or t.url.startswith(BLANK_PREFIXES)):
            blanks.append(t)
    return chosen, blanks


def grid(n: int, left: int, top: int, width: int, height: int) -> list[dict]:
    cols = 1 if n == 1 else 2
    rows = max(1, math.ceil(n / cols))
    w, h = width // cols, height // rows
    return [{"left": left + (i % cols) * w, "top": top + (i // cols) * h, "width": w, "height": h}
            for i in range(n)]


# ------------------------------------------------------------------ arrange over CDP
async def arrange(cdp_url: str, providers: list[ProviderConfig], log=print) -> dict[str, int]:
    """One window per provider, tiled 2×2. Returns provider -> windowId."""
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
        cdp = await browser.new_browser_cdp_session()

        async def page_targets() -> list[Target]:
            infos = (await cdp.send("Target.getTargets"))["targetInfos"]
            return [Target(i["targetId"], i["url"]) for i in infos if i["type"] == "page"]

        chosen, blanks = plan_tabs(await page_targets(), providers)
        used_windows: set[int] = set()
        result: dict[str, str] = {}
        for p in providers:
            t = chosen[p.id]
            if t is not None:
                win = (await cdp.send("Browser.getWindowForTarget", {"targetId": t.target_id}))["windowId"]
                if win not in used_windows:
                    used_windows.add(win)
                    result[p.id] = t.target_id
                    continue
                # shares a window with another chat: reopen it in its own window (cookies keep the login)
                url = t.url
                await cdp.send("Target.closeTarget", {"targetId": t.target_id})
            else:
                url = p.start_url or f"https://{p.hosts[0]}/"
            tid = (await cdp.send("Target.createTarget", {"url": url, "newWindow": True}))["targetId"]
            used_windows.add((await cdp.send("Browser.getWindowForTarget", {"targetId": tid}))["windowId"])
            result[p.id] = tid
            log(f"  {p.title}: отдельное окно -> {url}")
        for b in blanks:
            if b.target_id not in result.values():
                try:
                    await cdp.send("Target.closeTarget", {"targetId": b.target_id})
                except Exception:
                    pass

        # screen work area in CSS px (same units as Browser.setWindowBounds)
        area = {"l": 0, "t": 0, "w": 1600, "h": 900}
        await asyncio.sleep(0.5)
        for ctx in browser.contexts:
            for pg in ctx.pages:
                try:
                    area = await pg.evaluate(
                        "({l: screen.availLeft||0, t: screen.availTop||0, w: screen.availWidth, h: screen.availHeight})")
                    break
                except Exception:
                    continue
            else:
                continue
            break
        windows: dict[str, int] = {}
        boxes = grid(len(providers), area["l"], area["t"], area["w"], area["h"])
        for p, box in zip(providers, boxes):
            win = (await cdp.send("Browser.getWindowForTarget", {"targetId": result[p.id]}))["windowId"]
            await cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": {"windowState": "normal"}})
            await cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": box})
            windows[p.id] = win
        # Playwright.stop() only drops the connection; the user's browser stays open.
        return windows


async def _main(args) -> int:
    settings = get_settings()
    allp = load_providers(settings.providers_path)
    wanted = [x.strip().lower() for x in args.providers.split(",")] if args.providers else list(allp)
    providers = [allp[p] for p in wanted if p in allp]
    if not providers:
        print("Нет провайдеров для открытия (проверьте --providers и chat_providers.json)")
        return 1
    cdp_url = settings.cdp_url
    port = urlparse(cdp_url).port or 9222
    vd = None
    start_desktop = 0
    if args.desktop > 0 and sys.platform == "win32":
        vd = VirtualDesktops()
        start_desktop = vd.state()[1]
    try:
        if cdp_alive(cdp_url):
            if not args.arrange:
                print("ИИ-браузер уже запущен — переставляю окна на текущем рабочем столе "
                      "(перенести окна существующего браузера на другой стол нельзя; закройте его, чтобы открыть на столе "
                      f"{args.desktop}).")
                vd = None
        elif args.arrange:
            print(f"ИИ-браузер не запущен ({cdp_url}).")
            return 1
        else:
            exe = find_chrome()
            if not exe:
                print("Chrome/Edge не найден.")
                return 1
            if vd is not None:
                print(f"Переключаюсь на рабочий стол {args.desktop}…")
                vd.go_to(args.desktop - 1)
            launch_chrome(exe, port, providers[0].start_url or f"https://{providers[0].hosts[0]}/")
            deadline = time.time() + 20
            while not cdp_alive(cdp_url):
                if time.time() > deadline:
                    print("CDP-порт не открылся за 20 с.")
                    return 1
                await asyncio.sleep(0.3)
            await asyncio.sleep(1.0)
        if vd is not None and args.arrange:
            # chat windows live there: a window re-opened by arrange() must appear on that desktop too
            print(f"Переключаюсь на рабочий стол {args.desktop}…")
            vd.go_to(args.desktop - 1)
            await asyncio.sleep(0.5)
        print("Открываю окна чатов:")
        await arrange(cdp_url, providers)
        print(f"Готово: {len(providers)} окон. CDP: {cdp_url}")
        return 0
    finally:
        if vd is not None and not args.stay:
            await asyncio.sleep(0.5)
            vd.go_to(start_desktop)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ai_browser", description="BlinkParse AI browser: chat windows over CDP")
    ap.add_argument("--desktop", type=int, default=2, help="virtual desktop number (1-based); 0 = current")
    ap.add_argument("--stay", action="store_true", help="stay on that desktop afterwards")
    ap.add_argument("--arrange", action="store_true", help="only re-arrange an already running AI browser")
    ap.add_argument("--providers", default="", help="comma list, default: all from chat_providers.json")
    sys.exit(asyncio.run(_main(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
