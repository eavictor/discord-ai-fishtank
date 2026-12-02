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
from store import Store

log = logging.getLogger(__name__)


class BotRunner(QObject):
    status_changed = Signal(str, str)   # persona id, "starting" / "running" / "stopped" / "error: ..."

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

    # ---- state ------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def running_ids(self) -> set[str]:
        return set(self.bots)

    # ---- loop management ---------------------------------------------------
    def _ensure_loop(self, cfg: AppConfig) -> None:
        if self.is_running and self._stopping:
            self.thread.join(15)   # the last character just stopped: let that loop finish before a new one
        if self.is_running:
            return
        self._stopping = False
        ready = threading.Event()
        loop = asyncio.new_event_loop()

        def run():
            asyncio.set_event_loop(loop)
            store, llms = Store(cfg.memory.db_url), LLMPool()
            self.hub = Hub(cfg.model_copy(deep=True), store, llms)
            self.db_url = cfg.memory.db_url
            self.loop = loop
            loop.call_soon(self.hub.start)
            ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    loop.run_until_complete(self.hub.close())
                    loop.run_until_complete(llms.close())
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                finally:
                    store.close()
                    loop.close()
                    self.loop = self.hub = self.db_url = None
                    log.info("所有角色都已停止")

        self.thread = threading.Thread(target=run, daemon=True, name="discord-bots")
        self.thread.start()
        ready.wait()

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
        self._ensure_loop(cfg)
        snapshot = cfg.model_copy(deep=True)
        for p in todo:
            self.bots[p.id] = None
            self.tokens[p.id] = p.discord_token
            self._futures[p.id] = asyncio.run_coroutine_threadsafe(
                self._run(snapshot, snapshot.persona_by_id(p.id)), self.loop)

    async def _run(self, cfg: AppConfig, persona) -> None:
        bot = FishtankBot(self.hub.cfg, persona, self.hub, self._emit)
        self.bots[persona.id] = bot
        try:
            await run_bot(bot, persona.discord_token)
        finally:
            self.bots.pop(persona.id, None)
            self.tokens.pop(persona.id, None)
            self._futures.pop(persona.id, None)
            if not self.bots and self.loop:
                self._stopping = True
                self.loop.stop()   # nothing left running: shut the loop down

    def _emit(self, persona_id: str, status: str) -> None:
        self.status_changed.emit(persona_id, status)

    def stop(self, persona_id: str) -> None:
        if not self.loop:
            return
        bot = self.bots.get(persona_id)
        if bot is not None:
            asyncio.run_coroutine_threadsafe(bot.close(), self.loop)
        elif persona_id in self._futures:
            self._futures[persona_id].cancel()

    def stop_all(self, wait: float = 0) -> None:
        for pid in list(self.bots):
            self.stop(pid)
        if wait and self.thread:
            self.thread.join(wait)

    def apply_config(self, cfg: AppConfig) -> None:
        if self.loop and self.hub:
            self.loop.call_soon_threadsafe(self.hub.apply_config, cfg.model_copy(deep=True))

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
