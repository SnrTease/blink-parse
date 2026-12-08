"""AI-browser window layout: pure planning + real CDP arrange on the test Chromium."""
from playwright.async_api import async_playwright

from app.ai_browser import Target, arrange, grid, plan_tabs
from app.config import parse_providers

PROVIDERS = parse_providers({"providers": {
    pid: {"title": pid, "hosts": [host], "start_url": f"https://{host}/",
          "input": {"selectors": ["textarea"]}, "last_response": {"selectors": [".a"]}}
    for pid, host in [("deepseek", "chat.deepseek.com"), ("gemini", "gemini.google.com"),
                      ("qwen", "chat.qwen.ai"), ("kimi", "www.kimi.ai")]
}})


def test_grid_2x2_and_odd():
    boxes = grid(4, 0, 0, 1920, 1040)
    assert boxes[0] == {"left": 0, "top": 0, "width": 960, "height": 520}
    assert boxes[3] == {"left": 960, "top": 520, "width": 960, "height": 520}
    assert len(grid(3, 0, 0, 1000, 1000)) == 3 and grid(1, 5, 5, 100, 100)[0]["width"] == 100


def test_plan_tabs_picks_first_per_provider_and_blanks():
    provs = list(PROVIDERS.values())
    targets = [Target("1", "https://chat.deepseek.com/a/chat/s/1"), Target("2", "chrome://newtab/"),
               Target("3", "https://chat.deepseek.com/"), Target("4", "https://www.kimi.ai/chat/x"),
               Target("5", "https://example.com/")]
    chosen, blanks = plan_tabs(targets, provs)
    assert chosen["deepseek"].target_id == "1" and chosen["kimi"].target_id == "4"
    assert chosen["gemini"] is None and chosen["qwen"] is None
    assert [b.target_id for b in blanks] == ["2"]             # unrelated example.com tab is never closed


async def test_arrange_one_window_per_provider(cdp_url, site, fake_providers):
    # two FakeWebChat "providers" on different hosts (127.0.0.1 vs localhost) sharing one window
    base = fake_providers["fake"].model_dump()
    port = site.rsplit(":", 1)[1]
    provs = parse_providers({"providers": {
        "a": {**base, "title": "A", "hosts": ["127.0.0.1"], "start_url": f"{site}/fakechat/ta.html"},
        "b": {**base, "title": "B", "hosts": ["localhost"], "start_url": f"http://localhost:{port}/fakechat/ta.html"},
    }})
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        page = await browser.contexts[0].new_page()
        await page.goto(f"{site}/fakechat/ta.html")
        try:
            windows = await arrange(cdp_url, list(provs.values()), log=lambda *a: None)
            assert set(windows) == {"a", "b"} and len(set(windows.values())) == 2
            again = await arrange(cdp_url, list(provs.values()), log=lambda *a: None)
            assert again == windows                                # idempotent: no new windows
            n_pages = len([t for t in (await (await browser.new_browser_cdp_session()).send("Target.getTargets"))
                           ["targetInfos"] if t["type"] == "page" and "/fakechat/" in t["url"]])
            moved = await arrange(cdp_url, list(provs.values()), log=lambda *a: None, recreate={"a"})
            assert moved["a"] != windows["a"] and moved["b"] == windows["b"]   # "a" re-opened in a new window
            cdp2 = await browser.new_browser_cdp_session()
            assert len([t for t in (await cdp2.send("Target.getTargets"))["targetInfos"]
                        if t["type"] == "page" and "/fakechat/" in t["url"]]) == n_pages   # old one closed
        finally:
            cdp = await browser.new_browser_cdp_session()
            for t in (await cdp.send("Target.getTargets"))["targetInfos"]:
                if t["type"] == "page" and "/fakechat/" in t["url"]:
                    await cdp.send("Target.closeTarget", {"targetId": t["targetId"]})


async def test_missing_providers_from_running_browser(cdp_url, site, fake_providers):
    import asyncio

    from app.ai_browser import missing_providers
    base = fake_providers["fake"].model_dump()
    provs = list(parse_providers({"providers": {
        "a": {**base, "title": "A", "hosts": ["127.0.0.1"]},
        "z": {**base, "title": "Z", "hosts": ["chat.example.invalid"]},
    }}).values())
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        page = await browser.contexts[0].new_page()
        await page.goto(f"{site}/fakechat/ta.html")
        try:
            assert await asyncio.to_thread(missing_providers, cdp_url, provs) == ["z"]
        finally:
            await page.close()
