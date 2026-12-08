"""LLM layer: drives logged-in web-chat tabs (browser C) over CDP.

One TabSlot per physical tab, each with its own asyncio.Lock: a tab serves one prompt at a time,
different tabs (DeepSeek + Gemini + Qwen + ...) work in parallel.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from playwright.async_api import Browser, CDPSession, Locator, Page, Playwright

from .config import ProviderConfig, SetupStep
from .schemas import CdpStatus, ChatTab, ProviderStatus, TabState

LogFn = Callable[[str, str, "str | None"], Any]  # (level, message, tab_id)


class ChatError(Exception):
    """Generic failure of one chat call; caller may fall back to another tab."""


class ChatBlocked(ChatError):
    """Login / captcha was not resolved by the user in time."""


class ChatTimeout(ChatError):
    pass


class ChatLimit(ChatError):
    """Provider reported rate limit / overload; tab goes to cooldown."""


class NoTabsError(Exception):
    """No usable tab for the requested providers."""


@dataclass
class ChatReply:
    text: str
    provider: str
    tab_id: str
    ms: int
    chars_in: int
    chars_out: int
    chat_url: str | None = None


@dataclass
class TabSlot:
    tab_id: str
    provider: ProviderConfig
    page: Page
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: TabState = "ready"
    cooldown_until: float = 0.0
    calls: int = 0
    cdp: CDPSession | None = None
    gone: bool = False
    setup_at: float = -1.0          # monotonic time of the last model/mode setup
    model: str | None = None        # what setup selected, for logs
    emulated: tuple[int, int] | None = None   # desktop-size viewport override while the window is small

    def info(self, title: str | None = None) -> ChatTab:
        return ChatTab(tab_id=self.tab_id, provider=self.provider.id, title=title or "",
                       url=self.page.url if not self.page.is_closed() else "", state=self.state)


# ---------------------------------------------------------------- in-page scripts
STATE_JS = r"""
(a) => {
  const vis = (el) => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  const q = (sels) => { if (!sels || !sels.length) return []; try { return Array.from(document.querySelectorAll(sels.join(','))) } catch (e) { return [] } };
  // response selectors are ordered candidates (NOT a union): first selector with matches wins
  const first = (sels) => { for (const s of sels || []) { try { const r = document.querySelectorAll(s); if (r.length) return Array.from(r); } catch (e) {} } return []; };
  const res = first(a.response);
  const last = res.length ? res[res.length - 1] : null;
  let text = '', code = '';
  if (last) {
    let node = last;
    if (a.exclude.length && last.querySelector(a.exclude.join(','))) {
      node = last.cloneNode(true);
      node.querySelectorAll(a.exclude.join(',')).forEach(e => e.remove());
      text = node.textContent || '';
    } else {
      text = last.innerText || last.textContent || '';
    }
    if (a.code.length) {
      try { code = Array.from(node.querySelectorAll(a.code.join(','))).map(e => e.textContent || '').join('\n\n'); } catch (e) {}
    }
  }
  const stop = q(a.stop).some(vis);
  let blocked = null;
  if (q(a.captcha).some(vis)) blocked = 'captcha';
  else if (q(a.login).some(vis)) blocked = 'login';
  let error = null;
  if (a.errors.length) {
    const hay = [];
    if (text.length < 400) hay.push(text);
    q(a.errorSel).filter(vis).forEach(e => hay.push(e.innerText || ''));
    const low = hay.join('\n').toLowerCase();
    for (const t of a.errors) if (low.includes(t.toLowerCase())) { error = t; break; }
  }
  return {count: res.length, text, code, stop, blocked, error};
}
"""

BLOCKED_JS = r"""
(a) => {
  const vis = (el) => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  const q = (sels) => { if (!sels || !sels.length) return []; try { return Array.from(document.querySelectorAll(sels.join(','))) } catch (e) { return [] } };
  if (q(a.captcha).some(vis)) return 'captcha';
  if (q(a.login).some(vis)) return 'login';
  return null;
}
"""

ACCOUNT_JS = r"""
(a) => {
  const vis = (el) => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  const q = (sels) => { if (!sels || !sels.length) return []; try { return Array.from(document.querySelectorAll(sels.join(','))) } catch (e) { return [] } };
  if (q(a.captcha).some(vis)) return 'captcha';
  if (q(a.login).some(vis)) return 'login';
  if (q(a.guest).some(vis)) return 'guest';
  if (a.guestText) {
    let re = null; try { re = new RegExp(a.guestText, 'i') } catch (e) {}
    if (re && q(['button', 'a', '[role=button]']).some(el => vis(el) && re.test((el.innerText || '').trim()))) return 'guest';
  }
  return 'ok';
}
"""

GUEST_CLICK_JS = r"""
(a) => {
  const vis = (el) => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  let els = [];
  try { if (a.guest.length) els = Array.from(document.querySelectorAll(a.guest.join(','))) } catch (e) {}
  if (a.guestText) {
    let re = null; try { re = new RegExp(a.guestText, 'i') } catch (e) {}
    if (re) els = els.concat(Array.from(document.querySelectorAll('button,a,[role=button]'))
                                .filter(el => re.test((el.innerText || '').trim())));
  }
  const el = els.find(vis);
  if (el) { el.click(); return true }
  return false;
}
"""

PASTE_JS = r"""
(el, text) => {
  el.focus();
  const dt = new DataTransfer();
  dt.setData('text/plain', text);
  const ev = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
  const notHandled = el.dispatchEvent(ev);
  if (notHandled) {
    if (el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement) {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, text);
      el.dispatchEvent(new Event('input', {bubbles: true}));
    } else {
      document.execCommand('insertText', false, text);
    }
  }
}
"""

# Clicks the last "copy code" button of the last answer and captures the text WITHOUT touching the system
# clipboard (navigator.clipboard / copy event are intercepted only while capturing). Needed where code blocks
# are virtualised editors (Qwen renders code with Monaco: only visible lines exist in the DOM).
COPY_JS = r"""
async (a) => {
  if (!window.__bpHooked) {
    window.__bpHooked = true;
    const cb = navigator.clipboard;
    if (cb && cb.writeText) {
      const orig = cb.writeText.bind(cb);
      cb.writeText = (t) => { if (window.__bpCapture) { window.__bpCopied = String(t); return Promise.resolve(); } return orig(t); };
    }
    if (cb && cb.write) {
      const origW = cb.write.bind(cb);
      cb.write = async (items) => {
        if (!window.__bpCapture) return origW(items);
        for (const it of items) if (it.types.includes('text/plain')) window.__bpCopied = await (await it.getType('text/plain')).text();
      };
    }
    document.addEventListener('copy', (e) => {
      if (!window.__bpCapture) return;
      const s = (e.clipboardData && e.clipboardData.getData('text/plain')) || window.getSelection().toString();
      if (s) window.__bpCopied = s;
      e.preventDefault();
    }, true);
  }
  let res = [];
  for (const s of a.response) { try { const r = document.querySelectorAll(s); if (r.length) { res = Array.from(r); break; } } catch (e) {} }
  const last = res[res.length - 1];
  if (!last) return null;
  let btns = [];
  for (const s of a.copy) { try { btns = btns.concat(Array.from(last.querySelectorAll(s))); } catch (e) {} }
  const btn = btns[btns.length - 1];
  if (!btn) return null;
  window.__bpCopied = null;
  window.__bpCapture = true;
  try {
    btn.click();
    for (let i = 0; i < 20 && window.__bpCopied === null; i++) await new Promise(r => setTimeout(r, 50));
  } finally {
    window.__bpCapture = false;
  }
  return window.__bpCopied;
}
"""

SELECT_JS = r"""
async (a) => {
  const vis = el => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const text = e => (e.innerText || '').trim().replace(/\s+/g, ' ');
  const ver = t => { const m = t.match(/(\d+(?:\.\d+)?)/); return m ? parseFloat(m[1]) : -1; };
  const q = s => { try { return Array.from(document.querySelectorAll(s)).filter(vis); } catch (e) { return []; } };
  const poll = async (fn, ms) => { const end = Date.now() + ms; let r = fn();
    while (!r.length && Date.now() < end) { await sleep(150); r = fn(); } return r; };
  const open = q(a.items).length ? [] : a.open;   // menu left open -> don't toggle it shut
  for (const o of open) {             // SPA re-renders after a new chat: wait for the opener
    const el = (await poll(() => q(o), a.timeout))[0];
    if (!el) return {status: 'no_opener', opener: o};
    el.click();                       // JS click: not blocked by overlays in small windows
    await sleep(a.wait);
  }
  const items = await poll(() => q(a.items), a.timeout);
  let chosen = null;
  for (const p of a.prefer) {
    const rx = new RegExp(p, 'i');
    const m = items.filter(e => rx.test(text(e)));
    if (m.length) { chosen = a.pick === 'newest' ? m.reduce((x, y) => ver(text(y)) > ver(text(x)) ? y : x) : m[0]; break; }
  }
  if (!chosen) return {status: 'no_match', items: items.map(text).slice(0, 12)};
  let already = false;
  try { already = !!a.selected && (chosen.matches(a.selected) || !!chosen.querySelector(a.selected)); } catch (e) {}
  if (!already) { chosen.click(); await sleep(a.wait); }
  return {status: already ? 'kept' : 'selected', text: text(chosen).slice(0, 60)};
}
"""

TOGGLE_JS = r"""
async (a) => {
  const vis = el => !!el && (el.offsetParent !== null || el.getClientRects().length > 0);
  const rx = new RegExp(a.text, 'i');
  const find = () => { try { return Array.from(document.querySelectorAll(a.items)).filter(vis).find(e => rx.test((e.innerText || '').trim())); } catch (e) { return null; } };
  let el = find();
  for (const end = Date.now() + a.timeout; !el && Date.now() < end; el = find()) await new Promise(r => setTimeout(r, 150));
  if (!el) return {status: 'missing'};
  const isOn = () => { try { return el.matches(a.on_when) || el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-checked') === 'true'; } catch (e) { return false; } };
  if (isOn() === a.on) return {status: 'kept', on: a.on};
  el.click();
  await new Promise(r => setTimeout(r, a.wait));
  return {status: isOn() === a.on ? 'switched' : 'failed', on: a.on};
}
"""

INPUT_LEN_JS = r"""
(el) => ('value' in el && typeof el.value === 'string') ? el.value.length : (el.innerText || '').trim().length
"""


INCOMPLETE_GRACE_S = 10.0
# Chats switch to a mobile layout (other buttons, no model menu) in small windows, e.g. 4 windows in a grid.
# While we work in such a tab its viewport is emulated at least this big; cleared when the user must act.
MIN_VIEWPORT = (1100, 640)
VIEW_MARK = "blinkparse-view"      # window.name of tabs opened for the user to read: never pooled


def looks_incomplete(text: str) -> bool:
    """Heuristic: answer stopped changing but JSON / code fence is still open."""
    if text.count("```") % 2 == 1:
        return True
    start = text.find("{")
    return start != -1 and text.count("{", start) > text.count("}", start)


async def _call_log(log: LogFn | None, level: str, msg: str, tab_id: str | None = None) -> None:
    if log is None:
        return
    r = log(level, msg, tab_id)
    if inspect.isawaitable(r):
        await r


class CdpHub:
    """Connection to the user's AI browser + pool of chat tabs."""

    def __init__(self, playwright: Playwright, cdp_url: str, providers: dict[str, ProviderConfig],
                 cooldown_s: int = 600, setup_every_s: int = 600, blocked_policy: str = "skip",
                 blocked_recheck_s: int = 30):
        self._pw = playwright
        self.cdp_url = cdp_url
        self.providers = providers
        self.cooldown_s = cooldown_s
        self.setup_every_s = setup_every_s
        self.blocked_policy = blocked_policy        # "skip": move on to another tab; "wait": wait for the user
        self.blocked_recheck_s = blocked_recheck_s  # skipped tab is offered again after this many seconds
        self.reserved: set[str] = set()             # CDP target ids of tabs opened for the user to read
        self.browser: Browser | None = None
        self.error: str | None = None
        self._slots: dict[str, TabSlot] = {}
        self._by_page: dict[int, TabSlot] = {}
        self._titles: dict[str, str] = {}
        self._viewing: set[int] = set()
        self._logins: dict[str, asyncio.Task] = {}  # provider id -> watcher of its open sign-in window
        self._login_pages: dict[str, Page] = {}
        self._cond = asyncio.Condition()
        self._connect_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self.listeners: set[Callable[[ChatTab], Any]] = set()

    # ------------------------------------------------------------ connection
    @property
    def connected(self) -> bool:
        return self.browser is not None and self.browser.is_connected()

    async def connect(self) -> bool:
        async with self._connect_lock:
            if self.connected:
                return True
            self.browser = None
            self._slots.clear()
            self._by_page.clear()
            try:
                self.browser = await self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=5000)
                self.error = None
                return True
            except Exception as e:  # noqa: BLE001
                first = (str(e).strip().splitlines() or [type(e).__name__])[0]
                self.error = (f"Нет CDP-подключения к {self.cdp_url}: {first[:200]}. "
                              f"Запустите blinkparse.bat заново или нажмите «Запустить ИИ-браузер» в панели «Аккаунты».")
                return False

    def status(self) -> CdpStatus:
        version = None
        if self.connected:
            try:
                version = self.browser.version  # type: ignore[union-attr]
            except Exception:
                version = None
        return CdpStatus(url=self.cdp_url, connected=self.connected, browser=version,
                         error=None if self.connected else self.error)

    async def close(self) -> None:
        # Never close the user's browser: Playwright.stop() just drops the CDP connection.
        self.browser = None
        self._slots.clear()
        self._by_page.clear()

    # ------------------------------------------------------------ scanning
    def _provider_for(self, url: str) -> ProviderConfig | None:
        host = urlparse(url).hostname
        for p in self.providers.values():
            if p.matches_host(host):
                return p
        return None

    async def scan(self) -> list[TabSlot]:
        if not await self.connect():
            return []
        async with self._scan_lock:
            assert self.browser
            live_pages: list[Page] = []
            for ctx in self.browser.contexts:
                live_pages.extend(p for p in ctx.pages if not p.is_closed())
            live_ids = {id(p) for p in live_pages}
            # drop closed / re-targeted tabs (never a tab in use)
            for key, slot in list(self._by_page.items()):
                still = key in live_ids and not slot.page.is_closed()
                prov = self._provider_for(slot.page.url) if still else None
                if (not still or prov is None or prov.id != slot.provider.id) and not slot.lock.locked():
                    slot.gone = True
                    self._by_page.pop(key, None)
                    self._slots.pop(slot.tab_id, None)
            for page in live_pages:
                if id(page) in self._by_page or id(page) in self._viewing:
                    continue
                prov = self._provider_for(page.url)
                if prov is None or self.login_open(prov.id):
                    continue                    # sign-in in progress: its popups must not become chat tabs
                try:
                    marked = await page.evaluate("() => window.name") == VIEW_MARK
                except Exception:  # noqa: BLE001
                    marked = False
                if marked:                      # opened for reading via "Открыть чат" (survives restarts)
                    self._viewing.add(id(page))
                    continue
                slot = await self._make_slot(page, prov)
                if slot.tab_id in self.reserved:
                    self._viewing.add(id(page))
                    continue
                self._by_page[id(page)] = slot
                self._slots[slot.tab_id] = slot
            for slot in self._slots.values():
                try:
                    self._titles[slot.tab_id] = await slot.page.title()
                except Exception:
                    pass
                if slot.state in ("cooldown", "blocked") and not slot.lock.locked() \
                        and time.monotonic() >= slot.cooldown_until:
                    self._set_state(slot, "ready")
            return list(self._slots.values())

    async def _make_slot(self, page: Page, prov: ProviderConfig) -> TabSlot:
        tab_id = f"{prov.id}-{id(page):x}"
        cdp = None
        try:
            cdp = await page.context.new_cdp_session(page)
            info = await cdp.send("Target.getTargetInfo")
            tab_id = info["targetInfo"]["targetId"]
            # keep background tabs rendering the streamed answer
            await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except Exception:
            pass
        return TabSlot(tab_id=tab_id, provider=prov, page=page, cdp=cdp)

    def tabs(self) -> list[ChatTab]:
        return [s.info(self._titles.get(s.tab_id)) for s in self._slots.values()]

    def provider_statuses(self) -> list[ProviderStatus]:
        tabs = self.tabs()
        return [ProviderStatus(id=p.id, title=p.title, tabs=[t for t in tabs if t.provider == p.id])
                for p in self.providers.values()]

    def connected_tabs(self) -> dict[str, int]:
        out = {pid: 0 for pid in self.providers}
        for s in self._slots.values():
            out[s.provider.id] = out.get(s.provider.id, 0) + 1
        return out

    def usable_providers(self, allowed_tabs: set[str] | None) -> set[str]:
        return {s.provider.id for s in self._slots.values()
                if allowed_tabs is None or s.tab_id in allowed_tabs}

    # ------------------------------------------------------------ pool
    def _set_state(self, slot: TabSlot, state: TabState) -> None:
        if slot.state == state:
            return
        slot.state = state
        info = slot.info(self._titles.get(slot.tab_id))
        for fn in list(self.listeners):
            try:
                fn(info)
            except Exception:
                pass

    async def acquire(self, providers: list[str], allowed_tabs: set[str] | None = None,
                      exclude: set[str] | None = None, timeout: float | None = None) -> TabSlot:
        """First free tab by provider priority; waits while all matching tabs are busy."""
        exclude = exclude or set()
        deadline = None if timeout is None else time.monotonic() + timeout
        async with self._cond:
            while True:
                now = time.monotonic()
                cands = [s for pid in providers for s in self._slots.values()
                         if s.provider.id == pid and not s.gone and s.tab_id not in exclude
                         and (allowed_tabs is None or s.tab_id in allowed_tabs)]
                if not cands:
                    raise NoTabsError(f"нет вкладок для провайдеров: {', '.join(providers) or '—'}")
                for s in cands:
                    if s.state in ("cooldown", "blocked") and not s.lock.locked() and now >= s.cooldown_until:
                        self._set_state(s, "ready")
                    if s.state in ("cooldown", "blocked") or s.lock.locked():
                        continue
                    await s.lock.acquire()
                    self._set_state(s, "busy")
                    return s
                if all(s.state in ("cooldown", "blocked") for s in cands):
                    raise NoTabsError("все подходящие вкладки на паузе (лимит, капча или вход)")
                wait = 5.0 if deadline is None else min(5.0, deadline - now)
                if wait <= 0:
                    raise NoTabsError("не дождались свободной вкладки")
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

    def has_alternative(self, providers: list[str], allowed_tabs: set[str] | None, exclude: set[str]) -> bool:
        now = time.monotonic()
        return any(s.provider.id in providers and not s.gone and s.tab_id not in exclude
                   and (allowed_tabs is None or s.tab_id in allowed_tabs)
                   and (s.state not in ("cooldown", "blocked") or now >= s.cooldown_until)
                   for s in self._slots.values())

    async def release(self, slot: TabSlot) -> None:
        if slot.lock.locked():
            slot.lock.release()
        if slot.state not in ("cooldown", "blocked"):
            self._set_state(slot, "ready")
        if slot.page.is_closed():
            slot.gone = True
            self._slots.pop(slot.tab_id, None)
        async with self._cond:
            self._cond.notify_all()

    # ------------------------------------------------------------ one call
    async def ask(self, slot: TabSlot, prompt: str, *, new_chat: bool = True,
                  log: LogFn | None = None, can_skip: bool = False) -> ChatReply:
        """can_skip: another tab can take this call, so a captcha / login page is skipped instead of waited for
        (only with blocked_policy == "skip")."""
        cfg = slot.provider
        t = cfg.timeouts
        page = slot.page
        t0 = time.monotonic()
        if page.is_closed():
            slot.gone = True
            raise ChatError("вкладка закрыта")
        slot.calls += 1
        if await self._fit_viewport(slot) and new_chat:
            try:
                await page.reload(wait_until="domcontentloaded", timeout=t.new_chat_ms)
            except Exception:  # noqa: BLE001
                pass
        skip = can_skip and self.blocked_policy == "skip"
        await self._ensure_unblocked(slot, log, skip)
        if new_chat:
            await self._new_chat(slot, log)
            await self._ensure_unblocked(slot, log, skip)
            await self._setup(slot, log)
        inp = await self._find_visible(page, cfg.input.selectors, t.input_ms, t.poll_ms)
        if inp is None:
            raise ChatError(f"{cfg.title}: поле ввода не найдено (проверьте input.selectors)")
        before = await self._state(page, cfg)
        method = await self._insert(page, inp, prompt, cfg, log, slot.tab_id)
        await _call_log(log, "debug", f"{cfg.title}: промпт {len(prompt)} симв. вставлен ({method})", slot.tab_id)
        if not await self._send(page, inp, prompt, cfg, before):
            # text is in the DOM but the app did not take it (e.g. React not hydrated yet): re-type with real
            # input events and send again
            await _call_log(log, "debug", f"{cfg.title}: сообщение не ушло — вставляю заново и повторяю", slot.tab_id)
            await page.wait_for_timeout(1000)
            alt = [m for m in ("insert_text", "paste", "fill") if m != method.split("+")[0]]
            await self._insert(page, inp, prompt, cfg, log, slot.tab_id, methods=alt)
            if not await self._send(page, inp, prompt, cfg, before):
                raise ChatError(f"{cfg.title}: сообщение не отправилось (кнопка/Enter не сработали)")
        text = await self._wait_answer(slot, prompt, before, log)
        ms = int((time.monotonic() - t0) * 1000)
        return ChatReply(text=text, provider=cfg.id, tab_id=slot.tab_id, ms=ms,
                         chars_in=len(prompt), chars_out=len(text), chat_url=page.url)

    async def _state(self, page: Page, cfg: ProviderConfig) -> dict:
        return await page.evaluate(STATE_JS, {
            "response": cfg.last_response.selectors,
            "code": cfg.last_response.code_selectors,
            "exclude": cfg.last_response.exclude,
            "stop": cfg.stop_generating.selectors,
            "captcha": cfg.blocked.captcha,
            "login": cfg.blocked.login,
            "errors": cfg.error_texts,
            "errorSel": [],
        })

    async def _blocked_reason(self, slot: TabSlot) -> str | None:
        cfg = slot.provider
        url = slot.page.url.lower()
        for frag in cfg.blocked.url_contains:
            if frag.lower() in url:
                return "login"
        try:
            return await slot.page.evaluate(BLOCKED_JS, {"captcha": cfg.blocked.captcha, "login": cfg.blocked.login})
        except Exception:
            return None

    async def _ensure_unblocked(self, slot: TabSlot, log: LogFn | None, skip: bool = False) -> None:
        reason = await self._blocked_reason(slot)
        if not reason:
            return
        if skip:
            what = "капча / проверка Cloudflare" if reason == "captcha" else "нужен вход в аккаунт"
            slot.cooldown_until = time.monotonic() + self.blocked_recheck_s
            self._set_state(slot, "blocked")
            await self._fit_viewport(slot, for_user=True)
            await _call_log(log, "action", f"Вкладка {slot.provider.title}: {what}. Пропускаю её и работаю на других — "
                            f"решите проверку во вкладке, когда будет удобно.", slot.tab_id)
            raise ChatBlocked(f"{slot.provider.title}: {what} — вкладка пропущена")
        await self._wait_unblocked(slot, reason, log)

    async def _wait_unblocked(self, slot: TabSlot, reason: str, log: LogFn | None) -> float:
        """Wait for the user to solve login/captcha by hand. Returns seconds waited."""
        cfg = slot.provider
        wait_s = cfg.timeouts.block_wait_ms / 1000
        what = "капча / проверка Cloudflare" if reason == "captcha" else "нужен вход в аккаунт"
        prev = slot.state
        self._set_state(slot, "blocked")
        await self._fit_viewport(slot, for_user=True)
        await _call_log(log, "action", f"Вкладка {cfg.title}: {what}. Решите вручную во вкладке — жду до {int(wait_s)} с.",
                        slot.tab_id)
        try:
            await slot.page.bring_to_front()
        except Exception:
            pass
        t0 = time.monotonic()
        while time.monotonic() - t0 < wait_s:
            await asyncio.sleep(1.0)
            if slot.page.is_closed():
                raise ChatError("вкладка закрыта")
            if not await self._blocked_reason(slot):
                self._set_state(slot, prev if prev != "blocked" else "busy")
                await _call_log(log, "info", f"Вкладка {cfg.title}: блокировка снята, продолжаю.", slot.tab_id)
                return time.monotonic() - t0
        self._set_state(slot, prev if prev != "blocked" else "busy")
        raise ChatBlocked(f"{cfg.title}: {what} — не решено за {int(wait_s)} с")

    async def _fit_viewport(self, slot: TabSlot, for_user: bool = False) -> bool:
        """Small window -> emulate a desktop-size viewport (CDP); big window or user action -> real size."""
        if slot.cdp is None:
            return False
        try:
            b = (await slot.cdp.send("Browser.getWindowForTarget"))["bounds"]
            if b.get("windowState") == "minimized":
                w, h = 0, 0
            else:
                w, h = int(b.get("width", 0)) - 16, int(b.get("height", 0)) - 130   # minus frame / tab strip
            small = w < MIN_VIEWPORT[0] or h < MIN_VIEWPORT[1]
            if small and not for_user:
                want = (max(w, MIN_VIEWPORT[0]), max(h, MIN_VIEWPORT[1]))
                if slot.emulated != want:
                    await slot.cdp.send("Emulation.setDeviceMetricsOverride", {
                        "width": want[0], "height": want[1], "deviceScaleFactor": 0, "mobile": False})
                    first = slot.emulated is None
                    slot.emulated = want
                    await asyncio.sleep(0.3)          # let the app re-layout to desktop
                    return first                      # caller reloads: some apps pick the layout at load
            elif slot.emulated:
                await slot.cdp.send("Emulation.clearDeviceMetricsOverride")
                slot.emulated = None
        except Exception:  # noqa: BLE001
            pass
        return False

    async def _goto(self, page: Page, url: str, timeout_ms: int, log: LogFn | None, title: str) -> None:
        """page.goto with up to 2 retries on network errors (net::ERR_CONNECTION_CLOSED and friends)."""
        p = urlparse(page.url)
        url = url.replace("{origin}", f"{p.scheme}://{p.netloc}")
        for attempt in range(3):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                return
            except Exception as e:  # noqa: BLE001
                if "net::" not in str(e) or attempt == 2:
                    raise
                await _call_log(log, "debug", f"{title}: сеть оборвала загрузку "
                                f"({str(e).split(' at ')[0].replace('Page.goto: ', '')[:60]}) — повтор", None)
                await asyncio.sleep(1.5 * (attempt + 1))

    async def _chat_is_empty(self, page: Page, cfg: ProviderConfig, timeout_ms: int) -> bool:
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                if (await self._state(page, cfg))["count"] == 0:
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)

    async def _new_chat(self, slot: TabSlot, log: LogFn | None) -> None:
        cfg = slot.provider
        page = slot.page
        t = cfg.timeouts
        for act in cfg.new_chat:
            try:
                if act.action == "goto" and act.url:
                    await self._goto(page, act.url, t.new_chat_ms, log, cfg.title)
                elif act.action == "click" and act.selector:
                    # SPA "New chat" button: no page reload. Verified by an empty chat, else `else_goto`.
                    el = await self._find_visible(page, [act.selector], act.timeout_ms or 3000, t.poll_ms)
                    ok = False
                    if el is not None:
                        try:
                            await el.evaluate("e => e.click()")   # JS click: overlays in small windows
                            ok = await self._chat_is_empty(page, cfg, 5000)
                        except Exception:  # noqa: BLE001
                            ok = False
                    if not ok:
                        if act.else_goto:
                            await _call_log(log, "debug", f"{cfg.title}: кнопка «Новый чат» не сработала — "
                                            f"открываю заново", slot.tab_id)
                            await self._goto(page, act.else_goto, t.new_chat_ms, log, cfg.title)
                        else:
                            raise ChatError(f"не найден / не сработал {act.selector}")
                elif act.action == "press" and act.key:
                    await page.keyboard.press(act.key)
                elif act.action == "wait":
                    await page.wait_for_timeout(act.ms or 500)
                elif act.action == "wait_for" and act.selector:
                    await page.wait_for_selector(act.selector, state="visible",
                                                 timeout=act.timeout_ms or t.new_chat_ms)
            except Exception as e:  # noqa: BLE001
                if act.optional:
                    continue
                raise ChatError(f"{cfg.title}: new_chat шаг '{act.action}' не выполнен: {str(e)[:150]}") from e

    async def refresh(self, allowed_tabs: set[str] | None = None) -> list[dict]:
        """Fresh empty chat in every free tab + re-apply model setup; clears limit pauses and skipped captchas
        that are solved. Busy tabs are left alone."""
        await self.scan()
        out: list[dict] = []

        async def one(slot: TabSlot) -> dict:
            if slot.lock.locked():
                return {"tab_id": slot.tab_id, "provider": slot.provider.id, "status": "busy"}
            async with slot.lock:
                prev = slot.state
                self._set_state(slot, "busy")
                try:
                    await self._fit_viewport(slot)
                    await self._new_chat(slot, None)
                    reason = await self._blocked_reason(slot)
                    if reason:
                        slot.cooldown_until = 0
                        self._set_state(slot, "blocked")
                        return {"tab_id": slot.tab_id, "provider": slot.provider.id, "status": reason}
                    await self._setup(slot, None, force=True)
                    slot.cooldown_until = 0
                    self._set_state(slot, "ready")
                    return {"tab_id": slot.tab_id, "provider": slot.provider.id, "status": "ok", "model": slot.model}
                except Exception as e:  # noqa: BLE001
                    self._set_state(slot, prev if prev != "busy" else "ready")
                    return {"tab_id": slot.tab_id, "provider": slot.provider.id, "status": "error",
                            "error": str(e).splitlines()[0][:200]}
                finally:
                    async with self._cond:
                        self._cond.notify_all()

        slots = [s for s in self._slots.values() if not s.gone and (allowed_tabs is None or s.tab_id in allowed_tabs)]
        out = list(await asyncio.gather(*(one(s) for s in slots)))
        return out

    async def open_chat(self, url: str) -> dict:
        """Open a past conversation in its OWN new window of the AI browser (never as a tab inside another
        chat's window), in front. The tab is reserved: the pipeline never types into a tab the user reads."""
        prov = self._provider_for(url)
        if prov is None:
            raise ChatError("ссылка не относится к известным ИИ-чатам")
        await self._new_window(url, prov.timeouts.new_chat_ms)
        return {"provider": prov.id, "url": url}

    async def _new_window(self, url: str, timeout_ms: int) -> Page:
        """New window of the AI browser (CDP Target.createTarget), reserved (never pooled), in front."""
        if not await self.connect():
            raise ChatError(self.error or "нет CDP-подключения")
        assert self.browser
        bcdp = await self.browser.new_browser_cdp_session()
        try:
            tid = (await bcdp.send("Target.createTarget", {"url": "about:blank", "newWindow": True}))["targetId"]
        finally:
            await bcdp.detach()
        self.reserved.add(tid)
        page = await self._page_for_target(tid)
        if page is None:
            raise ChatError("новое окно не появилось")
        self._viewing.add(id(page))
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as e:  # noqa: BLE001
            if "net::" not in str(e):
                raise
        try:
            await page.evaluate("(m) => { window.name = m; }", VIEW_MARK)
        except Exception:  # noqa: BLE001
            pass
        try:
            await page.bring_to_front()
        except Exception:
            pass
        return page

    # ------------------------------------------------------------ accounts
    def login_open(self, provider_id: str) -> bool:
        t = self._logins.get(provider_id)
        return t is not None and not t.done()

    def _provider(self, provider_id: str) -> ProviderConfig:
        p = self.providers.get(provider_id)
        if p is None:
            raise ChatError(f"неизвестный чат: {provider_id}")
        return p

    async def _account_state(self, page: Page, cfg: ProviderConfig) -> str:
        """ok | guest (works, nobody signed in) | login (sign-in page) | captcha | unknown."""
        if page.is_closed():
            return "unknown"
        url = page.url.lower()
        if any(f.lower() in url for f in cfg.blocked.url_contains) or not cfg.matches_host(urlparse(url).hostname):
            return "login"
        try:
            return await page.evaluate(ACCOUNT_JS, {"captcha": cfg.blocked.captcha, "login": cfg.blocked.login,
                                                    "guest": cfg.account.guest, "guestText": cfg.account.guest_text})
        except Exception:  # noqa: BLE001
            return "unknown"

    async def accounts(self) -> list[dict]:
        """Sign-in state of every chat, read from its pooled tab (all tabs share the profile's cookies)."""
        await self.scan()
        out = []
        for p in self.providers.values():
            slots = [s for s in self._slots.values() if s.provider.id == p.id and not s.gone]
            status = await self._account_state(slots[0].page, p) if slots else "no_tab"
            out.append({"provider": p.id, "title": p.title, "status": status, "tabs": len(slots),
                        "login_open": self.login_open(p.id), "note": p.account.note})
        return out

    async def login(self, provider_id: str, fresh: bool = False, timeout_s: float = 900) -> dict:
        """Open the chat's sign-in page in its own window in front; the user signs in there by hand. A watcher
        closes the window once the chat is signed in and reloads the chat's working tabs.
        fresh: sign out first (switch account)."""
        p = self._provider(provider_id)
        if self.login_open(p.id):
            page = self._login_pages.get(p.id)
            if page is not None and not page.is_closed():
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
            return {"provider": p.id, "status": "already_open"}
        if fresh:
            await self.logout(p.id)
        url = p.account.login_url or p.start_url or f"https://{p.hosts[0]}/"
        page = await self._new_window(url, p.timeouts.new_chat_ms)
        if not p.account.login_url:
            # guest page: open its sign-in form (the user types the credentials, never BlinkParse)
            try:
                await page.wait_for_timeout(1500)
                await page.evaluate(GUEST_CLICK_JS, {"guest": p.account.guest, "guestText": p.account.guest_text})
            except Exception:  # noqa: BLE001
                pass
        self._login_pages[p.id] = page
        self._logins[p.id] = asyncio.create_task(self._watch_login(p, page, timeout_s))
        return {"provider": p.id, "status": "opened", "url": url}

    async def _watch_login(self, p: ProviderConfig, page: Page, timeout_s: float) -> str:
        """Close the sign-in window once the chat is signed in (seen signed-out before, then 'ok' with the input
        box twice in a row), then reload the chat's working tabs. Closed by the user -> reload too."""
        result = "timeout"
        seen_out = False
        ok_streak = 0
        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                if page.is_closed():
                    result = "closed"
                    break
                st = await self._account_state(page, p)
                if st in ("guest", "login", "captcha"):
                    seen_out, ok_streak = True, 0
                elif st == "ok" and await self._find_visible(page, p.input.selectors, 500, 250) is not None:
                    ok_streak += 1
                    if seen_out and ok_streak >= 2:
                        result = "ok"
                        await asyncio.sleep(1.0)          # let the site store its tokens
                        try:
                            await page.close()
                        except Exception:
                            pass
                        break
                await asyncio.sleep(2.0)
            if result != "timeout":
                await self._reload_provider(p)
            return result
        except Exception:  # noqa: BLE001
            return "error"
        finally:
            self._login_pages.pop(p.id, None)

    async def _reload_provider(self, p: ProviderConfig) -> None:
        """Re-open the chat's start page (or reload) in its free working tabs (after sign-in / sign-out)."""
        for s in list(self._slots.values()):
            if s.provider.id != p.id or s.gone or s.lock.locked() or s.page.is_closed():
                continue
            async with s.lock:
                try:
                    if p.start_url:
                        await self._goto(s.page, p.start_url, p.timeouts.new_chat_ms, None, p.title)
                    else:
                        await s.page.reload(wait_until="domcontentloaded", timeout=p.timeouts.new_chat_ms)
                except Exception:  # noqa: BLE001
                    pass
                s.setup_at, s.model, s.cooldown_until = -1.0, None, 0.0
                if s.state in ("blocked", "cooldown"):
                    self._set_state(s, "ready")
        async with self._cond:
            self._cond.notify_all()

    async def logout(self, provider_id: str) -> dict:
        """Sign out by clearing the chat's cookies and site storage in the AI browser profile."""
        p = self._provider(provider_id)
        if not await self.connect():
            raise ChatError(self.error or "нет CDP-подключения")
        assert self.browser
        await self.scan()
        if any(s.provider.id == p.id and s.lock.locked() for s in self._slots.values()):
            raise ChatError(f"{p.title}: вкладка занята задачей — дождитесь её конца")
        domains = [d.lower().lstrip(".") for d in (p.account.domains or p.hosts)]
        rx = re.compile(r"(^|\.)(" + "|".join(re.escape(d) for d in domains) + r")$")
        for ctx in self.browser.contexts:
            await ctx.clear_cookies(domain=rx)
        origins = {f"https://{h}" for h in p.hosts}
        for d in domains:
            origins |= {f"https://{d}", f"https://www.{d}"}
        for s in self._slots.values():
            if s.provider.id == p.id and not s.page.is_closed():
                u = urlparse(s.page.url)
                origins.add(f"{u.scheme}://{u.netloc}")
                try:            # open pages keep their storage area cached: clear it in the page too
                    await s.page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear() } catch (e) {} }")
                except Exception:  # noqa: BLE001
                    pass
        bcdp = await self.browser.new_browser_cdp_session()
        try:
            for o in sorted(origins):
                try:
                    await bcdp.send("Storage.clearDataForOrigin", {
                        "origin": o, "storageTypes": "local_storage,indexeddb,service_workers,cache_storage"})
                except Exception:  # noqa: BLE001
                    pass
        finally:
            await bcdp.detach()
        await self._reload_provider(p)
        return {"provider": p.id, "status": "signed_out", "domains": domains}

    async def _page_for_target(self, target_id: str, timeout_s: float = 5.0) -> Page | None:
        """Playwright Page of a CDP target created outside Playwright (new window)."""
        assert self.browser
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for ctx in self.browser.contexts:
                for pg in ctx.pages:
                    if id(pg) in self._by_page or id(pg) in self._viewing:
                        continue
                    try:
                        s = await ctx.new_cdp_session(pg)
                        tid = (await s.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
                        await s.detach()
                    except Exception:  # noqa: BLE001
                        continue
                    if tid == target_id:
                        return pg
            await asyncio.sleep(0.2)
        return None

    async def _setup(self, slot: TabSlot, log: LogFn | None, force: bool = False) -> list[dict]:
        """Select the newest fast model / switch off slow modes. Never fatal: failures are logged."""
        cfg = slot.provider
        if not cfg.setup or self.setup_every_s < 0:
            return []
        now = time.monotonic()
        fresh = (not force and slot.setup_at >= 0 and self.setup_every_s > 0
                 and now - slot.setup_at < self.setup_every_s)
        steps = [st for st in cfg.setup if not (fresh and st.kind == "select")]  # selects persist per account
        if not steps:
            return []
        results: list[dict] = []
        chosen: list[str] = []
        for step in steps:
            label = step.label or step.kind
            try:
                if step.kind == "select":
                    args = {"open": step.open, "items": step.items, "prefer": step.prefer, "pick": step.pick,
                            "selected": step.selected, "wait": step.wait_ms, "timeout": step.timeout_ms}
                    r = await slot.page.evaluate(SELECT_JS, args)
                    await self._close_menu(slot.page, step)
                    if r["status"] in ("no_opener", "no_match"):      # menus sometimes swallow the first click
                        await slot.page.wait_for_timeout(600)
                        r = await slot.page.evaluate(SELECT_JS, args)
                        await self._close_menu(slot.page, step)
                else:
                    r = await slot.page.evaluate(TOGGLE_JS, {"items": step.items, "text": step.text or ".",
                                                             "on": step.on, "on_when": step.on_when or ":not(*)",
                                                             "wait": step.wait_ms, "timeout": step.timeout_ms})
            except Exception as e:  # noqa: BLE001
                r = {"status": "error", "error": str(e)[:120]}
            r["label"] = label
            results.append(r)
            if r["status"] in ("selected", "kept") and r.get("text"):
                chosen.append(f"{label}: {r['text']}")
            elif r["status"] in ("switched", "kept") and "on" in r:
                chosen.append(f"{label}: {'вкл' if r['on'] else 'выкл'}")
            else:
                await _call_log(log, "warn", f"{cfg.title}: настройка «{label}» не применена ({r.get('status')}"
                                f"{', есть: ' + '; '.join(r['items']) if r.get('items') else ''})", None)  # no tab_id: not a user action
        sel_ok = all(r["status"] in ("selected", "kept") for st, r in zip(steps, results) if st.kind == "select")
        if not fresh:
            if sel_ok:                       # failed menus are retried on the next call
                slot.setup_at = time.monotonic()
            slot.model = ", ".join(chosen) or None
            if chosen:
                await _call_log(log, "info", f"{cfg.title}: {slot.model}", slot.tab_id)
        return results

    @staticmethod
    async def _close_menu(page: Page, step: SetupStep) -> None:
        for _ in range(len(step.open) + 2):
            try:
                still = await page.evaluate(
                    "(s) => { try { return [...document.querySelectorAll(s)].some(e => e.getClientRects().length > 0); }"
                    " catch (e) { return false; } }", step.items)
            except Exception:  # noqa: BLE001
                return
            if not still:
                return
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)

    async def _find_visible(self, page: Page, selectors: list[str], timeout_ms: int, poll_ms: int = 250) -> Locator | None:
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            for sel in selectors:
                try:
                    loc = page.locator(sel)
                    n = min(await loc.count(), 6)
                    for i in range(n - 1, -1, -1):  # last visible match: input boxes are usually at the bottom
                        el = loc.nth(i)
                        if await el.is_visible():
                            return el
                except Exception:
                    continue
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(poll_ms / 1000)

    async def _input_len(self, inp: Locator) -> int:
        try:
            return int(await inp.evaluate(INPUT_LEN_JS))
        except Exception:
            return 0

    async def _clear(self, page: Page, inp: Locator) -> None:
        try:
            await inp.fill("", timeout=2000)
        except Exception:
            try:
                await inp.click(timeout=2000)
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Delete")
            except Exception:
                pass

    async def _insert(self, page: Page, inp: Locator, prompt: str, cfg: ProviderConfig,
                      log: LogFn | None, tab_id: str, methods: list[str] | None = None) -> str:
        need = int(len(prompt.strip()) * 0.9)
        for method in methods or cfg.input_methods:
            try:
                await self._clear(page, inp)
                if method == "fill":
                    await inp.fill(prompt, timeout=cfg.timeouts.input_ms)
                elif method == "insert_text":
                    await inp.focus()
                    await page.keyboard.insert_text(prompt)
                else:
                    await inp.evaluate(PASTE_JS, prompt)
                await page.wait_for_timeout(200)
                got = await self._input_len(inp)
                if got >= need:
                    return method
                if cfg.input.attachment_selectors and await self._find_visible(
                        page, cfg.input.attachment_selectors, 1500, cfg.timeouts.poll_ms):
                    return f"{method}+attachment"
                await _call_log(log, "debug", f"{cfg.title}: метод {method} вставил {got}/{len(prompt)} симв.", tab_id)
            except Exception as e:  # noqa: BLE001
                await _call_log(log, "debug", f"{cfg.title}: метод {method} не сработал: {str(e)[:120]}", tab_id)
        raise ChatError(f"{cfg.title}: не удалось вставить промпт ни одним методом {cfg.input_methods}")

    async def _sent(self, page: Page, inp: Locator, prompt: str, cfg: ProviderConfig, before: dict,
                    wait_s: float = 2.5) -> bool:
        """Did the message leave the input? (box emptied, stop button shown or a new answer appeared)"""
        full = len(prompt.strip())
        deadline = time.monotonic() + wait_s
        while True:
            if await self._input_len(inp) < full * 0.5:
                return True
            try:
                st = await self._state(page, cfg)
                if st["stop"] or st["count"] > before["count"]:
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)

    async def _send(self, page: Page, inp: Locator, prompt: str, cfg: ProviderConfig, before: dict) -> bool:
        """Click send (or press the key); confirm the message actually went out. Returns False if it did not."""
        btn = await self._send_button(page, cfg)
        if btn is not None:
            try:
                await btn.click(timeout=5000)
            except Exception:
                pass
            if await self._sent(page, inp, prompt, cfg, before):
                return True
        if cfg.send.fallback_key:
            try:
                await inp.press(cfg.send.fallback_key)
            except Exception:
                pass
            return await self._sent(page, inp, prompt, cfg, before)
        if btn is None:
            raise ChatError(f"{cfg.title}: кнопка отправки не найдена")
        return False

    async def _send_button(self, page: Page, cfg: ProviderConfig) -> Locator | None:
        btn = None
        if cfg.send.selectors:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                btn = await self._find_visible(page, cfg.send.selectors, 0, cfg.timeouts.poll_ms)
                if btn is not None:
                    try:
                        if await btn.is_enabled() and (await btn.get_attribute("aria-disabled")) != "true":
                            break
                    except Exception:
                        pass
                    btn = None
                await asyncio.sleep(0.2)
        return btn

    async def _final_text(self, page: Page, cfg: ProviderConfig, dom_text: str) -> str:
        """Prefer the code copied via the chat's own copy button (exact text) over DOM text."""
        if cfg.last_response.copy_selectors:
            try:
                copied = await page.evaluate(COPY_JS, {"response": cfg.last_response.selectors,
                                                       "copy": cfg.last_response.copy_selectors})
            except Exception:
                copied = None
            if copied and copied.strip():
                return copied.strip()
        return dom_text

    async def _wait_answer(self, slot: TabSlot, prompt: str, before: dict, log: LogFn | None) -> str:
        cfg = slot.provider
        t = cfg.timeouts
        page = slot.page
        start_deadline = time.monotonic() + t.response_start_ms / 1000
        total_deadline = time.monotonic() + t.response_total_ms / 1000
        prompt_head = prompt.strip()[:200]
        started = False
        incomplete_deadline = 0.0
        stop_seen = False
        last = ""
        last_change = time.monotonic()
        while True:
            if page.is_closed():
                raise ChatError("вкладка закрыта во время ответа")
            st = await self._state(page, cfg)
            if st["blocked"]:
                waited = await self._wait_unblocked(slot, st["blocked"], log)
                start_deadline += waited
                total_deadline += waited
                continue
            if st["error"]:
                slot.cooldown_until = time.monotonic() + self.cooldown_s
                self._set_state(slot, "cooldown")
                raise ChatLimit(f"{cfg.title}: «{st['error']}» — вкладка на паузе {self.cooldown_s // 60} мин")
            stop_seen = stop_seen or st["stop"]
            cur = (st["code"] + "\n\n" + st["text"]).strip() if st["code"] else st["text"].strip()
            is_new = st["count"] > before["count"] or (cur and cur != (before["text"] or "").strip()
                                                         and st["count"] >= 1)
            if cur and prompt_head and prompt_head in cur:
                is_new = False  # selector matched our own message bubble
            now = time.monotonic()
            if not started:
                if is_new and cur:
                    started, last, last_change = True, cur, now
                    incomplete_deadline = now + t.response_total_ms / 1000
                elif st["stop"] and now <= total_deadline:
                    # generating but no visible answer yet (e.g. Qwen/DeepSeek "thinking" phase)
                    start_deadline = max(start_deadline, now + t.response_start_ms / 1000)
                elif now > start_deadline or now > total_deadline:
                    raise ChatTimeout(f"{cfg.title}: ответ не начался за {t.response_start_ms // 1000} с")
            else:
                if cur != last:
                    last, last_change = cur, now
                    incomplete_deadline = now + INCOMPLETE_GRACE_S
                else:
                    need = t.stable_ms if stop_seen or not cfg.stop_generating.selectors else max(t.stable_ms * 2, 3000)
                    if not st["stop"] and (now - last_change) * 1000 >= need:
                        if looks_incomplete(last) and now < incomplete_deadline:
                            pass  # unbalanced JSON / open code fence: streaming probably paused, keep waiting
                        else:
                            return await self._final_text(page, cfg, last)
                if now > total_deadline:
                    if last:
                        await _call_log(log, "warn", f"{cfg.title}: ответ не завершился за "
                                        f"{t.response_total_ms // 1000} с — беру то, что есть", slot.tab_id)
                        return last
                    raise ChatTimeout(f"{cfg.title}: нет ответа за {t.response_total_ms // 1000} с")
            await asyncio.sleep(t.poll_ms / 1000)


async def maybe_await(x: Awaitable | Any) -> Any:
    return await x if inspect.isawaitable(x) else x
