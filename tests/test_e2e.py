"""Full job through the HTTP API: fixture site + FakeWebChat tabs in a CDP browser."""
import asyncio
import json

import httpx
import pytest
from playwright.async_api import async_playwright

from app.main import create_app


def parse_sse(body: str) -> list[dict]:
    events = []
    for block in body.split("\n\n"):
        data = [l[6:] for l in block.splitlines() if l.startswith("data: ")]
        if data:
            events.append(json.loads("\n".join(data)))
    return events


@pytest.fixture
async def chat_tabs(cdp_url, site):
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        ctx = browser.contexts[0]
        pages = []
        for _ in range(2):
            p = await ctx.new_page()
            await p.goto(f"{site}/fakechat/ta.html")
            pages.append(p)
        yield pages
        for p in pages:
            await p.close()


@pytest.fixture
async def client(test_settings):
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     timeout=120) as c:
            yield c


async def test_health_reports_tabs(chat_tabs, client):
    r = await client.get("/api/health")
    h = r.json()
    assert r.status_code == 200 and h["cdp"]["connected"] is True
    assert h["connected_tabs"] == {"fake": 2}
    assert h["roles_ready"] == {"router": True, "worker": True, "critic": True, "writer": True}
    assert len(h["providers"][0]["tabs"]) == 2 and h["scraper_ready"] is True


async def test_full_job(chat_tabs, client, site, brain):
    brain.calls.clear()
    r = await client.post("/api/jobs", json={"url": f"{site}/catalog.html",
                                             "query": "Собери товары с ценой и наличием, только в наличии, "
                                                      "отсортируй по цене по убыванию", "max_pages": 10})
    assert r.status_code == 202, r.text
    job = r.json()
    r = await client.get(job["events_url"])
    events = parse_sse(r.text)
    types = [e["type"] for e in events]
    assert types[0] == "job.started" and types[-1] == "job.completed", [
        e["data"] for e in events if e["type"] in ("log", "job.failed")]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    plan = next(e for e in events if e["type"] == "router.plan")["data"]["plan"]
    assert len(plan["links"]) == 6 and plan["mode"] == "follow_links"
    assert sum(t == "page.fetched" for t in types) == 7
    assert sum(t == "worker.done" for t in types) == 6
    assert "rows.partial" in types and "verify.done" in types and "critic.report" in types
    tabs_used = {e["data"]["tab_id"] for e in events if e["type"] == "llm.call"}
    assert len(tabs_used) == 2                                       # both chat tabs worked

    result = events[-1]["data"]["result"]
    assert [c["key"] for c in result["columns"]] == ["name", "price", "in_stock", "url"]
    names = [row["name"] for row in result["rows"]]
    assert names == ["Товар 2", "Товар 1", "Товар 5"], result["rows"]
    assert [row["price"] for row in result["rows"]] == [2500, 1299, 499]
    st = result["stats"]
    assert st["rows_raw"] == 6 and st["rows_final"] == 3 and st["pages_fetched"] == 7
    assert st["chars_in"] > 0 and st["chars_out"] > 0 and st["providers_used"]["fake"] == st["llm_calls"] == 8
    assert "Удалено строк: 3" in result["report"]

    s = await client.get(f"/api/jobs/{job['job_id']}")
    assert s.json()["state"] == "completed"
    # replay after Last-Event-ID
    r2 = await client.get(job["events_url"], headers={"Last-Event-ID": str(len(events) - 1)})
    assert [e["type"] for e in parse_sse(r2.text)] == ["job.completed"]
    assert all(e["data"]["chat_url"] for e in events if e["type"] == "llm.call" and e["data"]["ok"])

    # history: saved after the job, with result and the chats used
    items = []
    for _ in range(50):
        items = (await client.get("/api/history")).json()
        if items:
            break
        await asyncio.sleep(0.1)
    assert items[0]["job_id"] == job["job_id"] and items[0]["state"] == "completed" and items[0]["rows"] == 3
    rec = (await client.get(f"/api/history/{job['job_id']}")).json()
    assert [r["name"] for r in rec["result"]["rows"]] == ["Товар 2", "Товар 1", "Товар 5"]
    assert rec["chats_list"] and all("/fakechat/" in c["url"] for c in rec["chats_list"])
    assert rec["request"]["max_pages"] == 10
    assert (await client.delete(f"/api/history/{job['job_id']}")).status_code == 200
    assert (await client.get(f"/api/history/{job['job_id']}")).status_code == 404
    assert (await client.get("/api/history/..%2F..%2Fetc")).status_code == 404


async def test_cancel_job(chat_tabs, client, site):
    r = await client.post("/api/jobs", json={"url": f"{site}/catalog.html", "query": "все товары"})
    job = r.json()
    await asyncio.sleep(1.0)
    c = await client.post(f"/api/jobs/{job['job_id']}/cancel")
    assert c.json()["status"] in ("cancelling", "finished")
    events = parse_sse((await client.get(job["events_url"])).text)
    assert events[-1]["type"] in ("job.cancelled", "job.completed")


async def test_validation_and_no_tabs(client):
    r = await client.post("/api/jobs", json={"url": "not a url", "query": "x"})
    assert r.status_code == 422
    r = await client.post("/api/jobs", json={"url": "https://example.com", "query": "что-то",
                                             "tab_ids": ["no-such-tab"]})
    assert r.status_code == 503
    assert (await client.get("/api/jobs/j_missing")).status_code == 404


async def test_index_served(client):
    r = await client.get("/")
    assert r.status_code == 200 and "BlinkParse" in r.text


async def test_accounts_api_and_origin_guard(chat_tabs, client):
    r = await client.get("/api/accounts")
    assert r.status_code == 200
    body = r.json()
    assert body["connected"] is True
    fake = {a["provider"]: a for a in body["accounts"]}["fake"]
    assert fake["status"] in ("guest", "ok", "unknown") and fake["tabs"] >= 1
    assert (await client.post("/api/accounts/nope/logout")).status_code == 400
    r = await client.post("/api/accounts/fake/logout", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = await client.post("/api/ai-browser/start")
    assert r.json() == {"started": False, "running": True}


async def test_telegram_preset_job_and_prompts(chat_tabs, client, site, brain):
    presets = (await client.get("/api/presets")).json()
    by_id = {p["id"]: p for p in presets}
    assert {"table", "telegram", "digest"} <= set(by_id) and by_id["telegram"]["output"] == "text"
    assert by_id["telegram"]["prompt"] == by_id["telegram"]["default_prompt"] and not by_id["telegram"]["customized"]
    # the user edits and saves the system prompt, then resets it
    r = await client.put("/api/presets/telegram", json={"prompt": "Мой промпт: ВСТАВЬ_МАРКЕР в конец поста"})
    assert r.status_code == 200 and r.json()["customized"] is True
    assert (await client.put("/api/presets/table", json={"prompt": "abcdefghijk"})).status_code == 400
    assert (await client.put("/api/presets/nope", json={"prompt": "abcdefghijk"})).status_code == 404
    assert (await client.post("/api/jobs", json={"url": f"{site}/catalog.html", "query": "пост",
                                                 "preset": "nope"})).status_code == 422

    brain.calls.clear()
    r = await client.post("/api/jobs", json={"url": f"{site}/catalog.html", "max_pages": 10, "preset": "telegram",
                                             "query": "Сделай пост про товары в наличии"})
    assert r.status_code == 202, r.text
    events = parse_sse((await client.get(r.json()["events_url"])).text)
    types = [e["type"] for e in events]
    assert types[-1] == "job.completed", [e["data"] for e in events if e["type"] in ("log", "job.failed")]
    assert events[0]["data"]["preset"] == "telegram" and "writer.done" in types
    assert any(e["type"] == "stage" and e["stage"] == "write" for e in events)
    result = events[-1]["data"]["result"]
    assert result["preset"] == "telegram" and result["rows"]
    assert result["text"].startswith("**Новинки магазина** 🛒") and "Товар 2" in result["text"]
    assert result["text"].endswith("[маркер]")                       # the saved user prompt was used
    assert brain.calls.count("writer") == 1
    writer_calls = [e["data"] for e in events if e["type"] == "llm.call" and e["data"]["role"] == "writer"]
    assert writer_calls and writer_calls[0]["ok"]

    # reset restores the built-in prompt
    r = await client.delete("/api/presets/telegram/prompt")
    assert r.json()["customized"] is False and r.json()["prompt"] == by_id["telegram"]["default_prompt"]


async def test_custom_categories_crud(client):
    r = await client.post("/api/presets", json={"title": "Отзывы клиентов", "output": "text",
                                                "query": "Собери отзывы", "prompt": "Сделай обзор плюсов и минусов"})
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["id"] == "u-otzyvy-klientov" and p["builtin"] is False and p["output"] == "text"
    assert (await client.post("/api/presets", json={"title": "Пусто", "output": "text"})).status_code == 422
    r = await client.put(f"/api/presets/{p['id']}", json={"title": "Отзывы", "query": "Все отзывы"})
    assert r.status_code == 200 and r.json()["title"] == "Отзывы" and r.json()["prompt"].startswith("Сделай")
    ids = [x["id"] for x in (await client.get("/api/presets")).json()]
    assert ids[:3] == ["table", "telegram", "digest"] and p["id"] in ids
    assert (await client.put("/api/presets/telegram", json={"title": "Хак"})).status_code == 400
    assert (await client.delete("/api/presets/telegram")).status_code == 400
    assert (await client.delete(f"/api/presets/{p['id']}/prompt")).status_code == 400
    assert (await client.delete(f"/api/presets/{p['id']}")).json() == {"deleted": p["id"]}
    assert p["id"] not in [x["id"] for x in (await client.get("/api/presets")).json()]
