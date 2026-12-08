"""Job orchestration: fetch -> route -> crawl/extract (pipelined) -> verify -> critic -> finalize."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from .agents import CallCtx, LLMFailure, run_critic, run_router, run_worker, run_writer
from .browser import FetchError, PageData, Scraper, filter_links
from .config import Settings
from .history import HistoryStore
from .jobs import Job
from .markdown import chunk_text
from .presets import PresetStore
from .postprocess import (PageIndex, apply_critic, assign_ids, dedupe_exact, ground_rows, normalize_rows,
                          public_row, sort_rows)
from .schemas import (ROLES, ChatTab, Column, CriticOutput, ErrorInfo, JobResult, Preset, ResolvedPlan, Role,
                      Stage, Stats)
from .web_llm import CdpHub

log = logging.getLogger("blinkparse")

# Router hint for text categories that don't define their own (e.g. the user's categories)
TEXT_ROUTER_HINT = ("The table is raw material for a text written afterwards from it (see the user's request). "
                    "Make ONE row per subject of the text (usually one row for the whole page unless the request is "
                    "about several items). Include a title, a derived 2–3 sentence summary, derived key points, the "
                    "concrete facts the text needs (numbers, prices, dates, conditions, names) and the source URL.")

STAGE_LABELS: dict[Stage, str] = {
    "fetch": "Загрузка стартовой страницы",
    "route": "Router: план и схема колонок",
    "crawl": "Обход страниц",
    "extract": "Workers: извлечение данных",
    "verify": "Проверка: типы, дубли, grounding",
    "critic": "Critic: чистка, фильтры, сортировка",
    "finalize": "Сборка результата",
    "write": "Writer: текст по пресету",
}


class PipelineError(Exception):
    def __init__(self, code: str, message: str, stage: Stage | None = None):
        super().__init__(message)
        self.code, self.message, self.stage = code, message, stage


@dataclass
class Services:
    settings: Settings
    scraper: Scraper
    hub: CdpHub
    history: HistoryStore | None = None
    presets: PresetStore | None = None


def resolve_roles(settings: Settings, usable: set[str]) -> tuple[dict[Role, list[str]], list[str]]:
    """Role priority lists filtered to providers that have selected tabs. Falls back to any usable provider."""
    notes: list[str] = []
    order: list[str] = []
    for role in ROLES:
        for p in settings.role_providers(role):
            if p not in order:
                order.append(p)
    order += sorted(p for p in usable if p not in order)
    roles: dict[Role, list[str]] = {}
    for role in ROLES:
        lst = [p for p in settings.role_providers(role) if p in usable]
        if not lst:
            lst = [p for p in order if p in usable]
            if lst:
                notes.append(f"{role}: нет вкладок из {settings.role_providers(role)} — использую {lst}")
        roles[role] = lst
    return roles, notes


class Runner:
    def __init__(self, job: Job, svc: Services):
        self.job = job
        self.svc = svc
        self.s = svc.settings
        self.req = job.request
        self.stats = Stats()
        self.t0 = time.monotonic()
        self.plan: ResolvedPlan | None = None
        self.rows: list[dict] = []
        self.pages: dict[str, PageIndex] = {}
        self._next_id = 1
        self._workers_total = 0
        self._workers_done = 0
        self._workers_failed = 0
        self._pages_total = 0
        self._pages_done = 0
        self._tab_ids: set[str] = set()
        self.preset: Preset | None = svc.presets.get(self.req.preset) if svc.presets else None

    # ---------------------------------------------------------- events
    def emit(self, type_: str, stage: Stage | None, data: dict[str, Any]) -> None:
        self.job.emit(type_, stage, data)

    def log(self, level: str, message: str, stage: Stage | None = None, tab_id: str | None = None) -> None:
        self.emit("log", stage, {"level": level, "message": message, "tab_id": tab_id})

    def stage(self, stage: Stage, status: str) -> None:
        self.emit("stage", stage, {"status": status, "label": STAGE_LABELS[stage]})

    def _on_tab(self, tab: ChatTab) -> None:
        if tab.tab_id in self._tab_ids:
            self.emit("tab.state", None, {"tab_id": tab.tab_id, "provider": tab.provider, "state": tab.state})

    # ---------------------------------------------------------- main
    async def run(self) -> None:
        hub = self.svc.hub
        ctx_browser = None
        hub.listeners.add(self._on_tab)
        try:
            await hub.scan()
            if not hub.connected:
                raise PipelineError("cdp_unavailable", hub.error or "нет CDP-подключения")
            allowed = set(self.req.tab_ids) if self.req.tab_ids else None
            tabs = [t for t in hub.tabs() if allowed is None or t.tab_id in allowed]
            self._tab_ids = {t.tab_id for t in tabs}
            roles, notes = resolve_roles(self.s, {t.provider for t in tabs})
            if not tabs or any(not v for v in roles.values()):
                raise PipelineError("no_chat_tabs", "Не найдено ни одной выбранной вкладки ИИ-чата")
            max_pages = min(self.req.max_pages, self.s.max_pages)
            self.emit("job.started", None, {
                "url": str(self.req.url), "query": self.req.query, "max_pages": max_pages,
                "follow_links": self.req.follow_links, "roles": roles,
                "preset": self.preset.id if self.preset else "table",
                "tabs": [t.model_dump() for t in tabs],
            })
            for n in notes:
                self.log("warn", n)
            ctx = CallCtx(hub=hub, settings=self.s, roles=roles, allowed_tabs=allowed,
                          emit=self.emit, log=self.log, stats=self.stats, chats=self.job.chats)

            # ---- fetch
            self.stage("fetch", "started")
            ctx_browser = await self.svc.scraper.new_context()
            url = str(self.req.url)
            try:
                start = await self.svc.scraper.fetch(ctx_browser, url)
            except FetchError as e:
                self.stats.pages_failed += 1
                self.emit("page.failed", "fetch", {"page_id": 0, "url": url, "error": str(e)})
                raise PipelineError("fetch_failed", f"Не удалось загрузить {url}: {e}", "fetch") from e
            self.stats.pages_fetched += 1
            links = filter_links(start.final_url or url, start.links)
            self._page_event(0, start, "fetch", len(links))
            self.stage("fetch", "finished")

            # ---- route
            self.stage("route", "started")
            try:
                self.plan = await run_router(ctx, query=self.req.query, url=start.final_url or url,
                                             title=start.title, markdown=start.markdown(False), links=links,
                                             max_pages=max_pages, follow_links=self.req.follow_links,
                                             output_hint=(self._text_preset.router_hint or TEXT_ROUTER_HINT)
                                             if self._text_preset else (self.preset.router_hint if self.preset else ""))
            except LLMFailure as e:
                raise PipelineError(e.code, f"Router: {e.message}", "route") from e
            self.emit("router.plan", "route", {"plan": self.plan.model_dump()})
            self.log("info", f"План: {self.plan.mode}, колонок {len(self.plan.columns)}, "
                             f"страниц к обходу {len(self.plan.links)}. {self.plan.reasoning}", "route")
            self.stage("route", "finished")

            # ---- crawl + extract (pipelined)
            await self._crawl_and_extract(ctx, ctx_browser, start)
            if not self.rows:
                if self._workers_total and self._workers_failed == self._workers_total:
                    raise PipelineError("llm_error", "Все запросы Workers завершились ошибкой", "extract")
                raise PipelineError("no_data", "Workers не нашли подходящих данных", "extract")

            # ---- verify
            self._verify()

            # ---- critic
            self.stage("critic", "started")
            ops: CriticOutput | None = None
            try:
                ops = await run_critic(ctx, plan=self.plan, query=self.req.query, rows=self.rows,
                                       progress=lambda d, t: self.emit("progress", "critic", {"done": d, "total": t}))
            except LLMFailure as e:
                self.log("warn", f"Critic недоступен ({e.message}) — результат без проверки Critic", "critic")
            if ops is not None:
                self.emit("critic.report", "critic", ops.model_dump())
            self.stage("critic", "finished")

            # ---- finalize
            self.stage("finalize", "started")
            result = self._finalize(ops)
            self.stage("finalize", "finished")

            # ---- write (text presets)
            if self._text_preset:
                await self._write(ctx, result, start)
            self.job.result = result
            self.emit("job.completed", None, {"result": result.model_dump()})
        except asyncio.CancelledError:
            partial = None
            try:
                if self.plan and self.rows:
                    self._verify(emit=False)
                    partial = self._finalize(None, cancelled=True)
            except Exception:
                partial = None
            self.job.result = partial
            self.emit("job.cancelled", None, {"partial_result": partial.model_dump() if partial else None})
        except PipelineError as e:
            self._fail(e.code, e.message, e.stage)
        except Exception as e:  # noqa: BLE001
            self._fail("internal", f"{type(e).__name__}: {e}", None)
        finally:
            hub.listeners.discard(self._on_tab)
            if ctx_browser is not None:
                try:
                    await ctx_browser.close()
                except Exception:
                    pass

    @property
    def _text_preset(self) -> Preset | None:
        return self.preset if self.preset is not None and self.preset.output == "text" else None

    async def _write(self, ctx: CallCtx, result: JobResult, start: PageData) -> None:
        preset = self._text_preset
        assert preset
        self.stage("write", "started")
        instructions = (self.req.preset_prompt or "").strip() or preset.prompt
        try:
            text = await run_writer(ctx, preset_title=preset.title, instructions=instructions, query=self.req.query,
                                    url=start.final_url or start.url, title=start.title, columns=result.columns,
                                    rows=result.rows, page=start.markdown(False))
            result.text = text
            self.emit("writer.done", "write", {"preset": preset.id, "chars": len(text)})
            self.log("info", f"{preset.title}: готово, {len(text)} симв.", "write")
        except LLMFailure as e:
            self.log("warn", f"Writer недоступен ({e.message}) — результат только таблицей", "write")
        self.stats.duration_ms = int((time.monotonic() - self.t0) * 1000)
        result.stats = self.stats.model_copy(deep=True)
        self.stage("write", "finished")

    def _fail(self, code: str, message: str, stage: Stage | None) -> None:
        err = ErrorInfo(code=code, message=message)  # type: ignore[arg-type]
        self.job.error = err
        self.log("error", message, stage)
        self.emit("job.failed", None, {"error": err.model_dump(), "stage": stage})

    def _page_event(self, page_id: int, p: PageData, stage: Stage, links_found: int) -> None:
        self.emit("page.fetched", stage, {
            "page_id": page_id, "url": p.url, "final_url": p.final_url, "title": p.title,
            "http_status": p.http_status, "chars": len(p.markdown(self.plan.keep_images if self.plan else False)),
            "links_found": links_found, "ms": p.ms,
        })

    # ---------------------------------------------------------- crawl + extract
    async def _crawl_and_extract(self, ctx: CallCtx, ctx_browser, start: PageData) -> None:
        assert self.plan
        plan = self.plan
        browser_sem = asyncio.Semaphore(self.s.browser_concurrency)
        worker_sem = asyncio.Semaphore(self.s.worker_concurrency)
        self._pages_total = len(plan.links)
        if plan.links:
            self.stage("crawl", "started")
        self.stage("extract", "started")

        async def extract_page(p: PageData) -> None:
            source = p.final_url or p.url
            md = p.markdown(plan.keep_images)
            self.pages[source] = PageIndex(md, [l.url for l in p.links])
            chunks = chunk_text(md, self.s.worker_chunk_chars, self.s.chunk_overlap_chars,
                                self.s.max_chunks_per_page) if md.strip() else []
            if not chunks:
                self.log("warn", f"Пустая страница после очистки: {source}", "extract")
                return
            self._workers_total += len(chunks)
            self._progress_extract()
            async with asyncio.TaskGroup() as tg:
                for i, ch in enumerate(chunks, 1):
                    tg.create_task(worker(p, source, ch, i, len(chunks)))

        async def worker(p: PageData, source: str, text: str, i: int, n: int) -> None:
            task_id = f"w{self._next_task()}"
            try:
                async with worker_sem:
                    out, provider = await run_worker(ctx, plan=plan, query=self.req.query, page_url=source,
                                                     title=p.title, text=text, chunk=i, chunks=n)
                rows = normalize_rows(out.rows, plan.columns, source)
                self._next_id = assign_ids(rows, self._next_id)
                self.rows.extend(rows)
                self.stats.rows_raw += len(rows)
                self.emit("worker.done", "extract", {"task_id": task_id, "url": source, "chunk": i, "chunks": n,
                                                     "rows_found": len(rows), "provider": provider,
                                                     "note": out.note})
                if rows:
                    self.emit("rows.partial", "extract", {"rows": [public_row(r, plan.columns) for r in rows]})
            except LLMFailure as e:
                self._workers_failed += 1
                self.emit("worker.failed", "extract", {"task_id": task_id, "url": source, "chunk": i, "chunks": n,
                                                       "error": e.message})
            except Exception as e:  # noqa: BLE001
                self._workers_failed += 1
                self.emit("worker.failed", "extract", {"task_id": task_id, "url": source, "chunk": i, "chunks": n,
                                                       "error": f"{type(e).__name__}: {e}"})
            finally:
                self._workers_done += 1
                self._progress_extract()

        async def crawl(pid: int, url: str) -> None:
            try:
                async with browser_sem:
                    p = await self.svc.scraper.fetch(ctx_browser, url)
            except FetchError as e:
                self.stats.pages_failed += 1
                self.emit("page.failed", "crawl", {"page_id": pid, "url": url, "error": str(e)})
                p = None
            except Exception as e:  # noqa: BLE001
                self.stats.pages_failed += 1
                self.emit("page.failed", "crawl", {"page_id": pid, "url": url, "error": f"{type(e).__name__}: {e}"})
                p = None
            self._pages_done += 1
            self.emit("progress", "crawl", {"done": self._pages_done, "total": self._pages_total})
            if p is None:
                return
            self.stats.pages_fetched += 1
            self._page_event(pid, p, "crawl", len(p.links))
            await extract_page(p)

        async with asyncio.TaskGroup() as tg:
            if plan.include_start_page or plan.mode == "single_page":
                tg.create_task(extract_page(start))
            for pid, url in enumerate(plan.links, 1):
                tg.create_task(crawl(pid, url))
        if plan.links:
            self.stage("crawl", "finished")
        self.stage("extract", "finished")

    _task_counter = 0

    def _next_task(self) -> int:
        self._task_counter += 1
        return self._task_counter

    def _progress_extract(self) -> None:
        self.emit("progress", "extract", {"done": self._workers_done, "total": self._workers_total})

    # ---------------------------------------------------------- verify / finalize
    def _verify(self, emit: bool = True) -> None:
        assert self.plan
        if emit:
            self.stage("verify", "started")
        before = len(self.rows)
        self.rows, dupes = dedupe_exact(self.rows, self.plan.columns)
        self.stats.duplicates_removed += dupes
        flagged = ground_rows(self.rows, self.plan.columns, self.pages)
        if emit:
            self.emit("verify.done", "verify", {"exact_duplicates": dupes, "flagged_values": flagged,
                                                "rows": len(self.rows)})
            self.log("info", f"Проверка: строк {before} → {len(self.rows)}, точных дублей {dupes}, "
                             f"неподтверждённых значений {flagged}", "verify")
            self.stage("verify", "finished")

    def _finalize(self, ops: CriticOutput | None, cancelled: bool = False) -> JobResult:
        assert self.plan
        cols: list[Column] = self.plan.columns
        rows = self.rows
        notes: list[str] = []
        if ops is not None:
            rows, info = apply_critic(rows, ops, cols)
            self.stats.duplicates_removed += info["duplicates"]
            rows = sort_rows(rows, ops.sort, cols)
            if ops.limit:
                rows = rows[: ops.limit]
            report = ops.report.strip()
        elif cancelled:
            report = "Задача отменена: показаны строки, собранные до отмены (без проверки Critic)."
        else:
            report = "Critic недоступен: применены только автоматические проверки (типы, точные дубли, grounding)."
        if self.stats.pages_failed:
            notes.append(f"Не загрузилось страниц: {self.stats.pages_failed}.")
        if self._workers_failed:
            notes.append(f"Ошибок Workers: {self._workers_failed}.")
        self.stats.rows_final = len(rows)
        self.stats.duration_ms = int((time.monotonic() - self.t0) * 1000)
        return JobResult(columns=cols, rows=[public_row(r, cols) for r in rows],
                         report=" ".join([report, *notes]).strip(), stats=self.stats.model_copy(deep=True),
                         preset=self.preset.id if self.preset else "table")


async def run_job(job: Job, svc: Services) -> None:
    try:
        await Runner(job, svc).run()
    finally:
        if svc.history is not None:
            try:
                await asyncio.to_thread(svc.history.save, job)
            except Exception as e:  # noqa: BLE001
                log.warning("history save failed: %s", e)
