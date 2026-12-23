"""Runs all character bots on one asyncio loop in a background thread, controlled from the Qt GUI."""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from PySide6.QtCore import QObject, Signal

from bot import FishtankBot, Hub, run_bot
from config import AppConfig
from llm import LLMPool
from store import Store, explain_db_error

log = logging.getLogger(__name__)

PREVIOUS_LOOP_WAIT = 60   # seconds a new loop waits for the last one to finish closing its connections


class BotRunner(QObject):
    status_changed = Signal(str, str)   # persona id, "starting" / "running" / "stopped" / "error: ..."

    mcp_problems = Signal(object)       # {MCP server name: why the running characters can't use it}, when that changes

    def __init__(self):
        super().__init__()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.hub: Hub | None = None
        self.db_url: str | None = None
        self.bots: dict[str, FishtankBot | None] = {}           # persona id -> bot (None while starting)
        self._futures: dict[str, concurrent.futures.Future] = {}
        self.tokens: dict[str, str] = {}                         # token each running bot was started with
        self._stopping = False                                   # the loop is shutting down
        self._lock = threading.Lock()                            # start / last-one-stopped must not overlap
        self._new_cfg: AppConfig | None = None                   # settings saved before the hub existed

    # ---- state ------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def running_ids(self) -> set[str]:
        return set(self.bots)

    # ---- loop management ---------------------------------------------------
    def _ensure_loop(self, cfg: AppConfig, starting: list[str]) -> None:
        """Start the bots' thread if needed. Never waits: opening the database (a server may take long to answer,
        or fail) and letting a previous loop finish both happen in the new thread. Call with self._lock held."""
        if self.is_running and not self._stopping:
            return
        previous = self.thread if self.is_running else None
        self._stopping = False
        loop = self.loop = asyncio.new_event_loop()
        self.hub, self.db_url = None, cfg.memory.db_url

        def run():
            asyncio.set_event_loop(loop)
            # from this thread, so the window handles it after the click that started us, not in the middle of it
            for pid in starting:
                self.status_changed.emit(pid, "starting")
            if previous:
                previous.join(PREVIOUS_LOOP_WAIT)
            try:
                store = Store(cfg.memory.db_url)
            except Exception as e:  # noqa: BLE001 - e.g. the database server can't be reached
                log.error("打不開資料庫，角色沒有啟動: %s", e)
                self._give_up(loop, f"error: 打不開資料庫：{explain_db_error(e).splitlines()[0]}")
                return
            llms = LLMPool()
            hub = Hub(cfg.model_copy(deep=True), store, llms)
            hub.on_mcp_problems = self.mcp_problems.emit
            with self._lock:
                if self.loop is loop:
                    self.hub = hub
                    if self._new_cfg is not None:   # saved while the database was being opened
                        loop.call_soon(hub.apply_config, self._new_cfg)
                self._new_cfg = None
            loop.call_soon(hub.start)
            try:
                loop.run_forever()
            finally:
                try:
                    loop.run_until_complete(hub.close())
                    loop.run_until_complete(llms.close())
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.wait(pending, timeout=10))   # never hang on one of them
                finally:
                    store.close()
                    self.mcp_problems.emit({})
                    self._forget_loop(loop)
                    loop.close()
                    log.info("所有角色都已停止")

        self.thread = threading.Thread(target=run, daemon=True, name="discord-bots")
        self.thread.start()

    def _forget_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if self.loop is loop:   # not when a new one has been started meanwhile
                self.loop = self.hub = self.db_url = None

    def _give_up(self, loop: asyncio.AbstractEventLoop, status: str) -> None:
        """The loop could not start: report it for every character that was waiting for it."""
        with self._lock:
            failed = list(self.bots)
            self.bots.clear()
            self.tokens.clear()
            self._futures.clear()
            self._new_cfg = None
            self._stopping = True   # this thread is about to end
        self._forget_loop(loop)
        # let the queued starts end quietly instead of being destroyed half-way
        waiting = asyncio.all_tasks(loop)
        loop.call_soon(loop.stop)
        loop.run_forever()
        for t in asyncio.all_tasks(loop) | waiting:
            t.cancel()
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        for pid in failed:
            self.status_changed.emit(pid, status)

    # ---- control -----------------------------------------------------------
    def start(self, cfg: AppConfig, persona_ids: list[str]) -> None:
        todo = []
        for pid in persona_ids:
            p = cfg.persona_by_id(pid)
            if p is None or pid in self.bots:
                continue
            if not p.discord_token.strip():
                self.status_changed.emit(pid, "error: 沒有填 Discord bot token")
                continue
            if p.discord_token in self.tokens.values():
                self.status_changed.emit(pid, "error: 這個 token 已經被另一個角色使用中")
                continue
            todo.append(p)
        if not todo:
            return
        snapshot = cfg.model_copy(deep=True)
        with self._lock:
            self._ensure_loop(cfg, [p.id for p in todo])
            for p in todo:
                self.bots[p.id] = None
                self.tokens[p.id] = p.discord_token
                self._futures[p.id] = asyncio.run_coroutine_threadsafe(
                    self._run(snapshot.persona_by_id(p.id), self.loop), self.loop)

    async def _run(self, persona, loop: asyncio.AbstractEventLoop) -> None:
        if self.loop is not loop or self.hub is None:   # the database could not be opened (_give_up)
            return
        bot = FishtankBot(self.hub.cfg, persona, self.hub, self._emit)
        self.bots[persona.id] = bot
        try:
            await run_bot(bot, persona.discord_token)
        finally:
            self._ended(persona.id, loop)

    def _ended(self, persona_id: str, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if self.loop is not loop:
                return
            self.bots.pop(persona_id, None)
            self.tokens.pop(persona_id, None)
            self._futures.pop(persona_id, None)
            if not self.bots:
                self._stopping = True
                loop.stop()   # nothing left running: shut the loop down

    def _emit(self, persona_id: str, status: str) -> None:
        self.status_changed.emit(persona_id, status)

    def stop(self, persona_id: str) -> None:
        if not self.loop:
            return
        bot = self.bots.get(persona_id)
        if bot is not None:
            asyncio.run_coroutine_threadsafe(bot.close(), self.loop)
        elif persona_id in self._futures:
            self._stop_requested(persona_id)

    def _stop_requested(self, persona_id: str) -> None:
        """Stop a character that is still waiting for the loop to start."""
        loop, fut = self.loop, self._futures[persona_id]

        def stop():
            bot = self.bots.get(persona_id)
            if bot is not None:
                asyncio.ensure_future(bot.close())
            elif self._futures.get(persona_id) is fut:
                fut.cancel()
                self._ended(persona_id, loop)
                self.status_changed.emit(persona_id, "stopped")
        loop.call_soon_threadsafe(stop)

    def stop_all(self, wait: float = 0) -> None:
        for pid in list(self.bots):
            self.stop(pid)
        if wait and self.thread:
            self.thread.join(wait)

    def apply_config(self, cfg: AppConfig) -> None:
        with self._lock:
            if self.loop and self.hub:
                self.loop.call_soon_threadsafe(self.hub.apply_config, cfg.model_copy(deep=True))
            elif self.is_running:
                self._new_cfg = cfg.model_copy(deep=True)

    def retry_mcp(self, names: set[str]) -> None:
        """Connect to these MCP servers again now instead of at the next scheduled try."""
        with self._lock:
            if self.loop and self.hub:
                self.loop.call_soon_threadsafe(self.hub.mcp.retry, names)

    def submit(self, coro_factory: Callable[[Hub], Awaitable[Any]]) -> concurrent.futures.Future | None:
        """Run a coroutine on the bots' loop; returns a concurrent Future, or None when nothing is running."""
        if not (self.loop and self.hub):
            return None
        return asyncio.run_coroutine_threadsafe(coro_factory(self.hub), self.loop)


class AsyncJob(QObject):
    """Runs a coroutine on a throwaway thread + loop and reports back on the Qt thread."""
    finished = Signal(object, object)  # result, error

    _alive: set["AsyncJob"] = set()

    def __init__(self, coro_factory: Callable[[], Awaitable[Any]], on_done: Callable[[Any, Any], None]):
        super().__init__()
        self._factory = coro_factory
        self.finished.connect(on_done)
        self.finished.connect(lambda *_: AsyncJob._alive.discard(self))
        AsyncJob._alive.add(self)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            result = asyncio.run(self._factory())
        except Exception as e:  # noqa: BLE001
            self.finished.emit(None, e)
        else:
            self.finished.emit(result, None)


class FutureBridge(QObject):
    """Delivers a concurrent.futures.Future result to a slot on the Qt thread."""
    done = Signal(object, object)

    def __init__(self, fut: concurrent.futures.Future, on_done: Callable[[Any, Any], None], parent=None):
        super().__init__(parent)
        self.done.connect(on_done)
        fut.add_done_callback(self._deliver)

    def _deliver(self, f: concurrent.futures.Future) -> None:
        if f.cancelled():
            self.done.emit(None, RuntimeError("角色已停止，工作被中斷"))
        elif f.exception():
            self.done.emit(None, f.exception())
        else:
            self.done.emit(f.result(), None)
