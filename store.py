"""Storage via SQLAlchemy: channel message log, shared per-user memory, real-time memory notes.

The database is chosen by URL (SQLite by default); the GUI builds it from host / user / password:
    sqlite:///fishtank.db
    postgresql+pg8000://user:pass@localhost:5432/fishtank
    mysql+pymysql://user:pass@localhost:3306/fishtank?charset=utf8mb4
    mssql+pymssql://user:pass@localhost:1433/fishtank
Text columns are Unicode (NVARCHAR on SQL Server) and MySQL tables use utf8mb4, so Chinese and emoji survive
on every backend. The database itself must already exist on the server; the tables are created automatically.
Switching databases starts with empty tables; `Store.copy_to` converts the data from one database to another.

How memory works:
  * every human message is logged (`messages`)
  * while chatting, a character can jot down something worth remembering (`memory_notes`); notes are
    visible to every character immediately and record which character wrote them
  * once a day the notes and the messages since the last run are merged into one note per user
    (`user_memory`); `last_message_id` marks how far the messages have been folded in
"""
from __future__ import annotations

import asyncio
import functools
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Index, Integer, TypeDecorator, Unicode, UnicodeText, case, create_engine,
    delete, event, func, insert, select, update,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import IntegrityError, NoSuchModuleError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


# time units a per-user call limit can count over, in seconds
LIMIT_UNITS = {"minute": 60, "hour": 3600, "day": 86400}
LIMIT_UNIT_NAMES = {"minute": "分鐘", "hour": "小時", "day": "天"}


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator):
    """A real date/time column in the database (always UTC), while the Python side keeps using Unix timestamps.

    PostgreSQL: TIMESTAMP WITH TIME ZONE · SQL Server: DATETIMEOFFSET · MySQL: DATETIME(6) · SQLite: date text.
    Backends without time zones get the UTC value without an offset; it is read back as UTC.
    """
    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "mysql":
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))   # keep microseconds
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, (int, float)):
            value = datetime.fromtimestamp(value, tz=timezone.utc)
        elif value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if dialect.name in ("sqlite", "mysql"):
            value = value.replace(tzinfo=None)   # no time zone support: store plain UTC
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()


class Message(Base):
    __tablename__ = "messages"
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    author_id: Mapped[int] = mapped_column(BigInteger)
    author_name: Mapped[str] = mapped_column(Unicode(200))
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    content: Mapped[str] = mapped_column(UnicodeText, default="")
    reply_to_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    created_at: Mapped[float] = mapped_column(UTCDateTime)

    __table_args__ = (
        Index("ix_messages_channel_msg", "channel_id", "message_id"),
        Index("ix_messages_author_msg", "author_id", "message_id"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class UserMemory(Base):
    """What the characters (shared) remember about one user."""
    __tablename__ = "user_memory"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_name: Mapped[str] = mapped_column(Unicode(200))
    memory: Mapped[str] = mapped_column(
        UnicodeText().with_variant(mysql.TEXT(charset="utf8mb4", collation="utf8mb4_bin"), "mysql"), default="")
    last_message_id: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[float | None] = mapped_column(UTCDateTime, nullable=True)


class MemoryNote(Base):
    """Something a character decided to remember mid-conversation, waiting for the daily merge."""
    __tablename__ = "memory_notes"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(Unicode(200))
    note: Mapped[str] = mapped_column(UnicodeText)
    written_by: Mapped[str] = mapped_column(Unicode(200))          # character name
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[float] = mapped_column(UTCDateTime)


class AppState(Base):
    """Small key/value table, e.g. when the daily memory merge last ran."""
    __tablename__ = "app_state"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
    key: Mapped[str] = mapped_column(Unicode(100), primary_key=True)
    value: Mapped[str] = mapped_column(UnicodeText)


# Plain DTOs handed to the rest of the app, so nothing depends on live ORM sessions.
@dataclass
class MessageRow:
    message_id: int
    channel_id: int
    guild_id: int | None
    author_id: int
    author_name: str
    is_bot: bool
    content: str
    reply_to_id: int | None
    created_at: float

    @classmethod
    def of(cls, m: Message) -> "MessageRow":
        return cls(m.message_id, m.channel_id, m.guild_id, m.author_id, m.author_name,
                   bool(m.is_bot), m.content, m.reply_to_id, m.created_at)


@dataclass
class MemoryRow:
    user_id: int
    user_name: str
    memory: str
    last_message_id: int
    updated_at: float | None

    @classmethod
    def of(cls, m: UserMemory) -> "MemoryRow":
        return cls(m.user_id, m.user_name, m.memory, m.last_message_id, m.updated_at)


@dataclass
class NoteRow:
    id: int
    user_id: int
    user_name: str
    note: str
    written_by: str
    message_id: int | None
    created_at: float

    @classmethod
    def of(cls, n: MemoryNote) -> "NoteRow":
        return cls(n.id, n.user_id, n.user_name, n.note, n.written_by, n.message_id, n.created_at)


CONNECT_TIMEOUT = 10   # seconds

# what the GUI offers; the driver is the one that installs everywhere (pure Python where possible)
BACKENDS = {
    "sqlite": {"label": "SQLite（單一檔案，預設）", "driver": "sqlite", "port": None, "package": None},
    "postgresql": {"label": "PostgreSQL", "driver": "postgresql+pg8000", "port": 5432, "package": "pg8000"},
    "mysql": {"label": "MySQL / MariaDB", "driver": "mysql+pymysql", "port": 3306, "package": "PyMySQL"},
    "mssql": {"label": "Microsoft SQL Server", "driver": "mssql+pymssql", "port": 1433, "package": "pymssql"},
}


def build_url(kind: str, *, path: str = "fishtank.db", host: str = "localhost", port: int | None = None,
              database: str = "fishtank", user: str = "", password: str = "") -> str:
    """Make a SQLAlchemy URL; user names and passwords with special characters are escaped properly."""
    if kind == "sqlite":
        return f"sqlite:///{path.strip() or 'fishtank.db'}"
    info = BACKENDS[kind]
    query = {"charset": "utf8mb4"} if kind == "mysql" else {}
    return URL.create(info["driver"], username=user or None, password=password or None, host=host or "localhost",
                      port=port or info["port"], database=database or None, query=query
                      ).render_as_string(hide_password=False)


def parse_url(url: str) -> dict:
    """The reverse of build_url, for filling the GUI form. kind is "custom" for anything it doesn't know."""
    u = make_url(normalize_url(url))
    backend = u.get_backend_name()
    if backend == "sqlite":
        return {"kind": "sqlite", "path": u.database or "fishtank.db"}
    kind = backend if backend in BACKENDS and u.drivername == BACKENDS[backend]["driver"] else "custom"
    return {"kind": kind, "host": u.host or "localhost", "port": u.port or (BACKENDS.get(backend) or {}).get("port"),
            "database": u.database or "", "user": u.username or "", "password": u.password or ""}


def safe_url(url: str) -> str:
    """The URL with the password hidden, for logs and labels."""
    u = make_url(normalize_url(url))
    if u.get_backend_name() == "sqlite":
        return f"sqlite:///{u.database or ''}"   # show the file path as typed, not percent-encoded
    return u.render_as_string(hide_password=True)


def explain_db_error(e: Exception) -> str:
    """A plain-language first line for common connection problems; the technical message follows."""
    text = str(e)
    low = text.lower()
    if isinstance(e, RuntimeError) and "驅動程式" in text:
        return text
    if any(k in low for k in ("password", "login failed", "access denied", "authentication")):
        hint_ = "帳號或密碼不對，或這個帳號沒有權限使用這個資料庫。"
    elif ("database" in low and "does not exist" in low and "server" not in low) or any(
            k in low for k in ("unknown database", "cannot open database")):
        hint_ = "伺服器連得上，但找不到這個資料庫名稱。請先在伺服器上建立資料庫。"
    elif "timed out" in low:
        hint_ = "連線逾時：主機不存在、沒開機，或被防火牆擋住。"
    elif any(k in low for k in ("connect", "refused", "10061", "unreachable", "unavailable", "getaddrinfo",
                                "name or service")):
        hint_ = "連不上資料庫伺服器：請確認主機、連接埠正確，伺服器有開，防火牆沒有擋。"
    else:
        hint_ = "資料庫回報錯誤。"
    return f"{hint_}\n\n技術訊息：{type(e).__name__}: {text.splitlines()[0][:300]}"


def normalize_url(url_or_path: str) -> str:
    """Accept a full SQLAlchemy URL or a bare file path (treated as SQLite)."""
    s = (url_or_path or "").strip() or "sqlite:///fishtank.db"
    return s if "://" in s else f"sqlite:///{s}"


def make_engine(url: str) -> Engine:
    url = normalize_url(url)
    backend = make_url(url).get_backend_name()
    is_sqlite = backend == "sqlite"
    kwargs: dict = {"pool_pre_ping": True}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    else:
        kwargs["pool_recycle"] = 1800   # servers drop idle connections (MySQL "gone away")
    if backend == "mssql":
        # NVARCHAR(max) instead of the legacy NTEXT, which can't be compared with "=" (the memory write needs that)
        kwargs["deprecate_large_types"] = True
    # don't hang forever on a host that never answers (pg8000 has no timeout by default)
    connect_timeouts = {"postgresql": {"timeout": CONNECT_TIMEOUT}, "mysql": {"connect_timeout": CONNECT_TIMEOUT},
                        "mssql": {"login_timeout": CONNECT_TIMEOUT}}
    if backend in connect_timeouts and make_url(url).drivername == BACKENDS[backend]["driver"]:
        kwargs["connect_args"] = connect_timeouts[backend]
    try:
        engine = create_engine(url, **kwargs)
    except (NoSuchModuleError, ModuleNotFoundError) as e:
        pkg = (BACKENDS.get(backend) or {}).get("package") or "對應的驅動程式"
        raise RuntimeError(f"缺少 {backend} 的驅動程式，請先執行：pip install {pkg}") from e
    if is_sqlite:
        @event.listens_for(engine, "connect")
        def _pragma(dbapi_conn, _):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()
    return engine


class Store:
    def __init__(self, url: str):
        self.url = normalize_url(url)
        self.engine = make_engine(self.url)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)

    def close(self) -> None:
        self.engine.dispose()

    def ping(self) -> str:
        """Connect and make sure the tables exist; returns the server's name/version for display."""
        with self.engine.connect():
            info = self.engine.dialect.server_version_info
        return f"{self.engine.dialect.name} {'.'.join(str(x) for x in info) if info else ''}".strip()

    # ---- converting to another database --------------------------------------
    COPY_BATCH = 1000

    def copy_to(self, target: "Store", progress: Callable[[str], None] | None = None) -> dict[str, int]:
        """Copy every row into `target` (any backend). Rows the target already has are skipped, never
        overwritten, and nothing is deleted here, so it is safe to run again. Returns rows copied per table."""
        say = progress or (lambda _msg: None)
        done: dict[str, int] = {}

        def copy_keyed(model, key: str, label: str) -> None:
            col = getattr(model, key)
            cols = [c.key for c in model.__table__.columns]
            total = self._count(model)
            copied = seen = 0
            last = None
            while True:
                with self.Session() as s:
                    q = select(model).order_by(col).limit(self.COPY_BATCH)
                    if last is not None:
                        q = q.where(col > last)
                    rows = [{c: getattr(r, c) for c in cols} for r in s.scalars(q)]
                if not rows:
                    break
                last = rows[-1][key]
                keys = [r[key] for r in rows]
                with target.Session.begin() as t:
                    have = set(t.scalars(select(col).where(col.in_(keys))))
                    new = [r for r in rows if r[key] not in have]
                    if new:
                        t.execute(insert(model), new)
                copied += len(new)
                seen += len(rows)
                say(f"{label}：{seen}/{total}")
            done[model.__tablename__] = copied

        copy_keyed(Message, "message_id", "訊息")
        copy_keyed(UserMemory, "user_id", "使用者記憶")
        copy_keyed(AppState, "key", "排程狀態")

        # notes have auto-numbered ids that differ between databases: let the target number them, and
        # recognise ones copied before by their content instead
        with self.Session() as s:
            notes = [NoteRow.of(n) for n in s.scalars(select(MemoryNote).order_by(MemoryNote.id))]
        copied = 0
        with target.Session.begin() as t:
            have = {(n.user_id, n.written_by, n.note, round(n.created_at, 3))
                    for n in map(NoteRow.of, t.scalars(select(MemoryNote)))}
            new = [n for n in notes if (n.user_id, n.written_by, n.note, round(n.created_at, 3)) not in have]
            if new:
                t.execute(insert(MemoryNote), [
                    {"user_id": n.user_id, "user_name": n.user_name, "note": n.note, "written_by": n.written_by,
                     "message_id": n.message_id, "created_at": n.created_at} for n in new])
            copied = len(new)
        say(f"即時筆記：{len(notes)}/{len(notes)}")
        done["memory_notes"] = copied
        return done

    def _count(self, model) -> int:
        with self.Session() as s:
            return s.scalar(select(func.count()).select_from(model)) or 0

    def counts(self) -> dict[str, int]:
        return {m.__tablename__: self._count(m) for m in (Message, UserMemory, MemoryNote, AppState)}

    # ---- messages --------------------------------------------------------
    def add_message(self, m: MessageRow) -> None:
        """Store a message once, however many characters report it at the same moment."""
        try:
            with self.Session.begin() as s:
                if s.get(Message, m.message_id) is None:
                    s.add(Message(**m.__dict__))
        except IntegrityError:
            if self.get_message(m.message_id) is None:
                raise   # not because someone else stored it just now

    def delete_messages(self, message_ids: list[int]) -> int:
        """Delete these messages. Returns how many were removed."""
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            return 0
        with self.Session.begin() as s:
            return s.execute(delete(Message).where(Message.message_id.in_(ids))).rowcount or 0

    def prune_messages(self, keep_per_user: int, older_than_days: int, keep_unmerged: bool = True,
                       now: float | None = None) -> int:
        """Delete old messages: for every author (people and bots), their newest `keep_per_user` stay whatever
        their age, and of the rest only those MORE than `older_than_days` days old go. With `keep_unmerged`,
        a person's messages not yet merged into their memory stay too. older_than_days <= 0: nothing is deleted.
        Returns how many were removed."""
        if older_than_days <= 0:
            return 0
        cutoff = (now if now is not None else datetime.now(timezone.utc).timestamp()) - older_than_days * 86400
        with self.Session() as s:
            authors = list(s.scalars(select(Message.author_id).where(Message.created_at < cutoff).distinct()))
        removed = 0
        for author in authors:
            with self.Session() as s:
                conds = [Message.author_id == author, Message.created_at < cutoff]
                if keep_per_user > 0:
                    newest = list(s.scalars(select(Message.message_id).where(Message.author_id == author)
                                            .order_by(Message.message_id.desc()).limit(keep_per_user)))
                    if len(newest) < keep_per_user:
                        continue   # fewer messages than are always kept
                    conds.append(Message.message_id < min(newest))
                if keep_unmerged:
                    last = s.scalar(select(UserMemory.last_message_id).where(UserMemory.user_id == author)) or 0
                    conds.append(Message.is_bot.is_(True) | (Message.message_id <= last))
                ids = list(s.scalars(select(Message.message_id).where(*conds)))
            for k in range(0, len(ids), 500):   # keep each IN (...) list small for every database
                removed += self.delete_messages(ids[k:k + 500])
        return removed

    def delete_messages_by_author(self, user_id: int) -> int:
        """Every stored message by this user (bot replies to them stay). Returns how many were removed."""
        with self.Session() as s:
            ids = list(s.scalars(select(Message.message_id).where(Message.author_id == user_id)))
        removed = 0
        for k in range(0, len(ids), 500):   # keep each IN (...) list small for every database
            removed += self.delete_messages(ids[k:k + 500])
        return removed

    def update_content(self, message_id: int, content: str) -> None:
        with self.Session.begin() as s:
            s.execute(update(Message).where(Message.message_id == message_id).values(content=content))

    def get_message(self, message_id: int) -> MessageRow | None:
        with self.Session() as s:
            m = s.get(Message, message_id)
            return MessageRow.of(m) if m else None

    def messages_by_id(self, ids: list[int]) -> dict[int, MessageRow]:
        if not ids:
            return {}
        with self.Session() as s:
            return {m.message_id: MessageRow.of(m)
                    for m in s.scalars(select(Message).where(Message.message_id.in_(ids)))}

    def recent_messages(self, channel_id: int, before_id: int, limit: int) -> list[MessageRow]:
        with self.Session() as s:
            rows = s.scalars(select(Message)
                             .where(Message.channel_id == channel_id, Message.message_id < before_id)
                             .order_by(Message.message_id.desc()).limit(limit)).all()
            return [MessageRow.of(m) for m in reversed(rows)]

    def count_channel(self, channel_id: int) -> int:
        with self.Session() as s:
            return s.scalar(select(func.count()).select_from(Message).where(Message.channel_id == channel_id)) or 0

    def messages_since(self, channel_id: int, author_id: int) -> int:
        """Messages by others since `author_id` last spoke in this channel."""
        with self.Session() as s:
            last = s.scalar(select(func.max(Message.message_id))
                            .where(Message.channel_id == channel_id, Message.author_id == author_id)) or 0
            return s.scalar(select(func.count()).select_from(Message).where(
                Message.channel_id == channel_id, Message.author_id != author_id, Message.message_id > last)) or 0

    def trailing_bot_count(self, channel_id: int, up_to_id: int) -> int:
        """How many bot messages in a row end the channel log (up to and including `up_to_id`)."""
        with self.Session() as s:
            flags = s.scalars(select(Message.is_bot)
                              .where(Message.channel_id == channel_id, Message.message_id <= up_to_id)
                              .order_by(Message.message_id.desc()).limit(50)).all()
        n = 0
        for is_bot in flags:
            if not is_bot:
                break
            n += 1
        return n

    def messages_by_author(self, user_id: int, limit: int = 50) -> list[MessageRow]:
        """The user's most recent messages, oldest first."""
        with self.Session() as s:
            rows = s.scalars(select(Message).where(Message.author_id == user_id)
                             .order_by(Message.message_id.desc()).limit(limit)).all()
            return [MessageRow.of(m) for m in reversed(rows)]

    # ---- memory (shared by all characters) ---------------------------------
    def get_memory(self, user_id: int) -> MemoryRow | None:
        with self.Session() as s:
            m = s.get(UserMemory, user_id)
            return MemoryRow.of(m) if m else None

    def save_memory_if_unchanged(self, user_id: int, user_name: str, memory: str, expected: str | None,
                                 last_message_id: int | None = None,
                                 consume_note_ids: list[int] | None = None) -> bool:
        """Write `memory` only if the stored note is still `expected` (None = there must be no note yet).
        The check and the write happen in one transaction, so nothing can slip in between; the real-time
        notes that were merged in (`consume_note_ids`) are removed in that same transaction.
        Returns False when someone else changed the note in the meantime; nothing is written then."""
        now = time.time()
        new_last = last_message_id or 0
        try:
            with self.Session.begin() as s:
                if expected is None:
                    s.add(UserMemory(user_id=user_id, user_name=user_name, memory=memory,
                                     last_message_id=new_last, updated_at=now))
                    s.flush()   # raises IntegrityError here if a note appeared meanwhile
                else:
                    result = s.execute(
                        update(UserMemory)
                        .where(UserMemory.user_id == user_id, UserMemory.memory == expected)
                        .values(user_name=user_name, memory=memory, updated_at=now,
                                last_message_id=case(
                                    (UserMemory.last_message_id > new_last, UserMemory.last_message_id),
                                    else_=new_last)))
                    if result.rowcount != 1:
                        s.rollback()
                        return False
                if consume_note_ids:
                    s.execute(delete(MemoryNote).where(MemoryNote.id.in_(consume_note_ids)))
            return True
        except IntegrityError:
            return False

    def save_memory(self, user_id: int, user_name: str, memory: str, last_message_id: int | None = None) -> None:
        with self.Session.begin() as s:
            m = s.get(UserMemory, user_id)
            if m is None:
                m = UserMemory(user_id=user_id, last_message_id=0)
                s.add(m)
            m.user_name = user_name
            m.memory = memory
            m.last_message_id = max(m.last_message_id or 0, last_message_id or 0)
            m.updated_at = time.time()

    def delete_memory(self, user_id: int) -> None:
        with self.Session.begin() as s:
            m = s.get(UserMemory, user_id)
            if m is not None:
                s.delete(m)

    # ---- real-time notes ---------------------------------------------------
    def add_note(self, user_id: int, user_name: str, note: str, written_by: str,
                 message_id: int | None = None) -> int:
        with self.Session.begin() as s:
            n = MemoryNote(user_id=user_id, user_name=user_name, note=note, written_by=written_by,
                           message_id=message_id, created_at=time.time())
            s.add(n)
            s.flush()
            return n.id

    def notes_for(self, user_id: int) -> list[NoteRow]:
        with self.Session() as s:
            rows = s.scalars(select(MemoryNote).where(MemoryNote.user_id == user_id)
                             .order_by(MemoryNote.id)).all()
            return [NoteRow.of(n) for n in rows]

    def delete_note(self, note_id: int) -> None:
        with self.Session.begin() as s:
            s.execute(delete(MemoryNote).where(MemoryNote.id == note_id))

    # ---- daily merge bookkeeping ---------------------------------------------
    def get_state(self, key: str) -> str | None:
        with self.Session() as s:
            row = s.get(AppState, key)
            return row.value if row else None

    def set_state(self, key: str, value: str) -> None:
        with self.Session.begin() as s:
            row = s.get(AppState, key)
            if row is None:
                s.add(AppState(key=key, value=value))
            else:
                row.value = value

    # ---- per-user call limits (app_state "limit:<user id>"; no entry = no limit) ----------------
    @staticmethod
    def _limit_from(raw: str | None) -> dict | None:
        try:
            d = json.loads(raw or "")
            count = max(0, int(d.get("count") or 0))
        except (ValueError, TypeError, AttributeError):
            return None
        if not count:
            return None
        return {"count": count, "unit": d.get("unit") if d.get("unit") in LIMIT_UNITS else "minute",
                "scope": "all" if d.get("scope") == "all" else "character"}

    def get_user_limit(self, user_id: int) -> dict | None:
        """{"count", "unit": "minute" | "hour" | "day", "scope": "character" | "all"}, or None = no limit."""
        return self._limit_from(self.get_state(f"limit:{user_id}"))

    def set_user_limit(self, user_id: int, count: int, unit: str, scope: str) -> None:
        """At most `count` calls per `unit`. 0 is kept as an explicit "no limit", so the new-user default
        never lands on someone an admin already decided about."""
        self.set_state(f"limit:{user_id}", json.dumps({"count": max(0, count),
                                                        "unit": unit if unit in LIMIT_UNITS else "minute",
                                                        "scope": "all" if scope == "all" else "character"}))

    # ---- nickname history (app_state "names:<user id>": [{"name", "since"}], oldest first) ----------
    def _names_from_log(self, s, user_id: int) -> list[dict]:
        """The nickname timeline as far as the stored messages tell it."""
        out: list[dict] = []
        for name, at in s.execute(select(Message.author_name, Message.created_at)
                                  .where(Message.author_id == user_id).order_by(Message.message_id)).all():
            if name and (not out or out[-1]["name"] != name):
                out.append({"name": name, "since": at})
        return out

    def name_history(self, user_id: int) -> list[dict]:
        """Every nickname this user has gone by, oldest first: [{"name", "since" (timestamp or None)}]."""
        try:
            stored = json.loads(self.get_state(f"names:{user_id}") or "[]")
        except ValueError:
            stored = []
        if stored:
            return stored
        with self.Session() as s:
            return self._names_from_log(s, user_id)

    def note_user_name(self, user_id: int, name: str, at: float) -> str | None:
        """Record the name a user is going by now. On a new nickname the history gets an entry and their memory
        and notes take the new name; returns the previous name then, otherwise None."""
        name = (name or "").strip()
        if not name:
            return None
        history = self.name_history(user_id)
        previous = history[-1]["name"] if history else None
        if previous == name:
            if history and self.get_state(f"names:{user_id}") is None:
                self.set_state(f"names:{user_id}", json.dumps(history, ensure_ascii=False))   # keep what the log knew
            return None
        history.append({"name": name, "since": at})
        self.set_state(f"names:{user_id}", json.dumps(history, ensure_ascii=False))
        if previous is not None:
            with self.Session.begin() as s:
                s.execute(update(UserMemory).where(UserMemory.user_id == user_id).values(user_name=name))
                s.execute(update(MemoryNote).where(MemoryNote.user_id == user_id).values(user_name=name))
        return previous

    def apply_new_user_limit(self, user_id: int, count: int, unit: str, scope: str) -> bool:
        """Give a first-time user the default limit. Someone with stored messages or a limit of their own
        (even "no limit") is not new. Returns True when the default was applied."""
        key = f"limit:{user_id}"
        with self.Session() as s:
            if s.get(AppState, key) is not None:
                return False
            if s.scalar(select(Message.message_id).where(Message.author_id == user_id).limit(1)) is not None:
                return False
        self.set_user_limit(user_id, count, unit, scope)
        return True

    def all_user_limits(self) -> dict[int, dict]:
        with self.Session() as s:
            rows = s.execute(select(AppState.key, AppState.value).where(AppState.key.like("limit:%"))).all()
        out = {}
        for key, value in rows:
            uid, lim = key.split(":", 1)[1], self._limit_from(value)
            if uid.isdigit() and lim:
                out[int(uid)] = lim
        return out

    def memories_over(self, max_chars: int) -> list[tuple[int, str]]:
        """(user_id, name) of everyone whose memory is longer than `max_chars`."""
        with self.Session() as s:
            return [(m.user_id, m.user_name or str(m.user_id)) for m in s.scalars(select(UserMemory)).all()
                    if len(m.memory or "") > max_chars]

    def users_with_pending(self) -> list[tuple[int, str, int, int]]:
        """(user_id, latest name, unmerged messages, unmerged notes) for everyone with something to merge."""
        with self.Session() as s:
            q = (select(Message.author_id, func.count(), func.max(Message.message_id))
                 .outerjoin(UserMemory, UserMemory.user_id == Message.author_id)
                 .where(Message.is_bot.is_(False),
                        Message.message_id > func.coalesce(UserMemory.last_message_id, 0))
                 .group_by(Message.author_id))
            out: dict[int, list] = {}
            for author_id, count, newest in s.execute(q).all():
                name = s.scalar(select(Message.author_name).where(Message.message_id == newest)) or str(author_id)
                out[author_id] = [author_id, name, count, 0]
            for user_id, name, count in s.execute(
                    select(MemoryNote.user_id, func.max(MemoryNote.user_name), func.count())
                    .group_by(MemoryNote.user_id)).all():
                out.setdefault(user_id, [user_id, name, 0, 0])[3] = count
            return [tuple(v) for v in out.values()]

    def pending_messages(self, user_id: int, limit: int = 200) -> list[MessageRow]:
        """The OLDEST `limit` of the user's unmerged messages plus bot replies to them, oldest first.
        Call repeatedly (after each merge advances last_message_id) to work through a big backlog."""
        with self.Session() as s:
            mem = s.get(UserMemory, user_id)
            last = mem.last_message_id if mem else 0
            mine = s.scalars(select(Message)
                             .where(Message.author_id == user_id, Message.message_id > last)
                             .order_by(Message.message_id).limit(limit)).all()
            if not mine:
                return []
            replies = s.scalars(select(Message).where(
                Message.is_bot.is_(True), Message.reply_to_id.in_([m.message_id for m in mine]))).all()
            return sorted((MessageRow.of(m) for m in [*mine, *replies]), key=lambda r: r.message_id)

    def memories_for_export(self) -> list[dict]:
        """Everyone with a merged memory or waiting notes, with both, ordered by name."""
        with self.Session() as s:
            mems = {m.user_id: MemoryRow.of(m) for m in s.scalars(select(UserMemory))}
            notes: dict[int, list[NoteRow]] = {}
            for n in s.scalars(select(MemoryNote).order_by(MemoryNote.id)):
                notes.setdefault(n.user_id, []).append(NoteRow.of(n))
        out = []
        for uid in set(mems) | set(notes):
            mem, ns = mems.get(uid), notes.get(uid, [])
            out.append({"user_id": uid, "user_name": mem.user_name if mem else ns[-1].user_name,
                        "memory": mem.memory if mem else "", "updated_at": mem.updated_at if mem else None,
                        "last_message_id": mem.last_message_id if mem else 0, "notes": ns})
        return sorted(out, key=lambda u: (u["user_name"].casefold(), u["user_id"]))

    def import_memories(self, users: list[dict], overwrite: bool) -> dict[str, int]:
        """Write imported memories (shape of `memory_export.load_json`) in one transaction.
        A user who already has a memory keeps it unless `overwrite`; notes are added unless the same note
        (same person, writer, text and time) is already there. Nothing else is touched."""
        now = time.time()
        added = replaced = kept = notes_added = 0
        with self.Session.begin() as s:
            for u in users:
                if u["memory"].strip():
                    m = s.get(UserMemory, u["user_id"])
                    if m is None:
                        s.add(UserMemory(user_id=u["user_id"], user_name=u["user_name"], memory=u["memory"],
                                         last_message_id=u["last_message_id"], updated_at=u["updated_at"] or now))
                        added += 1
                    elif m.memory == u["memory"]:
                        kept += 1
                    elif overwrite or not (m.memory or "").strip():
                        m.user_name, m.memory = u["user_name"], u["memory"]
                        # never move the merge point back: already-merged messages would be merged again
                        m.last_message_id = max(m.last_message_id or 0, u["last_message_id"])
                        m.updated_at = now
                        replaced += 1
                    else:
                        kept += 1
                if u["notes"]:
                    have = {(n.written_by, n.note, int(n.created_at or 0)) for n in s.scalars(
                        select(MemoryNote).where(MemoryNote.user_id == u["user_id"]))}
                    for n in u["notes"]:
                        created = n["created_at"] or now
                        if (n["written_by"], n["note"], int(created)) in have:
                            continue
                        s.add(MemoryNote(user_id=u["user_id"], user_name=u["user_name"], note=n["note"],
                                         written_by=n["written_by"], message_id=n["message_id"], created_at=created))
                        have.add((n["written_by"], n["note"], int(created)))
                        notes_added += 1
        return {"added": added, "replaced": replaced, "kept": kept, "notes": notes_added}

    def all_users(self) -> list[dict]:
        """Every human seen in the message log, with a memory or with notes; newest activity first.
        Each: user_id, name, messages, last_seen, pending (unmerged messages), notes (count), memory (or None)."""
        with self.Session() as s:
            mems = {m.user_id: MemoryRow.of(m) for m in s.scalars(select(UserMemory)).all()}
            notes = {uid: (name, count, last) for uid, name, count, last in s.execute(
                select(MemoryNote.user_id, func.max(MemoryNote.user_name), func.count(),
                       func.max(MemoryNote.created_at)).group_by(MemoryNote.user_id)).all()}
            rows = s.execute(select(Message.author_id, func.count(), func.max(Message.message_id),
                                    func.max(Message.created_at))
                             .where(Message.is_bot.is_(False)).group_by(Message.author_id)).all()
            users: dict[int, dict] = {}
            for author_id, count, newest, last_seen in rows:
                name = s.scalar(select(Message.author_name).where(Message.message_id == newest)) or str(author_id)
                mem = mems.get(author_id)
                pending = s.scalar(select(func.count()).select_from(Message).where(
                    Message.author_id == author_id, Message.message_id > (mem.last_message_id if mem else 0))) or 0
                users[author_id] = {"user_id": author_id, "name": name, "messages": count, "last_seen": last_seen,
                                    "pending": pending, "notes": notes.get(author_id, ("", 0, 0))[1], "memory": mem}
            for uid, mem in mems.items():   # memories written by hand for people not in the log
                users.setdefault(uid, {"user_id": uid, "name": mem.user_name, "messages": 0,
                                       "last_seen": mem.updated_at, "pending": 0,
                                       "notes": notes.get(uid, ("", 0, 0))[1], "memory": mem})
            for uid, (name, count, last) in notes.items():
                users.setdefault(uid, {"user_id": uid, "name": name, "messages": 0, "last_seen": last,
                                       "pending": 0, "notes": count, "memory": None})
        return sorted(users.values(), key=lambda u: u["last_seen"] or 0, reverse=True)


class AsyncStore:
    """The same methods as Store, but awaitable: each call runs on a small pool of database threads, so a slow
    or unreachable database server never freezes the bots' event loop (Discord heartbeats, other replies).

        db = AsyncStore(store)
        row = await db.get_message(123)
    """

    def __init__(self, store: Store, workers: int = 4):
        self.sync = store
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="db")

    def __getattr__(self, name: str):
        fn = getattr(self.sync, name)
        if not callable(fn):
            return fn

        async def call(*args, **kwargs):
            return await asyncio.get_running_loop().run_in_executor(self._pool, functools.partial(fn, *args, **kwargs))
        call.__name__ = name
        return call

    def close(self) -> None:
        """Stop the database threads (the Store itself is closed by whoever opened it)."""
        self._pool.shutdown(wait=False, cancel_futures=True)
