"""Pull a JSON object out of free-form chat output."""
from __future__ import annotations

import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.S)


class JsonExtractError(ValueError):
    pass


def _balanced_objects(text: str) -> list[str]:
    """All top-level {...} spans, respecting strings and escapes."""
    out: list[str] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = depth > 0
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                out.append(text[start:i + 1])
                start = -1
    return out


def _loads_lenient(s: str) -> Any:
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(s, strict=False)        # raw line breaks inside strings (long texts from the Writer)
    except json.JSONDecodeError:
        pass
    fixed = s.replace("“", '"').replace("”", '"').replace(" ", " ")
    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)  # trailing commas
    return json.loads(fixed, strict=False)


def candidates(text: str) -> list[str]:
    seen: list[str] = []
    for block in _FENCE.findall(text):
        for obj in _balanced_objects(block) or [block.strip()]:
            if obj not in seen:
                seen.append(obj)
    for obj in _balanced_objects(text):
        if obj not in seen:
            seen.append(obj)
    # biggest first among non-fenced: an answer usually is the largest object
    return seen


def extract_model(text: str, model: type[T]) -> T:
    """Return the first candidate object that parses AND validates; raise with the most useful error."""
    errors: list[str] = []
    cands = candidates(text)
    if not cands:
        raise JsonExtractError("no JSON object found in the answer")
    for cand in sorted(cands, key=len, reverse=True):
        try:
            data = _loads_lenient(cand)
        except json.JSONDecodeError as e:
            errors.append(f"invalid JSON: {e.msg} at line {e.lineno} col {e.colno}")
            continue
        if not isinstance(data, dict):
            errors.append("top-level value must be a JSON object")
            continue
        try:
            return model.model_validate(data)
        except ValidationError as e:
            errors.append(_short_validation(e))
    raise JsonExtractError(errors[0] if errors else "no valid JSON object")


def _short_validation(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:6]:
        loc = ".".join(str(x) for x in err["loc"])
        parts.append(f"{loc}: {err['msg']}")
    return "schema mismatch — " + "; ".join(parts)
