"""Read web pages with a real (headless) browser through Playwright, for sites that need JavaScript.

Safety:
  * every read uses a brand-new temporary browser context: no profile, no cookies, no logged-in accounts
  * read only: no downloads, no form filling, no clicking
  * any request the page makes to this computer / the local network is aborted (unless allowed in settings)
  * pages that block automated visitors (captcha, "verify you are human", login walls) are reported as
    unreadable instead of being worked around
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import tempfiles

log = logging.getLogger(__name__)

HostCheck = Callable[[str], Awaitable[bool]]   # url -> allowed?

SKIP_RESOURCES = {"image", "media", "font"}     # not needed for reading text; faster and lighter

# phrases that mean "this is a bot check / block page, not the content"
BLOCK_PATTERNS = [
    r"captcha", r"are you a (ro)?bot", r"verify (that )?you are (a )?human", r"confirm (that )?you are (a )?human",
    r"unusual traffic", r"automated quer(y|ies)", r"just a moment\.\.\.", r"checking your browser",
    r"enable javascript and cookies", r"access denied", r"attention required", r"request blocked",
    r"please complete the security check", r"人機驗證", r"驗證您是真人", r"確認您是人類", r"異常流量", r"存取被拒",
]
_BLOCK_RE = re.compile("|".join(BLOCK_PATTERNS), re.I)


class PageBlocked(Exception):
    """The site refused automated reading (bot check, captcha, login wall)."""


def looks_blocked(status: int | None, title: str, text: str) -> str:
    """Return a reason when the page is a block / challenge page, else ""."""
    head = f"{title}\n{text[:3000]}"
    if _BLOCK_RE.search(head) and len(text) < 6000:
        return "網站擋下了自動讀取（要求人機驗證）"
    if status in (401, 403, 429) and len(text) < 3000:
        return f"網站拒絕讀取（HTTP {status}）"
    return ""


class BrowserReader:
    def __init__(self, channel: str = "chrome", wait_ms: int = 1500, max_pages: int = 2):
        self.channel = channel
        self.wait_ms = wait_ms
        self._pw = None
        self._browser = None
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(max_pages)

    async def _ensure(self):
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright
            if self._pw is None:
                with tempfiles.as_temp_dir():   # its browser profiles are cleared with our own temporary files
                    self._pw = await async_playwright().start()
            kwargs = {"headless": True}
            if self.channel and self.channel != "chromium":
                kwargs["channel"] = self.channel   # use the installed Chrome / Edge, no download needed
            self._browser = await self._pw.chromium.launch(**kwargs)
            log.info("已啟動無頭瀏覽器（%s %s）", self.channel, self._browser.version)
            return self._browser

    async def close(self) -> None:
        async with self._lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:  # noqa: BLE001
                    pass
                self._browser = None
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._pw = None

    async def _load(self, url: str, host_allowed: HostCheck, timeout_s: float) -> dict:
        """Open `url` in a fresh, empty context and collect what we need from it."""
        browser = await self._ensure()
        async with self._slots:
            ctx = await browser.new_context(locale="zh-TW", accept_downloads=False, service_workers="block",
                                            viewport={"width": 1280, "height": 1600})

            async def guard(route):
                req = route.request
                scheme = urlparse(req.url).scheme
                if scheme in ("data", "blob"):
                    return await route.continue_()
                if scheme not in ("http", "https") or req.resource_type in SKIP_RESOURCES:
                    return await route.abort()
                if not await host_allowed(req.url):
                    log.warning("已阻擋網頁對本機 / 內網的請求：%s", req.url)
                    return await route.abort("blockedbyclient")
                return await route.continue_()

            await ctx.route("**/*", guard)
            try:
                page = await ctx.new_page()
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
                try:   # give client-side rendering a moment, but don't wait forever on chatty pages
                    await page.wait_for_load_state("networkidle", timeout=self.wait_ms + 1500)
                except Exception:  # noqa: BLE001
                    await page.wait_for_timeout(self.wait_ms)
                return {
                    "status": resp.status if resp else None,
                    "title": await page.title(),
                    "inner": await page.evaluate("document.body ? document.body.innerText : ''") or "",
                    "html": await page.content(),
                    "url": page.url,
                }
            finally:
                await ctx.close()

    async def read(self, url: str, host_allowed: HostCheck, timeout_s: float) -> dict:
        got = await self._load(url, host_allowed, timeout_s)
        text = await asyncio.to_thread(_main_text, got["html"]) or got["inner"]
        # check both: block notices often sit in <noscript>, which innerText leaves out
        reason = (looks_blocked(got["status"], got["title"], got["inner"])
                  or looks_blocked(got["status"], got["title"], text))
        if reason:
            raise PageBlocked(reason)
        return {"url": got["url"], "title": got["title"], "text": text, "status": got["status"]}


def _main_text(html: str) -> str:
    try:
        import trafilatura
        return trafilatura.extract(html, include_comments=False, include_tables=True, favor_recall=True) or ""
    except Exception:  # noqa: BLE001
        return ""
