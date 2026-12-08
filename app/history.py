"""Job history on disk: one JSON per job + a small index for the list view.

Location: HISTORY_DIR or %LOCALAPPDATA%/BlinkParse/history. Keeps the newest HISTORY_KEEP jobs.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

from .jobs import Job, now_iso
from .schemas import HistoryItem, HistoryRecord

_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def default_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BlinkParse" / "history"


class HistoryStore:
    def __init__(self, directory: str | Path | None = None, keep: int = 200):
        self.dir = Path(directory) if directory else default_dir()
        self.keep = max(1, keep)
        self._lock = threading.Lock()

    @property
    def _index(self) -> Path:
        return self.dir / "index.json"

    def _read_index(self) -> list[dict]:
        try:
            data = json.loads(self._index.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _write(self, path: Path, data) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)

    def save(self, job: Job) -> HistoryItem:
        res = job.result
        stats = res.stats if res else None
        item = HistoryItem(
            job_id=job.id, created_at=job.created_at, finished_at=now_iso(), state=job.state,
            url=str(job.request.url), query=job.request.query, preset=job.request.preset,
            rows=len(res.rows) if res else 0, duration_ms=stats.duration_ms if stats else 0,
            providers=sorted(stats.providers_used) if stats else sorted({c.provider for c in job.chats}),
            chats=len(job.chats), error=job.error.message if job.error else None,
        )
        rec = HistoryRecord(**item.model_dump(), request=job.request.model_dump(mode="json"),
                            result=res, chats_list=job.chats)
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._write(self.dir / f"{job.id}.json", rec.model_dump(mode="json"))
            index = [i for i in self._read_index() if i.get("job_id") != job.id]
            index.insert(0, item.model_dump(mode="json"))
            for old in index[self.keep:]:
                (self.dir / f"{old.get('job_id')}.json").unlink(missing_ok=True)
            self._write(self._index, index[: self.keep])
        return item

    def list(self) -> list[HistoryItem]:
        with self._lock:
            out = []
            for i in self._read_index():
                try:
                    out.append(HistoryItem.model_validate(i))
                except Exception:  # noqa: BLE001
                    continue
            return out

    def get(self, job_id: str) -> HistoryRecord | None:
        if not _ID.match(job_id):
            return None
        try:
            return HistoryRecord.model_validate_json((self.dir / f"{job_id}.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def delete(self, job_id: str) -> bool:
        if not _ID.match(job_id):
            return False
        with self._lock:
            index = self._read_index()
            new = [i for i in index if i.get("job_id") != job_id]
            path = self.dir / f"{job_id}.json"
            existed = path.exists() or len(new) != len(index)
            path.unlink(missing_ok=True)
            if self.dir.exists():
                self._write(self._index, new)
            return existed
