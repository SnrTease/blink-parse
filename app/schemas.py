"""All data contracts of BlinkParse. Mirrors docs/ARCHITECTURE.md §7–§8."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator

Scalar = str | int | float | bool | None
ColumnType = Literal["string", "number", "integer", "url", "date", "boolean"]
Stage = Literal["fetch", "route", "crawl", "extract", "verify", "critic", "finalize", "write"]
Role = Literal["router", "worker", "critic", "writer"]
TabState = Literal["ready", "busy", "blocked", "cooldown"]
Row = dict[str, Any]

ROLES: tuple[Role, ...] = ("router", "worker", "critic", "writer")


# ---------------------------------------------------------------- API
class JobRequest(BaseModel):
    url: HttpUrl
    query: str = Field(min_length=3, max_length=4000)
    max_pages: int = Field(default=20, ge=1, le=100)
    follow_links: Literal["auto", "yes", "no"] = "auto"
    tab_ids: list[str] | None = None
    preset: str = Field(default="table", pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    preset_prompt: str | None = Field(default=None, max_length=8000)   # this job only; None = saved prompt


class Preset(BaseModel):
    """presets.json entry (+ the user's saved prompt)."""
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str
    output: Literal["table", "text"] = "table"
    description: str = ""
    query: str = ""                    # suggested request for an empty query box
    router_hint: str = ""              # extra Router instruction: what the table must capture for the text
    prompt: str = ""                   # Writer instructions (user-editable)
    default_prompt: str = ""           # built-in prompt (for "reset")
    customized: bool = False           # prompt comes from the user's file
    builtin: bool = False              # from presets.json (can't be deleted; only the prompt is editable)


class PresetCreate(BaseModel):
    """The user's own category."""
    title: str = Field(min_length=1, max_length=40)
    output: Literal["table", "text"] = "text"
    description: str = Field(default="", max_length=300)
    query: str = Field(default="", max_length=4000)
    router_hint: str = Field(default="", max_length=1500)
    prompt: str = Field(default="", max_length=8000)


class PresetUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=40)
    output: Literal["table", "text"] | None = None
    description: str | None = Field(default=None, max_length=300)
    query: str | None = Field(default=None, max_length=4000)
    router_hint: str | None = Field(default=None, max_length=1500)
    prompt: str | None = Field(default=None, min_length=10, max_length=8000)


class JobCreated(BaseModel):
    job_id: str
    events_url: str


class ChatTab(BaseModel):
    tab_id: str
    provider: str
    title: str
    url: str
    state: TabState


class ProviderStatus(BaseModel):
    id: str
    title: str
    tabs: list[ChatTab]


class CdpStatus(BaseModel):
    url: str
    connected: bool
    browser: str | None = None
    error: str | None = None


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str
    cdp: CdpStatus
    providers: list[ProviderStatus]
    connected_tabs: dict[str, int]
    roles: dict[Role, list[str]]
    roles_ready: dict[Role, bool]
    scraper_ready: bool


# ---------------------------------------------------------------- Router
class Column(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    title: str = Field(min_length=1, max_length=60)
    type: ColumnType = "string"
    description: str = Field(default="", max_length=300)
    # written by the extractor (summary, verdict, category…) instead of copied from the page:
    # exempt from grounding, the Critic must not null it for "not found in the page"
    derived: bool = False


class RouterPlan(BaseModel):
    task_summary: str
    row_entity: str
    mode: Literal["single_page", "follow_links"]
    include_start_page: bool
    link_ids: list[int] = []
    keep_images: bool = False
    columns: list[Column] = Field(min_length=1, max_length=20)
    reasoning: str = ""

    @field_validator("columns")
    @classmethod
    def _unique_keys(cls, cols: list[Column]) -> list[Column]:
        seen: set[str] = set()
        for c in cols:
            if c.key in seen:
                raise ValueError(f"duplicate column key '{c.key}'")
            seen.add(c.key)
        return cols


class ResolvedPlan(RouterPlan):
    links: list[str] = []


# ---------------------------------------------------------------- Worker
class WorkerOutput(BaseModel):
    rows: list[dict[str, Any]]
    note: str | None = None


# ---------------------------------------------------------------- Critic
class CriticRemoval(BaseModel):
    id: str
    reason: Literal["duplicate", "hallucination", "filtered_out", "empty", "irrelevant"]
    note: str = ""


class CriticPatch(BaseModel):
    id: str
    key: str
    value: Scalar
    reason: str = ""


class SortKey(BaseModel):
    key: str
    direction: Literal["asc", "desc"] = "asc"


class CriticOutput(BaseModel):
    removed: list[CriticRemoval] = []
    patches: list[CriticPatch] = []
    sort: list[SortKey] = []
    limit: int | None = Field(default=None, ge=1)
    report: str


# ---------------------------------------------------------------- Result
class Stats(BaseModel):
    pages_fetched: int = 0
    pages_failed: int = 0
    llm_calls: int = 0
    llm_failed_calls: int = 0
    chars_in: int = 0
    chars_out: int = 0
    llm_ms: int = 0
    rows_raw: int = 0
    rows_final: int = 0
    duplicates_removed: int = 0
    duration_ms: int = 0
    providers_used: dict[str, int] = {}


class JobResult(BaseModel):
    columns: list[Column]
    rows: list[Row]
    report: str
    stats: Stats
    preset: str = "table"
    text: str | None = None            # text presets: the Writer's output (None if it failed)


class WriterOutput(BaseModel):
    text: str = Field(min_length=1)


class ChatRef(BaseModel):
    """One web-chat conversation used by a job (for history / "open chat")."""
    ts: str
    role: Role
    stage: Stage | None = None
    provider: str
    tab_id: str
    url: str


class HistoryItem(BaseModel):
    job_id: str
    created_at: str
    finished_at: str
    state: Literal["running", "completed", "failed", "cancelled"]
    url: str
    query: str
    preset: str = "table"
    rows: int = 0
    duration_ms: int = 0
    providers: list[str] = []
    chats: int = 0
    error: str | None = None


class HistoryRecord(HistoryItem):
    request: dict[str, Any]
    result: JobResult | None = None
    chats_list: list[ChatRef] = []


class RefreshRequest(BaseModel):
    tab_ids: list[str] | None = None


class OpenChatRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


AccountState = Literal["ok", "guest", "login", "captcha", "unknown", "no_tab"]


class AccountStatus(BaseModel):
    provider: str
    title: str
    status: AccountState
    tabs: int                       # working tabs of this chat
    login_open: bool                # a sign-in window opened by BlinkParse is waiting for the user
    note: str | None = None         # caveat about signing out (e.g. Gemini = all of Google)


class AccountsResponse(BaseModel):
    connected: bool
    error: str | None = None
    accounts: list[AccountStatus]


class LoginRequest(BaseModel):
    fresh: bool = False             # sign out first: switch account


ErrorCode = Literal["fetch_failed", "cdp_unavailable", "no_chat_tabs", "llm_error",
                    "invalid_llm_output", "no_data", "internal"]


class ErrorInfo(BaseModel):
    code: ErrorCode
    message: str


class JobStatus(BaseModel):
    job_id: str
    state: Literal["running", "completed", "failed", "cancelled"]
    last_seq: int
    result: JobResult | None = None
    error: ErrorInfo | None = None


# ---------------------------------------------------------------- SSE
class Event(BaseModel):
    seq: int
    ts: str
    job_id: str
    type: str
    stage: Stage | None = None
    data: dict[str, Any]


TERMINAL_EVENTS = frozenset({"job.completed", "job.failed", "job.cancelled"})
