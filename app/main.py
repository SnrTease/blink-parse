"""FastAPI app: one Playwright instance (scraper B + CDP hub C) managed by lifespan."""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from playwright.async_api import async_playwright

from .browser import Scraper
from .config import ROOT, VERSION, Settings, get_settings, load_providers
from .history import HistoryStore
from .presets import PresetError, PresetStore
from .jobs import JobManager
from .pipeline import Services, resolve_roles, run_job
from .schemas import (ROLES, AccountsResponse, AccountStatus, HealthResponse, HistoryItem, HistoryRecord,
                      JobCreated, JobRequest, JobStatus, LoginRequest, OpenChatRequest, Preset, PresetCreate, PresetUpdate,
                      RefreshRequest)
from .web_llm import CdpHub, ChatError

log = logging.getLogger("blinkparse")
STATIC = ROOT / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        providers = load_providers(settings.providers_path)
        pw = await async_playwright().start()
        scraper = Scraper(pw, timeout_ms=settings.page_timeout_ms)
        try:
            await scraper.start()
        except Exception as e:  # noqa: BLE001
            log.error("Scraper browser failed to start: %s (run: python -m playwright install chromium)", e)
        hub = CdpHub(pw, settings.cdp_url, providers, cooldown_s=settings.tab_cooldown_s,
                     setup_every_s=settings.model_setup_every_s, blocked_policy=settings.blocked_policy,
                     blocked_recheck_s=settings.blocked_recheck_s)
        try:
            await hub.scan()
        except Exception as e:  # noqa: BLE001
            log.warning("Initial CDP scan failed: %s", e)
        app.state.svc = Services(settings=settings, scraper=scraper, hub=hub,
                                 history=HistoryStore(settings.history_dir or None, settings.history_keep),
                                 presets=PresetStore(settings.presets_path,
                                                     Path(settings.presets_user_file) if settings.presets_user_file
                                                     else None))
        app.state.jobs = JobManager(keep=settings.max_jobs_kept)
        try:
            yield
        finally:
            await app.state.jobs.shutdown()
            await hub.close()
            await scraper.close()
            await pw.stop()

    app = FastAPI(title="BlinkParse", version=VERSION, lifespan=lifespan)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        # other sites open in the user's browser must not drive the API (sign out, start jobs, delete history)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost", "::1"):
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    async def index() -> Any:
        f = STATIC / "index.html"
        if not f.exists():
            return JSONResponse({"error": "static/index.html missing"}, status_code=500)
        return FileResponse(f, headers={"Cache-Control": "no-store"})

    @app.get("/api/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        svc: Services = request.app.state.svc
        try:
            await svc.hub.scan()
        except Exception as e:  # noqa: BLE001
            svc.hub.error = f"Ошибка сканирования вкладок: {e}"
        usable = svc.hub.usable_providers(None)
        roles = {r: settings.role_providers(r) for r in ROLES}
        return HealthResponse(
            version=VERSION,
            cdp=svc.hub.status(),
            providers=svc.hub.provider_statuses(),
            connected_tabs=svc.hub.connected_tabs(),
            roles=roles,
            roles_ready={r: any(p in usable for p in roles[r]) for r in ROLES},
            scraper_ready=svc.scraper.ready,
        )

    @app.post("/api/jobs", response_model=JobCreated, status_code=202)
    async def create_job(req: JobRequest, request: Request) -> JobCreated:
        svc: Services = request.app.state.svc
        if svc.presets is not None and svc.presets.get(req.preset) is None:
            raise HTTPException(422, detail=f"Неизвестный пресет: {req.preset}")
        await svc.hub.scan()
        if not svc.hub.connected:
            raise HTTPException(503, detail=svc.hub.error or "Нет CDP-подключения к ИИ-браузеру")
        allowed = set(req.tab_ids) if req.tab_ids else None
        usable = svc.hub.usable_providers(allowed)
        roles, _ = resolve_roles(settings, usable)
        if not usable or any(not v for v in roles.values()):
            raise HTTPException(503, detail="Не найдено ни одной (выбранной) вкладки ИИ-чата. "
                                            "Откройте чаты в ИИ-браузере (его запускает blinkparse.bat).")
        if not svc.scraper.ready:
            try:
                await svc.scraper.start()
            except Exception as e:  # noqa: BLE001
                raise HTTPException(503, detail=f"Headless-браузер не запускается: {e}") from e
        jobs: JobManager = request.app.state.jobs
        job = jobs.create(req)
        job.task = asyncio.create_task(run_job(job, svc), name=f"job-{job.id}")
        return JobCreated(job_id=job.id, events_url=f"/api/jobs/{job.id}/events")

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, request: Request, last_event_id: str | None = Header(default=None)):
        job = request.app.state.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, detail="job not found")
        try:
            last = int(last_event_id) if last_event_id else 0
        except ValueError:
            last = 0

        async def gen():
            async for chunk in job.sse(last):
                if await request.is_disconnected():
                    return
                yield chunk

        return StreamingResponse(gen(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive",
        })

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, request: Request) -> dict:
        job = request.app.state.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, detail="job not found")
        if job.finished or job.task is None or job.task.done():
            return {"job_id": job_id, "status": "finished"}
        job.task.cancel()
        return {"job_id": job_id, "status": "cancelling"}

    @app.get("/api/jobs/{job_id}", response_model=JobStatus)
    async def job_status(job_id: str, request: Request) -> JobStatus:
        job = request.app.state.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, detail="job not found")
        return job.status()

    # ------------------------------------------------------------ tabs: fresh chats / open a past chat
    @app.post("/api/tabs/refresh")
    async def refresh_tabs(req: RefreshRequest, request: Request) -> dict:
        svc: Services = request.app.state.svc
        await svc.hub.scan()
        if not svc.hub.connected:
            raise HTTPException(503, detail=svc.hub.error or "Нет CDP-подключения к ИИ-браузеру")
        results = await svc.hub.refresh(set(req.tab_ids) if req.tab_ids else None)
        return {"results": results, "tabs": [t.model_dump() for t in svc.hub.tabs()]}

    @app.post("/api/chats/open")
    async def open_chat(req: OpenChatRequest, request: Request) -> dict:
        svc: Services = request.app.state.svc
        try:
            return await svc.hub.open_chat(req.url)
        except ChatError as e:
            raise HTTPException(400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, detail=f"Не удалось открыть чат: {str(e).splitlines()[0][:200]}") from e

    # ------------------------------------------------------------ accounts in the AI browser
    @app.get("/api/accounts", response_model=AccountsResponse)
    async def accounts(request: Request) -> AccountsResponse:
        svc: Services = request.app.state.svc
        items = await svc.hub.accounts()
        return AccountsResponse(connected=svc.hub.connected, error=None if svc.hub.connected else svc.hub.error,
                                accounts=[AccountStatus(**a) for a in items])

    @app.post("/api/accounts/{provider}/login")
    async def account_login(provider: str, req: LoginRequest, request: Request) -> dict:
        svc: Services = request.app.state.svc
        try:
            return await svc.hub.login(provider, fresh=req.fresh)
        except ChatError as e:
            raise HTTPException(400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, detail=f"Не удалось открыть вход: {str(e).splitlines()[0][:200]}") from e

    @app.post("/api/accounts/{provider}/logout")
    async def account_logout(provider: str, request: Request) -> dict:
        svc: Services = request.app.state.svc
        try:
            return await svc.hub.logout(provider)
        except ChatError as e:
            raise HTTPException(400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, detail=f"Не удалось выйти: {str(e).splitlines()[0][:200]}") from e

    @app.post("/api/ai-browser/start")
    async def ai_browser_start(request: Request) -> dict:
        """Start the AI browser (as blinkparse.bat does at start-up) when it is not running."""
        svc: Services = request.app.state.svc
        if await svc.hub.connect():
            return {"started": False, "running": True}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen([sys.executable, "-m", "app.ai_browser"], cwd=str(ROOT), creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        return {"started": True, "running": False}

    # ------------------------------------------------------------ presets
    @app.get("/api/presets", response_model=list[Preset])
    async def presets_list(request: Request) -> list[Preset]:
        return await asyncio.to_thread(request.app.state.svc.presets.list)

    async def _presets(request: Request, fn: str, *args):
        try:
            return await asyncio.to_thread(getattr(request.app.state.svc.presets, fn), *args)
        except PresetError as e:
            raise HTTPException(e.status, detail=e.message) from e

    @app.post("/api/presets", response_model=Preset, status_code=201)
    async def preset_create(req: PresetCreate, request: Request) -> Preset:
        return await _presets(request, "create", req)

    @app.put("/api/presets/{preset_id}", response_model=Preset)
    async def preset_update(preset_id: str, req: PresetUpdate, request: Request) -> Preset:
        return await _presets(request, "update", preset_id, req)

    @app.delete("/api/presets/{preset_id}")
    async def preset_delete(preset_id: str, request: Request) -> dict:
        await _presets(request, "delete", preset_id)
        return {"deleted": preset_id}

    @app.delete("/api/presets/{preset_id}/prompt", response_model=Preset)
    async def preset_reset(preset_id: str, request: Request) -> Preset:
        return await _presets(request, "reset_prompt", preset_id)

    # ------------------------------------------------------------ history
    @app.get("/api/history", response_model=list[HistoryItem])
    async def history_list(request: Request) -> list[HistoryItem]:
        return await asyncio.to_thread(request.app.state.svc.history.list)

    @app.get("/api/history/{job_id}", response_model=HistoryRecord)
    async def history_get(job_id: str, request: Request) -> HistoryRecord:
        rec = await asyncio.to_thread(request.app.state.svc.history.get, job_id)
        if rec is None:
            raise HTTPException(404, detail="нет такой задачи в истории")
        return rec

    @app.delete("/api/history/{job_id}")
    async def history_delete(job_id: str, request: Request) -> dict:
        ok = await asyncio.to_thread(request.app.state.svc.history.delete, job_id)
        if not ok:
            raise HTTPException(404, detail="нет такой задачи в истории")
        return {"deleted": job_id}

    return app


app = create_app()
