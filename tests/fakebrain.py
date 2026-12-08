"""Deterministic stand-in for the LLMs behind FakeWebChat. Recognises the role from the prompt."""
from __future__ import annotations

import json
import re
import threading

ITEMS = {
    # n: (name, price text, in stock)
    1: ("Товар 1", "1 299", True),
    2: ("Товар 2", "2 500", True),
    3: ("Товар 3", "3 100", False),
    4: ("Товар 4", "4 400", True),   # worker "hallucinates" its price -> grounding flag -> critic removes
    5: ("Товар 5", "499", True),
    6: ("Товар 1", "1 299", True),   # same product under another URL -> critic removes as duplicate
}


def item_page(n: int) -> str:
    name, price, stock = ITEMS[n]
    filler = ("Отличный товар для дома и офиса. Произведён из качественных материалов, прошёл контроль "
              "качества. Подходит для ежедневного использования, легко чистится и долго служит. ") * 3
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>{name} — магазин</title></head>
<body><nav><a href="/">Главная</a> <a href="/catalog.html">Каталог</a></nav>
<main><h1>{name}</h1><p class="price">Цена: {price} ₽</p><p>В наличии: {'да' if stock else 'нет'}</p>
<p>{filler}</p></main><footer>© 2026 Тестовый магазин</footer></body></html>"""


def fenced(obj: dict) -> str:
    return "Вот результат:\n```json\n" + json.dumps(obj, ensure_ascii=False, indent=2) + "\n```\nГотово."


class FakeBrain:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[str] = []
        self.fail_once: set[str] = set()     # roles whose next answer is broken JSON (tests repair)
        self._pending: str | None = None

    def reply(self, prompt: str) -> str:
        with self.lock:
            role = self._role(prompt)
            self.calls.append(role)
            if role == "repair":
                return self._pending or fenced({"error": "nothing to repair"})
            good = getattr(self, f"_{role}")(prompt) if role != "unknown" else "Привет! Чем помочь?"
            if role in self.fail_once:
                self.fail_once.discard(role)
                self._pending = good
                return 'Конечно! Вот данные: {"rows": [ {"name": "oops", } '
            return good

    @staticmethod
    def _role(prompt: str) -> str:
        if prompt.startswith("Your previous answer could not be used"):
            return "repair"
        m = re.search(r"BLINKPARSE ROLE: (\w+)", prompt)
        return m.group(1).lower() if m else "unknown"

    # ---------------------------------------------------------------- roles
    def _router(self, prompt: str) -> str:
        links = re.search(r"<links>\n(.*?)\n</links>", prompt, re.S)
        ids = []
        for line in (links.group(1).splitlines() if links else []):
            m = re.match(r"\[(\d+)\] (\S+)", line)
            if m and "/item/" in m.group(2):
                ids.append(int(m.group(1)))
        return fenced({
            "task_summary": "Товары с ценой и наличием",
            "row_entity": "один товар",
            "mode": "follow_links",
            "include_start_page": False,
            "link_ids": ids,
            "keep_images": False,
            "columns": [
                {"key": "name", "title": "Название", "type": "string", "description": "Название товара"},
                {"key": "price", "title": "Цена, ₽", "type": "number", "description": "Цена числом"},
                {"key": "in_stock", "title": "В наличии", "type": "boolean", "description": "Есть ли в наличии"},
                {"key": "url", "title": "Ссылка", "type": "url", "description": "Ссылка на товар"},
            ],
            "reasoning": "Цены и наличие — на страницах товаров.",
        })

    def _worker(self, prompt: str) -> str:
        page = re.search(r'<page url="([^"]+)"[^>]*>\n(.*?)\n</page>', prompt, re.S)
        if not page:
            return fenced({"rows": [], "note": "no page"})
        url, text = page.group(1), page.group(2)
        name = re.search(r"^#\s+(.+)$", text, re.M)
        price = re.search(r"Цена:\s*([\d\s ]+)", text)
        stock = re.search(r"В наличии:\s*(да|нет)", text)
        if not name:
            return fenced({"rows": [], "note": "not a product page"})
        p = int(re.sub(r"\D", "", price.group(1))) if price else None
        if name.group(1).strip() == "Товар 4":
            p = 9999  # hallucination
        return fenced({"rows": [{"name": name.group(1).strip(), "price": p,
                                 "in_stock": (stock.group(1) == "да") if stock else None, "url": url}],
                       "note": None})

    def _writer(self, prompt: str) -> str:
        block = re.search(r'<rows count="\d+">\n(.*?)\n</rows>', prompt, re.S)
        rows = [json.loads(l) for l in block.group(1).splitlines() if l.strip()] if block else []
        names = ", ".join(r.get("name", "?") for r in rows)
        marker = " [маркер]" if "ВСТАВЬ_МАРКЕР" in prompt else ""
        text = f"**Новинки магазина** 🛒\n\n✅ {names}\n🔗 источник{marker}"
        # raw line breaks inside the JSON string (models do that): the parser must cope
        return '```json\n{"text": "' + text + '"}\n```'

    def _critic(self, prompt: str) -> str:
        block = re.search(r"<rows count=\"\d+\">\n(.*?)\n</rows>", prompt, re.S)
        rows = [json.loads(l) for l in block.group(1).splitlines() if l.strip()] if block else []
        removed, seen = [], {}
        for r in rows:
            if any(f.startswith("unverified:") for f in r.get("_flags", [])):
                removed.append({"id": r["_id"], "reason": "hallucination", "note": "flagged"})
            elif r.get("name") in seen:
                removed.append({"id": r["_id"], "reason": "duplicate", "note": f"same as {seen[r['name']]}"})
            elif r.get("in_stock") is False:
                removed.append({"id": r["_id"], "reason": "filtered_out", "note": "not in stock"})
            else:
                seen[r.get("name")] = r["_id"]
        return fenced({"removed": removed, "patches": [], "sort": [{"key": "price", "direction": "desc"}],
                       "limit": None, "report": f"Удалено строк: {len(removed)}. Сортировка по цене по убыванию."})
