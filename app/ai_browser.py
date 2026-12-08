"""Start / arrange the AI browser (C): one window per chat provider, tiled, on a Windows virtual desktop.

    python -m app.ai_browser                  # windows on virtual desktop 2, then back to desktop 1
    python -m app.ai_browser --desktop 0      # current desktop, no switching
    python -m app.ai_browser --stay           # stay on desktop 2 afterwards
    python -m app.ai_browser --arrange        # only re-arrange an already running AI browser

Normally not run by hand: `blinkparse.bat` (python -m app) calls ensure() before starting the server.

New top-level windows appear on the active virtual desktop, so the script switches there first
(Win+Ctrl+Arrow / Win+Ctrl+D), opens and tiles the windows over CDP, then switches back.
"""
from __future__ import annotations

import argparse
import asyncio
import json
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

    VK_LWIN, VK_CONTROL, VK_LEFT, VK_RIGHT, VK_D, VK_F4 = 0x5B, 0x11, 0x25, 0x27, 0x44, 0x73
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

    @staticmethod
    def desktop_ids() -> list[bytes]:
        """GUIDs (16 raw bytes each, as in the registry) of the virtual desktops, in order."""
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops") as k:
                ids = winreg.QueryValueEx(k, "VirtualDesktopIDs")[0] or b""
        except OSError:
            return []
        return [ids[i:i + 16] for i in range(0, len(ids), 16)]

    @staticmethod
    def windows_on(desktop_id: bytes, skip_pids: set[int] | None = None) -> list[str]:
        """Titles of the user's ordinary windows (visible, titled, not tool windows) on that virtual desktop."""
        found = VirtualDesktops._enum_windows()
        return [t for t, d, pid in found if d == desktop_id and pid not in (skip_pids or set())]

    @staticmethod
    def _enum_windows() -> list[tuple[str, bytes, int]]:
        """(title, desktop GUID bytes, pid) of visible titled top-level non-tool windows."""
        import ctypes
        from ctypes import wintypes
        out: list[tuple[str, bytes, int]] = []
        user32 = ctypes.windll.user32
        GWL_EXSTYLE, WS_EX_TOOLWINDOW = -20, 0x80
        titles: list[tuple[int, str, int]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(hwnd, _):
            if user32.IsWindowVisible(hwnd) and not (user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW):
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                if buf.value.strip():
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    titles.append((hwnd, buf.value, pid.value))
            return True

        user32.EnumWindows(each, 0)
        ids = VirtualDesktops._desktop_of([h for h, _, _ in titles])
        for (h, t, pid), d in zip(titles, ids):
            if d is not None:
                out.append((t, d, pid))
        return out

    @staticmethod
    def _desktop_of(hwnds: list[int]) -> list[bytes | None]:
        """IVirtualDesktopManager::GetWindowDesktopId for each window (None: no desktop, e.g. system windows)."""
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort),
                        ("d4", ctypes.c_ubyte * 8)]

        def guid(s: str) -> GUID:
            return GUID.from_buffer_copy(uuid.UUID(s).bytes_le)

        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        mgr = ctypes.c_void_p()
        clsid, iid = guid("aa509086-5ca9-4c25-8f95-589d3c07b48a"), guid("a5cd92ff-29be-454c-8d04-d82879fb3f1b")
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, 0x1 | 0x4, ctypes.byref(iid), ctypes.byref(mgr)) != 0:
            return [None] * len(hwnds)
        vtbl = ctypes.cast(mgr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        get_id = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.POINTER(GUID))(vtbl[4])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
        out: list[bytes | None] = []
        try:
            for h in hwnds:
                g = GUID()
                ok = get_id(mgr, h, ctypes.byref(g)) == 0 and any(bytes(g))
                out.append(bytes(g) if ok else None)
        finally:
            release(mgr)
        return out

    def remove(self, target: int) -> bool:
        """Close virtual desktop `target` (0-based, never the first): switch there, Win+Ctrl+F4, come back.
        Windows still on it would move to the neighbour desktop — the caller checks it is empty first."""
        count, cur = self.state()
        if target <= 0 or target >= count:
            return False
        self.go_to(target)
        self._combo(self.VK_F4)
        # Windows lands on the left neighbour; go back to where the user was (its index shifts if it was to the right)
        self.go_to(min(cur - 1 if cur > target else cur, count - 2))
        return True

    @staticmethod
    def windows_by_title(parts: list[str]) -> dict[str, bytes]:
        """part -> desktop GUID (raw bytes) of the visible top-level window whose title contains it.
        Documented IVirtualDesktopManager::GetWindowDesktopId (works for windows of other processes)."""
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort),
                        ("d4", ctypes.c_ubyte * 8)]

        def guid(s: str) -> GUID:
            return GUID.from_buffer_copy(uuid.UUID(s).bytes_le)

        ole32, user32 = ctypes.windll.ole32, ctypes.windll.user32
        ole32.CoInitialize(None)
        mgr = ctypes.c_void_p()
        clsid, iid = guid("aa509086-5ca9-4c25-8f95-589d3c07b48a"), guid("a5cd92ff-29be-454c-8d04-d82879fb3f1b")
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, 0x1 | 0x4, ctypes.byref(iid), ctypes.byref(mgr)) != 0:
            return {}
        vtbl = ctypes.cast(mgr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        get_id = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.POINTER(GUID))(vtbl[4])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
        out: dict[str, bytes] = {}

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                for part in parts:
                    if part in buf.value and part not in out:
                        g = GUID()
                        if get_id(mgr, hwnd, ctypes.byref(g)) == 0:
                            out[part] = bytes(g)
            return True

        try:
            user32.EnumWindows(each, 0)
        finally:
            release(mgr)
        return out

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
async def off_desktop(cdp_url: str, providers: list[ProviderConfig], desktop: int) -> list[str]:
    """Providers whose chat window is NOT on virtual desktop `desktop` (1-based). Windows: a window is found by a
    temporary unique document.title of its chat tab (the window title shows it), then asked for its desktop."""
    ids = VirtualDesktops.desktop_ids()
    want = ids[desktop - 1] if 0 < desktop <= len(ids) else None
    token = f"blinkparse-{os.getpid()}-{int(time.time())}"
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
        cdp = await browser.new_browser_cdp_session()
        infos = (await cdp.send("Target.getTargets"))["targetInfos"]
        chosen, _ = plan_tabs([Target(i["targetId"], i["url"]) for i in infos if i["type"] == "page"], providers)
        want_tids = {t.target_id: pid for pid, t in chosen.items() if t is not None}
        marked: dict[str, tuple] = {}
        for ctx in browser.contexts:
            for pg in ctx.pages:
                try:
                    s = await ctx.new_cdp_session(pg)
                    tid = (await s.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
                    await s.detach()
                    if tid in want_tids:
                        pid = want_tids[tid]
                        old = await pg.title()
                        await pg.evaluate("(t) => { document.title = t }", f"{token}-{pid}")
                        marked[pid] = (pg, old)
                except Exception:  # noqa: BLE001
                    continue
        try:
            await asyncio.sleep(0.5)            # window titles follow the active tab's title
            found = await asyncio.to_thread(VirtualDesktops.windows_by_title, [f"{token}-{p}" for p in marked])
        finally:
            for pg, old in marked.values():
                try:
                    await pg.evaluate("(t) => { document.title = t }", old)
                except Exception:  # noqa: BLE001
                    pass
    return [pid for pid in marked if f"{token}-{pid}" in found and found[f"{token}-{pid}"] != want]


async def arrange(cdp_url: str, providers: list[ProviderConfig], log=print,
                  recreate: set[str] | None = None) -> dict[str, int]:
    """One window per provider, tiled 2×2. Returns provider -> windowId.
    recreate: providers whose window is re-opened (e.g. it is on another virtual desktop: new windows appear on
    the active one, and Windows does not let another process move a window between desktops)."""
    recreate = recreate or set()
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
            old = None
            if t is not None:
                win = (await cdp.send("Browser.getWindowForTarget", {"targetId": t.target_id}))["windowId"]
                if win not in used_windows and p.id not in recreate:
                    used_windows.add(win)
                    result[p.id] = t.target_id
                    continue
                # shares a window with another chat / on another desktop: reopen it in its own window here
                # (cookies keep the login). New window first: closing the last one would quit the browser.
                url, old = t.url, t.target_id
            else:
                url = p.start_url or f"https://{p.hosts[0]}/"
            tid = (await cdp.send("Target.createTarget", {"url": url, "newWindow": True}))["targetId"]
            if old is not None:
                await cdp.send("Target.closeTarget", {"targetId": old})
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
        await arrange(cdp_url, providers, recreate=set(getattr(args, "recreate", None) or ()))
        print(f"Готово: {len(providers)} окон. CDP: {cdp_url}")
        return 0
    finally:
        if vd is not None and not args.stay:
            await asyncio.sleep(0.5)
            vd.go_to(start_desktop)


def missing_providers(cdp_url: str, providers: list[ProviderConfig]) -> list[str]:
    """Providers of a running AI browser that have no tab."""
    raw = urllib.request.urlopen(cdp_url.rstrip("/") + "/json/list", timeout=2).read()
    targets = [Target(t["id"], t.get("url", "")) for t in json.loads(raw) if t.get("type") == "page"]
    chosen, _ = plan_tabs(targets, providers)
    return [pid for pid, t in chosen.items() if t is None]


def ensure(desktop: int = 2, log=print) -> bool:
    """Single entry point: the AI browser runs with one window per chat. Not running -> start it on virtual
    desktop `desktop` and come back; running but some chat window missing -> open it there; else nothing."""
    settings = get_settings()
    providers = list(load_providers(settings.providers_path).values())
    args = argparse.Namespace(desktop=desktop, stay=False, arrange=False, providers="", recreate=[])
    if cdp_alive(settings.cdp_url):
        try:
            miss = missing_providers(settings.cdp_url, providers)
        except Exception:  # noqa: BLE001
            miss = []
        off: list[str] = []
        if desktop > 0 and sys.platform == "win32":
            try:
                off = asyncio.run(off_desktop(settings.cdp_url, providers, desktop))
            except Exception as e:  # noqa: BLE001
                log(f"Не удалось проверить рабочие столы окон: {str(e).splitlines()[0][:120] if str(e) else e!r}")
        if not miss and not off:
            log("ИИ-браузер уже запущен, окна чатов на месте.")
            return True
        titles = {p.id: p.title for p in providers}
        if miss:
            log(f"ИИ-браузер запущен, нет окон: {', '.join(titles[m] for m in miss)} — открываю.")
        if off:
            log(f"Окна не на рабочем столе {desktop}: {', '.join(titles[o] for o in off)} — переоткрываю там.")
        args.arrange, args.recreate = True, off
    else:
        log("Запускаю ИИ-браузер" + (f" на рабочем столе {desktop}…" if desktop > 0 else "…"))
    try:
        return asyncio.run(_main(args)) == 0
    except Exception as e:  # noqa: BLE001
        log(f"ИИ-браузер не запустился: {str(e).splitlines()[0][:200] if str(e) else type(e).__name__}")
        return False


async def _close_browser(cdp_url: str) -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=5000)
        cdp = await browser.new_browser_cdp_session()
        try:
            await cdp.send("Browser.close")          # graceful: Chrome saves cookies / storage of the profile
        except Exception:  # noqa: BLE001 - the connection drops while the browser quits
            pass


def shutdown(desktop: int = 2, log=print) -> None:
    """On app exit: close the AI browser (all chat windows) and remove its virtual desktop if nothing else is
    left on it."""
    settings = get_settings()
    if cdp_alive(settings.cdp_url):
        log("Закрываю ИИ-браузер…")
        try:
            asyncio.run(_close_browser(settings.cdp_url))
        except Exception as e:  # noqa: BLE001
            log(f"ИИ-браузер не закрылся: {str(e).splitlines()[0][:150] if str(e) else e!r}")
        deadline = time.time() + 10
        while cdp_alive(settings.cdp_url) and time.time() < deadline:
            time.sleep(0.3)
        time.sleep(0.8)                              # windows disappear a moment after the process exits
    if desktop <= 1 or sys.platform != "win32":
        return
    try:
        vd = VirtualDesktops()
        ids = vd.desktop_ids()
        if len(ids) < desktop:
            return
        left = vd.windows_on(ids[desktop - 1])
        if left:
            shown = ", ".join(f"«{t[:40]}»" for t in left[:3]) + (" …" if len(left) > 3 else "")
            log(f"Рабочий стол {desktop} не удаляю: на нём есть другие окна ({shown}).")
            return
        if vd.remove(desktop - 1):
            log(f"Рабочий стол {desktop} удалён.")
    except Exception as e:  # noqa: BLE001
        log(f"Не удалось удалить рабочий стол {desktop}: {e}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ai_browser", description="BlinkParse AI browser: chat windows over CDP")
    ap.add_argument("--desktop", type=int, default=2, help="virtual desktop number (1-based); 0 = current")
    ap.add_argument("--stay", action="store_true", help="stay on that desktop afterwards")
    ap.add_argument("--arrange", action="store_true", help="only re-arrange an already running AI browser")
    ap.add_argument("--providers", default="", help="comma list, default: all from chat_providers.json")
    ap.add_argument("--close", action="store_true", help="close the AI browser and remove its desktop")
    args = ap.parse_args(argv)
    if args.close:
        shutdown(args.desktop)
        sys.exit(0)
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
