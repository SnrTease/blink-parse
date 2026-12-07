"""Scraper browser (B): one headless Chromium, one context per job, one page per URL."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

from playwright.async_api import Browser, BrowserContext, Playwright, Route

from .markdown import html_to_markdown

SKIP_EXT = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif",
    ".zip", ".rar", ".7z", ".gz", ".tar", ".exe", ".msi", ".dmg", ".apk",
    ".mp3", ".mp4", ".avi", ".mov", ".webm", ".wav", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".csv", ".xml", ".rss", ".css", ".js", ".json",
}
BLOCKED_RESOURCES = {"image", "media", "font"}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Runs inside the page: collects links BEFORE cleanup, returns cleaned HTML of the main content.
EXTRACT_JS = r"""
() => {
  const abs = (h) => { try { return new URL(h, document.baseURI).href } catch (e) { return null } };
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const txt = (el) => clean(el.textContent);
  // Values that live only in markup (CSS classes, aria-label/title, data-*, style width, alt) are lost by the
  // HTML->Markdown step. Turn them into short bracketed text: "[rating: 3]", "[В корзину]", "[img: Sharp Objects]".
  const annotateHints = (root) => {
    const WORDS = {zero: 0, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, nine: 9, ten: 10};
    const RATE = /(^|[-_\s])(stars?|rating|rated|rate|score)(?=[-_\s]|$)/i;
    const num = (v) => { v = clean(v); return /^\d{1,3}([.,]\d+)?$/.test(v) ? v.replace(',', '.') : null; };
    const ratingOf = (el) => {
      for (const a of ['data-rating', 'data-score', 'data-value', 'data-stars', 'aria-valuenow']) {
        const v = num(el.getAttribute(a)); if (v) return v;
      }
      const lbl = clean(el.getAttribute('aria-label') || el.getAttribute('title'));
      if (lbl && /\d/.test(lbl) && lbl.length <= 60) return lbl;
      for (const t of el.classList) {
        const w = WORDS[t.toLowerCase()]; if (w !== undefined) return String(w);
        const m = t.match(/(?:^|[-_])(\d{1,2})(?:[-_](\d))?$/);
        if (m && RATE.test(t)) return m[2] !== undefined ? `${m[1]}.${m[2]}` : (+m[1] > 10 && m[1].length === 2 ? `${m[1][0]}.${m[1][1]}` : m[1]);
      }
      const styled = [el, ...el.querySelectorAll('[style*="width"]')].find(e => /width:\s*[\d.]+%/.test(e.getAttribute('style') || ''));
      if (styled) return (styled.getAttribute('style').match(/width:\s*([\d.]+)%/) || [])[1] + '%';
      return null;
    };
    for (const el of root.querySelectorAll('[class],[id],[data-rating],[data-score],[data-stars]')) {
      const name = (el.getAttribute('class') || '') + ' ' + (el.getAttribute('id') || '');
      if (!RATE.test(name) && !el.matches('[data-rating],[data-score],[data-stars]')) continue;
      if (el.closest('[data-bp-hint]') || /\d/.test(txt(el))) continue;   // already readable / annotated
      const v = ratingOf(el);
      if (v) { el.setAttribute('data-bp-hint', '1'); el.prepend(document.createTextNode(` [rating: ${v}] `)); }
    }
    for (const el of root.querySelectorAll('[aria-label],[title]')) {
      if (el.matches('button,input,select,textarea,option,[role=button],[data-bp-hint]') || el.closest('[data-bp-hint]')) continue;
      if (txt(el) || el.querySelector('img[alt]:not([alt=""])')) continue;
      const lbl = clean(el.getAttribute('aria-label') || el.getAttribute('title'));
      if (lbl && lbl.length <= 80) { el.setAttribute('data-bp-hint', '1'); el.append(document.createTextNode(` [${lbl}] `)); }
    }
    for (const img of root.querySelectorAll('img[alt]')) {     // image-only links: alt is the only label
      const alt = clean(img.getAttribute('alt')); const a = img.closest('a');
      if (alt && alt.length <= 100 && a && !txt(a)) img.after(document.createTextNode(` [img: ${alt}] `));
    }
  };
  const links = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const u = abs(a.getAttribute('href'));
    if (!u) continue;
    links.push({url: u, text: clean(a.innerText || a.getAttribute('title') || a.getAttribute('aria-label')).slice(0, 120)});
  }
  const all = document.body ? document.body.querySelectorAll('*') : [];
  if (all.length < 25000) {
    for (const el of all) {
      const cs = getComputedStyle(el);
      if (el.tagName === 'META') continue;            // display:none by nature; microdata handled below
      if (cs.display === 'none' || cs.visibility === 'hidden') el.setAttribute('data-bp-hidden', '1');
    }
  }
  const root = document.body ? document.body.cloneNode(true) : document.createElement('div');
  for (const el of document.querySelectorAll('[data-bp-hidden]')) el.removeAttribute('data-bp-hidden');
  root.querySelectorAll('[data-bp-hidden]').forEach(e => e.remove());
  // schema.org microdata kept in <meta itemprop content> (price, ratingValue, availability...) -> visible text
  root.querySelectorAll('meta[itemprop][content]').forEach(m => {
    let v = clean(m.getAttribute('content'));
    if (/^https?:\/\/schema\.org\//i.test(v)) v = v.replace(/^.*\//, '');
    if (v && v.length <= 120) m.replaceWith(document.createTextNode(` [${m.getAttribute('itemprop')}: ${v}] `));
  });
  annotateHints(root);
  root.querySelectorAll('script,style,noscript,svg,canvas,iframe,template,link,meta,object,embed,[aria-hidden="true"],[hidden],dialog')
      .forEach(e => e.remove());
  root.querySelectorAll('[id*="cookie" i],[class*="cookie" i],[id*="consent" i],[class*="consent" i],[class*="gdpr" i]')
      .forEach(e => { if ((e.textContent || '').length < 2000) e.remove(); });
  root.querySelectorAll('a[href]').forEach(a => { const u = abs(a.getAttribute('href')); if (u) a.setAttribute('href', u); });
  root.querySelectorAll('img').forEach(i => {
    const s = i.getAttribute('src') || i.getAttribute('data-src') || i.getAttribute('data-lazy-src');
    const u = s && !s.startsWith('data:') ? abs(s) : null;
    if (u) i.setAttribute('src', u); else i.removeAttribute('src');
  });
  const total = (root.textContent || '').length;
  const main = root.querySelector('main, [role="main"], article');
  let html;
  if (main && (main.textContent || '').length >= 500 && (main.textContent || '').length >= 0.4 * total) {
    html = main.outerHTML;
  } else {
    html = root.innerHTML;
  }
  return {title: document.title || '', html, links};
}
"""


@dataclass
class Link:
    url: str
    text: str = ""


@dataclass
class PageData:
    url: str
    final_url: str
    title: str
    http_status: int | None
    html: str
    links: list[Link] = field(default_factory=list)
    ms: int = 0
    _md: dict[bool, str] = field(default_factory=dict, repr=False)

    def markdown(self, keep_images: bool = False) -> str:
        if keep_images not in self._md:
            self._md[keep_images] = html_to_markdown(self.html, keep_images=keep_images)
        return self._md[keep_images]


def _strip_www(host: str) -> str:
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def normalize_url(url: str) -> str:
    p = urlparse(url)
    path = p.path or "/"
    return p._replace(fragment="", path=path).geturl()


def filter_links(start_url: str, links: list[Link], limit: int | None = None) -> list[Link]:
    """Internal http(s) links only: same host (± www) or subdomain, no files, deduped, no start page."""
    base_host = _strip_www(urlparse(start_url).hostname or "")
    seen: dict[str, Link] = {}
    start_norm = normalize_url(start_url).rstrip("/")
    for link in links:
        p = urlparse(link.url)
        if p.scheme not in ("http", "https") or not p.hostname:
            continue
        host = _strip_www(p.hostname)
        if not (host == base_host or host.endswith("." + base_host)):
            continue
        path = p.path.lower()
        dot = path.rfind(".")
        if dot != -1 and "/" not in path[dot:] and path[dot:] in SKIP_EXT:
            continue
        norm = normalize_url(link.url)
        if norm.rstrip("/") == start_norm:
            continue
        if norm in seen:
            if not seen[norm].text and link.text:
                seen[norm].text = link.text
            continue
        seen[norm] = Link(norm, link.text)
    out = list(seen.values())
    return out[:limit] if limit else out


class FetchError(Exception):
    pass


class Scraper:
    def __init__(self, playwright: Playwright, timeout_ms: int = 30000):
        self._pw = playwright
        self.timeout_ms = timeout_ms
        self.browser: Browser | None = None

    @property
    def ready(self) -> bool:
        return self.browser is not None and self.browser.is_connected()

    async def start(self) -> None:
        self.browser = await self._pw.chromium.launch(headless=True)

    async def close(self) -> None:
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
            self.browser = None

    async def new_context(self) -> BrowserContext:
        if not self.ready:
            await self.start()
        assert self.browser
        ctx = await self.browser.new_context(
            user_agent=USER_AGENT, locale="ru-RU", viewport={"width": 1366, "height": 900},
            ignore_https_errors=True,
        )

        async def _route(route: Route) -> None:
            if route.request.resource_type in BLOCKED_RESOURCES:
                await route.abort()
            else:
                await route.continue_()

        await ctx.route("**/*", _route)
        return ctx

    async def fetch(self, ctx: BrowserContext, url: str) -> PageData:
        t0 = time.monotonic()
        page = await ctx.new_page()
        try:
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception as e:  # noqa: BLE001
                raise FetchError(_short(e)) from e
            try:
                await page.wait_for_load_state("networkidle", timeout=3000)
            except Exception:
                pass
            for _ in range(3):
                try:
                    await page.evaluate("window.scrollBy(0, Math.max(window.innerHeight, 900))")
                    await page.wait_for_timeout(250)
                except Exception:
                    break
            try:
                await page.wait_for_load_state("networkidle", timeout=1500)
            except Exception:
                pass
            data = await page.evaluate(EXTRACT_JS)
            return PageData(
                url=url,
                final_url=page.url,
                title=data.get("title", ""),
                http_status=resp.status if resp else None,
                html=data.get("html", ""),
                links=[Link(l["url"], l.get("text", "")) for l in data.get("links", [])],
                ms=int((time.monotonic() - t0) * 1000),
            )
        finally:
            try:
                await page.close()
            except Exception:
                pass


def _short(e: BaseException) -> str:
    return str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__
