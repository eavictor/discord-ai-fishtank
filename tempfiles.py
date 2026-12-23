"""Temporary files: all in one folder per running program, cleared when it closes. Whatever a crash or a forced
stop left behind is cleared the next time the program starts.

    %TEMP%/discord-ai-fishtank/<process id>/      downloads of linked videos, the headless browser's profile
"""
from __future__ import annotations

import atexit
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(tempfile.gettempdir()) / "discord-ai-fishtank"
LOCK = "in_use"                    # locked for as long as the program that owns the folder runs
MCP_LOG_MAX = 2_000_000            # bytes; a bigger MCP log keeps only its newest part
MCP_LOG_KEEP = 200_000

_mine: Path | None = None
_lock_file = None
_guard = threading.Lock()


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def folder() -> Path:
    """This program's own temporary folder."""
    global _mine, _lock_file
    with _guard:
        if _mine is None or not _mine.is_dir():
            mine = ROOT / str(os.getpid())
            mine.mkdir(parents=True, exist_ok=True)
            if _lock_file is None:
                atexit.register(_remove_mine)
            else:
                _lock_file.close()
            _lock_file = open(mine / LOCK, "a+b")
            _lock_file.seek(0)
            _try_lock(_lock_file)
            _mine = mine
        return _mine


def _remove_mine() -> None:
    if _lock_file is not None:
        _lock_file.close()
    if _mine is not None:
        shutil.rmtree(_mine, ignore_errors=True)


def _in_use(path: Path) -> bool:
    """Does a running program own this folder? (Its lock goes away by itself when that program ends.)"""
    try:
        with open(path / LOCK, "r+b") as f:
            return not _try_lock(f)
    except FileNotFoundError:
        return time.time() - path.stat().st_mtime < 60   # another program may be creating it right now
    except OSError:
        return True


@contextmanager
def as_temp_dir():
    """Programs started inside this block put their temporary files in our folder."""
    names = ("TEMP", "TMP") if os.name == "nt" else ("TMPDIR",)
    before = {n: os.environ.get(n) for n in names}
    os.environ.update({n: str(folder()) for n in names})
    try:
        yield
    finally:
        for n, v in before.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def clean_leftovers() -> None:
    """Remove temporary folders of programs that are no longer running."""
    try:
        old = [p for p in ROOT.iterdir() if re.fullmatch(r"\d+", p.name) and p.is_dir() and not p.is_symlink()
               and p != _mine]
    except OSError:   # nothing was ever stored
        return
    removed = 0
    for p in old:
        try:
            if _in_use(p):
                continue
        except OSError:   # gone in the meantime
            continue
        shutil.rmtree(p, ignore_errors=True)
        removed += not p.exists()
    if removed:
        log.info("🧹 清掉上次留下的 %d 個暫存資料夾", removed)


def clean_mcp_logs(logs: Path) -> None:
    """Drop empty MCP logs and shorten huge ones. One that a running program is writing to is left alone."""
    for p in logs.glob("*.log") if logs.is_dir() else ():
        try:
            size = p.stat().st_size
            if size == 0:
                p.unlink()
            elif size > MCP_LOG_MAX:
                with open(p, "rb") as f:
                    f.seek(-MCP_LOG_KEEP, os.SEEK_END)
                    f.readline()   # the first line is cut in half
                    newest = f.read()
                small = p.with_suffix(".tmp")
                small.write_bytes(newest)
                try:
                    small.replace(p)
                except OSError:
                    small.unlink(missing_ok=True)
        except OSError:
            continue


def clean_at_start(logs: Path) -> None:
    """Called once when the program starts; the folders are removed in the background, opening isn't held up."""
    clean_mcp_logs(logs)
    threading.Thread(target=clean_leftovers, name="cleanup", daemon=True).start()
