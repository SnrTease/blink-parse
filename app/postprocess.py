"""Deterministic post-processing: type coercion, exact dedupe, grounding, Critic ops, sorting."""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Iterable
from urllib.parse import urljoin

from .schemas import Column, CriticOutput, Row, SortKey

_WS = re.compile(r"\s+")
_NUM_TOKEN = re.compile(r"[-+−]?\d[\d   '’.,]*")
_NUM_GROUPED = re.compile(r"\d{1,3}(?:[   '’.,]\d{3})+(?:[.,]\d+)?")
_NUM_PLAIN = re.compile(r"\d+(?:[.,]\d+)?")
_GROUND_STRIP = re.compile(r"[\s*_`#>|\\\[\]()]+")
_TRUE = {"true", "yes", "да", "1", "y", "есть", "в наличии", "+"}
_FALSE = {"false", "no", "нет", "0", "n", "отсутствует", "нет в наличии", "-"}
_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d", "%d.%m.%y", "%Y-%m-%dT%H:%M:%S",
                 "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d %B %Y", "%B %d, %Y", "%b %d, %Y")
META_KEYS = ("_id", "_source", "_flags")


# ------------------------------------------------------------------ coercion
def parse_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return None if (isinstance(value, float) and not math.isfinite(value)) else float(value)
    m = _NUM_TOKEN.search(str(value))
    if not m:
        return None
    s = m.group(0).strip().replace("−", "-")
    s = re.sub(r"[   '’]", "", s).rstrip(".,")
    if not s or s in "+-":
        return None
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif has_c:
        parts = s.split(",")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif has_d:
        parts = s.split(".")
        if len(parts) > 2:
            s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def _as_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "; ".join(_as_text(v) for v in value if v not in (None, ""))
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_as_text(v)}" for k, v in value.items())
    return _WS.sub(" ", str(value)).strip()


def coerce_value(value: Any, ctype: str, source: str | None = None) -> Any:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in ("", "null", "none", "n/a", "—", "-", "нет данных"):
        return None
    if ctype in ("number", "integer"):
        n = parse_number(value if not isinstance(value, (list, tuple)) else (value[0] if value else None))
        if n is None:
            return None
        if ctype == "integer" or n.is_integer():
            return int(round(n))
        return n
    if ctype == "boolean":
        if isinstance(value, bool):
            return value
        t = _as_text(value).lower()
        if t in _TRUE:
            return True
        if t in _FALSE:
            return False
        return None
    text = _as_text(value)
    if not text:
        return None
    if ctype == "url":
        if source and not re.match(r"^[a-z][a-z0-9+.-]*:", text, re.I):
            text = urljoin(source, text)
        return text if text.startswith(("http://", "https://")) else None
    if ctype == "date":
        for fmt in _DATE_FORMATS:
            try:
                dt = datetime.strptime(text, fmt)
                return dt.date().isoformat() if fmt.count("%H") == 0 else dt.isoformat()
            except ValueError:
                continue
        return text
    return text


def normalize_rows(raw_rows: Iterable[dict], columns: list[Column], source: str) -> list[Row]:
    """Keep only schema keys, coerce types, drop all-empty rows. Ids are assigned later."""
    out: list[Row] = []
    lower_map = {c.key.lower(): c for c in columns}
    for raw in raw_rows:
        if not isinstance(raw, dict):
            continue
        fixed = {str(k).strip().lower(): v for k, v in raw.items()}
        row: Row = {"_source": source, "_flags": []}
        empty = True
        for key, col in lower_map.items():
            v = coerce_value(fixed.get(key), col.type, source)
            row[col.key] = v
            if v is not None:
                empty = False
        if not empty:
            out.append(row)
    return out


def assign_ids(rows: list[Row], start: int = 1) -> int:
    n = start
    for r in rows:
        r["_id"] = f"r{n}"
        n += 1
    return n


# ------------------------------------------------------------------ dedupe
def _norm_key(v: Any) -> Any:
    if isinstance(v, str):
        return _WS.sub(" ", v).strip().casefold()
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def dedupe_exact(rows: list[Row], columns: list[Column]) -> tuple[list[Row], int]:
    """Rows equal on every column (ignoring case/whitespace) collapse to the first one.
    Near-duplicates (differing nulls, wording) are left for the Critic."""
    keys = [c.key for c in columns]
    seen: set[tuple] = set()
    out: list[Row] = []
    removed = 0
    for r in rows:
        sig = tuple(_norm_key(r.get(k)) for k in keys)
        if sig in seen:
            removed += 1
            continue
        seen.add(sig)
        out.append(r)
    return out, removed


# ------------------------------------------------------------------ grounding
class PageIndex:
    """Normalized view of a source page for cheap 'does this value appear here' checks."""

    def __init__(self, markdown: str, links: Iterable[str] = ()):
        low = markdown.casefold().replace(" ", " ").replace(" ", " ")
        self.text = _GROUND_STRIP.sub(" ", low)
        self.words = set(re.findall(r"\w{3,}", self.text))
        self.raw = low
        self.links = {l.rstrip("/").casefold() for l in links}
        nums: set[float] = set()
        for rx in (_NUM_GROUPED, _NUM_PLAIN):
            for m in rx.finditer(low):
                n = parse_number(m.group(0))
                if n is not None:
                    nums.add(round(n, 4))
        self.numbers = nums

    def has_text(self, value: str) -> bool:
        v = _GROUND_STRIP.sub(" ", value.casefold()).strip()
        if len(v) < 3 or v in self.text:
            return True
        words = re.findall(r"\w{3,}", v)
        if not words:
            return True
        hit = sum(1 for w in words if w in self.words)
        return hit / len(words) >= 0.8

    def has_number(self, value: float) -> bool:
        if round(value, 4) in self.numbers:
            return True
        return any(abs(n - value) < 1e-6 for n in self.numbers)

    def has_url(self, url: str) -> bool:
        u = url.rstrip("/").casefold()
        return u in self.links or u in self.raw or url.split("?")[0].rstrip("/").casefold() in self.raw


def ground_rows(rows: list[Row], columns: list[Column], pages: dict[str, PageIndex]) -> int:
    """Flag values not found in their source page as 'unverified:<key>'. Returns number of flags."""
    flagged = 0
    for r in rows:
        page = pages.get(r.get("_source", ""))
        if page is None:
            continue
        flags: list[str] = r.setdefault("_flags", [])
        for c in columns:
            v = r.get(c.key)
            if v is None or isinstance(v, bool) or c.derived:
                continue                    # derived = written by the extractor, not copied from the page
            ok = True
            if c.type in ("number", "integer") and isinstance(v, (int, float)):
                ok = page.has_number(float(v))
            elif c.type == "url":
                src = str(r.get("_source", "")).rstrip("/").casefold()
                ok = str(v).rstrip("/").casefold() == src or page.has_url(str(v))
            elif c.type == "date":
                years = re.findall(r"\d{4}", str(v))
                ok = not years or any(y in page.raw for y in years)
            else:
                ok = page.has_text(str(v))
            if not ok:
                tag = f"unverified:{c.key}"
                if tag not in flags:
                    flags.append(tag)
                    flagged += 1
    return flagged


# ------------------------------------------------------------------ critic + sorting
def apply_critic(rows: list[Row], ops: CriticOutput, columns: list[Column]) -> tuple[list[Row], dict[str, int]]:
    by_id = {r["_id"]: r for r in rows}
    col_types = {c.key: c.type for c in columns}
    derived = {c.key for c in columns if c.derived}
    removed_ids = {op.id for op in ops.removed if op.id in by_id}
    applied = 0
    for p in ops.patches:
        r = by_id.get(p.id)
        if r is None or p.key not in col_types or p.id in removed_ids:
            continue
        if p.value is None and p.key in derived and r.get(p.key) is not None:
            continue                        # a written summary is never "not found on the page"
        r[p.key] = coerce_value(p.value, col_types[p.key], r.get("_source"))
        flags = r.get("_flags", [])
        tag = f"unverified:{p.key}"
        if tag in flags:
            flags.remove(tag)
        applied += 1
    kept = [r for r in rows if r["_id"] not in removed_ids]
    dupes = sum(1 for op in ops.removed if op.id in removed_ids and op.reason == "duplicate")
    return kept, {"removed": len(removed_ids), "patched": applied, "duplicates": dupes}


def sort_rows(rows: list[Row], sort: list[SortKey], columns: list[Column]) -> list[Row]:
    col_types = {c.key: c.type for c in columns}
    out = list(rows)
    for sk in reversed([s for s in sort if s.key in col_types]):
        ctype = col_types[sk.key]

        def keyf(r: Row, _k=sk.key, _t=ctype):
            v = r.get(_k)
            if v is None:
                return (1, 0)
            if _t in ("number", "integer"):
                n = v if isinstance(v, (int, float)) and not isinstance(v, bool) else parse_number(v)
                return (1, 0) if n is None else (0, n)
            if isinstance(v, bool):
                return (0, int(v))
            return (0, str(v).casefold())

        present = [r for r in out if keyf(r)[0] == 0]
        missing = [r for r in out if keyf(r)[0] == 1]
        present.sort(key=lambda r: keyf(r)[1], reverse=sk.direction == "desc")
        out = present + missing
    return out


def public_row(r: Row, columns: list[Column]) -> Row:
    """Row as it goes into JobResult: meta fields first, then columns in schema order."""
    out: Row = {"_id": r.get("_id"), "_source": r.get("_source"), "_flags": list(r.get("_flags", []))}
    for c in columns:
        out[c.key] = r.get(c.key)
    return out
