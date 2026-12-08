"""Scraper (B) against the fixture site + web-chat layer (C) against FakeWebChat over real CDP."""
import asyncio
import time

import pytest
from playwright.async_api import async_playwright

from app.agents import CallCtx, LLMFailure, call_json
from app.browser import Scraper, filter_links
from app.schemas import Stats, WorkerOutput
from app.web_llm import CdpHub, ChatBlocked


async def test_scraper_renders_js_and_cleans(site):
    async with async_playwright() as pw:
        sc = Scraper(pw, timeout_ms=15000)
        await sc.start()
        ctx = await sc.new_context()
        try:
            page = await sc.fetch(ctx, f"{site}/catalog.html")
        finally:
            await ctx.close()
            await sc.close()
    md = page.markdown()
    assert page.http_status == 200 and "Каталог" in page.title
    assert "Товар 5" in md and "Товар 6" in md                   # rendered by JS after load
    assert "cookies" not in md and "СКРЫТАЯ" not in md            # banner + display:none removed
    assert "setTimeout" not in md
    urls = [l.url for l in filter_links(page.final_url, page.links)]
    assert f"{site}/item/3.html" in urls                         # relative link resolved
    assert sum("/item/" in u for u in urls) == 6
    assert not any("external" in u or u.endswith(".pdf") or u.startswith("mailto") for u in urls)
    assert f"{site}/catalog.html" not in urls                    # self link (with #top) dropped



async def test_scraper_keeps_values_hidden_in_markup(site):
    """Ratings in CSS classes / style width / aria-label, microdata, title-only and image-only links survive."""
    async with async_playwright() as pw:
        sc = Scraper(pw, timeout_ms=15000)
        await sc.start()
        ctx = await sc.new_context()
        try:
            page = await sc.fetch(ctx, f"{site}/hints.html")
        finally:
            await ctx.close()
            await sc.close()
    md = page.markdown()
    assert "[rating: 3]" in md                    # <p class="star-rating Three">
    assert "[rating: 4.5]" in md                  # class stars-45 (container text has digits -> child annotated)
    assert "[rating: 80%]" in md                  # width bar
    assert "[Оценка 4 из 5]" in md or "[rating: Оценка 4 из 5]" in md
    assert "[price: 12.50]" in md and "[availability: InStock]" in md
    assert "[img: Обложка Книги Б]" in md and "[В корзину]" in md
    assert "Закрыть" not in md                    # button labels are UI noise


class Tabs:
    """Opens FakeWebChat tabs in the CDP browser and closes them afterwards."""

    def __init__(self, hub: CdpHub, site: str):
        self.hub, self.site, self.pages = hub, site, []

    async def open(self, path: str = "/fakechat/ta.html") -> None:
        assert await self.hub.connect(), self.hub.error
        ctx = self.hub.browser.contexts[0]
        page = await ctx.new_page()
        await page.goto(self.site + path)
        self.pages.append(page)

    async def close(self) -> None:
        for p in self.pages:
            try:
                await p.close()
            except Exception:
                pass


@pytest.fixture
async def hub_tabs(cdp_url, fake_providers, site):
    async with async_playwright() as pw:
        hub = CdpHub(pw, cdp_url, fake_providers)
        tabs = Tabs(hub, site)
        yield hub, tabs
        await tabs.close()
        await hub.close()


async def test_scan_and_long_prompt_textarea(hub_tabs, brain):
    hub, tabs = hub_tabs
    await tabs.open()
    slots = await hub.scan()
    assert len(slots) == 1 and hub.connected_tabs() == {"fake": 1}
    assert hub.status().connected and hub.status().browser
    slot = await hub.acquire(["fake"])
    try:
        prompt = "BLINKPARSE ROLE: WORKER\n" + ("Длинный текст страницы. " * 900)  # ~21k chars
        t0 = time.monotonic()
        reply = await hub.ask(slot, prompt, new_chat=True)
        assert time.monotonic() - t0 < 15
    finally:
        await hub.release(slot)
    assert reply.chars_in == len(prompt) > 20000
    assert "no page" in reply.text and reply.text.lstrip().startswith("{")  # JSON read from the <pre> block
    assert slot.state == "ready"


async def test_contenteditable_input(hub_tabs, fake_providers):
    hub, tabs = hub_tabs
    fake_providers["fake"].new_chat[0].url = "{origin}/fakechat/ce.html"
    await tabs.open("/fakechat/ce.html")
    await hub.scan()
    slot = await hub.acquire(["fake"])
    try:
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nстрока 1\nстрока 2\n" + "x" * 5000)
    finally:
        await hub.release(slot)
    assert "no page" in reply.text


async def test_captcha_waits_for_user_then_continues(hub_tabs):
    hub, tabs = hub_tabs
    await tabs.open("/fakechat/ta.html?captcha_ms=2500")
    await hub.scan()
    logs = []
    slot = await hub.acquire(["fake"])
    try:
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False,
                              log=lambda lvl, msg, tab: logs.append((lvl, msg, tab)))
    finally:
        await hub.release(slot)
    assert any(l[0] == "action" and "капча" in l[1] and l[2] == slot.tab_id for l in logs)
    assert any("блокировка снята" in l[1] for l in logs)
    assert "no page" in reply.text


async def test_captcha_timeout_raises(hub_tabs, fake_providers):
    hub, tabs = hub_tabs
    fake_providers["fake"].timeouts.block_wait_ms = 1500
    await tabs.open("/fakechat/ta.html?captcha_ms=60000")
    await hub.scan()
    slot = await hub.acquire(["fake"])
    try:
        with pytest.raises(ChatBlocked):
            await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False)
    finally:
        await hub.release(slot)


async def test_parallel_tabs_and_lock(hub_tabs):
    hub, tabs = hub_tabs
    await tabs.open()
    await tabs.open()
    await hub.scan()
    assert hub.connected_tabs()["fake"] == 2
    used = []

    async def one(i):
        slot = await hub.acquire(["fake"])
        try:
            used.append(slot.tab_id)
            return await hub.ask(slot, f"BLINKPARSE ROLE: WORKER\nзапрос {i}")
        finally:
            await hub.release(slot)

    t0 = time.monotonic()
    replies = await asyncio.gather(*(one(i) for i in range(4)))
    elapsed = time.monotonic() - t0
    assert len(replies) == 4 and len(set(used)) == 2
    single = max(r.ms for r in replies) / 1000
    assert elapsed < single * 4 * 0.85          # two tabs really ran in parallel


async def test_call_json_repairs_in_same_chat(hub_tabs, brain, test_settings):
    hub, tabs = hub_tabs
    await tabs.open()
    await hub.scan()
    events, stats = [], Stats()
    ctx = CallCtx(hub=hub, settings=test_settings, roles={"router": ["fake"], "worker": ["fake"], "critic": ["fake"]},
                  allowed_tabs=None, emit=lambda t, s, d: events.append((t, d)),
                  log=lambda *a, **k: None, stats=stats)
    brain.fail_once.add("worker")
    out, provider = await call_json(ctx, "worker", "extract", "BLINKPARSE ROLE: WORKER\nnothing", WorkerOutput)
    assert provider == "fake" and out.note == "no page"
    call = [d for t, d in events if t == "llm.call"][-1]
    assert call["ok"] and call["repaired"] and stats.llm_calls == 2 and stats.chars_out > 0


async def test_call_json_no_tabs(cdp_url, fake_providers, test_settings):
    async with async_playwright() as pw:
        hub = CdpHub(pw, cdp_url, fake_providers)
        await hub.scan()
        ctx = CallCtx(hub=hub, settings=test_settings, roles={"router": ["fake"], "worker": ["nope"], "critic": []},
                      allowed_tabs=None, emit=lambda *a: None, log=lambda *a, **k: None, stats=Stats())
        with pytest.raises(LLMFailure) as e:
            await call_json(ctx, "worker", "extract", "x", WorkerOutput)
        assert e.value.code == "no_chat_tabs"


async def test_long_thinking_keeps_waiting_while_stop_visible(hub_tabs, fake_providers):
    hub, tabs = hub_tabs
    fake_providers["fake"].timeouts.response_start_ms = 1500     # shorter than the 4 s "thinking" phase
    await tabs.open("/fakechat/ta.html?think_ms=4000")
    await hub.scan()
    slot = await hub.acquire(["fake"])
    try:
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False)
    finally:
        await hub.release(slot)
    assert "no page" in reply.text


async def test_send_not_taken_is_retried(hub_tabs):
    hub, tabs = hub_tabs
    await tabs.open("/fakechat/ta.html?deaf_ms=6000")   # click + Enter ignored, then re-insert + resend works
    await hub.scan()
    logs = []
    slot = await hub.acquire(["fake"])
    try:
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False,
                              log=lambda lvl, msg, tab: logs.append(msg))
    finally:
        await hub.release(slot)
    assert "no page" in reply.text
    assert any("не ушло" in m for m in logs)


async def test_setup_picks_newest_fast_model_and_disables_toggle(hub_tabs, fake_providers):
    from app.config import SetupStep
    hub, tabs = hub_tabs
    fake_providers["fake"].setup = [
        SetupStep(kind="select", label="Модель", open=["#model-btn"], items=".model-item",
                  prefer=["Flash", "Turbo"], selected=".sel"),
        SetupStep(kind="toggle", label="Поиск", items=".tgl", text="^Search", on=False, on_when=".on"),
    ]
    await tabs.open()
    await hub.scan()
    logs = []
    slot = await hub.acquire(["fake"])
    try:
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER" + chr(10) + "hello", new_chat=True,
                              log=lambda lvl, msg, tab: logs.append((lvl, msg)))
        page = slot.page
        assert await page.inner_text("#model-btn") == "Turbo 3.1"       # newest among the preferred family
        assert await page.locator(".tgl.on").count() == 0                 # search switched off
        assert await page.locator("#menu").is_hidden()                    # menu closed again
        again = await hub._setup(slot, None)                              # cached: select skipped, toggle kept
        assert [r["status"] for r in again] == ["kept"]
    finally:
        await hub.release(slot)
    assert "no page" in reply.text
    assert ("info", "FakeChat: Модель: Turbo 3.1, Поиск: выкл") in logs, logs



async def test_captcha_tab_is_skipped_when_another_tab_can_work(hub_tabs):
    hub, tabs = hub_tabs
    await tabs.open("/fakechat/ta.html?captcha_ms=60000")
    await tabs.open()
    await hub.scan()
    blocked_page = tabs.pages[0]
    slot = next(s for s in hub._slots.values() if s.page is blocked_page)
    await slot.lock.acquire()
    hub._set_state(slot, "busy")
    logs = []
    t0 = time.monotonic()
    try:
        assert hub.has_alternative(["fake"], None, {slot.tab_id})
        with pytest.raises(ChatBlocked):
            await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False, can_skip=True,
                          log=lambda lvl, msg, tab: logs.append((lvl, msg, tab)))
    finally:
        await hub.release(slot)
    assert time.monotonic() - t0 < 3                                     # no 8 s wait
    assert slot.state == "blocked"
    assert any(l[0] == "action" and "Пропускаю" in l[1] for l in logs)
    other = await hub.acquire(["fake"])                                  # skipped tab is not offered
    try:
        assert other.tab_id != slot.tab_id
        reply = await hub.ask(other, "BLINKPARSE ROLE: WORKER\nhello", new_chat=False)
    finally:
        await hub.release(other)
    assert "no page" in reply.text and reply.chat_url and "/fakechat/ta.html" in reply.chat_url


async def test_new_chat_button_without_reload_and_goto_fallback(hub_tabs, fake_providers):
    from app.config import Action
    hub, tabs = hub_tabs
    cfg = fake_providers["fake"]
    cfg.new_chat = [Action(action="click", selector="#new-chat", else_goto="{origin}/fakechat/ta.html")]
    await tabs.open()
    await hub.scan()
    slot = await hub.acquire(["fake"])
    await hub.ask(slot, "BLINKPARSE ROLE: WORKER" + chr(10) + "hello", new_chat=True)  # warm-up (one-time viewport fit)
    navs = []
    slot.page.on("framenavigated", lambda f: navs.append(f.url) if f == slot.page.main_frame else None)
    try:
        for _ in range(2):
            reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=True)
            assert "no page" in reply.text
        assert navs == []                                                # SPA button: no page reload
        assert await slot.page.locator(".msg.assistant").count() == 1    # old answer was cleared
        cfg.new_chat = [Action(action="click", selector="#missing", else_goto="{origin}/fakechat/ta.html")]
        reply = await hub.ask(slot, "BLINKPARSE ROLE: WORKER\nhello", new_chat=True)
        assert "no page" in reply.text and len(navs) == 1                # fallback navigated once
    finally:
        await hub.release(slot)


async def test_refresh_and_open_chat_reserved(hub_tabs, site):
    hub, tabs = hub_tabs
    await tabs.open()
    await hub.scan()
    res = await hub.refresh()
    assert [r["status"] for r in res] == ["ok"]
    n = len(hub._slots)
    out = await hub.open_chat(f"{site}/fakechat/ta.html?view=1")
    assert out["provider"] == "fake"
    await hub.scan()
    assert len(hub._slots) == n                                          # viewing tab never joins the pool
    viewing = [p for p in hub.browser.contexts[0].pages if "view=1" in p.url]
    assert len(viewing) == 1
    await viewing[0].close()


async def test_accounts_login_watch_and_logout(hub_tabs, fake_providers, site):
    hub, tabs = hub_tabs
    fake_providers["fake"].start_url = f"{site}/fakechat/ta.html"
    await tabs.open()
    acc = {a["provider"]: a for a in await hub.accounts()}
    assert acc["fake"]["status"] == "guest" and acc["fake"]["tabs"] == 1
    n = len(hub._slots)
    out = await hub.login("fake", timeout_s=30)
    assert out["status"] == "opened" and hub.login_open("fake")
    page = hub._login_pages["fake"]
    await page.wait_for_selector("#pw", state="visible", timeout=5000)   # guest "Войти" was clicked for the user
    await hub.scan()
    assert len(hub._slots) == n                                            # sign-in window never joins the pool
    assert (await hub.login("fake"))["status"] == "already_open"
    # the user signs in by hand (the test plays the user)
    await page.evaluate("() => { localStorage.setItem('fake_user', 'u1'); "
                        "document.cookie = 'fake_session=1; path=/'; location.reload(); }")
    assert await asyncio.wait_for(hub._logins["fake"], 25) == "ok"
    assert page.is_closed()
    acc = {a["provider"]: a for a in await hub.accounts()}
    assert acc["fake"]["status"] == "ok" and not acc["fake"]["login_open"]
    out = await hub.logout("fake")
    assert out["status"] == "signed_out"
    cookies = await hub.browser.contexts[0].cookies()
    assert not any(c["name"] == "fake_session" for c in cookies)
    acc = {a["provider"]: a for a in await hub.accounts()}
    assert acc["fake"]["status"] == "guest"


async def test_login_window_closed_by_user(hub_tabs, fake_providers, site):
    hub, tabs = hub_tabs
    fake_providers["fake"].start_url = f"{site}/fakechat/ta.html"
    await tabs.open()
    await hub.scan()
    await hub.login("fake", timeout_s=30)
    await hub._login_pages["fake"].close()
    assert await asyncio.wait_for(hub._logins["fake"], 10) == "closed"
    assert not hub.login_open("fake")
