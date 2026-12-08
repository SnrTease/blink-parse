"""Router / Worker / Critic calls on top of the web-chat pool, with repair + provider fallback."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel

from . import prompts
from .browser import Link
from .config import Settings
from .jsonx import JsonExtractError, extract_model
from .jobs import now_iso
from .schemas import (ChatRef, Column, CriticOutput, ResolvedPlan, Role, RouterPlan, Stage, Stats, WriterOutput,
                      WorkerOutput)
from .web_llm import CdpHub, ChatError, ChatReply, NoTabsError

T = TypeVar("T", bound=BaseModel)

EmitFn = Callable[..., Any]          # emit(type, stage, data)
LogFn = Callable[..., Any]           # log(level, message, stage=None, tab_id=None)


class LLMFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class CallCtx:
    hub: CdpHub
    settings: Settings
    roles: dict[Role, list[str]]
    allowed_tabs: set[str] | None
    emit: EmitFn
    log: LogFn
    stats: Stats
    max_attempts: int = 3
    chats: list[ChatRef] = field(default_factory=list)


def _remember_chat(ctx: CallCtx, role: Role, stage: Stage, reply: ChatReply) -> None:
    if not reply.chat_url:
        return
    if any(c.url == reply.chat_url for c in ctx.chats):
        return
    ctx.chats.append(ChatRef(ts=now_iso(), role=role, stage=stage, provider=reply.provider,
                             tab_id=reply.tab_id, url=reply.chat_url))


def _record(ctx: CallCtx, reply: ChatReply) -> None:
    s = ctx.stats
    s.llm_calls += 1
    s.chars_in += reply.chars_in
    s.chars_out += reply.chars_out
    s.llm_ms += reply.ms
    s.providers_used[reply.provider] = s.providers_used.get(reply.provider, 0) + 1


async def call_json(ctx: CallCtx, role: Role, stage: Stage, prompt: str, model: type[T]) -> tuple[T, str]:
    """Send prompt to the best free tab of the role; repair once in the same chat; then fall back."""
    tried: set[str] = set()
    last_error = "нет доступных вкладок"
    last_code = "llm_error"
    for attempt in range(ctx.max_attempts):
        try:
            slot = await ctx.hub.acquire(ctx.roles[role], ctx.allowed_tabs, exclude=tried)
        except NoTabsError as e:
            if attempt == 0:
                raise LLMFailure("no_chat_tabs", str(e)) from e
            break
        tried.add(slot.tab_id)
        provider = slot.provider.id
        repaired = False

        def chat_log(level: str, msg: str, tab_id: str | None = None) -> Any:
            return ctx.log(level, msg, stage=stage, tab_id=tab_id)

        can_skip = ctx.hub.has_alternative(ctx.roles[role], ctx.allowed_tabs, tried)
        try:
            reply = await ctx.hub.ask(slot, prompt, new_chat=ctx.settings.new_chat_each_call, log=chat_log,
                                      can_skip=can_skip)
            _record(ctx, reply)
            _remember_chat(ctx, role, stage, reply)
            total_ms, cin, cout = reply.ms, reply.chars_in, reply.chars_out
            try:
                parsed = extract_model(reply.text, model)
            except JsonExtractError as e:
                ctx.log("warn", f"{slot.provider.title}: ответ не по схеме ({e}) — прошу исправить", stage=stage,
                        tab_id=slot.tab_id)
                head = " ".join(reply.text.split())[:240]
                ctx.log("debug", f"{slot.provider.title}: начало ответа ({len(reply.text)} симв.): {head}",
                        stage=stage, tab_id=slot.tab_id)
                repaired = True
                reply2 = await ctx.hub.ask(slot, prompts.repair_prompt(str(e)), new_chat=False, log=chat_log)
                _record(ctx, reply2)
                _remember_chat(ctx, role, stage, reply2)
                reply = reply2
                total_ms += reply2.ms
                cin += reply2.chars_in
                cout += reply2.chars_out
                parsed = extract_model(reply2.text, model)
            ctx.emit("llm.call", stage, {
                "role": role, "provider": provider, "tab_id": slot.tab_id, "ms": total_ms,
                "chars_in": cin, "chars_out": cout, "ok": True, "repaired": repaired,
                "fallback": attempt > 0, "error": None, "chat_url": reply.chat_url,
            })
            return parsed, provider
        except JsonExtractError as e:
            last_error, last_code = f"{slot.provider.title}: невалидный JSON после исправления: {e}", "invalid_llm_output"
        except ChatError as e:
            last_error, last_code = str(e), "llm_error"
        finally:
            await ctx.hub.release(slot)
        ctx.stats.llm_failed_calls += 1
        ctx.emit("llm.call", stage, {
            "role": role, "provider": provider, "tab_id": slot.tab_id, "ms": 0, "chars_in": len(prompt),
            "chars_out": 0, "ok": False, "repaired": repaired, "fallback": attempt > 0, "error": last_error,
        })
        # no tab_id: a failed call is not a user action (only level "action" asks the user to do something)
        ctx.log("warn", f"{role}: {last_error} — пробую другую вкладку", stage=stage)
    raise LLMFailure(last_code, last_error)


# ------------------------------------------------------------------ Router
def _short_link(url: str, start_host: str) -> str:
    p = urlparse(url)
    if (p.hostname or "").lower() == start_host:
        return (p.path or "/") + (f"?{p.query}" if p.query else "")
    return url


async def run_router(ctx: CallCtx, *, query: str, url: str, title: str, markdown: str, links: list[Link],
                     max_pages: int, follow_links: str, output_hint: str = "") -> ResolvedPlan:
    s = ctx.settings
    start_host = (urlparse(url).hostname or "").lower()
    shown = links[: s.max_links_for_router]
    numbered = [(i + 1, _short_link(l.url, start_host), l.text[:80]) for i, l in enumerate(shown)]

    def build(page_chars: int, n_links: int) -> str:
        return prompts.router_prompt(query=query, url=url, title=title, page=markdown[:page_chars],
                                     links=numbered[:n_links], max_pages=max_pages, follow_links=follow_links,
                                     output_hint=output_hint)

    page_chars, n_links = s.router_page_chars, len(numbered)
    prompt = build(page_chars, n_links)
    while len(prompt) > s.prompt_max_chars and (page_chars > 2000 or n_links > 30):
        if page_chars > 2000:
            page_chars = max(2000, page_chars - (len(prompt) - s.prompt_max_chars) - 200)
        else:
            n_links = max(30, n_links - 20)
        prompt = build(page_chars, n_links)

    plan, _ = await call_json(ctx, "router", "route", prompt, RouterPlan)
    mark_derived(plan.columns)

    ids = [i for i in dict.fromkeys(plan.link_ids) if 1 <= i <= min(n_links, len(shown))]
    if follow_links == "no":
        plan.mode, ids = "single_page", []
    if plan.mode == "single_page":
        ids = []
        plan.include_start_page = True
    if follow_links == "yes" and not ids and shown:
        ctx.log("warn", "Router не выбрал ссылки при follow_links=yes — беру первые по списку", stage="route")
        ids = [n for n, _, _ in numbered[:max_pages]]
        plan.mode = "follow_links"
    if plan.mode == "follow_links" and not ids:
        ctx.log("warn", "Router выбрал обход ссылок, но без ссылок — извлекаю со стартовой страницы", stage="route")
        plan.mode, plan.include_start_page = "single_page", True
    ids = ids[:max_pages]
    resolved = ResolvedPlan(**plan.model_dump(), links=[shown[i - 1].url for i in ids])
    resolved.link_ids = ids
    return resolved


DERIVED_RX = re.compile(r"(^|_)(summary|summarize|tldr|overview|abstract|brief|gist|conclusion|verdict|"
                        r"sentiment|takeaways?|pros|cons|recommendation|resume)(_|$)")


def mark_derived(columns: list[Column]) -> None:
    """Safety net: summary-like string columns are derived even if the Router forgot to say so."""
    for c in columns:
        if not c.derived and c.type == "string" and DERIVED_RX.search(c.key):
            c.derived = True


# ------------------------------------------------------------------ Worker
async def run_worker(ctx: CallCtx, *, plan: ResolvedPlan, query: str, page_url: str, title: str,
                     text: str, chunk: int, chunks: int) -> tuple[WorkerOutput, str]:
    def build(t: str) -> str:
        return prompts.worker_prompt(query=query, task_summary=plan.task_summary, row_entity=plan.row_entity,
                                     columns=plan.columns, page_url=page_url, title=title, page=t,
                                     chunk=chunk, chunks=chunks)

    prompt = build(text)
    if len(prompt) > ctx.settings.prompt_max_chars:
        over = len(prompt) - ctx.settings.prompt_max_chars
        prompt = build(text[: max(1000, len(text) - over - 100)])
    return await call_json(ctx, "worker", "extract", prompt, WorkerOutput)


# ------------------------------------------------------------------ Critic
def _critic_row(r: dict, columns: list[Column]) -> dict:
    out = {"_id": r["_id"], "_source": r.get("_source")}
    if r.get("_flags"):
        out["_flags"] = r["_flags"]
    for c in columns:
        out[c.key] = r.get(c.key)
    return out


def critic_batches(rows: list[dict], columns: list[Column], max_rows: int, max_chars: int) -> list[list[dict]]:
    batches: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for r in rows:
        line = len(json.dumps(_critic_row(r, columns), ensure_ascii=False)) + 1
        if cur and (len(cur) >= max_rows or size + line > max_chars):
            batches.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += line
    if cur:
        batches.append(cur)
    return batches


async def run_critic(ctx: CallCtx, *, plan: ResolvedPlan, query: str, rows: list[dict],
                     progress: Callable[[int, int], Any] | None = None) -> CriticOutput:
    overhead = len(prompts.critic_prompt(query=query, row_entity=plan.row_entity, columns=plan.columns,
                                         rows=[], batch=1, batches=2))
    budget = max(3000, ctx.settings.prompt_max_chars - overhead)
    batches = critic_batches(rows, plan.columns, ctx.settings.critic_batch_rows, budget)
    merged = CriticOutput(report="")
    reports: list[str] = []
    valid_ids = {r["_id"] for r in rows}
    keys = {c.key for c in plan.columns}
    for i, batch in enumerate(batches, 1):
        prompt = prompts.critic_prompt(query=query, row_entity=plan.row_entity, columns=plan.columns,
                                       rows=[_critic_row(r, plan.columns) for r in batch],
                                       batch=i, batches=len(batches))
        out, _ = await call_json(ctx, "critic", "critic", prompt, CriticOutput)
        merged.removed += [x for x in out.removed if x.id in valid_ids]
        merged.patches += [p for p in out.patches if p.id in valid_ids and p.key in keys]
        if not merged.sort and out.sort:
            merged.sort = [s for s in out.sort if s.key in keys]
        if merged.limit is None and out.limit:
            merged.limit = out.limit
        if out.report.strip():
            reports.append(out.report.strip())
        if progress:
            progress(i, len(batches))
    merged.report = " ".join(reports) if len(reports) <= 1 else "\n".join(
        f"[{i}] {r}" for i, r in enumerate(reports, 1))
    return merged


# ------------------------------------------------------------------ Writer
async def run_writer(ctx: CallCtx, *, preset_title: str, instructions: str, query: str, url: str, title: str,
                     columns: list[Column], rows: list[dict], page: str) -> str:
    """Text preset: one call that turns the final rows (+ the start page text) into the user's text."""
    clean = [{c.key: r.get(c.key) for c in columns if r.get(c.key) is not None} | {"_source": r.get("_source")}
             for r in rows]

    def build(rs: list[dict], pg: str) -> str:
        return prompts.writer_prompt(preset_title=preset_title, instructions=instructions, query=query, url=url,
                                     title=title, rows=rs, page=pg)

    budget = ctx.settings.prompt_max_chars
    page = page[: ctx.settings.writer_page_chars]
    prompt = build(clean, page)
    if len(prompt) > budget:                       # page text goes first, then the tail of the rows
        page = page[: max(0, len(page) - (len(prompt) - budget) - 100)]
        prompt = build(clean, page)
    while len(prompt) > budget and len(clean) > 1:
        clean = clean[: max(1, int(len(clean) * 0.8))]
        prompt = build(clean, page)
    out, _ = await call_json(ctx, "writer", "write", prompt, WriterOutput)
    return out.text.strip()
