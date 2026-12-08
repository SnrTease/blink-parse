import asyncio
import json

import pytest

from app.agents import critic_batches
from app.browser import Link, filter_links
from app.config import ROOT, Settings, load_providers, parse_providers
from app.jobs import Job, format_sse
from app.jsonx import JsonExtractError, extract_model
from app.markdown import chunk_text, html_to_markdown
from app.pipeline import resolve_roles
from app.postprocess import (PageIndex, apply_critic, assign_ids, coerce_value, dedupe_exact, ground_rows,
                             normalize_rows, parse_number, sort_rows)
from app.schemas import Column, CriticOutput, JobRequest, RouterPlan, SortKey, WorkerOutput

COLS = [Column(key="name", title="Название"), Column(key="price", title="Цена", type="number"),
        Column(key="url", title="Ссылка", type="url")]


@pytest.mark.parametrize("raw,expected", [
    ("1 299 ₽", 1299), ("1 299,50 руб.", 1299.5), ("$1,299.99", 1299.99), ("1.299,00 €", 1299.0),
    ("12,5", 12.5), ("1,299", 1299), ("от 500", 500), ("−15", -15), (42, 42), ("нет", None), (None, None),
])
def test_parse_number(raw, expected):
    assert parse_number(raw) == expected


def test_coerce_types():
    assert coerce_value("2 500 ₽", "number") == 2500
    assert coerce_value("3.7", "integer") == 4
    assert coerce_value("да", "boolean") is True
    assert coerce_value("/item/1", "url", "https://shop.ru/catalog/") == "https://shop.ru/item/1"
    assert coerce_value("31.01.2026", "date") == "2026-01-31"
    assert coerce_value(["a", "b"], "string") == "a; b"
    assert coerce_value("N/A", "string") is None


def test_markdown_cleanup_and_images():
    html = '<h1>T</h1><p>a&nbsp;b</p><a href="https://x.ru/"></a><img src="https://x.ru/i.png" alt="Фото">'
    md = html_to_markdown(html)
    assert md.startswith("# T") and "a b" in md and "](https://x.ru/)" not in md and "i.png" not in md
    assert "https://x.ru/i.png" in html_to_markdown(html, keep_images=True)


def test_chunking_overlap_and_cap():
    text = "\n\n".join(f"para {i} " + "x" * 90 for i in range(100))
    chunks = chunk_text(text, 1000, 100, 5)
    assert len(chunks) == 5 and all(len(c) <= 1000 for c in chunks)
    assert chunk_text("short", 1000, 100, 5) == ["short"]


def test_filter_links():
    links = [Link("https://www.shop.ru/item/1"), Link("https://shop.ru/item/1#reviews", "Товар 1"),
             Link("https://m.shop.ru/item/2"), Link("https://other.ru/x"), Link("mailto:a@b.c"),
             Link("https://shop.ru/price.pdf"), Link("https://shop.ru/catalog"), Link("https://shop.ru/catalog/")]
    out = filter_links("https://shop.ru/catalog", links)
    urls = [l.url for l in out]
    assert urls == ["https://www.shop.ru/item/1", "https://shop.ru/item/1", "https://m.shop.ru/item/2"]
    assert out[1].text == "Товар 1"


def test_jsonx_variants():
    txt = 'Конечно!\n```json\n{"rows": [{"name": "A", "price": 1,}], "note": null}\n```\nВсё.'
    assert extract_model(txt, WorkerOutput).rows[0]["name"] == "A"
    prose = 'Here: {"rows": [], "note": "пусто"} hope it helps {"x": 1}'
    assert extract_model(prose, WorkerOutput).note == "пусто"
    with pytest.raises(JsonExtractError, match="schema mismatch"):
        extract_model('{"foo": 1}', RouterPlan)
    with pytest.raises(JsonExtractError):
        extract_model("нет json", WorkerOutput)
    tricky = '```json\n{"rows": [{"name": "brace } in \\"string\\" {"}], "note": null}\n```'
    assert extract_model(tricky, WorkerOutput).rows[0]["name"] == 'brace } in "string" {'


def test_router_plan_rejects_duplicate_keys():
    with pytest.raises(Exception):
        RouterPlan(task_summary="t", row_entity="r", mode="single_page", include_start_page=True,
                   columns=[{"key": "a", "title": "A"}, {"key": "a", "title": "B"}])


def _rows():
    rows = normalize_rows([
        {"name": "Товар 1", "price": "1 299 ₽", "url": "/item/1"},
        {"Name": " товар  1 ", "price": 1299, "url": "/item/1"},      # exact dupe after normalisation
        {"name": "Товар 2", "price": 9999, "url": "/item/2"},           # price not on page
        {"name": None, "price": None, "url": None},                     # empty -> dropped
    ], COLS, "https://shop.ru/catalog")
    assign_ids(rows)
    return rows


def test_normalize_dedupe_ground():
    rows = _rows()
    assert len(rows) == 3
    rows, dupes = dedupe_exact(rows, COLS)
    assert dupes == 1 and len(rows) == 2
    page = PageIndex("Товар 1 — 1 299 ₽ [Товар 1](https://shop.ru/item/1)\nТовар 2 — 2 500 ₽ "
                     "[Товар 2](https://shop.ru/item/2)")
    flagged = ground_rows(rows, COLS, {"https://shop.ru/catalog": page})
    assert flagged == 1 and rows[1]["_flags"] == ["unverified:price"] and rows[0]["_flags"] == []


def test_apply_critic_and_sort():
    rows = _rows()
    ops = CriticOutput(removed=[{"id": "r2", "reason": "duplicate"}, {"id": "zzz", "reason": "empty"}],
                       patches=[{"id": "r3", "key": "price", "value": "2 500", "reason": "fix"},
                                {"id": "r1", "key": "bogus", "value": 1}],
                       sort=[SortKey(key="price", direction="desc")], report="ok")
    kept, info = apply_critic(rows, ops, COLS)
    assert info == {"removed": 1, "patched": 1, "duplicates": 1}
    kept = sort_rows(kept, ops.sort, COLS)
    assert [r["price"] for r in kept] == [2500, 1299]
    with_null = kept + [{"_id": "r9", "name": "Z", "price": None}]
    assert sort_rows(with_null, [SortKey(key="price")], COLS)[-1]["_id"] == "r9"
    assert [r["name"] for r in sort_rows(kept, [SortKey(key="name")], COLS)] == ["Товар 1", "Товар 2"]


def test_critic_batches_split_by_rows_and_chars():
    rows = [{"_id": f"r{i}", "_source": "s", "name": "x" * 50, "price": i, "url": None} for i in range(10)]
    assert [len(b) for b in critic_batches(rows, COLS, 4, 10_000)] == [4, 4, 2]
    assert len(critic_batches(rows, COLS, 100, 300)) >= 3


def test_providers_config_real_file_and_merge():
    real = load_providers(ROOT / "chat_providers.json")
    assert set(real) == {"deepseek", "gemini", "qwen", "kimi"}
    assert real["gemini"].matches_host("gemini.google.com")
    assert real["kimi"].matches_host("www.kimi.ai") and real["kimi"].matches_host("kimi.moonshot.cn")
    assert "#challenge-form" in real["deepseek"].blocked.captcha        # merged from defaults
    assert real["qwen"].timeouts.stable_ms == 1500
    p = parse_providers({"defaults": {"timeouts": {"stable_ms": 900}}, "providers": {
        "x": {"title": "X", "hosts": ["x.ai"], "input": {"selectors": ["textarea"]},
              "last_response": {"selectors": [".a"]}, "timeouts": {"poll_ms": 50}}}})
    assert p["x"].timeouts.stable_ms == 900 and p["x"].timeouts.poll_ms == 50


def test_settings_roles_and_resolve():
    s = Settings(_env_file=None, router_providers="Gemini, deepseek,gemini", worker_providers="deepseek,qwen",
                 critic_providers="kimi")
    assert s.role_providers("router") == ["gemini", "deepseek"]
    roles, notes = resolve_roles(s, {"deepseek", "qwen"})
    assert roles["router"] == ["deepseek"] and roles["worker"] == ["deepseek", "qwen"]
    assert roles["critic"] == ["deepseek", "qwen"] and notes  # kimi missing -> fallback with note
    roles, _ = resolve_roles(s, set())
    assert roles["router"] == []


def test_sse_format_and_replay():
    async def run():
        job = Job(JobRequest(url="https://a.ru", query="все товары"), job_id="j_test")
        job.emit("log", "fetch", {"level": "info", "message": "привет", "tab_id": None})
        job.emit("progress", "extract", {"done": 1, "total": 2})
        chunks = []

        async def reader():
            async for c in job.sse(last_id=1, heartbeat_s=0.05):
                chunks.append(c)

        t = asyncio.create_task(reader())
        await asyncio.sleep(0.12)
        job.emit("job.completed", None, {"result": None})
        await asyncio.wait_for(t, 2)
        return job, chunks

    job, chunks = asyncio.run(run())
    body = "".join(chunks)
    assert "привет" not in body                          # replay starts after Last-Event-ID=1
    assert "id: 2\nevent: progress\n" in body and ": ping\n\n" in body
    assert body.rstrip().endswith("}") and "event: job.completed" in body
    data = json.loads(format_sse(job.events[0]).split("data: ", 1)[1])
    assert data["seq"] == 1 and data["ts"].endswith("Z") and data["stage"] == "fetch"
    assert job.state == "completed"


def test_looks_incomplete():
    from app.web_llm import looks_incomplete
    assert looks_incomplete('Вот:\n```json\n{"rows": [')
    assert looks_incomplete('{"a": {"b": 1}')
    assert not looks_incomplete('```json\n{"a": {"b": 1}}\n```\nГотово')
    assert not looks_incomplete("просто текст без json")



def test_derived_columns_not_grounded_and_kept_by_critic():
    from app.agents import mark_derived
    from app.schemas import Column
    cols = [Column(key="title", title="Заголовок"), Column(key="short_summary", title="Кратко"),
            Column(key="verdict_text", title="Итог", derived=True)]
    mark_derived(cols)
    assert [c.derived for c in cols] == [False, True, True]
    rows = [{"_id": "r1", "_source": "https://x.ru/", "_flags": [], "title": "Plagiat AI",
             "short_summary": "Сервис бесплатно проверяет тексты на заимствования.", "verdict_text": "Полезно"}]
    page = PageIndex("# Plagiat AI\nБесплатная онлайн проверка на антиплагиат")
    assert ground_rows(rows, cols, {"https://x.ru/": page}) == 0 and rows[0]["_flags"] == []
    ops = CriticOutput(patches=[{"id": "r1", "key": "short_summary", "value": None, "reason": "unverified"},
                                {"id": "r1", "key": "title", "value": "Plagiat AI — сервис"}], report="ok")
    kept, info = apply_critic(rows, ops, cols)
    assert kept[0]["short_summary"].startswith("Сервис") and info["patched"] == 1
    assert "[derived]" in __import__("app.prompts", fromlist=["x"])._columns_block(cols)
