"""MCP (Model Context Protocol) servers as tools for the characters.

Each server in the settings is connected on first use and kept open; its tools are offered to the characters
that are allowed to use that server. The model sees them as `<server>__<tool>` (OpenAI function names allow only
letters, digits, `_` and `-`, at most 64 characters).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

from config import McpServerConfig

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 60       # seconds to start a server and read its tool list
RETRY_AFTER = 60           # a server that failed to start is not tried again for this long
MAX_RESULT_CHARS = 8000    # longer tool results are cut (the model's context is limited)
LOG_DIR = Path("mcp_logs")  # stderr of stdio servers (relative to the program folder, where main.py runs)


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
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._failed_at = 0.0
        self._lock = asyncio.Lock()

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
        if cfg.transport == "sse":
            from mcp.client.sse import sse_client
            return sse_client(url, headers=dict(cfg.headers) or None)
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client
        if not cfg.headers:
            return url
        return streamable_http_client(url, http_client=create_mcp_http_client(headers=dict(cfg.headers)))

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
                self.error = ""
                self._ready.set()
                log.info("MCP「%s」已連線，%d 個工具", self.cfg.name, len(tools))
                await self._stop.wait()
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001 - anyio wraps errors in exception groups
            self.error = _plain_error(e)
            self._failed_at = time.monotonic()
            log.warning("MCP「%s」連線失敗或中斷: %s", self.cfg.name, self.error)
        finally:
            self.client = None
            self._ready.set()
            if errlog:
                errlog.close()

    async def ensure(self) -> bool:
        """Connected (starting it if needed)? A server that just failed is not retried for RETRY_AFTER s."""
        async with self._lock:
            if self.alive:
                return True
            if self._failed_at and time.monotonic() - self._failed_at < RETRY_AFTER:
                return False
            self._stop = asyncio.Event()
            self._ready = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name=f"mcp-{self.prefix}")
            try:
                await asyncio.wait_for(self._ready.wait(), CONNECT_TIMEOUT)
            except asyncio.TimeoutError:
                self.error = f"{CONNECT_TIMEOUT} 秒內沒有連上"
                self._failed_at = time.monotonic()
                log.warning("MCP「%s」%s", self.cfg.name, self.error)
                await self.close()
            return self.alive

    def allowed(self, tool_name: str) -> bool:
        return not self.cfg.allowed_tools or tool_name in self.cfg.allowed_tools

    def specs(self) -> list[dict]:
        out = []
        for t in self.tools:
            if not self.allowed(t.name):
                continue
            desc = (t.description or t.title or t.name).strip()
            out.append({"name": f"{self.prefix}__{t.name}"[:64],
                        "description": f"（MCP：{self.cfg.name}）{desc}"[:1024],
                        "parameters": _schema(t)})
        return out

    async def call(self, tool: str, args: dict) -> str:
        if not self.alive and not await self.ensure():
            return f"MCP 伺服器「{self.cfg.name}」連不上：{self.error or '原因不明'}"
        try:
            result = await self.client.call_tool(tool, args, read_timeout_seconds=self.cfg.timeout)
        except Exception as e:  # noqa: BLE001 - errors go back to the model as text
            log.warning("MCP「%s」工具 %s 失敗: %s", self.cfg.name, tool, e)
            return f"工具 {tool} 執行失敗：{_plain_error(e)}"
        return result_text(result)

    async def close(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task and not task.done():
            try:
                await asyncio.wait_for(task, 10)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                task.cancel()
        self.client = None


def _plain_error(e: BaseException) -> str:
    """The first real error inside anyio's exception groups."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


class McpManager:
    """All configured MCP servers. Connections open on first use and stay open until close()."""

    def __init__(self, servers: list[McpServerConfig]):
        self._servers: dict[str, _Server] = {}
        self._by_prefix: dict[str, _Server] = {}
        self._pending_close: list[_Server] = []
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
            self._servers[cfg.name] = server
        for server in self._servers.values():   # prefixes: kept ones first, then new ones
            if not server.prefix:
                server.prefix = slug(server.cfg.name, taken)
            self._by_prefix[server.prefix] = server
        self._pending_close += old.values()

    async def _close_pending(self) -> None:
        pending, self._pending_close = self._pending_close, []
        for s in pending:
            await s.close()

    async def tool_specs(self, names: list[str]) -> list[dict]:
        """Tools of these servers (by name), connecting to them if needed. Servers that can't be reached are
        skipped (and logged)."""
        await self._close_pending()
        servers = [self._servers[n] for n in dict.fromkeys(names) if n in self._servers]
        ok = await asyncio.gather(*(s.ensure() for s in servers), return_exceptions=True)
        specs: list[dict] = []
        for s, up in zip(servers, ok):
            if up is True:
                specs += s.specs()
        return specs

    def owns(self, tool_name: str) -> bool:
        prefix, sep, _ = tool_name.partition("__")
        return bool(sep) and prefix in self._by_prefix

    async def call(self, tool_name: str, args: dict, allowed_servers: list[str]) -> str:
        prefix, _, tool = tool_name.partition("__")
        server = self._by_prefix.get(prefix)
        if server is None or server.cfg.name not in allowed_servers:
            return f"沒有這個工具：{tool_name}"
        if not server.allowed(tool):
            return f"工具 {tool} 沒有開放使用"
        log.info("🧩 MCP「%s」：%s %s", server.cfg.name, tool, json.dumps(args, ensure_ascii=False)[:200])
        return await server.call(tool, args)

    async def close(self) -> None:
        await self._close_pending()
        for s in list(self._servers.values()):
            await s.close()


async def probe(cfg: McpServerConfig) -> tuple[list[tuple[str, str]], str]:
    """Connect once (e.g. the GUI's test button): ([(tool name, description)], error or "")."""
    server = _Server(cfg.model_copy(update={"enabled": True}), slug(cfg.name, set()))
    try:
        if not await server.ensure():
            return [], server.error or "連不上"
        return [(t.name, (t.description or "").strip().splitlines()[0] if t.description else "")
                for t in server.tools], ""
    finally:
        await server.close()

