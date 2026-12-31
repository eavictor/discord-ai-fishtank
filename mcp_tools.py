"""MCP (Model Context Protocol) servers as tools for the characters.

The servers that running characters may use are connected in the background and kept connected (McpManager.keep);
a reply uses what is connected at that moment and never waits for a connection. The model sees them as `<server>__<tool>` (OpenAI function names allow only
letters, digits, `_` and `-`, at most 64 characters).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from config import McpServerConfig
from mcp_oauth import LoginNeeded, provider as oauth_provider

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 60       # seconds to start a server and read its tool list
CALL_WAIT = 10             # a tool call whose server just dropped out waits this long for it to come back
RETRY_AFTER = 60           # a server that failed to start is not tried again for this long…
RETRY_MAX = 300            # …doubling with every failure in a row up to this
PING_EVERY = 30            # seconds between checks that a server on this computer is still there…
PING_REMOTE_EVERY = 300    # …and one on the internet; also noticed at once when a tool is used
PING_ON_REPLY = 5          # a reply has the servers it may use checked, unless that was done this recently
PING_TIMEOUT = 10
SLOW_CONNECT = 10          # connecting for longer than this counts as "not available"
CONNECTION_CLOSED = -32000  # MCP error code
MAX_RESULT_CHARS = 8000    # longer tool results are cut (the model's context is limited)
LOG_DIR = Path("mcp_logs")  # stderr of stdio servers (relative to the program folder, where main.py runs)


GITHUB_HOST = "api.githubcopilot.com"
# Reading tools of servers that may not mark them (https://developers.notion.com/docs/mcp-supported-tools)
KNOWN_READ_TOOLS = {"mcp.notion.com": {"notion-" + n for n in (
    "search", "connector-search", "fetch", "list-pages", "list-page-backlinks", "query-meeting-notes", "get-self",
    "get-teams", "get-groups", "get-users", "get-tool-access", "get-version-changes", "view-version", "get-comments",
    "get-suggested-edit", "get-async-task", "query-data-sources", "download-attachment", "get-file-content",
    "get-file-download-urls")}}


def slug(name: str, taken: set[str]) -> str:
    """An ASCII prefix for a server's tools, unique among the servers."""
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_-")[:24] or "mcp"
    out, n = base, 2
    while out in taken:
        out, n = f"{base}{n}", n + 1
    taken.add(out)
    return out


def _schema(tool) -> dict:
    schema = dict(getattr(tool, "input_schema", None) or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def result_text(result) -> str:
    """A tools/call result as text for the model."""
    parts: list[str] = []
    for c in getattr(result, "content", None) or []:
        kind = getattr(c, "type", "")
        if kind == "text":
            parts.append(c.text)
        elif kind == "image":
            parts.append("[圖片]")
        elif kind == "audio":
            parts.append("[音訊]")
        elif kind == "resource":
            res = c.resource
            parts.append(getattr(res, "text", None) or f"[檔案 {getattr(res, 'uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[連結 {getattr(c, 'uri', '')}]")
    if not parts and getattr(result, "structured_content", None) is not None:
        parts.append(json.dumps(result.structured_content, ensure_ascii=False))
    text = "\n".join(p for p in parts if p).strip() or "（工具沒有回傳內容）"
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n…（後面太長，已截掉）"
    if getattr(result, "is_error", False):
        text = f"工具回報錯誤：{text}"
    return text


class _Server:
    """One MCP server connection, held open by its own task (the SDK's contexts must be entered and left in
    the same task)."""

    def __init__(self, cfg: McpServerConfig, prefix: str):
        self.cfg = cfg
        self.prefix = prefix
        self.client = None
        self.tools: list = []
        self.error = ""
        self._auth = None      # OAuth provider of the current connection, if the server uses a sign-in
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._failed_at = 0.0
        self._failures = 0     # in a row
        self._logged_error = ""
        self._pinged_at = 0.0
        self._silent = False         # connected, but didn't answer the last check
        self._lost = False           # was connected, and isn't back yet
        self._connect_started = 0.0
        self._lock = asyncio.Lock()
        self._connecting: asyncio.Task | None = None   # ensure() running in the background (see connect)

    @property
    def alive(self) -> bool:
        return self.client is not None and self._task is not None and not self._task.done()

    def _transport(self):
        cfg = self.cfg
        if cfg.transport == "stdio":
            from mcp import StdioServerParameters
            if not cfg.command.strip():
                raise ValueError("沒有填啟動指令")
            # Python-based servers: UTF-8 on the pipes even on Windows
            return StdioServerParameters(command=cfg.command.strip(), args=list(cfg.args),
                                         env={"PYTHONIOENCODING": "utf-8", **cfg.env}, cwd=cfg.cwd.strip() or None)
        url = cfg.url.strip()
        if not url:
            raise ValueError("沒有填網址")
        self._auth = oauth_provider(cfg) if cfg.oauth else None
        headers = dict(cfg.headers)
        if cfg.access == "read_only" and urlparse(url).hostname == GITHUB_HOST:
            headers = {k: v for k, v in headers.items() if k.lower() != "x-mcp-readonly"} | {"X-MCP-Readonly": "true"}
        if cfg.transport == "sse":
            from mcp.client.sse import sse_client
            return sse_client(url, headers=headers or None, auth=self._auth)
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client
        if not headers and self._auth is None:
            return url
        return streamable_http_client(url, http_client=create_mcp_http_client(headers=headers or None,
                                                                              auth=self._auth))

    def _explain(self, e: BaseException) -> str:
        """The error as text. A missing sign-in can reach us wrapped in some transport error, so ask the provider."""
        if self._auth is not None and self._auth.login_needed:
            return str(LoginNeeded(self._auth.login_needed))
        return _plain_error(e)

    async def _run(self) -> None:
        from mcp import Client
        errlog = None
        try:
            transport = self._transport()
            kwargs = {"read_timeout_seconds": self.cfg.timeout}
            if self.cfg.transport == "stdio":
                # stderr of the server process: pythonw has no console, so it goes to a file
                LOG_DIR.mkdir(exist_ok=True)
                errlog = open(LOG_DIR / f"{self.prefix}.log", "a", encoding="utf-8", errors="replace")
                from mcp.client.stdio import stdio_client
                transport = stdio_client(transport, errlog=errlog)
            async with Client(transport, **kwargs) as client:
                tools, cursor = [], None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    tools += page.tools
                    cursor = page.next_cursor
                    if not cursor:
                        break
                self.tools = tools
                self.client = client
                self.error = self._logged_error = ""
                self._failures = 0
                self._failed_at = 0.0
                self._silent = self._lost = False
                self._pinged_at = time.monotonic()
                self._ready.set()
                log.info("MCP「%s」已連線，%d 個工具", self.cfg.name, len(tools))
                await self._stop.wait()
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001 - anyio wraps errors in exception groups
            self._lost = self._lost or self.client is not None
            self._failed(self._explain(e))
        finally:
            self.client = None
            self._ready.set()
            if errlog:
                errlog.close()

    def _failed(self, error: str) -> None:
        self.error = error
        self._failed_at = time.monotonic()
        self._failures += 1
        # it is retried in the background for as long as characters run: say the same thing only once
        log.log(logging.DEBUG if error == self._logged_error else logging.WARNING,
                "MCP「%s」連線失敗或中斷，背景會再試: %s", self.cfg.name, error)
        self._logged_error = error

    def _retry_after(self) -> float:
        if self._auth is not None and self._auth.login_needed or "按「登入」" in self.error:
            return RETRY_AFTER   # works again as soon as the owner has signed in
        return min(RETRY_AFTER * 2 ** max(0, self._failures - 1), RETRY_MAX)

    async def ensure(self) -> bool:
        """Connected (starting it if needed)? A server that just failed is not retried for a while."""
        async with self._lock:
            if self.alive:
                return True
            if self._failed_at and time.monotonic() - self._failed_at < self._retry_after():
                return False
            if not await self.close():   # a dropped connection still being cleaned up must not touch the new one
                self._failed("前一個連線還沒關閉")
                return False
            self._stop = asyncio.Event()
            self._ready = asyncio.Event()
            self._connect_started = time.monotonic()
            self._task = asyncio.create_task(self._run(), name=f"mcp-{self.prefix}")
            try:
                await asyncio.wait_for(self._ready.wait(), CONNECT_TIMEOUT)
            except asyncio.TimeoutError:
                self._failed(f"{CONNECT_TIMEOUT} 秒內沒有連上")
                await self.close()
            return self.alive

    def connect(self) -> None:
        """Start connecting in the background, unless it is connected, busy connecting or failed just now."""
        if not self.alive and (self._connecting is None or self._connecting.done()):
            self._connecting = asyncio.create_task(self.ensure(), name=f"mcp-connect-{self.prefix}")

    async def check(self, every: float | None = None) -> None:
        """Notice a server that has died or stopped answering."""
        local = self.cfg.transport == "stdio" or urlparse(self.cfg.url.strip()).hostname in ("localhost", "127.0.0.1", "::1")
        if every is None:
            every = PING_EVERY if local or self.problem() else PING_REMOTE_EVERY
        if not self.alive or time.monotonic() - self._pinged_at < every:
            return
        self._pinged_at = time.monotonic()
        try:
            await asyncio.wait_for(self.client.list_tools(), PING_TIMEOUT)   # any small question will do
            self._silent = False
        except Exception as e:  # noqa: BLE001 - slow or an error answer is not gone
            self._silent = isinstance(e, asyncio.TimeoutError)
            self._drop_if_gone(e)

    def retry(self) -> None:
        """Try again (or check) at the next keep(), e.g. because the owner has just signed in."""
        self._failed_at = self._pinged_at = 0.0

    def problem(self) -> str:
        """Why characters can't use it right now, for the owner; "" = they can (or it has only just been started)."""
        if self.alive:
            if self._auth is not None and self._auth.login_needed in ("登入已失效", "還沒登入"):
                return str(LoginNeeded(self._auth.login_needed))
            return "沒有回應" if self._silent else ""
        if self.error.startswith(("還沒登入", "登入已失效")):
            return self.error
        if self.error:
            return ("斷線了，重新連線失敗：" if self._lost else "無法連線：") + self.error.strip().splitlines()[0]
        if self._lost:
            return "斷線了，正在重新連線"
        if self._connect_started and time.monotonic() - self._connect_started > SLOW_CONNECT:
            return "還沒連上，仍在嘗試"
        return ""

    def _drop_if_gone(self, e: Exception) -> bool:
        """After an error: is the connection itself dead? Then leave it, so that it is made anew."""
        code = getattr(getattr(e, "error", None), "code", None)
        if isinstance(e, asyncio.TimeoutError) or self._explain(e).startswith(("還沒登入", "登入")):
            return False
        if code is not None and code != CONNECTION_CLOSED and "session" not in str(e).lower():
            return False   # an answer from a server that is there
        if self.client is not None:
            log.warning("MCP「%s」斷線了，重新連線", self.cfg.name)
            self.client = None
            self._lost = True
            self._stop.set()
        return True

    def allowed(self, tool_name: str) -> bool:
        return not self.cfg.allowed_tools or tool_name in self.cfg.allowed_tools

    def readable(self, tool) -> bool:
        """Does the access setting allow this tool? Read-only: only tools the server says change nothing."""
        if self.cfg.access != "read_only":
            return True
        hint = getattr(getattr(tool, "annotations", None), "read_only_hint", None)
        if hint is None and self.cfg.transport != "stdio":
            return tool.name in KNOWN_READ_TOOLS.get(urlparse(self.cfg.url.strip()).hostname or "", ())
        return hint is True

    def open_to(self, user_id: int, is_bot: bool) -> bool:
        """May this person's message make a character use the server?"""
        cfg = self.cfg
        if cfg.user_mode == "all":
            return True
        if user_id in cfg.blocked_users:   # wins over allowed_users
            return False
        if cfg.user_mode == "allow":
            return user_id in cfg.allowed_users
        return not is_bot   # a blocked person could ask through another character

    def specs(self) -> list[dict]:
        out = []
        for t in self.tools:
            if not self.allowed(t.name) or not self.readable(t):
                continue
            desc = (t.description or t.title or t.name).strip()
            out.append({"name": f"{self.prefix}__{t.name}"[:64],
                        "description": f"（MCP：{self.cfg.name}）{desc}"[:1024],
                        "parameters": _schema(t)})
        return out

    async def call(self, tool: str, args: dict) -> str:
        if not self.alive:
            self.connect()
            if self._connecting:
                await asyncio.wait({self._connecting}, timeout=CALL_WAIT)
        if not self.alive:
            return f"MCP 伺服器「{self.cfg.name}」連不上：{self.error or '還在連線，請稍後再試'}"
        if not any(t.name == tool and self.readable(t) for t in self.tools):
            return f"工具 {tool} 不存在，或「{self.cfg.name}」設定成只讀所以不能用"
        try:
            result = await self.client.call_tool(tool, args, read_timeout_seconds=self.cfg.timeout)
        except Exception as e:  # noqa: BLE001 - errors go back to the model as text
            log.warning("MCP「%s」工具 %s 失敗: %s", self.cfg.name, tool, e)
            if self._drop_if_gone(e):
                self.connect()
                return f"工具 {tool} 執行到一半，和「{self.cfg.name}」的連線斷了，不確定有沒有完成；正在重新連線"
            return f"工具 {tool} 執行失敗：{self._explain(e)}"
        return result_text(result)

    async def close(self) -> bool:
        """Closed? May be called again while an earlier close is still at it: both wait for the same clean-up.
        The connection task is cancelled at most once: a second time would interrupt the SDK while it ends the
        server's process, which then stays behind and the task never finishes."""
        stopping = self._stop.is_set()
        self._stop.set()
        if self._connecting and self._connecting is not asyncio.current_task():   # ensure() itself calls close()
            self._connecting.cancel()
            self._connecting = None
        task = self._task
        if task and not task.done():
            if self.client is None and not stopping:   # still connecting: it may never get to look at _stop
                task.cancel()
            if not (await asyncio.wait({task}, timeout=10))[0]:
                log.warning("MCP「%s」關不掉", self.cfg.name)
                return False
        return True


def _plain_error(e: BaseException) -> str:
    """The first real error inside anyio's exception groups."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    if isinstance(e, LoginNeeded):
        return str(e)
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


def endpoint(cfg: McpServerConfig) -> tuple:
    """Where the server's calls go: address and port, or for a program we start ourselves, that program."""
    if cfg.transport == "stdio":
        return ("stdio", cfg.name)
    url = urlparse(cfg.url.strip())
    host = url.hostname or ""
    try:
        port = url.port
    except ValueError:   # not a number: the call will fail and say so
        port = None
    return ("localhost" if host in ("127.0.0.1", "::1") else host, port or (443 if url.scheme == "https" else 80))


class McpManager:
    """All configured MCP servers. See keep() for when they are connected."""

    def __init__(self, servers: list[McpServerConfig]):
        self._servers: dict[str, _Server] = {}
        self._by_prefix: dict[str, _Server] = {}
        self._pending_close: list[_Server] = []
        self._queues: dict[tuple, asyncio.Lock] = {}   # endpoint() -> held while a tool call runs there
        self.apply(servers)

    def apply(self, servers: list[McpServerConfig]) -> None:
        """New settings: servers whose settings changed (or that were removed) are closed and reopened on next use."""
        old = self._servers
        self._servers, self._by_prefix = {}, {}
        taken: set[str] = set()
        for cfg in servers:
            if not cfg.enabled or not cfg.name.strip() or cfg.name in self._servers:
                continue
            prev = old.pop(cfg.name, None)
            if prev and prev.cfg == cfg:
                taken.add(prev.prefix)
                server = prev
            else:
                if prev:
                    self._pending_close.append(prev)
                server = _Server(cfg, "")
                if cfg.user_mode != "all" and cfg.listed_twice():
                    log.warning("MCP「%s」：這些使用者同時在白名單和黑名單，以黑名單為準，不能使用：%s",
                                cfg.name, "、".join(map(str, cfg.listed_twice())))
            self._servers[cfg.name] = server
        for server in self._servers.values():   # prefixes: kept ones first, then new ones
            if not server.prefix:
                server.prefix = slug(server.cfg.name, taken)
            self._by_prefix[server.prefix] = server
        self._pending_close += old.values()

    async def _close_pending(self) -> None:
        pending = list(self._pending_close)
        await asyncio.gather(*(s.close() for s in pending))
        self._pending_close = [s for s in self._pending_close if s not in pending]

    async def keep(self, names: set[str]) -> None:
        """Keep these servers connected and close the others. Called every few seconds; doesn't wait for
        connections."""
        closing = [s for n, s in self._servers.items() if n not in names and (s.alive or s._connecting)]
        wanted = [s for n, s in self._servers.items() if n in names]
        for s in wanted:
            s.connect()
        await asyncio.gather(self._close_pending(), *(s.close() for s in closing), *(s.check() for s in wanted))

    def problems(self, names: set[str]) -> dict[str, str]:
        """Which of these servers can't be used right now, and why."""
        return {n: why for n, s in self._servers.items() if n in names and (why := s.problem())}

    def _usable(self, names: list[str], user_id: int) -> list[_Server]:
        return [s for n in names if (s := self._servers.get(n)) and s.open_to(user_id, False)]

    async def check(self, names: list[str], user_id: int) -> None:
        """Look now whether the servers this person may use are still there."""
        await asyncio.gather(*(s.check(PING_ON_REPLY) for s in self._usable(names, user_id)))

    def unavailable(self, names: list[str], user_id: int) -> list[str]:
        """"name（無法連線）" of the servers this person could use if they worked. Without the details of
        problem(): addresses and paths are the owner's business, and this goes to Discord."""
        return [f"{s.cfg.name}（{'需要登入' if '登入' in why.split('：')[0] else why.split('：')[0].split('，')[0]}）"
                for s in self._usable(names, user_id) if (why := s.problem())]

    def retry(self, names: set[str]) -> None:
        for n in names & self._servers.keys():
            self._servers[n].retry()

    async def tool_specs(self, names: list[str], user_id: int, is_bot: bool = False) -> list[dict]:
        """Tools of these servers (by name) that this Discord user may use, as far as they are connected now.
        The others are connected in the background for next time."""
        servers = [self._servers[n] for n in dict.fromkeys(names)
                   if n in self._servers and self._servers[n].open_to(user_id, is_bot)]
        specs: list[dict] = []
        for s in servers:
            if s.alive:
                specs += s.specs()
            else:
                s.connect()
        return specs

    def owns(self, tool_name: str) -> bool:
        prefix, sep, _ = tool_name.partition("__")
        return bool(sep) and prefix in self._by_prefix

    async def call(self, tool_name: str, args: dict, allowed_servers: list[str], user_id: int,
                   is_bot: bool = False) -> str:
        """One call at a time per address and port, whichever character it is for; different ones run side by side."""
        prefix = tool_name.partition("__")[0]
        while server := self._by_prefix.get(prefix):
            place = endpoint(server.cfg)
            async with self._queues.setdefault(place, asyncio.Lock()):
                now = self._by_prefix.get(prefix)   # the settings may have changed while this waited its turn
                if now is None or endpoint(now.cfg) == place:
                    return await self._call(tool_name, args, allowed_servers, user_id, is_bot)
        return f"沒有這個工具：{tool_name}"

    async def _call(self, tool_name: str, args: dict, allowed_servers: list[str], user_id: int, is_bot: bool) -> str:
        prefix, _, tool = tool_name.partition("__")
        server = self._by_prefix.get(prefix)
        if server is None or server.cfg.name not in allowed_servers:
            return f"沒有這個工具：{tool_name}"
        if not server.open_to(user_id, is_bot):
            return "跟你說話的這個人沒有使用這個工具的權限"
        if not server.allowed(tool):
            return f"工具 {tool} 沒有開放使用"
        log.info("🧩 MCP「%s」：%s %s", server.cfg.name, tool, json.dumps(args, ensure_ascii=False)[:200])
        return await server.call(tool, args)

    async def close(self) -> None:
        await asyncio.gather(self._close_pending(), *(s.close() for s in self._servers.values()))


async def probe(cfg: McpServerConfig) -> tuple[list[tuple[str, str, bool]], str]:
    """Connect once (e.g. the GUI's test button): ([(tool name, description, offered to characters)], error or "")."""
    server = _Server(cfg.model_copy(update={"enabled": True}), slug(cfg.name, set()))
    try:
        if not await server.ensure():
            return [], server.error or "連不上"
        return [(t.name, (t.description or "").strip().splitlines()[0] if t.description else "",
                 server.allowed(t.name) and server.readable(t))
                for t in server.tools], ""
    finally:
        await server.close()

