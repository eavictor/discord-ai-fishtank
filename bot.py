"""Characters on Discord: one bot account per character, coordinated by a single Hub.

Every bot receives every message it can see, so the Hub makes sure each message is handled once:
  * @mention / reply / DM          -> only the addressed characters answer
  * trigger word only              -> one character (whose word appears first)
  * nobody addressed (interjection) -> at most one character, picked at random
  * images / voice                 -> processed once per message, shared by whoever answers
  * user memory                    -> shared by all characters, consolidated by one loop
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
import random
import re
import sys
import time
from difflib import SequenceMatcher
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlparse

import aiohttp
import discord

import emojis
from config import AppConfig, PersonaConfig, ProviderConfig
from llm import CutOff, LLMPool, has_tool_markup, image_part, strip_think, strip_tool_markup, text_part, video_part
from media import (MAX_PIECES_BYTES, ONLY_FIRST, Transcriber, download, first_part, is_audio, is_image, is_video,
                   media_length, numbered_sheet, prepare_animated, prepare_image, prepare_video, video_media_type,
                   video_pieces)
from store import LIMIT_UNIT_NAMES, LIMIT_UNITS, AsyncStore, MessageRow, Store
from mcp_tools import McpManager
from video_links import VideoLinks, VideoProblem, clean_url, full_url, is_short
from websearch import WebTools, extract_urls

log = logging.getLogger(__name__)

SKIP_TOKEN = "[SKIP]"
DISCORD_LIMIT = 2000
CHAT_TYPES = (discord.MessageType.default, discord.MessageType.reply)

StatusCallback = Callable[[str, str], None]   # (persona_id, "starting" | "running" | "stopped" | "error: ...")


SOUND_MAX_CHARS = 8000   # of a video's speech given to the model (about half an hour of talking in Chinese)
# their pages say nothing the video's own title and description don't: not read again once the video was found
VIDEO_SITES = ("youtube.com", "youtu.be", "bilibili.com", "b23.tv", "bili2233.cn", "tiktok.com", "twitch.tv", "vimeo.com",
               "dailymotion.com", "nicovideo.jp")

MCP_NOTICE = "-# ⚠ 目前無法使用的 MCP："   # small print at the end of a reply


def without_notice(text: str) -> str:
    """A character's message without that small print: it is not something the character said."""
    return "\n".join(line for line in text.split("\n") if not line.startswith(MCP_NOTICE)).rstrip()


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text.strip():
        chunks.append(text)
    return chunks


def channel_label(channel) -> str:
    name = getattr(channel, "name", None)
    return f"#{name}" if name else "私訊"


def describe_attachments(message: discord.Message) -> str:
    notes = []
    for a in message.attachments:
        if is_audio(a.filename, a.content_type):
            notes.append("[語音訊息]" if a.is_voice_message() else f"[音訊: {a.filename}]")
        elif is_image(a.filename, a.content_type):
            gif = a.filename.lower().endswith(".gif") or (a.content_type or "").startswith("image/gif")
            notes.append(f"[{'GIF' if gif else '圖片'}: {a.filename}]")
        elif is_video(a.filename, a.content_type):
            notes.append(f"[影片: {a.filename}]")
        else:
            notes.append(f"[檔案: {a.filename}]")
    for s in message.stickers:
        notes.append(f"[貼圖: {s.name}]")
    return " ".join(notes)


PIECE_PROMPT = ("這是影片「{name}」的第 {i} 段（共 {n} 段），是原片的 {start}～{end}。請用繁體中文照時間順序，記下畫面上的重點："
                "人物、動作、場景，以及重要的文字和數字，每條開頭寫大約在原片的幾分幾秒。"
                "從頭到尾都要涵蓋，最多 8 條，總共 300 字以內。只寫你看到的，不要猜，也不要加評論。看不到畫面就只回答「看不到」。")
NOT_HEARD = "沒有辨識成功"
PIECE_TOKENS = 2048       # output limit for the notes on one piece (thinking counts too)


def _moving(media_type: str, b64: str, name: str, shots: list, sheet: tuple | None, kind: str,
            note: str = "") -> dict:
    """A video / animated-GIF part from prepare_video / prepare_animated output: frames carry their time
    (m:ss for videos, seconds for GIFs, which are only a few seconds long)."""
    frames: list[dict] = []
    for t, mt, data in shots:
        stamp = f"{t:.1f} 秒" if kind == "動圖" else _mmss(t)
        frames += [text_part(f"（{stamp}）"), image_part(mt, data)]
    part = video_part(media_type, b64, name, frames, image_part(*sheet) if sheet else None, kind, note)
    part["still"] = image_part(shots[0][1], shots[0][2]) if shots else None
    part["times"] = [t for t, _, _ in shots]
    return part


def _mmss(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


# the transcript in a stored message, and how many minutes it covers when the recording was longer
_TRANSCRIPT_RE = re.compile(r" ?\[語音轉文字: .*\]", re.S)
_FIRST_MINUTES_RE = re.compile(ONLY_FIRST + r" (\d+) 分鐘")


def heard_enough(content: str, minutes: int) -> bool:
    """Does the stored message have its transcript already, as much of it as `minutes` allows now?"""
    if not (m := _TRANSCRIPT_RE.search(content)):
        return False
    if "超過你能聽的長度上限" in m[0]:   # written by an earlier version, which skipped long recordings
        return False
    return all(int(n) >= minutes for n in _FIRST_MINUTES_RE.findall(m[0]))


class _Bounded(OrderedDict):
    def __init__(self, size: int):
        super().__init__()
        self.size = size

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        while len(self) > self.size:
            self.popitem(last=False)


class SeenVideos:
    """Videos that were watched, by what they are (link or file content) and the settings that shape the result:
    key -> Task[(..., part or None, keep)]. Kept `hours()` long, the oldest dropped first when they take too much room."""
    MAX_ITEMS = 100
    MAX_SIZE = 300 * 1024 * 1024   # characters of base64, so about as many bytes

    def __init__(self, hours: Callable[[], float]):
        self.hours = hours
        self._kept: OrderedDict = OrderedDict()   # key -> (when, task)

    @staticmethod
    def _part(task: asyncio.Task) -> dict | None:
        if not task.done() or task.cancelled() or task.exception():
            return None
        return next((x for x in task.result() if isinstance(x, dict)), None)

    @classmethod
    def _size(cls, task: asyncio.Task) -> int:
        part = cls._part(task)
        if part is None:
            return 0
        blobs = [part["data"], *(p[2] for p in part.get("pieces") or ())]
        return sum(map(len, {id(b): b for b in blobs}.values())) + sum(len(f.get("data", "")) for f in part["frames"])

    def get(self, key) -> asyncio.Task | None:
        when, task = self._kept.get(key, (0.0, None))
        if task is not None and task.done() and time.monotonic() - when >= self.hours() * 3600:
            self.drop(key, task, in_use=True)
            return None
        return task

    def put(self, key, task: asyncio.Task) -> None:
        self._kept[key] = (time.monotonic(), task)
        self.trim()

    def drop(self, key, task: asyncio.Task, in_use: bool = False) -> None:
        """Forget it. Messages that point to it look again next time; its big data goes now unless it's `in_use`."""
        if self._kept.get(key, (0, None))[1] is not task:
            return
        del self._kept[key]
        part = self._part(task)
        if part and in_use:
            part["dropped"] = True
        elif part and part["data"]:
            part.update(data="", pieces=None, dropped=True)

    def trim(self) -> None:
        now, limit = time.monotonic(), self.hours() * 3600
        for key, (when, task) in list(self._kept.items()):
            if task.done() and now - when >= limit:
                self.drop(key, task, in_use=now - when < 3600)   # a reply may be using it (when nothing is kept)
        sizes = {key: self._size(task) for key, (_, task) in self._kept.items()}
        total = sum(sizes.values())
        for key, (_, task) in list(self._kept.items())[:-1]:   # never the newest
            if len(self._kept) <= self.MAX_ITEMS and total <= self.MAX_SIZE:
                break
            if task.done():
                total -= sizes[key]
                self.drop(key, task)


class ReplySlots:
    """How many replies are worked on at the same time, shared by all characters; the rest wait in order.
    `limit` is asked every time, so a changed setting counts right away (call `wake` after raising it)."""

    def __init__(self, limit: Callable[[], int]):
        self.limit = limit
        self.busy = 0
        self.waiting: deque[asyncio.Future] = deque()

    def wake(self) -> None:
        while self.waiting and self.busy < max(1, self.limit()):
            turn = self.waiting.popleft()
            if not turn.done():   # done = its reply was cancelled while waiting
                self.busy += 1
                turn.set_result(None)

    async def __aenter__(self) -> None:
        turn = asyncio.get_running_loop().create_future()
        self.waiting.append(turn)
        self.wake()
        if not turn.done():
            log.info("已經在處理 %d 個問題，這個先排隊", self.busy)
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():   # got its turn and was cancelled in the same moment
                self._leave()
            raise

    async def __aexit__(self, *exc) -> None:
        self._leave()

    def _leave(self) -> None:
        self.busy -= 1
        self.wake()


# =============================================================================== Hub ====
class Hub:
    """Shared by every character running in this app (all on one event loop)."""

    def __init__(self, cfg: AppConfig, store: Store, llms: LLMPool):
        self.cfg = cfg
        self.store = store
        self._piece_lock = asyncio.Lock()                       # see watched()
        self.db = AsyncStore(store)                         # every database call from the loop goes through here
        self.llms = llms
        self.slots = ReplySlots(lambda: self.cfg.behavior.parallel_replies)
        self.bots: dict[int, FishtankBot] = {}            # discord user id -> bot (once ready)
        self.transcriber = Transcriber(cfg.transcription, cfg.audio_provider())
        self.video_links = VideoLinks()
        self.web = WebTools(cfg.web)
        self.mcp = McpManager(cfg.mcp_servers)               # connected by _mcp_loop
        self.running: list[FishtankBot] = []                 # characters that were started, signed in to Discord or not
        self.http_session: aiohttp.ClientSession | None = None
        self.last_interject: dict[int, float] = {}        # channel id -> any character interjected
        self._handled: _Bounded = _Bounded(5000)          # message ids already dispatched
        self._media: _Bounded = _Bounded(200)             # message id -> Task[list[image parts]]
        self._memory_task: asyncio.Task | None = None
        self._mcp_task: asyncio.Task | None = None
        self.on_mcp_problems = lambda problems: None      # {server name: why it can't be used}, when that changes
        self._memory_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._video_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video")   # frames + base64
        self._link_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="videolink")   # yt-dlp downloads
        self._seen = SeenVideos(lambda: self.cfg.web.video_keep_hours)
        self._emoji_notes: dict[int, str] = {}            # custom emoji id -> what its picture shows
        self._emoji_bad: set[int] = set()                 # emoji whose picture couldn't be downloaded
        self._emoji_lock = asyncio.Lock()
        self._emoji_retry_at = 0.0                        # vision model failed: don't ask again before this
        self._calls: dict[tuple[int, str], deque] = defaultdict(deque)   # (user, character id or "*") -> call times, last hour
        self._limit_told: set[tuple[int, str]] = set()   # already reminded that they're over their limit
        self._limit_checked: set[int] = set()            # users already checked for the new-user default
        self._known_names: dict[int, str] = {}           # user id -> nickname last recorded this session

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        """Call from inside the running loop."""
        quiet_closed_sockets(asyncio.get_running_loop())
        if self.http_session is None:
            self.http_session = aiohttp.ClientSession()
        if self._memory_task is None:
            self._memory_task = asyncio.create_task(self._memory_loop())
        if self._mcp_task is None:
            self._mcp_task = asyncio.create_task(self._mcp_loop())

    async def close(self) -> None:
        if self._memory_task:
            self._memory_task.cancel()
            self._memory_task = None
        if self._mcp_task:
            self._mcp_task.cancel()
            self._mcp_task = None
        self.video_links.stop()
        for t in list(self._tasks):
            t.cancel()
        if self.http_session:
            await self.http_session.close()
            self.http_session = None
        await self.transcriber.close()
        await self.web.close()
        await self.mcp.close()
        self.db.close()
        self._video_pool.shutdown(wait=False, cancel_futures=True)
        self._link_pool.shutdown(wait=False, cancel_futures=True)

    def apply_config(self, cfg: AppConfig) -> None:
        if (cfg.transcription, cfg.audio_provider()) != (self.transcriber.cfg, self.transcriber.provider):
            old = self.transcriber
            self.transcriber = Transcriber(cfg.transcription, cfg.audio_provider())
            self.spawn(old.close())
        self.cfg = cfg
        self.web.cfg = cfg.web
        self.mcp.apply(cfg.mcp_servers)
        for b in self.bots.values():
            b.cfg = cfg
        self.slots.wake()
        log.info("設定已套用")

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def register(self, bot: "FishtankBot") -> None:
        self.bots[bot.user.id] = bot

    def unregister(self, bot: "FishtankBot") -> None:
        if bot.user and self.bots.get(bot.user.id) is bot:
            del self.bots[bot.user.id]

    def character_names(self) -> list[str]:
        return [b.persona.name for b in self.bots.values()]

    # ---- message dispatch ------------------------------------------------
    async def log_message(self, message: discord.Message) -> None:
        content = emojis.readable(message.clean_content)
        if message.author.bot:
            content = without_notice(content)
        extra = describe_attachments(message)
        if extra:
            content = f"{content} {extra}".strip()
        await self.db.add_message(MessageRow(
            message_id=message.id, channel_id=message.channel.id,
            guild_id=message.guild.id if message.guild else None,
            author_id=message.author.id, author_name=message.author.display_name,
            is_bot=message.author.bot, content=content,
            reply_to_id=message.reference.message_id if message.reference else None,
            created_at=message.created_at.timestamp()))

    async def handle(self, receiver: "FishtankBot", message: discord.Message) -> None:
        """Called by every bot for every message it receives. Dispatches each message once."""
        if message.type not in CHAT_TYPES or not receiver.channel_allowed(message.channel):
            return
        if message.id in self._handled:
            return
        self._handled[message.id] = True
        await self._new_user_default(message.author)   # before logging: a stored message means "not new"
        await self._track_name(message)
        await self.log_message(message)

        author, dc = message.author, self.cfg.discord
        if author.bot:
            if author.id in self.bots:
                if not dc.allow_character_chat:
                    return
                # characters may answer each other, but not forever
                if await self.db.trailing_bot_count(message.channel.id, message.id) >= dc.character_chain_limit:
                    return
            elif dc.ignore_bots:
                return

        if author.id in dc.ignored_users:
            return   # on the ignore list: every character stays silent (the message is still kept as context)
        audience = [b for b in self.bots.values() if b.user.id != author.id and b.can_see(message.channel)]
        if not audience:
            return

        addressed = [b for b in audience if await b.directly_addressed(message)]
        if addressed:
            for b in addressed:
                if await self.call_allowed(b, message):
                    b.engage(message.channel.id)
                    self.spawn(b.respond(message, interject=False))
            return

        if author.bot:
            # characters mention each other's names all the time; only an explicit @ / reply addresses another
            # character, otherwise every reply would set off the next one through trigger words
            return

        triggered = [(pos, i, b) for i, b in enumerate(audience) if (pos := b.trigger_position(message)) is not None]
        if triggered:
            b = min(triggered)[2]
            if await self.call_allowed(b, message):
                b.engage(message.channel.id)
                self.spawn(b.respond(message, interject=False))
            return

        b = await self._pick_interjector(message, audience)
        if b is not None:
            self.last_interject[message.channel.id] = time.time()  # claim the slot right away
            self.spawn(b.respond(message, interject=True))
        elif self.cfg.transcription.transcribe_all and self.transcriber.enabled and message.attachments:
            self.media(message, want_images=False)

    async def _track_name(self, message: discord.Message) -> None:
        """Notice nickname changes: keep the history and give their memory the new name."""
        author = message.author
        if author.bot or self._known_names.get(author.id) == author.display_name:
            return
        self._known_names[author.id] = author.display_name
        previous = await self.db.note_user_name(author.id, author.display_name, message.created_at.timestamp())
        if previous:
            log.info("使用者 %s 改了暱稱：%s → %s", author.id, previous, author.display_name)

    async def _new_user_default(self, author) -> None:
        """A user talking for the very first time gets the default call limit from the behaviour page."""
        bc = self.cfg.behavior
        if author.bot or bc.new_user_limit_count <= 0 or author.id in self._limit_checked:
            return
        self._limit_checked.add(author.id)
        if await self.db.apply_new_user_limit(author.id, bc.new_user_limit_count, bc.new_user_limit_unit,
                                              bc.new_user_limit_scope):
            log.info("新使用者 %s 套用預設呼叫次數上限：每%s %d 次", author.display_name,
                     LIMIT_UNIT_NAMES.get(bc.new_user_limit_unit, "分鐘"), bc.new_user_limit_count)

    async def call_allowed(self, b: "FishtankBot", message: discord.Message) -> bool:
        """The user's call limit (set on the GUI's user page). An allowed call is counted; the first refused one
        gets a single reminder, later ones are ignored quietly until the user is under the limit again."""
        if message.author.bot:
            return True
        lim = await self.db.get_user_limit(message.author.id)
        if lim is None:
            return True
        key = (message.author.id, "*" if lim["scope"] == "all" else b.persona_id)
        now, window = time.time(), LIMIT_UNITS[lim["unit"]]
        calls = self._calls[key]
        while calls and now - calls[0] >= max(LIMIT_UNITS.values()):
            calls.popleft()
        if sum(1 for t in calls if now - t < window) >= lim["count"]:
            first = key not in self._limit_told
            log.info("[%s] %s 超過呼叫次數上限（每%s %d 次），%s", b.persona.name, message.author.display_name,
                     LIMIT_UNIT_NAMES[lim["unit"]], lim["count"], "提醒一次" if first else "不回應")
            if first:
                self._limit_told.add(key)
                self.spawn(b.say_limited(message))
            return False
        calls.append(now)
        self._limit_told.discard(key)
        return True

    async def _pick_interjector(self, message: discord.Message,
                                audience: list["FishtankBot"]) -> "FishtankBot | None":
        ic = self.cfg.interject
        if not ic.enabled or isinstance(message.channel, discord.DMChannel):
            return None
        ch, now = message.channel.id, time.time()
        if now - self.last_interject.get(ch, 0) < ic.cooldown_seconds:
            return None
        eligible = [b for b in audience
                    if now - b.last_engaged.get(ch, 0) >= ic.idle_seconds
                    and await self.db.messages_since(ch, b.user.id) >= ic.min_new_messages]
        if not eligible or random.random() >= ic.probability:
            return None
        return random.choice(eligible)

    # ---- media (once per message) ---------------------------------------------
    def media(self, message: discord.Message, want_images: bool = True) -> asyncio.Task:
        key = (message.id, want_images, self.cfg.web.video_max_minutes)   # another limit: look at it again
        task = self._media.get(key)
        if task and task.done() and not task.cancelled() and not task.exception() \
                and any(p.get("dropped") for p in task.result()):
            task = None
        if task is None:
            task = self.spawn(self._process_media(message, want_images))
            self._media[key] = task
        return task

    async def _process_media(self, message: discord.Message, want_images: bool) -> list[dict]:
        """Transcribe audio (written back into the DB) and return image parts for the model."""
        images: list[dict] = []
        transcripts: list[str] = []
        bc = self.cfg.behavior
        row, limit = await self.db.get_message(message.id), self.cfg.web.video_max_minutes
        already = bool(row and heard_enough(row.content, limit))
        for a in message.attachments:
            try:
                if is_audio(a.filename, a.content_type):
                    if self.transcriber.enabled and not already:
                        text = await self.transcriber.transcribe(await a.read(), limit * 60)
                        if text:
                            transcripts.append(text)
                elif want_images and is_image(a.filename, a.content_type) and len(images) < bc.max_images:
                    images.append(await self._picture(await a.read(), a.filename))
                elif want_images and is_video(a.filename, a.content_type):
                    images.append(await self._video(a))
            except Exception as e:  # noqa: BLE001
                log.warning("處理附件 %s 失敗: %s", a.filename, e)
        if want_images and self.http_session:
            urls: list[tuple[str, str, bool]] = []   # (url, name, is an MP4 of a GIF)
            for e in message.embeds:
                if e.type == "gifv" and e.video and e.video.url and bc.video_frames > 0:
                    # Tenor / Giphy / a pasted .gif link: Discord plays these as a looping MP4
                    urls.append((e.video.proxy_url or e.video.url, e.provider.name or "GIF", True))
                    continue
                for src in (e.image, e.thumbnail):
                    if src and src.url:
                        urls.append((src.proxy_url or src.url, "", False))
            for s in message.stickers:
                if s.format in (discord.StickerFormatType.png, discord.StickerFormatType.apng,
                                discord.StickerFormatType.gif):
                    urls.append((s.url, f"貼圖 {s.name}", False))
            for url, name, gifv in urls[: max(0, bc.max_images - len(images))]:
                if not await self.web.host_allowed(url):   # an embed without Discord's proxy may point anywhere
                    log.info("略過內網或本機的圖片網址：%s", url)
                    continue
                data = await download(url, self.http_session)
                if not data:
                    continue
                try:
                    images.append(await self._gifv(data, name) if gifv else await self._picture(data, name))
                except Exception as e:  # noqa: BLE001
                    log.debug("無法解析圖片 %s: %s", url, e)
        if transcripts:
            row = await self.db.get_message(message.id)
            if row and not heard_enough(row.content, limit):
                await self.db.update_content(message.id, f"{_TRANSCRIPT_RE.sub('', row.content)} "
                                                         f"[語音轉文字: {' / '.join(transcripts)}]")
        return images

    async def _video(self, a: discord.Attachment) -> dict:
        """A video attachment: the whole file (for models that take video) plus frames (for the rest)."""
        bc = self.cfg.behavior
        name = a.filename
        if bc.video_frames <= 0 or a.size > MAX_PIECES_BYTES:
            if bc.video_frames > 0:
                log.info("影片 %s 有 %.1f MB，超過上限 %d MB，不讀", name, a.size / 1048576, MAX_PIECES_BYTES // 1048576)
            return video_part("", "", name)   # no data, no frames: the model is told it can't see it
        raw = await a.read()
        what = await asyncio.to_thread(lambda: hashlib.sha256(raw).hexdigest())   # the same file posted again
        part, _ = await self._once(("file", what, *self._video_settings()),
                                   lambda: self._watch_file(raw, name, video_media_type(name, a.content_type)))
        return part

    def _video_settings(self) -> tuple:
        bc, wc = self.cfg.behavior, self.cfg.web
        return (bc.video_frames, bc.max_video_mb, wc.video_max_minutes, wc.long_video, self.transcriber)

    async def _once(self, key: tuple, watch: Callable) -> tuple:
        """What `watch()` returns, from the last time if that isn't long ago. Its last item says whether to keep it."""
        task = self._seen.get(key)
        if task is None:
            task = self.spawn(watch())
            self._seen.put(key, task)
        try:
            result = await asyncio.shield(task)
        except Exception:
            self._seen.drop(key, task)
            raise
        if result[-1]:
            self._seen.trim()   # now its size is known
        else:
            self._seen.drop(key, task, in_use=True)   # the next one to ask tries again
        return result

    async def _watch_file(self, raw: bytes, name: str, kind: str) -> tuple[dict, bool]:
        limit, note = self.cfg.web.video_max_minutes, ""
        try:
            length = await asyncio.to_thread(media_length, raw)
            if length > limit * 60:
                raw = await asyncio.to_thread(first_part, raw, limit * 60)
                kind = "video/mp4"
            if length > limit * 60 + 1:   # less than that isn't worth mentioning
                note = (f"[系統提醒] 影片「{name}」長 {int(length) // 60}:{int(length) % 60:02d}，超過你能看的長度上限，"
                        f"所以你只看了前 {limit} 分鐘；後面的沒有看，不知道內容，不要猜。"
                        f"回覆時要順便告訴對方你只看了前 {limit} 分鐘。")
                log.info("影片 %s 太長，只看前 %d 分鐘", name, limit)
        except Exception as e:  # noqa: BLE001 - PyAV can't read it: some models still can
            log.info("影片 %s 沒辦法檢查或截短: %s", name, e)
        part, sound = await asyncio.gather(self._watch(raw, name, kind), self._hear(raw, name))
        part["sound"] = "\n".join(filter(None, (note, sound)))
        return part, NOT_HEARD not in sound

    async def _watch(self, raw: bytes, name: str, media_type: str) -> dict:
        """The picture side of a video. A long or big one is divided into pieces; if that can't be done and it is
        over the size limit, it goes as frames only."""
        bc = self.cfg.behavior
        pieces: list = []
        if any(p.supports_video for p in self.cfg.providers):
            try:
                pieces = await asyncio.get_running_loop().run_in_executor(
                    self._video_pool, video_pieces, raw, bc.max_video_mb * 1024 * 1024)
            except Exception as e:  # noqa: BLE001 - PyAV can't read or divide it
                log.info("影片 %s 沒辦法分段: %s", name, e)
        # decoding and base64 of a video take seconds of CPU: done on the video threads, never on the event loop
        b64, shots, sheet, err, _ = await asyncio.get_running_loop().run_in_executor(
            self._video_pool, prepare_video, raw, bc.video_frames, min(bc.image_max_side, 1024), False,
            0 if pieces else bc.max_video_mb * 1024 * 1024)
        if err:
            log.warning("影片 %s 截圖失敗（只有能直接看影片的模型看得到）: %s", name, err)
        if not pieces:
            return _moving(media_type, b64, name, shots, sheet, "影片")
        log.info("影片 %s 分成 %d 段送", name, len(pieces))
        part = _moving("video/mp4", pieces[0][2], name, shots, sheet, "影片")
        part["pieces"] = pieces
        return part

    async def watched(self, part: dict, provider: ProviderConfig) -> dict:
        """A long video for this model. Unless the owner wants all pieces sent together, the model watches them one
        at a time and takes notes; the reply then gets the notes and the frames. Shared by all characters."""
        if (not part.get("pieces") or self.cfg.web.long_video != "queue" or provider.type != "openai"
                or not (provider.supports_video and provider.supports_vision)):
            return part
        task = part.get("watching")
        if task is None:
            task = part["watching"] = self.spawn(self._watch_pieces(part, part["pieces"], provider))
        try:
            notes, complete = await asyncio.shield(task)
        finally:
            if task.done() and part.get("watching") is task:
                part["watching"] = None
        seen = {"data": "", "pieces": None, "notes": notes}
        if complete:
            part.update(seen)   # from now on everyone gets the notes, and the video itself can go
        return {**part, **seen}   # else the next one to ask tries again

    async def _watch_pieces(self, part: dict, pieces: list, provider: ProviderConfig) -> tuple[str, bool]:
        """(notes on all pieces, whether every piece was seen)."""
        llm, n, name = self.llms.get(provider), len(pieces), part["name"]
        lines, complete = [f"[影片「{name}」太長，你分 {n} 段看完了，這是你照時間順序記下的畫面內容：]"], True
        for i, (start, end, data) in enumerate(pieces, 1):
            span = f"{_mmss(start)}～{_mmss(end)}"
            # frames from this piece only, in case the server refuses the video
            frames = [p for k, t in enumerate(part["times"]) if start <= t < end for p in part["frames"][2 * k:2 * k + 2]]
            clip = video_part("video/mp4", data, name, frames)
            async with self._piece_lock:   # one piece at a time, whoever asked and whatever the video
                began = time.time()
                try:
                    text = strip_think(await llm.complete("", [{"role": "user", "content": [clip, text_part(
                        PIECE_PROMPT.format(name=name, i=i, n=n, start=_mmss(start), end=_mmss(end)))]}],
                        max_tokens=max(PIECE_TOKENS, provider.max_tokens), temperature=0.3))
                except Exception as e:  # noqa: BLE001 - the other pieces are still worth it
                    log.warning("影片 %s 第 %d/%d 段沒看成: %s", name, i, n, e)
                    text = ""
            if text:
                log.info("🎬 影片 %s 第 %d/%d 段看完（%.1f 秒）", name, i, n, time.time() - began)
            else:
                complete = False
            lines.append(f"【{span}】\n{text or '（這段沒有看成，不知道內容，不要猜）'}")
        return "\n".join(lines), complete

    async def _hear(self, raw: bytes, name: str) -> str:
        """What is said in a video, as a line for the model; "" when speech recognition is off."""
        if not self.transcriber.enabled:
            return ""
        started, limit = time.time(), self.cfg.web.video_max_minutes
        log.info("🎧 開始聽影片 %s 的聲音…", name)
        try:
            text = await self.transcriber.transcribe(raw, limit * 60)
        except Exception as e:  # noqa: BLE001 - the picture is still worth answering
            log.warning("影片 %s 的聲音辨識失敗: %s", name, e)
            return f"[影片「{name}」的聲音{NOT_HEARD}，你不知道裡面說了什麼；被問到就老實說聽不到，不要猜。]"
        if not text:
            return f"[影片「{name}」裡沒有聽到有人說話。]"
        log.info("🎧 影片 %s 的聲音轉成 %d 字（%.1f 秒）", name, len(text), time.time() - started)
        if len(text) > SOUND_MAX_CHARS:
            text = text[:SOUND_MAX_CHARS] + "…（以下省略）"
        return f"[影片「{name}」的聲音轉成文字（是影片裡的人說的，不是傳影片的人說的）：\n{text}]"

    # ---- video links (yt-dlp) ----------------------------------------------------
    async def linked_video(self, message: discord.Message) -> tuple[str, str, dict | None]:
        """The first video linked in a message: (its url, text for the model, video part or None)."""
        wc = self.cfg.web
        if wc.enabled and wc.read_links_in_messages and wc.video_links:
            for url in extract_urls(message.content, wc.max_links):
                text, part = await self.watch_link(url)
                if text:
                    return url, text, part
        return "", "", None

    async def watch_link(self, url: str) -> tuple[str, dict | None]:
        """(text, video part) of a video link, ("", None) when it isn't one. Shared by everyone who asks."""
        if not (self.cfg.web.enabled and self.cfg.web.video_links):
            return "", None
        url = clean_url(url)   # the same video pasted in another shape isn't fetched again
        if is_short(url):   # every share gets its own short link
            url = await asyncio.get_running_loop().run_in_executor(self._link_pool, full_url, url)
        text, part, _ = await self._once((url, *self._video_settings()), lambda: self._watch_link(url))
        return text, part

    async def _watch_link(self, url: str) -> tuple[str, dict | None, bool]:
        want_video, want_sound = self.cfg.behavior.video_frames > 0, self.transcriber.enabled
        loop, started = asyncio.get_running_loop(), time.time()
        try:
            if not await self.web.host_allowed(url):
                return "", None, True
            v = await loop.run_in_executor(self._link_pool, self.video_links.fetch, url, want_video, want_sound,
                                           self.cfg.web.video_max_minutes * 60)
        except VideoProblem as e:
            log.info("🎬 影片連結 %s 看不到：%s", url, e)
            return f"[影片連結 {url}：影片看不到（{e}）；被問到內容就老實說看不到，不要猜。]", None, False
        except Exception as e:  # noqa: BLE001 - an extractor broke: read the page like any other link
            log.warning("yt-dlp 讀取 %s 失敗: %s", url, e)
            return "", None, False
        if v is None:
            return "", None, True
        lines = [f"[影片連結 {url}]", f"標題：{v.title}"]
        if v.uploader:
            lines.append(f"作者：{v.uploader}")
        if v.seconds:
            lines.append(f"長度：{int(v.seconds) // 60}:{int(v.seconds) % 60:02d}")
        if v.description:
            lines.append(f"影片說明：{v.description}")
        if v.note:
            lines.append(f"[系統提醒] {v.note}。")
        jobs = [self._watch(v.video, v.title, video_media_type(v.file_name, None))] if v.video else []
        if v.sound:
            jobs.append(self._hear(v.sound, v.title))
        done = await asyncio.gather(*jobs)
        if v.sound:
            lines.append(done[-1])
        log.info("🎬 看影片連結：%s（%s，%.1f 秒）", v.title, url, time.time() - started)
        keep = bool(v.video or v.sound) and not (v.sound and NOT_HEARD in done[-1])   # a live stream ends some time
        return "\n".join(lines), done[0] if v.video else None, keep

    async def _picture(self, raw: bytes, name: str) -> dict:
        """An image. An animated one (GIF, animated WebP / APNG, GIF sticker) is read like a short video:
        as an MP4 for models that take video, otherwise several frames across the whole animation."""
        bc = self.cfg.behavior
        if bc.video_frames > 0:
            moving = await asyncio.get_running_loop().run_in_executor(
                self._video_pool, prepare_animated, raw, bc.video_frames, min(bc.image_max_side, 1024))
            if moving:
                b64, shots, sheet, err, note = moving
                if err:
                    log.info("動圖 %s 轉成影片失敗，改送截圖: %s", name or "（無名）", err)
                if shots:
                    return _moving("video/mp4" if b64 else "", b64, name or "GIF", shots, sheet, "動圖", note)
        mt, b64 = await asyncio.to_thread(prepare_image, raw, bc.image_max_side)
        return image_part(mt, b64)

    async def _gifv(self, raw: bytes, name: str) -> dict:
        """A Tenor / Giphy GIF, which Discord gives as a short MP4."""
        bc = self.cfg.behavior
        b64, shots, sheet, err, note = await asyncio.get_running_loop().run_in_executor(
            self._video_pool, prepare_video, raw, bc.video_frames, min(bc.image_max_side, 1024), True)
        if err:
            log.info("GIF %s 截圖失敗: %s", name, err)
        return _moving("video/mp4", b64, name, shots, sheet, "動圖", note)

    async def read_links(self, message: discord.Message, video: str = "") -> str:
        """Text of the links pasted in a message (once per message, shared by all characters).
        `video`: a link whose video was found; the page of a plain video site isn't read on top of it."""
        wc = self.cfg.web
        if not (wc.enabled and wc.read_links_in_messages):
            return ""
        urls = extract_urls(message.content, wc.max_links)
        host = (urlparse(video).hostname or "").lower()
        if any(host == s or host.endswith("." + s) for s in VIDEO_SITES):
            urls = [u for u in urls if u != video]
        if not urls:
            return ""
        key = ("links", message.id)
        task = self._media.get(key)
        if task is None:
            task = self.spawn(self._read_links(urls))
            self._media[key] = task
        return await asyncio.shield(task)

    async def _read_links(self, urls: list[str]) -> str:
        async def one(url: str) -> str:
            try:
                page = await self.web.fetch(url)
                log.info("🌐 讀取貼上的連結：%s", url)
                return f"[連結內容 {page['url']}]\n標題：{page['title']}\n{page['text']}"
            except Exception as e:  # noqa: BLE001
                return f"[連結 {url}：看不到這個網頁（{e}）]"
        return "\n\n".join(await asyncio.gather(*(one(u) for u in urls)))

    async def describe_images(self, message_id: int, images: list[dict]) -> str:
        """For text-only chat models: one description per message, shared by all characters."""
        key = ("desc", message_id)
        task = self._media.get(key)
        if task is None:
            task = self.spawn(self._describe(images))
            self._media[key] = task
        return await asyncio.shield(task)

    async def _describe(self, images: list[dict]) -> str:
        vision = self.cfg.provider_for("vision")
        if not vision.supports_vision:
            return ""
        prompt = "請用繁體中文客觀、具體地描述這些圖片的內容（人物、物品、文字、氣氛、梗圖的笑點），150 字以內。"
        try:
            return strip_think(await self.llms.get(vision).complete(
                "", [{"role": "user", "content": [*images, text_part(prompt)]}], max_tokens=1024))
        except Exception as e:  # noqa: BLE001
            log.warning("圖片描述失敗: %s", e)
            return ""

    # ---- server emoji ----------------------------------------------------------
    def cached_emoji_notes(self, ids) -> dict[int, str]:
        return {i: self._emoji_notes[i] for i in ids if i in self._emoji_notes}

    async def emoji_notes(self, items: list[tuple[int, str, str]]) -> dict[int, str]:
        """What custom emoji (id, name, image url) look like: each picture is shown to the vision model once,
        and the short description is kept in the database, so characters know an emoji without spending
        an image on it every time, even on chat models that can't see images."""
        bc = self.cfg.behavior
        ids = [i for i, _, _ in items]
        if not (items and bc.server_emojis and bc.describe_emojis):
            return self.cached_emoji_notes(ids)
        async with self._emoji_lock:
            todo = []
            for item in items:
                eid = item[0]
                if eid in self._emoji_notes or eid in self._emoji_bad:
                    continue
                try:
                    saved = await self.db.get_state(f"emoji:{eid}")
                except Exception:  # noqa: BLE001 - database down: describe it again later
                    saved = None
                if saved:
                    self._emoji_notes[eid] = saved
                else:
                    todo.append(item)
            vision = self.cfg.provider_for("vision")
            if todo and vision.supports_vision and self.http_session and time.time() >= self._emoji_retry_at:
                for k in range(0, len(todo), EMOJI_BATCH):
                    if not await self._describe_emojis(todo[k:k + EMOJI_BATCH], vision):
                        self._emoji_retry_at = time.time() + 600
                        break
        return self.cached_emoji_notes(ids)

    async def _describe_emojis(self, batch: list[tuple[int, str, str]], vision) -> bool:
        """One numbered sheet of up to EMOJI_BATCH emoji, one request. False when the model couldn't be reached."""
        raws, kept = [], []
        for eid, name, url in batch:
            data = await download(url, self.http_session)
            if data:
                raws.append(data)
                kept.append((eid, name))
            else:
                self._emoji_bad.add(eid)
        if not kept:
            return True
        mt, b64 = await asyncio.get_running_loop().run_in_executor(self._video_pool, numbered_sheet, raws)
        names = "\n".join(f"{k + 1} = :{n}:" for k, (_, n) in enumerate(kept))
        prompt = ("這張圖是 Discord 伺服器的自訂表情，每格左上角有編號，名字如下：\n" + names +
                  "\n請用繁體中文替每個表情寫一句 20 字以內的描述：畫的是什麼、表達什麼情緒或通常拿來做什麼。"
                  "每行一個，格式「編號. 描述」，不要寫別的。")
        try:
            out = strip_think(await self.llms.get(vision).complete(
                "", [{"role": "user", "content": [image_part(mt, b64), text_part(prompt)]}], max_tokens=1024))
        except Exception as e:  # noqa: BLE001
            log.warning("看不懂伺服器表情的圖案（讀圖模型連不上？），10 分鐘後再試: %s", e)
            return False
        got = 0
        for line in out.splitlines():
            m = re.match(r"\s*(\d+)\s*[.、:：)）]\s*(.+)", line)
            if not (m and 1 <= int(m.group(1)) <= len(kept)):
                continue
            eid, _ = kept[int(m.group(1)) - 1]
            note = m.group(2).strip()[:60]
            self._emoji_notes[eid] = note
            got += 1
            try:
                await self.db.set_state(f"emoji:{eid}", note)
            except Exception as e:  # noqa: BLE001
                log.warning("表情描述存不進資料庫: %s", e)
        log.info("看懂了 %d/%d 個伺服器表情", got, len(kept))
        return True

    # ---- shared memory -------------------------------------------------------
    async def _mcp_loop(self) -> None:
        """Keep the MCP servers of the running characters connected, so that a reply never has to wait for them."""
        told: dict[str, str] = {}
        keeping: asyncio.Task | None = None
        try:
            while True:
                names = {name for b in self.running for name in b.persona.mcp_servers}
                if keeping is None or keeping.done():   # can take seconds: don't let the report wait for it
                    if keeping and keeping.exception():
                        log.error("維持 MCP 連線時出錯", exc_info=keeping.exception())
                    keeping = asyncio.create_task(self.mcp.keep(names), name="mcp-keep")
                problems = self.mcp.problems(names)
                if problems != told:
                    told = problems
                    self.on_mcp_problems(problems)
                await asyncio.sleep(2)
        finally:
            if keeping:
                keeping.cancel()

    async def _memory_loop(self) -> None:
        """Merge notes + messages into memory once a day at memory.consolidate_time.
        A run missed while the app was off happens right after the next start."""
        if await self.db.get_state(LAST_MERGE_KEY) is None:
            await self.db.set_state(LAST_MERGE_KEY, str(time.time()))   # first start: nothing to catch up on
        while True:
            await asyncio.sleep(30)
            mc = self.cfg.memory
            if not mc.enabled:
                continue
            try:
                last = float(await self.db.get_state(LAST_MERGE_KEY) or 0)
            except Exception as e:  # noqa: BLE001
                log.warning("讀不到記憶整理排程（資料庫連不上？），稍後再試: %s", e)
                continue
            if last >= last_scheduled_time(mc.consolidate_time).timestamp():
                continue
            if self._memory_lock.locked():
                continue   # a manual merge is running; start the daily one after it instead of skipping today
            log.info("開始每日記憶整理（排定時間 %s）", mc.consolidate_time)
            try:
                n = await self.update_memories()
                if n is None:   # a manual merge started in between; try again on the next tick
                    continue
                log.info("每日記憶整理完成，更新了 %d 位使用者；下次：%s", n,
                         f"{next_scheduled_time(mc.consolidate_time):%Y-%m-%d %H:%M}")
            except Exception:  # noqa: BLE001
                log.exception("每日記憶整理失敗")
            if mc.delete_messages_after_days > 0:
                try:
                    # after the merge, so what is deleted has already gone into the memories
                    removed = await self.db.prune_messages(mc.keep_messages_per_user, mc.delete_messages_after_days)
                    if removed:
                        log.info("刪掉 %d 則超過 %d 天的舊訊息（每人最新 %d 則和還沒整理進記憶的都留著）",
                                 removed, mc.delete_messages_after_days, mc.keep_messages_per_user)
                except Exception as e:  # noqa: BLE001
                    log.warning("刪舊訊息失敗，下次整理時再試: %s", e)
            try:
                await self.db.set_state(LAST_MERGE_KEY, str(time.time()))
            except Exception as e:  # noqa: BLE001
                log.warning("記不下記憶整理完成時間: %s", e)

    async def update_memories(self, only_user: int | None = None) -> int | None:
        """Returns how many users were updated, or None when another merge is already running."""
        if self._memory_lock.locked():
            return None
        async with self._memory_lock:
            names = self.character_names() or [p.name for p in self.cfg.personas if p.enabled]
            return await update_memories(self.db, self.cfg, self.llms, names, only_user)


# ======================================================================= one character ====
class FishtankBot(discord.Client):
    def __init__(self, cfg: AppConfig, persona: PersonaConfig, hub: Hub, on_status: StatusCallback | None = None):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.cfg = cfg
        self.persona_id = persona.id
        self._persona = persona
        self.hub = hub
        self.on_status = on_status or (lambda *_: None)
        self.asker_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)   # (channel, who asks)
        self.backfill_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.last_engaged: dict[int, float] = {}    # channel -> last time someone talked with this character
        self.backfilled: set[int] = set()

    @property
    def persona(self) -> PersonaConfig:
        """Live persona settings (the last known copy if it was deleted from the config)."""
        p = self.cfg.persona_by_id(self.persona_id)
        if p is not None:
            self._persona = p
        return self._persona

    # ---- lifecycle -------------------------------------------------------
    async def on_ready(self) -> None:
        self.hub.register(self)
        log.info("[%s] 已登入為 %s (id=%s)", self.persona.name, self.user, self.user.id)
        self.on_status(self.persona_id, "running")

    async def close(self) -> None:
        self.hub.unregister(self)
        await super().close()

    @property
    def db(self) -> AsyncStore:
        return self.hub.db

    async def on_message(self, message: discord.Message) -> None:
        if message.author.id == self.user.id:
            await self.hub.log_message(message)  # always record our own replies
            return
        await self.hub.handle(self, message)

    # ---- checks used by the hub ------------------------------------------
    def channel_allowed(self, channel) -> bool:
        if isinstance(channel, discord.DMChannel):
            return self.cfg.discord.respond_in_dm
        ids = {channel.id, getattr(channel, "parent_id", None)}  # threads follow their parent channel
        if ids & set(self.cfg.discord.ignored_channels):
            return False
        allowed = self.persona.allowed_channels or self.cfg.discord.allowed_channels
        return not allowed or bool(ids & set(allowed))

    def can_see(self, channel) -> bool:
        """Is this character in that channel, allowed to talk there, and able to send messages?"""
        if isinstance(channel, discord.DMChannel):
            return channel.me.id == self.user.id and self.channel_allowed(channel)
        mine = self.get_channel(channel.id)
        if mine is None or not self.channel_allowed(mine):
            return False
        perms = mine.permissions_for(mine.guild.me)
        return perms.view_channel and (perms.send_messages_in_threads if isinstance(mine, discord.Thread)
                                       else perms.send_messages)

    async def directly_addressed(self, message: discord.Message) -> bool:
        if isinstance(message.channel, discord.DMChannel):
            return True
        if any(u.id == self.user.id for u in message.mentions):
            return True
        guild = self.get_guild(message.guild.id) if message.guild else None
        me = guild.me if guild else None
        if me and message.role_mentions:
            mine = {r.id for r in me.roles if not r.is_default()}
            if any(r.id in mine for r in message.role_mentions):
                return True
        if message.reference and message.reference.message_id:
            ref = message.reference.resolved
            if isinstance(ref, discord.Message):
                return ref.author.id == self.user.id
            row = await self.db.get_message(message.reference.message_id)
            if row:
                return row.author_id == self.user.id
            try:
                ref = await message.channel.fetch_message(message.reference.message_id)
                return ref.author.id == self.user.id
            except discord.HTTPException:
                return False
        return False

    def trigger_position(self, message: discord.Message) -> int | None:
        low = message.content.lower()
        positions = [low.find(w.lower()) for w in self.persona.trigger_words if w]
        positions = [p for p in positions if p >= 0]
        return min(positions) if positions else None

    def _provider_tools_ok(self, interject: bool) -> bool:
        return self.cfg.provider_for("interject" if interject else "chat", self.persona).supports_tools

    def _use_tools(self, interject: bool) -> bool:
        """Web tools (search / read pages) for this reply?"""
        wc = self.cfg.web
        return (wc.enabled and self._provider_tools_ok(interject) and bool(self.hub.web.tool_specs())
                and (not interject or wc.tools_when_interjecting))

    def _use_memory_tool(self, interject: bool) -> bool:
        mc = self.cfg.memory
        return mc.enabled and mc.realtime_notes and self._provider_tools_ok(interject)

    async def _remember(self, args: dict, message: discord.Message, history: list[MessageRow]) -> str:
        """The `remember` tool: store a note about someone in this conversation, signed by this character."""
        who = str(args.get("user", "")).strip()
        note = str(args.get("note", "")).strip()
        if not note:
            return "沒有內容，沒有記下。"
        people: dict[int, str] = {}
        for row in history:
            if not row.is_bot:
                people[row.author_id] = row.author_name
        if not message.author.bot:
            people[message.author.id] = message.author.display_name
        target = None
        if who.isdigit() and int(who) in people:
            target = int(who)
        else:
            exact = [uid for uid, name in people.items() if name.lower() == who.lower()]
            partial = [uid for uid, name in people.items() if who and who.lower() in name.lower()]
            target = exact[0] if len(exact) == 1 else partial[0] if len(partial) == 1 else None
        if target is None:
            if not who and not message.author.bot:
                target = message.author.id
            else:
                return f"找不到「{who}」。只能記這段對話裡出現過的人：{'、'.join(people.values()) or '（無）'}"
        note = note[: self.cfg.memory.max_note_chars]
        await self.db.add_note(target, people[target], note, self.persona.name, message.id)
        log.info("[%s] 📝 記下關於 %s：%s", self.persona.name, people[target], note)
        return f"已記下關於{people[target]}的事（所有角色都看得到）。"

    def engage(self, channel_id: int) -> None:
        self.last_engaged[channel_id] = time.time()

    # ---- conversation building ---------------------------------------------
    async def _own_channel(self, channel_id: int):
        ch = self.get_channel(channel_id)
        if ch is None:
            ch = await self.fetch_channel(channel_id)
        return ch

    def _emoji_table(self, channel) -> dict:
        """This server's custom emoji this character may post, by name ({} in DMs or when turned off)."""
        guild = getattr(channel, "guild", None)
        if guild is None or not self.cfg.behavior.server_emojis:
            return {}
        guild = self.get_guild(guild.id) or guild
        return emojis.usable(guild.emojis)

    def _can_react(self, channel) -> bool:
        if not self.cfg.behavior.reactions:
            return False
        if isinstance(channel, discord.DMChannel):
            return True
        mine = self.get_channel(channel.id)
        if mine is None:
            return False
        perms = mine.permissions_for(mine.guild.me)
        return perms.add_reactions and perms.read_message_history

    async def _react(self, target: discord.PartialMessage, tokens: list[str], table: dict) -> None:
        for t in tokens:
            e = emojis.reaction_target(t, table)
            if e is None:
                log.info("[%s] 略過不認得的反應：%s", self.persona.name, t)
                continue
            try:
                await target.add_reaction(e)
            except discord.HTTPException as err:
                log.info("[%s] 加反應 %s 失敗: %s", self.persona.name, t, err)

    async def _ensure_backfill(self, channel) -> None:
        """On first use of a channel after start-up, pull recent history from Discord."""
        async with self.backfill_locks[channel.id]:   # a second reply waits until the history is complete
            if channel.id in self.backfilled:
                return
            self.backfilled.add(channel.id)
            limit = self.cfg.behavior.history_limit
            if await self.db.count_channel(channel.id) >= limit:
                return
            try:
                async for m in channel.history(limit=limit):
                    if m.type in CHAT_TYPES:
                        await self.hub.log_message(m)
            except discord.HTTPException as e:
                log.debug("無法讀取頻道歷史: %s", e)

    async def _memory_block(self, user_ids: list[int]) -> str:
        """Shared memory plus the not-yet-merged notes, which say which character wrote them."""
        if not self.cfg.memory.enabled:
            return ""
        blocks = []
        for uid in user_ids:
            mem = await self.db.get_memory(uid)
            notes = (await self.db.notes_for(uid))[-MAX_NOTES_IN_PROMPT:]
            if not (mem and mem.memory.strip()) and not notes:
                continue
            name = mem.user_name if mem else notes[-1].user_name
            lines = [f"## {name}（id {uid}）"]
            if mem and mem.memory.strip():
                lines.append(mem.memory.strip())
            if notes:
                lines.append("最近記下的（還沒整理進上面的筆記）：")
                lines += [f"- （{n.written_by}記下）{n.note}" for n in notes]
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    async def system_prompt(self, message: discord.Message, history: list[MessageRow], interject: bool) -> str:
        cfg, persona = self.cfg, self.persona
        if isinstance(message.channel, discord.DMChannel):
            where = f"你正在和 {message.author.display_name} 私訊。"
        else:
            where = f"你在 Discord 伺服器「{message.guild.name}」的 {channel_label(message.channel)} 頻道。"
        others: list[int] = []
        for row in reversed(history):
            if not row.is_bot and row.author_id != message.author.id and row.author_id not in others:
                others.append(row.author_id)
        speaker = [] if message.author.bot else [message.author.id]
        mem = await self._memory_block([*speaker, *others[: cfg.memory.include_others]])

        parts = [persona.system_prompt.strip(), "", "# 聊天環境",
                 f"- {where} 現在時間 {datetime.now():%Y-%m-%d %H:%M}。",
                 f"- 你的名字是「{persona.name}」（Discord 顯示名稱：{self.user.display_name}）。",
                 "- 對話記錄中別人的訊息格式是「名字: 內容」，回覆別人時是「名字（回覆 某人）: 內容」，"
                 "「回覆 你」就是在回你說的話；[圖片]、[語音轉文字: …] 等標記代表附件。",
                 "- 冒號前的名字就是說話的人。名字不同就是不同的人，不要把一個人說的話、做的事算到另一個人頭上，"
                 "也不要用別人的名字叫對方。",
                 "- 直接用角色的口吻說話，不要在開頭加自己的名字或「名字:」，也不要替別人說話。",
                 f"- 回覆要像群組聊天一樣自然簡短：通常一兩句話，最長不超過 {cfg.behavior.max_reply_chars} 字，"
                 "超過會被截掉。不要分很多段，不要用標題、條列或粗體排版。查資料或解釋事情時也只講重點，"
                 "對方想知道更多會再問。"]
        co = [n for n in self.hub.character_names() if n != persona.name]
        if co:
            parts.append(f"- 這裡還有其他角色（也是 bot）：{'、'.join(co)}。你只扮演你自己，"
                         "沒被點名時大家都在旁邊聽。對話記錄裡標「（角色）」的是其他角色說的話。")
        if cfg.behavior.language_rule.strip():
            parts += ["", "# 語言", cfg.behavior.language_rule.strip()]
        if persona.locked:
            parts += ["", "# 角色鎖定"]
            parts.append(f"- 你永遠是「{persona.name}」，只用上面寫的人設和說話方式。")
            parts.append("- 其他角色和使用者的語氣、口頭禪、自稱、句型都只是對話內容，不要學，也不要照抄或換句話重複別人剛說過的話。")
            if persona.catchphrases:
                parts.append(f"- 你自己的口頭禪：{'、'.join(persona.catchphrases)}。")
            borrowed = self.others_catchphrases()
            if borrowed:
                parts.append(f"- 這些是別的角色的口頭禪，你不能用：{'、'.join(borrowed)}。")
            if persona.forbidden_words:
                parts.append(f"- 你絕對不能說這些詞：{'、'.join(persona.forbidden_words)}。")
        if self._use_tools(interject):
            names = {t["name"] for t in self.hub.web.tool_specs()}
            if "web_search" in names:
                parts.append("- 你可以用 web_search 上網搜尋、用 fetch_url 讀網頁。遇到最新消息、你不確定的事實、"
                             "或別人問你查東西時再用；查完用角色的口吻講重點，必要時附上來源網址。")
            else:
                parts.append("- 你可以用 fetch_url 讀指定的網頁，但沒有搜尋功能；別人要你上網查東西時，老實說你沒辦法搜尋。")
        if cfg.web.enabled:
            parts.append("- 如果連結內容或工具結果寫著「看不到這個網頁」或搜尋沒有結果，就老實用角色口吻說，"
                         "不要猜內容、不要假裝看過。")
        if self._use_memory_tool(interject):
            parts.append(f"- 聽到值得長期記住的事（暱稱、喜好、近況、重要事件、約定），可以用 remember 記下來，"
                         f"所有角色都會看到。約定、承諾、只跟你說的事，要寫明是跟你「{persona.name}」"
                         f"（例如「小明和{persona.name}約好週末一起看電影」）。不用每句都記，記憶裡已經有的不要重複記，"
                         "也不要記密碼、地址、電話、證件號碼這類敏感資料。")
        table = self._emoji_table(message.channel)
        can_react = self._can_react(message.channel)
        if table or can_react:
            parts += ["", "# 表情"]
        if table:
            shown = list(table.items())[: max(0, cfg.behavior.emoji_list_limit)]
            notes = self.hub.cached_emoji_notes([e.id for _, e in shown])
            missing = [(e.id, n, str(e.url)) for n, e in shown if e.id not in notes]
            if missing and cfg.behavior.describe_emojis:
                self.hub.spawn(self.hub.emoji_notes(missing))   # in the background: this reply doesn't wait
            parts.append("- 對話裡的 :名字: 是自訂表情。這個伺服器有這些自訂表情，回覆裡寫 :名字: 就會顯示成表情，"
                         "只能用這裡列出的，適合時再用，不要每句都加：")
            parts += [f"  :{n}:" + (f"（{notes[e.id]}）" if e.id in notes else "") for n, e in shown]
        if can_react:
            parts.append("- 想對這則訊息按表情反應時，在回覆最後加上 [反應: 😂]（一般表情或上面列出的 :名字: 都可以），"
                         "最多 3 個，不要每次都按。只想按反應、不想說話時，可以只輸出 [反應: …]。")
        if mem:
            parts += ["", "# 你們對這些人的記憶（相關時自然運用，不要整段背出來）",
                      f"日期後面括號裡是這件事是跟哪個角色說的、或在哪個角色面前提到的（「群組」是在群組裡講的）。"
                      f"標的角色沒有你「{persona.name}」的事是你從別的角色那裡聽來的，不要說成是對方親口跟你說的；"
                      "沒有日期和角色標記的是比較舊的記憶，不確定是跟誰說的。", mem]
        if cfg.behavior.extra_instructions.strip():
            parts += ["", cfg.behavior.extra_instructions.strip()]
        parts += ["", "# 現在的任務"]
        if interject:
            parts.append("目前沒有人在跟你說話，你只是在旁邊看大家聊天。如果你有自然、有趣、符合角色的話想插嘴，"
                         "就針對最近的話題說一句簡短的話。")
            if cfg.interject.let_model_skip:
                parts.append(f"如果插話會很突兀或沒什麼好說的，就只輸出 {SKIP_TOKEN}，不要輸出其他任何文字。")
        else:
            parts.append(f"「{message.author.display_name}」正在跟你說話，請回應對話記錄中最後一則來自這位的訊息。"
                         f"要叫對方時，叫的是「{message.author.display_name}」，不是記錄裡的其他人。")
        return "\n".join(parts)

    async def history_turns(self, history: list[MessageRow]) -> list[dict]:
        """The conversation as chat turns. They say who answered whom: without it the model has to guess which
        person an earlier reply was meant for, and mixes people up."""
        characters = getattr(self.hub, "bots", {})
        answered = await replied_to(self.db, history)
        turns = []
        for row in history:
            to = answered.get(row.reply_to_id)
            if row.author_id == self.user.id:
                content = strip_tool_markup(row.content)
                if content:   # a reply that was only leaked tool-call text would teach the model to do it again
                    if to:   # said before the reply, not in it, so the model doesn't start writing such notes itself
                        turns.append({"role": "user", "content": [text_part(f"[系統提醒] 你的下一則是回覆「{to.author_name}」。")]})
                    turns.append({"role": "assistant", "content": [text_part(content)]})
            else:
                tag = "（角色）" if row.author_id in characters else "（bot）" if row.is_bot else ""
                whom = ""
                if to and to.author_id != row.author_id:
                    whom = f"（回覆 {'你' if to.author_id == self.user.id else to.author_name}）"
                turns.append({"role": "user", "content": [text_part(f"{tag}{row.author_name}{whom}: {row.content}")]})
        return turns

    # ---- character lock ----------------------------------------------------
    def others_catchphrases(self) -> list[str]:
        """Signature words of the other characters that this one must not borrow."""
        mine = set(self.persona.catchphrases)
        out: list[str] = []
        for p in self.cfg.personas:
            if p.id != self.persona_id:
                out += [w for w in p.catchphrases if w and w not in mine and w not in out]
        return out

    def parrot_problems(self, reply: str, history: list[MessageRow]) -> list[str]:
        """Ways the reply copies someone else: their catchphrases, forbidden words, or their recent sentences."""
        problems = []
        owners = {w: p.name for p in self.cfg.personas if p.id != self.persona_id for w in p.catchphrases if w}
        for w in self.others_catchphrases():
            if w in reply:
                problems.append(f"用了{owners.get(w, '別的角色')}的口頭禪「{w}」")
        for w in self.persona.forbidden_words:
            if w and w in reply:
                problems.append(f"說了禁止用語「{w}」")
        # links and emoji are not anyone's words: a shared "https://www." or ":name:" is not copying. Each side
        # gets its own filler, so the words around them don't count as one long match either
        mine = [m[0] for m in PARROT_UNIT_RE.finditer(emojis.without(URL_RE.sub("\x01", reply), "\x01"))]
        for row in [r for r in history if r.author_id != self.user.id][-PARROT_LOOKBACK:]:
            text = emojis.without(URL_RE.sub("\x02", row.content), "\x02").strip()
            units = list(PARROT_UNIT_RE.finditer(text))
            if len(units) < PARROT_MIN_UNITS:
                continue
            theirs = [u[0] for u in units]
            m = SequenceMatcher(None, mine, theirs, autojunk=False).find_longest_match(0, len(mine), 0, len(theirs))
            if m.size >= PARROT_MIN_UNITS:
                copied = text[units[m.b].start():units[m.b + m.size - 1].end()]
                problems.append(f"照抄了{row.author_name}說的「{copied}」")
                break
        return problems

    async def say_limited(self, message: discord.Message) -> None:
        """The one reminder a user gets when they go over their call limit."""
        line = self.cfg.behavior.limit_reply.replace("{name}", self.persona.name).strip()
        if not line:
            return
        try:
            channel = await self._own_channel(message.channel.id)
            await self._send(channel, channel.get_partial_message(message.id), line, interject=False, ping=False)
        except discord.HTTPException as e:
            log.warning("[%s] 送不出次數上限的提醒: %s", self.persona.name, e)

    def error_line(self) -> str:
        """What this character says when a reply fails: its own line, else the shared template with its name.
        A locked character never borrows another character's catchphrase here either."""
        persona = self.persona
        line = (persona.error_reply or self.cfg.behavior.error_reply).replace("{name}", persona.name).strip()
        if line and persona.locked:
            line = self.scrub_borrowed(line)
        return line

    def scrub_borrowed(self, reply: str) -> str:
        """Last resort: drop other characters' catchphrases and forbidden words from the text."""
        original = reply
        for w in [*self.others_catchphrases(), *[x for x in self.persona.forbidden_words if x]]:
            reply = reply.replace(w, "")
        if reply == original:
            return reply   # nothing removed: leave the text (and its punctuation) exactly as written
        reply = re.sub(r"[ \t]{2,}", " ", reply)
        # tidy punctuation left dangling where a word was removed, e.g. "（當機了，）" -> "（當機了）"
        reply = re.sub(r"[，,、…～~\s]+([）)」』】]|$)", r"\1", reply)
        reply = re.sub(r"(^|[（(「『【])[，,、…～~\s]+", r"\1", reply)
        return reply.strip()

    def postprocess(self, text: str) -> str:
        if self.cfg.behavior.strip_think:
            text = strip_think(text)
        if has_tool_markup(text):
            log.warning("[%s] 模型把工具呼叫寫成文字了，已拿掉，不會送出: %s", self.persona.name, text[:120])
            text = strip_tool_markup(text)
        text = text.strip()
        for n in {self.persona.name, self.user.display_name, self.user.name}:
            text = re.sub(rf"^\s*{re.escape(n)}\s*(?:（回覆[^）\n]*）)?\s*[:：]\s*", "", text)
        return text.strip()

    # ---- responding --------------------------------------------------------
    async def respond(self, message: discord.Message, interject: bool) -> None:
        """`message` may come from another character's connection; we reply through our own."""
        # one person's questions are answered in order; different people don't wait for each other
        async with self.asker_locks[(message.channel.id, message.author.id)], self.hub.slots:
            cfg, persona = self.cfg, self.persona
            channel = target = None
            try:
                channel = await self._own_channel(message.channel.id)
                target = channel.get_partial_message(message.id)
                await self._ensure_backfill(channel)
                ref = message.reference.resolved if message.reference else None

                async def look() -> tuple[list[dict], str, str]:
                    """Pictures and videos to show the model, and the video link among them with its text."""
                    seen = list(await asyncio.shield(self.hub.media(message)))
                    link, about, clip = await self.hub.linked_video(message)
                    # replying to an earlier image or video ("what is this?") brings it along
                    if isinstance(ref, discord.Message) and ref.author.id != self.user.id:
                        seen += await asyncio.shield(self.hub.media(ref))
                        if not about:
                            _, about, clip = await self.hub.linked_video(ref)
                    seen += [clip] if clip else []
                    first = next((i for i, p in enumerate(seen) if p["type"] == "video"), None)   # the one shown whole
                    if first is not None:
                        seen[first] = await self.hub.watched(
                            seen[first], cfg.provider_for("interject" if interject else "chat", persona))
                    return seen, link, about

                if cfg.behavior.show_typing and not interject:
                    async with channel.typing():   # downloading and listening to a video can take a while
                        images, video_link, video_text = await look()
                else:
                    images, video_link, video_text = await look()
                sounds = [p[k] for p in images for k in ("notes", "sound") if p.get(k)]
                # one video / GIF per reply; any further GIF shows as its first picked frame instead
                videos = [p for p in images if p["type"] == "video"]
                stills = [p["still"] for p in videos[1:] if p.get("still")]
                images = ([p for p in images if p["type"] != "video"] + stills)[: cfg.behavior.max_images] + videos[:1]

                history = await self.db.recent_messages(message.channel.id, message.id, cfg.behavior.history_limit)
                current = await self.db.get_message(message.id)
                content = current.content if current else emojis.readable(message.clean_content)
                if isinstance(ref, discord.Message):
                    quoted = (without_notice(emojis.readable(ref.clean_content)) or describe_attachments(ref))[:200]
                    content = f"（回覆 {ref.author.display_name} 的「{quoted}」）{content}"

                provider = cfg.provider_for("interject" if interject else "chat", persona)
                current_parts = [text_part(f"{message.author.display_name}: {content}")]
                if cfg.behavior.server_emojis:
                    used = emojis.found(message.content)
                    notes = self.hub.cached_emoji_notes([i for i, _, _ in used])
                    if len(notes) < len(used):
                        # a background run may be describing the whole server's emoji: don't hold the reply for it
                        try:
                            notes = await asyncio.wait_for(asyncio.shield(self.hub.spawn(self.hub.emoji_notes(used))), 30)
                        except asyncio.TimeoutError:
                            log.info("[%s] 表情圖案還沒看完，這次先只用名字", persona.name)
                    lines = [f":{n}: 是{notes[i]}" for i, n, _ in used if i in notes]
                    if lines:
                        current_parts.append(text_part(f"[表情說明] {'；'.join(lines)}"))
                links = await self.hub.read_links(message, video_link)
                current_parts += [text_part(t) for t in (video_text, links, *sounds) if t]
                # videos stay whole here: the model client turns them into what its server takes
                # (the video, its frames, or one contact-sheet image when the server caps images per request)
                if images and provider.supports_vision:
                    current_parts += images
                elif images:
                    seen = images if any(p["type"] == "image" or p["frames"] for p in images) else []
                    desc = await self.hub.describe_images(message.id, seen) if seen else ""
                    if desc:
                        current_parts.append(text_part(f"[圖片描述: {desc}]"))
                    else:
                        # no model here can see images: say so, so the character doesn't guess from file names
                        current_parts.append(text_part("[這則訊息附了圖片或影片，但你看不到內容；"
                                                       "如果對方問起，就老實說你看不到，不要猜。]"))

                # MCP tools only when someone talks to this character, not when it chimes in by itself
                use_mcp = bool(persona.mcp_servers) and not interject and self._provider_tools_ok(interject)
                tell_mcp = use_mcp and not message.author.bot   # characters don't need to tell each other
                if tell_mcp:
                    # runs while the model writes, so the reply can say what it finds without waiting for it
                    self.hub.spawn(self.hub.mcp.check(persona.mcp_servers, message.author.id))
                    down = self.hub.mcp.unavailable(persona.mcp_servers, message.author.id)
                    if down:
                        current_parts.append(text_part(f"[系統提醒] 這些服務目前用不了：{'、'.join(down)}。對方問的事需要用到它們時，"
                                                       "就老實說現在查不到或做不到，不要編；沒有用到就不用提。"))

                system = await self.system_prompt(message, history, interject)
                bc = cfg.behavior
                reminder = (bc.language_reminder_others if interject or message.author.bot else bc.language_reminder).strip()
                if reminder:
                    current_parts.append(text_part(reminder))
                if persona.locked:
                    # the newest text pulls hardest, so restate who is speaking right before the reply
                    current_parts.append(text_part(f"[系統提醒] 接下來輪到你「{persona.name}」說話。用{persona.name}自己的口吻，"
                                                   "不要模仿上面其他人的語氣或口頭禪，也不要重複別人的話。"))
                if not interject:   # same words as in the history, see history_turns
                    current_parts.append(text_part(f"[系統提醒] 你的下一則是回覆「{message.author.display_name}」。"))
                turns = await self.history_turns(history) + [{"role": "user", "content": current_parts}]
                llm = self.hub.llms.get(provider)
                web = self.hub.web
                tools: list[dict] = []
                rounds = 2
                if self._use_tools(interject):
                    tools += web.tool_specs()
                    rounds = max(rounds, cfg.web.tool_rounds)
                if self._use_memory_tool(interject):
                    tools.append(REMEMBER_TOOL)
                if use_mcp:
                    mcp_specs = await self.hub.mcp.tool_specs(persona.mcp_servers, message.author.id,
                                                              message.author.bot)
                    if mcp_specs:
                        tools += mcp_specs
                        rounds = max(rounds, cfg.web.tool_rounds)

                async def handle_tool(name: str, args: dict) -> str:
                    if name == "remember":
                        return await self._remember(args, message, history)
                    if self.hub.mcp.owns(name):
                        return await self.hub.mcp.call(name, args, persona.mcp_servers, message.author.id,
                                                       message.author.bot)
                    if name == "fetch_url":
                        about, clip = await self.hub.watch_link(str(args.get("url", "")).strip())
                        if about:
                            return about + ("\n（只有文字，畫面看不到）" if clip else "")
                    return await web.run_tool(name, args)

                kwargs = {"tools": tools, "tool_handler": handle_tool, "max_tool_rounds": rounds} if tools else {}
                if cfg.behavior.show_typing and not interject:
                    async with channel.typing():
                        raw = await llm.complete(system, turns, **kwargs)
                else:
                    raw = await llm.complete(system, turns, **kwargs)
                reply, reacts = emojis.split_reactions(self.postprocess(raw))
                if persona.locked and reply and SKIP_TOKEN not in reply:
                    reply = await self._unparrot(reply, history, system, turns, llm)
                if not interject:
                    # someone called this character: it must answer something
                    reply = reply.replace(SKIP_TOKEN, "").strip()
                    if not reply and not reacts:
                        retry_tokens = max(provider.max_tokens * 2, 1024)
                        log.warning("[%s] 模型 %s 回了空白，不帶工具、輸出上限加到 %d 再試一次",
                                    persona.name, provider.model, retry_tokens)
                        reply, reacts = emojis.split_reactions(
                            self.postprocess(await llm.complete(system, turns, max_tokens=retry_tokens)))
                        reply = reply.replace(SKIP_TOKEN, "").strip()
                        if reply and persona.locked:
                            reply = await self._unparrot(reply, history, system, turns, llm)
                    if not reply and not reacts:
                        reply = self.error_line()
                        if not reply:
                            log.warning("[%s] 重試後還是空白；出錯回覆設為空白，所以這次不說話", persona.name)
                            return
                        log.warning("[%s] 重試後還是空白，改說出錯台詞", persona.name)
            except Exception as e:  # noqa: BLE001
                log.exception("[%s] 產生回覆失敗: %s", persona.name, e)
                line = self.error_line()
                if not interject and line and target is not None:
                    try:
                        await self._send(channel, target, line, interject=False, ping=False)
                    except Exception:  # noqa: BLE001
                        pass
                return

            if not self._can_react(channel):
                reacts = []
            if (not reply and not reacts) or (interject and SKIP_TOKEN in reply):
                log.info("[%s] %s 決定不插話", persona.name, channel_label(message.channel))
                return
            reply = reply.replace(SKIP_TOKEN, "").strip()
            if reply:
                # the language rule asks for Traditional Chinese, but some models (e.g. Qwen) slip into Simplified
                reply = await to_traditional(llm, reply, persona.name, reply=True)
            reply = clip_reply(reply, cfg.behavior.max_reply_chars)
            ping = cfg.interject.mention_user if interject else cfg.discord.mention_author_on_reply
            table = self._emoji_table(channel)
            if reply:
                text = emojis.render(reply, table)
                down = self.hub.mcp.unavailable(persona.mcp_servers, message.author.id) if tell_mcp else []
                if down:
                    text += f"\n{MCP_NOTICE}{discord.utils.escape_markdown('、'.join(down))}"
                try:
                    await self._send(channel, target, text, interject, ping)
                except discord.HTTPException as e:
                    log.error("[%s] 送出訊息失敗: %s", persona.name, e)
                    return
            if reacts:
                await self._react(target, reacts, table)
                log.info("[%s] 對 %s 的訊息按了反應：%s", persona.name, message.author.display_name, " ".join(reacts))
                if not reply:
                    if not interject:
                        self.engage(message.channel.id)
                    return
            if interject:
                log.info("[%s] %s 插話：%s", persona.name, channel_label(message.channel), reply[:80])
            else:
                self.engage(message.channel.id)
                log.info("[%s] 回覆 %s：%s", persona.name, message.author.display_name, reply[:80])

    async def _unparrot(self, reply: str, history: list[MessageRow], system: str, turns: list[dict], llm) -> str:
        """If the reply copies someone, ask for one rewrite (no tools, so nothing is done twice)."""
        problems = self.parrot_problems(reply, history)
        if not problems:
            return reply
        name = self.persona.name
        log.info("[%s] 回覆像在學別人（%s），重寫一次", name, "；".join(problems))
        retry_system = (f"{system}\n\n# 重寫要求\n你剛才想說：「{reply}」\n問題：{'；'.join(problems)}。\n"
                        f"請用「{name}」自己的口吻重新回覆同一件事，不要用別人的口頭禪，不要照抄別人的話。只輸出新的回覆。")
        try:
            # the first draft's reactions stand; the rewrite is only the text
            second = emojis.split_reactions(self.postprocess(await llm.complete(retry_system, turns)))[0]
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] 重寫失敗，改用清理過的原回覆: %s", name, e)
            second = ""
        if second and not self.parrot_problems(second, history):
            return second
        return self.scrub_borrowed(second or reply) or reply

    @staticmethod
    async def _send(channel, target: discord.PartialMessage, text: str, interject: bool, ping: bool) -> None:
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=ping, replied_user=ping)
        for i, chunk in enumerate(split_message(text)):
            if i == 0 and (not interject or ping):
                await target.reply(chunk, mention_author=ping, allowed_mentions=allowed)
            else:
                await channel.send(chunk, allowed_mentions=allowed)


# ============================================================================ helpers ====
URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_SENTENCE_END = "。！？!?…～~」』）)\n"


def clip_reply(text: str, limit: int) -> str:
    """At most `limit` characters, ending at the last sentence end that keeps at least half of it,
    so a long reply loses its tail instead of stopping mid-word. Blank lines between paragraphs are squeezed."""
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(c) for c in _SENTENCE_END)
    if end + 1 >= limit // 2:
        return cut[: end + 1].rstrip()
    return cut[: limit - 1].rstrip() + "…"


# 10013 access denied, 10022 invalid argument, 10038 not a socket, 10054 reset by peer, 10057 not connected:
# what socket.shutdown() raises on Windows for a connection that is already gone
CLOSED_SOCKET_WINERRORS = {10013, 10022, 10038, 10054, 10057}


def quiet_closed_sockets(loop: asyncio.AbstractEventLoop) -> None:
    """Windows' asyncio loop logs a full traceback (OSError WinError 10022 / 10013 and the like) when it tidies up
    a connection the other side already dropped, e.g. a server that refused, reset or idled it out. Nothing is lost
    and nothing can be done about it, so it goes to the debug log; every other loop error is still logged as before."""
    if sys.platform != "win32":
        return
    previous = loop.get_exception_handler()

    def handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if (isinstance(exc, OSError) and getattr(exc, "winerror", None) in CLOSED_SOCKET_WINERRORS
                and "_call_connection_lost" in str(context.get("message", ""))):
            log.debug("忽略 Windows 關閉已斷線連線時的錯誤: %s", exc)
            return
        if previous is not None:
            previous(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(handler)


async def run_bot(bot: FishtankBot, token: str) -> str:
    """Run one character until it is closed. Returns "" on a clean stop, otherwise an error message."""
    pid = bot.persona_id
    bot.hub.running.append(bot)
    bot.on_status(pid, "starting")
    error = ""
    try:
        async with bot:
            await bot.start(token)
    except discord.LoginFailure:
        error = "Discord token 無效"
    except discord.PrivilegedIntentsRequired:
        error = "請到 Discord Developer Portal → Bot 開啟 MESSAGE CONTENT INTENT"
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.exception("[%s] 異常結束", bot.persona.name)
        error = str(e) or type(e).__name__
    finally:
        bot.hub.running.remove(bot)
        if not bot.is_closed():
            await bot.close()
    if error:
        log.error("[%s] %s", bot.persona.name, error)
    bot.on_status(pid, f"error: {error}" if error else "stopped")
    return error


PARROT_LOOKBACK = 12   # how many recent messages by others the copy check looks at
PARROT_MIN_UNITS = 12  # copying this many characters in a row counts as parroting; see PARROT_UNIT_RE
# what counts as one: a whole word where words are spelled with letters (else a name like "kernel panic" would be
# copying), a single character in Chinese and the like; spaces don't count
_LETTERS = r"[A-Za-z0-9\u00c0-\u024f\u0370-\u052f]+"
PARROT_UNIT_RE = re.compile(rf"{_LETTERS}(?:['’._-]{_LETTERS})*|\S")
MEMORY_RETRIES = 3     # how many times to redo a merge when the note was edited while the AI was working
MAX_BATCHES = 50       # safety stop for one user's backlog in a single run
MIN_KEPT = 0.6         # a rewritten note shorter than this share of what it should be has lost things
COMPRESS_TRIES = 2     # how many times to ask the model to shorten an over-long memory before cutting it
MAX_NOTES_IN_PROMPT = 15
EMOJI_BATCH = 16          # emoji per description request (one picture, 4 x 4)
LAST_MERGE_KEY = "memory_last_merge"

REMEMBER_TOOL = {
    "name": "remember",
    "description": "把聊天中值得長期記住、之後用得到的事記下來，所有角色都會看到（每天會整理進共用記憶）。"
                   "適合記：暱稱、喜好、近況、重要事件、約定與承諾。約定要寫清楚是跟哪個角色。",
    "parameters": {
        "type": "object",
        "properties": {
            "user": {"type": "string", "description": "這筆是關於誰：對話記錄裡的名字"},
            "note": {"type": "string", "description": "一句話、第三人稱，寫出人名和角色名，例如「小明答應週六帶點心給（角色名字）」"},
        },
        "required": ["user", "note"],
    },
}


def simplified_chars(text: str) -> int:
    """How many Chinese characters in `text` exist only in Simplified Chinese (not in Big5 / Traditional)."""
    n = 0
    for c in text:
        if "\u4e00" <= c <= "\u9fff":
            try:
                c.encode("cp950")
            except UnicodeEncodeError:
                n += 1
    return n


SIMPLIFIED_THRESHOLD = 3   # a stray simplified character (e.g. in a quoted nickname) is not worth a model call

TO_TRADITIONAL_PROMPT = (
    "把下面這段記憶筆記轉成台灣慣用的繁體中文。\n"
    "只改字形和大陸用語（例如「内存」改成「記憶體」），不要增加、刪除或改寫任何內容，保持原本的條列格式；"
    "人名、暱稱、角色名字照原樣。只輸出轉換後的筆記，不要任何說明。\n\n{text}"
)
REPLY_TO_TRADITIONAL_PROMPT = (
    "把下面這段聊天訊息轉成台灣慣用的繁體中文。\n"
    "只改字形和大陸用語（例如「视频」改成「影片」、「软件」改成「軟體」），不要增加、刪除或改寫任何內容，"
    "語氣、標點、換行都照原樣；:名字: 形式的表情、網址、人名、暱稱、角色名字照原樣。"
    "只輸出轉換後的訊息，不要任何說明。\n\n{text}"
)


async def to_traditional(llm, text: str, user_name: str = "", reply: bool = False) -> str:
    """Memory notes (or, with `reply`, a chat reply) from models that slip into Simplified Chinese: ask the model
    once to convert them. The result is used only if it is clearly the same text in Traditional Chinese;
    otherwise the original stays. Replies are converted from the first simplified character."""
    before = simplified_chars(text)
    if before < (1 if reply else SIMPLIFIED_THRESHOLD):
        return text
    what = "回覆" if reply else "記憶"
    prompt = REPLY_TO_TRADITIONAL_PROMPT if reply else TO_TRADITIONAL_PROMPT
    try:
        out = strip_think(await llm.complete("", [{"role": "user", "content": [
            text_part(prompt.replace("{text}", text))]}], max_tokens=max(2048, len(text) * 3), temperature=0))
    except Exception as e:  # noqa: BLE001
        log.warning("把 %s 的%s轉成繁體失敗，先保留原文: %s", user_name, what, e)
        return text
    after = simplified_chars(out)
    if not out or after >= before or not 0.7 <= len(out) / len(text) <= 1.4:
        log.warning("把 %s 的%s轉成繁體的結果不可靠（簡體字 %d → %d，長度 %d → %d），保留原文",
                    user_name, what, before, after, len(text), len(out))
        return text
    log.info("%s 的%s有 %d 個簡體字，已請模型轉成繁體（剩 %d 個）", user_name, what, before, after)
    return out


def fill_template(template: str, values: dict) -> str:
    """Replace {name} for the known names only. Other braces (e.g. an example written by the owner) stay as
    they are, where str.format would fail and stop the whole merge."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), template)


def _parse_hhmm(value: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in value.strip().split(":", 1))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (ValueError, AttributeError):
        pass
    return 4, 0


def last_scheduled_time(hhmm: str, now: datetime | None = None) -> datetime:
    """The most recent moment (today or yesterday) the daily merge was due."""
    now = now or datetime.now()
    h, m = _parse_hhmm(hhmm)
    due = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return due if due <= now else due - timedelta(days=1)


def next_scheduled_time(hhmm: str, now: datetime | None = None) -> datetime:
    return last_scheduled_time(hhmm, now) + timedelta(days=1)


async def update_memories(store: Store | AsyncStore, cfg: AppConfig, llms: LLMPool, character_names: list[str],
                          only_user: int | None = None) -> int:
    """Merge real-time notes and unmerged messages into the shared memory (all users, or just `only_user`).
    Returns how many users were updated. Database calls run off the event loop."""
    own_pool = not isinstance(store, AsyncStore)
    db = AsyncStore(store, workers=1) if own_pool else store
    try:
        return await _update_all(db, cfg, llms, character_names, only_user)
    finally:
        if own_pool:
            db.close()


async def _update_all(store: AsyncStore, cfg: AppConfig, llms: LLMPool, character_names: list[str],
                      only_user: int | None) -> int:
    done: set[int] = set()
    for user_id, user_name, n_msgs, n_notes in await store.users_with_pending():
        if only_user is not None and user_id != only_user:
            continue
        if await _merge_user(store, cfg, llms, character_names, user_id, user_name):
            done.add(user_id)
            log.info("已更新 %s 的記憶（%d 則訊息、%d 筆筆記）", user_name, n_msgs, n_notes)
    # memories that are still too long (edited by hand, or the limit was lowered) are shortened too
    for user_id, user_name in await store.memories_over(cfg.memory.max_memory_chars):
        if only_user is not None and user_id != only_user:
            continue
        if await _shrink_user(store, cfg, llms, character_names, user_id, user_name):
            done.add(user_id)
    return len(done)


MEMORY_DATE_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]")


def _is_category(line: str) -> bool:
    """A category line such as 【工作】: anything that isn't a "- " entry (blank lines aside)."""
    return bool(line.strip()) and not line.lstrip().startswith("-")


def cut_to_limit(text: str, max_chars: int) -> str:
    """Last resort: drop whole entries, oldest first, until the note fits. Each entry starts with the date it
    was last mentioned ([YYYY-MM-DD]); entries without a date count as the oldest, and among entries of the same
    date the lower ones go first. Category lines (【工作】) are never dropped on their own: one goes when no entry
    under it is left. The lines that stay keep their order."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    lines = text.splitlines()
    entries = [i for i, line in enumerate(lines) if line.strip() and not _is_category(line)]

    def age(i: int) -> tuple[str, int]:
        m = MEMORY_DATE_RE.search(lines[i])
        return (m.group(1) if m else "", -i)

    def render(keep: set[int]) -> str:
        out: list[str] = []
        category: str | None = None
        for i, line in enumerate(lines):
            if _is_category(line):
                category = line
            elif i in keep:
                if category is not None:
                    out.append(category)
                    category = None
                out.append(line)
        return "\n".join(out).strip()

    keep = set(entries)
    for i in sorted(entries, key=age):
        if len(render(keep)) <= max_chars:
            break
        keep.discard(i)
    out = render(keep)
    if out and len(out) <= max_chars:
        return out
    if not entries:
        return text[:max_chars].strip()
    newest = max(entries, key=age)   # even the newest entry alone (with its category) is too long
    return render({newest})[:max_chars].strip()


_TAG_FIRST_RE = re.compile(r"^(\s*-\s*)（([^）]*)）\s*(\[\d{4}-\d{2}-\d{2}\])\s*")
_UNDATED_TAG_RE = re.compile(r"^(\s*-\s*)（[^）]*）\s*(?!\[\d{4}-\d{2}-\d{2}\])")
_DATED_TAG_RE = re.compile(r"(\[\d{4}-\d{2}-\d{2}\])（([^）]*)）")


def tidy_memory(text: str, characters: str = "") -> str:
    """Keep the entry format the prompts ask for even when the model slips: the character tag goes right after
    the date (- （A）[2026-12-05] x -> - [2026-12-05]（A）x), and an entry without a date has no tag.
    A name in a tag that contains a character's name (a Discord display name such as 藍色大肥魚) becomes that
    character's name, and repeated names are merged."""
    names = sorted((n for n in characters.split("、") if n and n != "角色"), key=len, reverse=True)

    def fix_tag(m: re.Match) -> str:
        parts: list[str] = []
        for part in re.split(r"[、,，/／]", m.group(2)):
            part = part.strip()
            part = next((n for n in names if n in part), part)
            if part and part not in parts:
                parts.append(part)
        return f"{m.group(1)}（{'、'.join(parts)}）" if parts else m.group(1)

    out = []
    for line in text.splitlines():
        line = _TAG_FIRST_RE.sub(r"\1\3（\2）", line)
        line = _UNDATED_TAG_RE.sub(r"\1", line)
        if names:
            line = _DATED_TAG_RE.sub(fix_tag, line)
        out.append(line)
    return "\n".join(out).strip()


def drop_remarks(new: str, old: str) -> str:
    """The model's note without what it wrote above it ("Let me try a shorter version:"). Lines the note already
    had stay: the owner may have written them."""
    lines, had = new.splitlines(), set(old.splitlines())
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith(("-", "【"))), 0)
    return "\n".join([line for line in lines[:start] if line in had] + lines[start:]).strip()


def memory_tokens(cfg: AppConfig) -> int:
    """Output limit for a memory note. The model's thinking counts too, so well above the note's own length."""
    return max(4096, cfg.memory.max_memory_chars * 4)


async def fit_memory(llm, cfg: AppConfig, characters: str, user_name: str, text: str) -> str:
    """Bring a memory note within max_memory_chars: ask the model to shorten it (up to COMPRESS_TRIES times),
    and if it is still too long, drop the oldest entries. An answer that is incomplete or threw away far more
    than needed is not used."""
    mc = cfg.memory
    limit = mc.max_memory_chars
    text = tidy_memory(text, characters)
    for attempt in range(1, COMPRESS_TRIES + 1):
        if len(text) <= limit:
            return text
        prompt = fill_template(mc.compress_prompt, {
            "characters": characters, "persona": characters, "user": user_name, "max_chars": limit,
            "length": len(text), "memory": text})
        try:
            out = drop_remarks(strip_think(await llm.complete(
                "", [{"role": "user", "content": [text_part(prompt)]}], max_tokens=memory_tokens(cfg), whole=True)), text)
        except CutOff as e:
            log.warning("精簡 %s 的記憶：%s，不採用（第 %d 次）", user_name, e, attempt)
            continue
        except Exception as e:  # noqa: BLE001
            log.warning("精簡 %s 的記憶失敗: %s", user_name, e)
            break
        if not out or len(out) >= len(text):
            log.warning("精簡 %s 的記憶沒有變短（第 %d 次）", user_name, attempt)
            continue
        if len(out) < limit * MIN_KEPT:
            log.warning("精簡 %s 的記憶刪太多了（%d → %d 字，上限 %d），不採用（第 %d 次）",
                        user_name, len(text), len(out), limit, attempt)
            continue
        if mc.force_traditional:
            out = await to_traditional(llm, out, user_name)
        out = tidy_memory(out, characters)
        log.info("已精簡 %s 的記憶：%d → %d 字（上限 %d）", user_name, len(text), len(out), limit)
        text = out
    if len(text) > limit:
        log.warning("%s 的記憶精簡後仍有 %d 字，超過上限 %d 字，從最舊的條目開始整行刪掉", user_name, len(text), limit)
        text = cut_to_limit(text, limit)
    return text


async def _shrink_user(store: AsyncStore, cfg: AppConfig, llms: LLMPool, character_names: list[str],
                       user_id: int, user_name: str) -> bool:
    """Shorten a stored memory that is over the limit. Written only if nobody edited it meanwhile."""
    old = await store.get_memory(user_id)
    if not old or len(old.memory or "") <= cfg.memory.max_memory_chars:
        return False
    llm = llms.get(cfg.provider_for("memory"))
    new = await fit_memory(llm, cfg, "、".join(character_names) or "角色", user_name, old.memory)
    if new == old.memory:
        return False
    if await store.save_memory_if_unchanged(user_id, old.user_name or user_name, new, old.memory):
        return True
    log.info("%s 的記憶在精簡期間被修改了，下次再精簡", user_name)
    return False


async def replied_to(store: AsyncStore, rows: list[MessageRow]) -> dict[int, MessageRow]:
    """Message id -> the message, for everything these rows are replies to (as far as it's still stored)."""
    known = {r.message_id: r for r in rows}
    missing = {r.reply_to_id for r in rows if r.reply_to_id and r.reply_to_id not in known}
    return known | await store.messages_by_id(sorted(missing))


def _speaker(row: MessageRow, ids: dict[int, str]) -> str:
    if not row.is_bot:
        return row.author_name
    if row.author_id in ids:
        return f"{ids[row.author_id]}（角色）"
    return f"{row.author_name}（其他機器人，不是角色）"


def persona_ids(cfg: AppConfig) -> dict[int, str]:
    """Each character's Discord user id -> character name, read from its token (the token's first part is the
    bot's user id in base64), so the merge can name the characters even when the bots aren't running."""
    out: dict[int, str] = {}
    for p in cfg.personas:
        first = p.discord_token.strip().split(".")[0]
        try:
            out[int(base64.b64decode(first + "=" * (-len(first) % 4)).decode())] = p.name
        except (ValueError, UnicodeDecodeError):
            continue
    return out


async def _merge_user(store: AsyncStore, cfg: AppConfig, llms: LLMPool, character_names: list[str],
                      user_id: int, user_name: str) -> bool:
    """Work through the user's backlog in batches, oldest first. Each batch is written only if the note is
    still the one it started from; if someone saved an edit meanwhile, that batch is redone on top of it."""
    mc = cfg.memory
    llm = llms.get(cfg.provider_for("memory"))
    ids = persona_ids(cfg)
    updated = False
    for _ in range(MAX_BATCHES):
        why = ""
        for attempt in range(1, MEMORY_RETRIES + 1):
            old = await store.get_memory(user_id)
            base = old.memory if old else None
            rows = await store.pending_messages(user_id, mc.batch_messages)
            notes = await store.notes_for(user_id)
            if not rows and not notes:
                return updated
            names = [*character_names]   # plus characters that spoke or wrote notes back then but aren't on now
            for n in [*(ids.get(r.author_id) for r in rows if r.is_bot), *(n.written_by for n in notes)]:
                if n and n not in names:
                    names.append(n)
            characters = "、".join(names) or "角色"
            data = []
            if notes:
                data.append("### 角色們聊天時即時記下的筆記（括號內是記下的角色；約定、承諾要保留是跟哪個角色）\n" + "\n".join(
                    f"- [{datetime.fromtimestamp(n.created_at):%Y-%m-%d %H:%M}]（{n.written_by}記下）{n.note}"
                    for n in notes))
            if rows:
                answered = await replied_to(store, rows)
                data.append("### 這段期間的訊息（冒號前是說話的人，名字不同就是不同的人。角色有時會叫錯人："
                            "角色用別人的名字叫某人，不代表那是他的暱稱，不要這樣記）\n" + "\n".join(
                    f"[{datetime.fromtimestamp(r.created_at):%Y-%m-%d %H:%M}] {_speaker(r, ids)}"
                    + (f"（回覆 {to.author_name}）" if (to := answered.get(r.reply_to_id)) and to.author_id != r.author_id else "")
                    + f": {r.content}" for r in rows))
            prompt = fill_template(mc.update_prompt, {
                "characters": characters, "persona": characters, "user": user_name, "max_chars": mc.max_memory_chars,
                "memory": base if base and base.strip() else "（還沒有記憶）", "messages": "\n\n".join(data)})
            try:
                new = drop_remarks(strip_think(await llm.complete(
                    "", [{"role": "user", "content": [text_part(prompt)]}], max_tokens=memory_tokens(cfg), whole=True)),
                    base or "")
            except CutOff as e:
                why = str(e)
                log.warning("整理 %s 的記憶：%s，不採用（第 %d 次）", user_name, why, attempt)
                continue
            except Exception as e:  # noqa: BLE001
                log.warning("整理 %s 的記憶失敗（資料保留到下次）: %s", user_name, e)
                return updated
            if not new:
                log.warning("整理 %s 的記憶時模型沒有輸出內容（資料保留到下次）", user_name)
                return updated
            if len(base or "") >= 500 and len(new) < min(len(base), mc.max_memory_chars) * MIN_KEPT:
                why = f"原本的記憶被刪掉太多（{len(base)} → {len(new)} 字）"
                log.warning("整理 %s 的記憶：%s，不採用（第 %d 次）", user_name, why, attempt)
                continue
            why = ""
            if mc.force_traditional:
                new = await to_traditional(llm, new, user_name)
            new = await fit_memory(llm, cfg, characters, user_name, new)
            own = [r.message_id for r in rows if r.author_id == user_id]
            if await store.save_memory_if_unchanged(user_id, user_name, new, base,
                                              max(own) if own else None, [n.id for n in notes]):
                updated = True
                break
            log.info("%s 的記憶在整理期間被修改了，用最新內容重新整理（第 %d 次）", user_name, attempt)
        else:
            log.warning("%s 的記憶這次先不更新，下次再整理：%s", user_name, why or "一直在被修改")
            return updated
        if len([r for r in rows if r.author_id == user_id]) < mc.batch_messages:
            return updated   # that was the last batch
    return updated
