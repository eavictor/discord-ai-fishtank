"""Web access for the characters: search, read pages, and read links pasted in chat.

The model uses these through function calling (see llm.py); nothing here needs a browser.
Pages on this computer / the local network are refused unless `allow_private_hosts` is on, so people
on Discord cannot make the bot read local services (e.g. the LLM server, a router admin page).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import unicodedata
from urllib.parse import urljoin, urlparse

import aiohttp

from browser import BrowserReader, PageBlocked, looks_blocked
from config import WebConfig

log = logging.getLogger(__name__)

# ASCII only, so Chinese text glued to a link ("https://x.com/a。還有") is not swallowed into it
URL_RE = re.compile(r"https?://[!#-&(-;=?-_a-{}~]+", re.I)
_TRAILING = ".,;:!?)]}>。，、！？）」』】"
MEDIA_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".mp4", ".mov", ".webm", ".mp3", ".ogg", ".wav")
SKIP_HOSTS = ("cdn.discordapp.com", "media.discordapp.net", "tenor.com", "giphy.com")
MAX_BYTES = 3 * 1024 * 1024
MIN_USEFUL_CHARS = 200   # less text than this from a plain fetch -> probably needs JavaScript; try the browser
SEARCH_KEEP_MAX = 200    # how many searches are remembered
UNREADABLE = "看不到這個網頁"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

TOOL_SPECS = [
    {
        "name": "web_search",
        "description": "搜尋網路，取得最新資訊、新聞、事實查證或你不知道的東西。回傳標題、網址與摘要。",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "搜尋關鍵字"}},
            "required": ["query"],
        },
    },
    {
        "name": "fetch_url",
        "description": "讀取一個網頁的文字內容（例如搜尋結果或使用者貼的連結）。",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "http(s) 網址"}},
            "required": ["url"],
        },
    },
]


def extract_urls(text: str, limit: int) -> list[str]:
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        url = m.group(0)
        while url and url[-1] in _TRAILING:
            # keep a ")" that closes a "(" inside the URL, e.g. wiki/Fish_(food)
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            url = url[:-1]
        host = (urlparse(url).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
            continue
        if urlparse(url).path.lower().endswith(MEDIA_EXT):
            continue
        if url not in out:
            out.append(url)
        if len(out) >= limit:
            break
    return out


# Python's is_private does not include CGNAT 100.64.0.0/10, which Tailscale and carrier NAT use
_EXTRA_BLOCKED = [ipaddress.ip_network("100.64.0.0/10")]
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _ip_blocked(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return (a.is_private or a.is_loopback or a.is_link_local or a.is_reserved
            or a.is_multicast or a.is_unspecified or getattr(a, "is_site_local", False)
            or any(a in net for net in _EXTRA_BLOCKED if a.version == net.version))


class WebTools:
    def __init__(self, cfg: WebConfig):
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None
        self._browser: BrowserReader | None = None
        self._host_cache: dict[str, bool] = {}
        self._searched: dict[tuple, tuple[float, list[dict], list[str]]] = {}   # search -> (when, results, problems)
        self._searching: dict[tuple, asyncio.Task] = {}                         # searches under way

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # verify certificates with the operating system's trust store (like a browser does);
            # Python's own bundle misses some intermediate certificates on Windows
            try:
                import truststore
                ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            except ImportError:
                ctx = ssl.create_default_context()
            self._session = aiohttp.ClientSession(headers=HEADERS, connector=aiohttp.TCPConnector(ssl=ctx))
        return self._session

    async def close(self) -> None:
        running = list(self._searching.values())
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        if self._session and not self._session.closed:
            await self._session.close()
        if self._browser is not None:
            await self._browser.close()
            self._browser = None

    def _browser_reader(self) -> BrowserReader:
        if self._browser is None or self._browser.channel != self.cfg.browser_channel:
            old, self._browser = self._browser, BrowserReader(self.cfg.browser_channel, self.cfg.browser_wait_ms)
            if old is not None:
                asyncio.ensure_future(old.close())
        return self._browser

    @property
    def search_enabled(self) -> bool:
        """Search is offered to the model only when it is switched on and at least one engine is set up."""
        c = self.cfg
        return c.enabled and c.search_enabled and bool(c.searxng_url.strip() or c.brave_api_key.strip())

    def tool_specs(self) -> list[dict]:
        if not self.cfg.enabled:
            return []
        return [t for t in TOOL_SPECS if t["name"] != "web_search" or self.search_enabled]

    async def run_tool(self, name: str, args: dict) -> str:
        try:
            if name == "web_search":
                query = str(args.get("query", "")).strip()
                log.info("🔎 搜尋：%s", query)
                results, problems = await self.search(query)
                if not results:
                    detail = "；".join(problems) if problems else "沒有找到結果"
                    return f"搜尋沒有結果（{detail}）。"
                return "\n\n".join(f"[{i}] {r['title']}\n{r['url']}\n{r['snippet']}" for i, r in enumerate(results, 1))
            if name == "fetch_url":
                url = str(args.get("url", "")).strip()
                log.info("🌐 讀取：%s", url)
                page = await self.fetch(url)
                return f"標題：{page['title']}\n網址：{page['url']}\n\n{page['text']}"
            return f"沒有這個工具：{name}"
        except PageBlocked as e:
            log.info("看不到網頁：%s", e)
            return f"{UNREADABLE}：{e}"
        except Exception as e:  # noqa: BLE001 - errors go back to the model as text
            log.warning("工具 %s 失敗: %s", name, e)
            return f"錯誤：{e}"

    # ---- search ----------------------------------------------------------
    async def search(self, query: str) -> tuple[list[dict], list[str]]:
        """Returns (results, problems met along the way). The same search by several characters is made once:
        those who ask while it is under way wait for it, and those who ask later get the kept result."""
        query = " ".join(query.split())
        if not query or not self.search_enabled:
            return [], []
        c = self.cfg
        key = (unicodedata.normalize("NFKC", query).casefold(), c.searxng_url, c.brave_api_key, c.max_results)
        kept = self._searched.get(key)
        if kept and time.monotonic() - kept[0] < c.search_keep_minutes * 60:
            log.info("🔎 剛搜過一樣的，直接用上次的結果：%s", query)
            return kept[1], kept[2]
        task = self._searching.get(key)
        if task is None:
            task = self._searching[key] = asyncio.create_task(self._search_and_keep(key, query))
            task.add_done_callback(lambda _: self._searching.pop(key, None))
        else:
            log.info("🔎 正在搜一樣的，等它的結果：%s", query)
        return await asyncio.shield(task)   # one reply being cancelled doesn't take the search from the others

    async def _search_and_keep(self, key: tuple, query: str) -> tuple[list[dict], list[str]]:
        results, problems = await self._search(query)
        if results:   # a failed or empty search is tried again next time
            self._searched.pop(key, None)
            while len(self._searched) >= SEARCH_KEEP_MAX:
                del self._searched[next(iter(self._searched))]   # the oldest
            self._searched[key] = (time.monotonic(), results, problems)
        return results, problems

    async def _search(self, query: str) -> tuple[list[dict], list[str]]:
        """Try SearXNG, then the Brave Search API; skip any that is not set up or fails."""
        problems: list[str] = []
        for name, engine, configured in (("SearXNG", self._searxng, self.cfg.searxng_url.strip()),
                                         ("Brave Search API", self._brave, self.cfg.brave_api_key.strip())):
            if not configured:
                continue
            try:
                results = await engine(query)
            except Exception as e:  # noqa: BLE001 - fall through to the next engine
                log.warning("%s 搜尋失敗，換下一個：%s", name, e)
                problems.append(f"{name} 失敗：{e}")
                continue
            if results:
                log.info("🔎 %s 找到 %d 筆", name, len(results))
                return results, problems
            problems.append(f"{name} 沒有結果")
        return [], problems

    async def _searxng(self, query: str) -> list[dict]:
        # your own SearXNG instance; which upstream engines it uses is set in its settings.yml
        # (JSON output must be enabled there: search.formats: [html, json])
        http = await self._http()
        url = self.cfg.searxng_url.strip().rstrip("/") + "/search"
        async with http.get(url, params={"q": query, "format": "json"},
                            timeout=aiohttp.ClientTimeout(total=self.cfg.timeout)) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
                for x in data.get("results", [])[: self.cfg.max_results]]

    async def _brave(self, query: str) -> list[dict]:
        # official Brave Search API (key from https://api-dashboard.search.brave.com)
        http = await self._http()
        async with http.get("https://api.search.brave.com/res/v1/web/search",
                            params={"q": query, "count": self.cfg.max_results},
                            headers={"X-Subscription-Token": self.cfg.brave_api_key.strip(),
                                     "Accept": "application/json"},
                            timeout=aiohttp.ClientTimeout(total=self.cfg.timeout)) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")}
                for x in (data.get("web") or {}).get("results", [])[: self.cfg.max_results]]

    # ---- fetch -------------------------------------------------------------
    def _is_searxng(self, url: str) -> bool:
        """The SearXNG set in settings often sits on the LAN; reading it is allowed, but only that host and port,
        not other services on the same machine."""
        base = self.cfg.searxng_url.strip()
        if not base:
            return False
        try:
            a, b = urlparse(base), urlparse(url)
            return (b.scheme in ("http", "https") and bool(b.hostname) and b.hostname == a.hostname
                    and (b.port or _DEFAULT_PORTS[b.scheme]) == (a.port or _DEFAULT_PORTS.get(a.scheme, 0)))
        except ValueError:   # a malformed port
            return False

    async def host_allowed(self, url: str) -> bool:
        """False for this computer / the local network (unless allowed in settings, or it is the SearXNG)."""
        if self.cfg.allow_private_hosts or self._is_searxng(url):
            return True
        host = urlparse(url).hostname
        if not host:
            return False
        if host in self._host_cache:
            return self._host_cache[host]
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            ok = not any(_ip_blocked(info[4][0]) for info in infos)
        except socket.gaierror:
            ok = True   # unknown host: let the request fail by itself
        if len(self._host_cache) > 2000:
            self._host_cache.clear()
        self._host_cache[host] = ok
        return ok

    async def _check_url(self, url: str) -> None:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ValueError("只能讀取 http / https 網址")
        if not await self.host_allowed(url):
            raise ValueError("不允許讀取本機或內部網路的網址")

    async def fetch(self, url: str) -> dict:
        """Read a page. Plain HTTP first; the headless browser when that is not enough (per settings).
        Raises PageBlocked when the site refuses automated reading."""
        await self._check_url(url)
        mode = self.cfg.browser_mode
        if mode != "always":
            page, error = None, None
            try:
                page = await self._fetch_plain(url)
            except Exception as e:  # noqa: BLE001 - decided below
                error = e
            enough = page is not None and (page.get("binary") or len(page["text"]) >= MIN_USEFUL_CHARS)
            if enough or mode == "off":
                if page is None:
                    raise error
                return self._trim(page)
            log.info("一般讀取不夠（%s），改用瀏覽器：%s", error or "內容太少，可能需要 JavaScript", url)
        page = await self._browser_reader().read(url, self.host_allowed, self.cfg.timeout)
        return self._trim(page)

    def _trim(self, page: dict) -> dict:
        text = (page.get("text") or "").strip()
        if text[:1] in ("{", "["):
            # APIs (SearXNG's format=json among them) write Chinese as \uXXXX: six times longer, hard to read
            try:
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=1)
            except ValueError:
                pass
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        limit = self.cfg.max_page_chars
        if len(text) > limit:
            text = text[:limit] + "\n…（以下省略）"
        return {"url": page["url"], "title": page.get("title", ""), "text": text or "（讀不到文字內容）"}

    async def _fetch_plain(self, url: str) -> dict:
        http = await self._http()
        timeout = aiohttp.ClientTimeout(total=self.cfg.timeout)
        for _ in range(6):  # follow redirects ourselves so every hop is checked
            await self._check_url(url)
            async with http.get(url, allow_redirects=False, timeout=timeout) as r:
                if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    url = urljoin(url, r.headers["Location"])
                    continue
                status = r.status
                ctype = r.headers.get("Content-Type", "").lower()
                raw = await r.content.read(MAX_BYTES)
                charset = r.charset or "utf-8"
                break
        else:
            raise ValueError("轉址次數過多")

        if ctype and not any(t in ctype for t in ("html", "xml", "text", "json")):
            return {"url": url, "title": "", "text": f"（非文字內容：{ctype.split(';')[0]}）", "binary": True}
        html = raw.decode(charset, errors="replace")
        if "html" in ctype or "<html" in html[:2000].lower():
            title, text = await asyncio.to_thread(_extract_html, html)
        else:
            title, text = "", html
        reason = looks_blocked(status, title, text)
        if reason:
            raise PageBlocked(reason)
        if status >= 400:
            raise ValueError(f"HTTP {status}")
        return {"url": url, "title": title, "text": text}


def _extract_html(html: str) -> tuple[str, str]:
    title, text = "", ""
    try:
        import trafilatura
        text = trafilatura.extract(html, include_comments=False, include_tables=True, favor_recall=True) or ""
        meta = trafilatura.extract_metadata(html)
        title = (meta.title if meta else "") or ""
    except Exception as e:  # noqa: BLE001
        log.debug("trafilatura 失敗: %s", e)
    if not text or not title:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        if not title and soup.title:
            title = soup.title.get_text(strip=True)
        if not text:
            for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "form"]):
                tag.decompose()
            text = soup.get_text("\n", strip=True)
        if not text:
            desc = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", property="og:description")
            text = desc.get("content", "") if desc else ""
    return title, text
