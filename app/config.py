"""Settings (.env) and web-chat provider rules (chat_providers.json)."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .schemas import Role

ROOT = Path(__file__).resolve().parent.parent
VERSION = "0.2.1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    cdp_url: str = "http://127.0.0.1:9222"
    chat_providers_file: str = "chat_providers.json"

    router_providers: str = "gemini,deepseek"
    worker_providers: str = "deepseek,qwen,gemini"
    critic_providers: str = "kimi,deepseek"
    writer_providers: str = "deepseek,kimi,gemini"
    presets_file: str = "presets.json"
    presets_user_file: str = ""                        # "" -> %LOCALAPPDATA%/BlinkParse/presets.user.json
    ai_browser_on_exit: Literal["close", "keep"] = "close"   # app window closed: close the AI browser + desktop
    writer_page_chars: int = 6000                      # start-page text given to the Writer next to the rows

    max_pages: int = 20
    browser_concurrency: int = 4
    worker_concurrency: int = 6
    page_timeout_ms: int = 30000
    prompt_max_chars: int = 20000
    router_page_chars: int = 9000
    max_links_for_router: int = 150
    worker_chunk_chars: int = 14000
    chunk_overlap_chars: int = 600
    max_chunks_per_page: int = 5
    critic_batch_rows: int = 120
    new_chat_each_call: bool = True
    model_setup_every_s: int = 600       # re-check model/mode per tab; 0 = every call, -1 = never
    tab_cooldown_s: int = 600
    blocked_policy: Literal["skip", "wait"] = "skip"   # captcha/login in a tab: skip it (if another tab can
    blocked_recheck_s: int = 30                        # take the call) and retry it after N s; or wait for user
    history_dir: str = ""                              # "" -> %LOCALAPPDATA%/BlinkParse/history
    history_keep: int = 200
    max_jobs_kept: int = 20

    def role_providers(self, role: Role) -> list[str]:
        raw = getattr(self, f"{role}_providers")
        out: list[str] = []
        for p in raw.split(","):
            p = p.strip().lower()
            if p and p not in out:
                out.append(p)
        return out

    @property
    def presets_path(self) -> Path:
        p = Path(self.presets_file)
        return p if p.is_absolute() else ROOT / p

    @property
    def providers_path(self) -> Path:
        p = Path(self.chat_providers_file)
        return p if p.is_absolute() else ROOT / p


# ------------------------------------------------------------------ chat_providers.json
class Timeouts(BaseModel):
    new_chat_ms: int = 15000
    input_ms: int = 10000
    response_start_ms: int = 30000
    response_total_ms: int = 240000
    stable_ms: int = 1500
    block_wait_ms: int = 60000
    poll_ms: int = 250


class Action(BaseModel):
    action: Literal["goto", "click", "press", "wait", "wait_for"]
    url: str | None = None
    selector: str | None = None
    key: str | None = None
    ms: int | None = None
    timeout_ms: int | None = None
    optional: bool = False
    else_goto: str | None = None          # click: if the button is missing / chat not emptied -> goto this url


class SelectorSet(BaseModel):
    selectors: list[str] = []


class InputCfg(SelectorSet):
    attachment_selectors: list[str] = []


class SendCfg(SelectorSet):
    fallback_key: str | None = "Enter"


class ResponseCfg(SelectorSet):
    code_selectors: list[str] = []
    copy_selectors: list[str] = []      # "copy code" buttons inside the answer; text captured without clipboard
    exclude: list[str] = []


class BlockedCfg(BaseModel):
    login: list[str] = []
    captcha: list[str] = []
    url_contains: list[str] = []


class AccountCfg(BaseModel):
    """Account panel (docs §5 "Аккаунты"): how to tell a guest page from a signed-in one and how to sign out."""
    guest: list[str] = []               # visible -> chat works, but nobody is signed in ("Войти" button)
    guest_text: str | None = None       # regex on visible button / link text, for buttons without a stable CSS
    login_url: str | None = None        # page opened by "Войти" (default: start_url)
    domains: list[str] = []             # cookie / storage domains cleared on sign-out (default: hosts)
    note: str | None = None             # shown next to "Выйти" (e.g. "выйдет из всех сервисов Google")


class SetupStep(BaseModel):
    """Model / mode selection applied after opening a new chat (see docs §4).

    select: click `open` selectors in order (menus), among visible `items` take the first `prefer` regex that
            matches anything; with pick="newest" choose the highest version number among the matches.
            Already selected (`selected` CSS) -> nothing clicked. Menus are closed with Escape.
    toggle: element in `items` whose text matches `text`; click it if its state (`on_when` CSS) != `on`.
    """
    kind: Literal["select", "toggle"]
    label: str = ""
    open: list[str] = []
    items: str
    prefer: list[str] = []
    pick: Literal["first", "newest"] = "newest"
    selected: str | None = None
    text: str | None = None
    on: bool = False
    on_when: str | None = None
    wait_ms: int = 500
    timeout_ms: int = 6000              # how long to wait for the opener / items to render


class ProviderConfig(BaseModel):
    id: str
    title: str
    hosts: list[str]
    start_url: str | None = None          # opened by `python -m app.ai_browser`
    new_chat: list[Action] = []
    setup: list[SetupStep] = []           # pick the newest fast model, switch off slow modes
    input: InputCfg
    send: SendCfg = SendCfg()
    stop_generating: SelectorSet = SelectorSet()
    last_response: ResponseCfg
    blocked: BlockedCfg = BlockedCfg()
    account: AccountCfg = AccountCfg()
    error_texts: list[str] = []
    input_methods: list[Literal["fill", "insert_text", "paste"]] = ["fill", "insert_text", "paste"]
    timeouts: Timeouts = Field(default_factory=Timeouts)

    def matches_host(self, host: str | None) -> bool:
        if not host:
            return False
        host = host.lower()
        return any(host == h or host.endswith("." + h) for h in self.hosts)


def parse_providers(raw: dict) -> dict[str, ProviderConfig]:
    """Merge `defaults` into each provider and validate."""
    defaults = raw.get("defaults", {})
    d_timeouts = defaults.get("timeouts", {})
    d_blocked = defaults.get("blocked", {})
    d_methods = defaults.get("input_methods")
    out: dict[str, ProviderConfig] = {}
    for pid, spec in raw.get("providers", {}).items():
        spec = dict(spec)
        spec["id"] = pid
        spec["timeouts"] = {**d_timeouts, **spec.get("timeouts", {})}
        blocked = dict(spec.get("blocked", {}))
        for k in ("login", "captcha", "url_contains"):
            blocked[k] = list(dict.fromkeys(list(blocked.get(k, [])) + list(d_blocked.get(k, []))))
        spec["blocked"] = blocked
        if "input_methods" not in spec and d_methods:
            spec["input_methods"] = d_methods
        out[pid] = ProviderConfig.model_validate(spec)
    return out


def load_providers(path: Path) -> dict[str, ProviderConfig]:
    return parse_providers(json.loads(path.read_text(encoding="utf-8")))


@lru_cache
def get_settings() -> Settings:
    return Settings()
