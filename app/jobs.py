"""Job registry + per-job event buffer + SSE streaming with Last-Event-ID replay."""
from __future__ import annotations

import asyncio
import json
import secrets
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from .schemas import (TERMINAL_EVENTS, ChatRef, ErrorInfo, Event, JobRequest, JobResult, JobStatus, Stage)

HEARTBEAT_S = 15.0
_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"


def new_job_id() -> str:
    return "j_" + "".join(secrets.choice(_ALPHABET) for _ in range(10))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def format_sse(ev: Event) -> str:
    data = json.dumps(ev.model_dump(), ensure_ascii=False, separators=(",", ":"))
    return f"id: {ev.seq}\nevent: {ev.type}\ndata: {data}\n\n"


class Job:
    def __init__(self, request: JobRequest, job_id: str | None = None):
        self.id = job_id or new_job_id()
        self.request = request
        self.state: str = "running"
        self.events: list[Event] = []
        self.result: JobResult | None = None
        self.error: ErrorInfo | None = None
        self.task: asyncio.Task | None = None
        self.created_at = now_iso()
        self.chats: list[ChatRef] = []          # conversations used (history / "open chat")
        self._signal = asyncio.Event()

    @property
    def finished(self) -> bool:
        return self.state != "running"

    def emit(self, type_: str, stage: Stage | None = None, data: dict[str, Any] | None = None) -> Event:
        if self.finished and type_ not in TERMINAL_EVENTS:
            # late events after a terminal one would be lost by clients anyway
            return self.events[-1]
        ev = Event(seq=len(self.events) + 1, ts=now_iso(), job_id=self.id, type=type_, stage=stage, data=data or {})
        self.events.append(ev)
        if type_ == "job.completed":
            self.state = "completed"
        elif type_ == "job.failed":
            self.state = "failed"
        elif type_ == "job.cancelled":
            self.state = "cancelled"
        sig, self._signal = self._signal, asyncio.Event()
        sig.set()
        return ev

    def status(self) -> JobStatus:
        return JobStatus(job_id=self.id, state=self.state, last_seq=len(self.events),  # type: ignore[arg-type]
                         result=self.result, error=self.error)

    async def sse(self, last_id: int = 0, heartbeat_s: float = HEARTBEAT_S) -> AsyncIterator[str]:
        idx = max(0, last_id)
        yield "retry: 2000\n\n"
        while True:
            sig = self._signal
            while idx < len(self.events):
                ev = self.events[idx]
                idx += 1
                yield format_sse(ev)
                if ev.type in TERMINAL_EVENTS:
                    return
            if self.finished:
                return
            try:
                await asyncio.wait_for(sig.wait(), timeout=heartbeat_s)
            except asyncio.TimeoutError:
                yield ": ping\n\n"


class JobManager:
    def __init__(self, keep: int = 20):
        self.keep = keep
        self.jobs: OrderedDict[str, Job] = OrderedDict()

    def create(self, request: JobRequest) -> Job:
        job = Job(request)
        self.jobs[job.id] = job
        self._evict()
        return job

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def _evict(self) -> None:
        while len(self.jobs) > self.keep:
            for jid, job in self.jobs.items():
                if job.finished:
                    del self.jobs[jid]
                    break
            else:
                return

    async def shutdown(self) -> None:
        tasks = [j.task for j in self.jobs.values() if j.task and not j.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)
