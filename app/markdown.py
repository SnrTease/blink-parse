"""Cleaned HTML -> compact Markdown, plus chunking for LLM prompts."""
from __future__ import annotations

import re

from markdownify import MarkdownConverter

_BLANKS = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")
_TRAILING_WS = re.compile(r"[ \t]+\n")
_EMPTY_LINK = re.compile(r"\[\s*\]\((?:[^)]*)\)")
_DATA_IMG = re.compile(r"!\[[^\]]*\]\(data:[^)]*\)")
_IMG = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")


class _Converter(MarkdownConverter):
    def __init__(self, keep_images: bool, **kw):
        super().__init__(**kw)
        self._keep_images = keep_images

    def convert_img(self, el, text, *args, **kwargs):  # signature differs between versions
        if not self._keep_images:
            alt = (el.get("alt") or "").strip()
            return alt and f" {alt} "
        return super().convert_img(el, text, *args, **kwargs)


def html_to_markdown(html: str, keep_images: bool = False) -> str:
    md = _Converter(
        keep_images=keep_images,
        heading_style="ATX",
        bullets="-",
        strip=["button", "input", "select", "option", "label"],
    ).convert(html)
    return normalize_markdown(md, keep_images)


def normalize_markdown(md: str, keep_images: bool = False) -> str:
    md = md.replace("\r\n", "\n").replace("\xa0", " ")
    md = _DATA_IMG.sub("", md)
    if not keep_images:
        md = _IMG.sub(lambda m: m.group(1), md)
    md = _EMPTY_LINK.sub("", md)
    md = _TRAILING_WS.sub("\n", md)
    md = re.sub(r"[ \t]{2,}", " ", md)
    md = _BLANKS.sub("\n\n", md)
    return md.strip()


def chunk_text(text: str, size: int, overlap: int, max_chunks: int) -> list[str]:
    """Split on paragraph boundaries where possible; chunks overlap by `overlap` chars."""
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text) and len(chunks) < max_chunks:
        end = min(start + size, len(text))
        if end < len(text):
            cut = text.rfind("\n\n", start + size // 2, end)
            if cut == -1:
                cut = text.rfind("\n", start + size // 2, end)
            if cut != -1:
                end = cut
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [c for c in chunks if c]
