"""Output presets (docs §4 "presets.json"): a table, or a text written from the table by the Writer role.

Built-in presets live in presets.json (repo). Everything the user changes lives outside the repo, in
presets.user.json next to the history, so updates never overwrite it:
    {"prompts": {"telegram": "<edited prompt of a built-in preset>"},
     "presets": [{"id": "u-reviews", "title": "Отзывы", "output": "text", ...}]}     # the user's own categories
"""
from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from pathlib import Path

from .schemas import Preset, PresetCreate, PresetUpdate

USER_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BlinkParse" / "presets.user.json"
MAX_CUSTOM = 50

_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                      "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


class PresetError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def slugify(title: str) -> str:
    s = "".join(_TRANSLIT.get(ch, ch) for ch in title.lower())
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:30]
    return s or "preset"


class PresetStore:
    def __init__(self, builtin: Path, user_file: Path | None = None):
        self.builtin = builtin
        self.user_file = user_file or USER_FILE
        self._lock = threading.Lock()

    # ---------------------------------------------------------- storage
    def _defaults(self) -> list[Preset]:
        raw = json.loads(self.builtin.read_text(encoding="utf-8"))
        return [Preset.model_validate(p) for p in raw.get("presets", [])]

    def _user(self) -> dict:
        try:
            data = json.loads(self.user_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if "prompts" not in data and "presets" not in data:      # early format: {"telegram": {"prompt": "…"}}
            data = {"prompts": {k: v.get("prompt") for k, v in data.items()
                                if isinstance(v, dict) and isinstance(v.get("prompt"), str)}}
        prompts = data.get("prompts") if isinstance(data.get("prompts"), dict) else {}
        presets = data.get("presets") if isinstance(data.get("presets"), list) else []
        return {"prompts": prompts, "presets": presets}

    def _write(self, data: dict) -> None:
        self.user_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.user_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.user_file)

    # ---------------------------------------------------------- read
    def list(self) -> list[Preset]:
        user = self._user()
        out: list[Preset] = []
        for p in self._defaults():
            p.builtin = True
            p.default_prompt = p.prompt
            custom = user["prompts"].get(p.id)
            if p.output == "text" and isinstance(custom, str) and custom.strip():
                p.prompt, p.customized = custom, True
            out.append(p)
        ids = {p.id for p in out}
        for raw in user["presets"]:
            try:
                p = Preset.model_validate({**raw, "builtin": False, "customized": False})
            except Exception:  # noqa: BLE001 - a hand-broken entry must not break the list
                continue
            if p.id in ids:
                continue
            p.default_prompt = p.prompt
            ids.add(p.id)
            out.append(p)
        return out

    def get(self, preset_id: str) -> Preset | None:
        return next((p for p in self.list() if p.id == preset_id), None)

    # ---------------------------------------------------------- the user's own categories
    def create(self, req: PresetCreate) -> Preset:
        with self._lock:
            user = self._user()
            if len(user["presets"]) >= MAX_CUSTOM:
                raise PresetError(400, f"не больше {MAX_CUSTOM} своих категорий")
            taken = {p.id for p in self.list()}
            base = "u-" + slugify(req.title)
            pid, n = base, 2
            while pid in taken:
                pid, n = f"{base}-{n}", n + 1
            entry = {"id": pid, **req.model_dump()}
            if entry["output"] == "text" and not entry["prompt"].strip():
                raise PresetError(422, "для текстовой категории нужен промпт")
            user["presets"].append(entry)
            self._write(user)
        return self.get(pid)  # type: ignore[return-value]

    def update(self, preset_id: str, req: PresetUpdate) -> Preset:
        """Own category: any field. Built-in: only the prompt (saved as the user's version)."""
        with self._lock:
            user = self._user()
            p = self.get(preset_id)
            if p is None:
                raise PresetError(404, "нет такой категории")
            changes = req.model_dump(exclude_unset=True, exclude_none=True)
            if p.builtin:
                if set(changes) - {"prompt"}:
                    raise PresetError(400, "у встроенной категории можно менять только промпт")
                if p.output != "text":
                    raise PresetError(400, "у категории «Таблица» нет промпта")
                if "prompt" in changes:
                    user["prompts"][preset_id] = changes["prompt"]
            else:
                for entry in user["presets"]:
                    if entry.get("id") == preset_id:
                        entry.update(changes)
                        if entry.get("output") == "text" and not str(entry.get("prompt", "")).strip():
                            raise PresetError(422, "для текстовой категории нужен промпт")
                        Preset.model_validate(entry)
                        break
            self._write(user)
        return self.get(preset_id)  # type: ignore[return-value]

    def delete(self, preset_id: str) -> None:
        with self._lock:
            user = self._user()
            p = self.get(preset_id)
            if p is None:
                raise PresetError(404, "нет такой категории")
            if p.builtin:
                raise PresetError(400, "встроенную категорию удалить нельзя")
            user["presets"] = [e for e in user["presets"] if e.get("id") != preset_id]
            self._write(user)

    # ---------------------------------------------------------- built-in prompts
    def save_prompt(self, preset_id: str, prompt: str) -> Preset:
        return self.update(preset_id, PresetUpdate(prompt=prompt))

    def reset_prompt(self, preset_id: str) -> Preset:
        with self._lock:
            p = self.get(preset_id)
            if p is None:
                raise PresetError(404, "нет такой категории")
            if not p.builtin:
                raise PresetError(400, "у своей категории нет встроенного промпта — измените её")
            user = self._user()
            user["prompts"].pop(preset_id, None)
            self._write(user)
        return self.get(preset_id)  # type: ignore[return-value]
