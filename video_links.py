"""Videos behind links people paste (YouTube, Bilibili, X, TikTok, ...), fetched with yt-dlp.

Only sites yt-dlp knows by name are tried; its "generic" extractor, which would open any address, stays off, so a
pasted link can't be used to reach this computer or the local network. No account or browser cookies are used.
Everything here blocks (yt-dlp is not async): run it on a worker thread.
"""
from __future__ import annotations

import copy
import http.client
import logging
import re
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import tempfiles
from media import first_part, media_length
from websearch import _ip_blocked

log = logging.getLogger(__name__)

MAX_DOWNLOAD = 200 * 1024 * 1024   # per file; a 10-minute 480p video is about 40 MB
TIME_LIMIT = 180.0                 # seconds for all downloads of one link
DESCRIPTION_CHARS = 800
# small on purpose: models look at a few frames or a downscaled video anyway. H.264 first: every server reads it
VIDEO_FORMAT = ("bv*[height<=480][vcodec^=avc1][protocol^=http]/b[height<=480][protocol^=http]/bv*[height<=480]/"
                "b[height<=480]/wv*/w")
AUDIO_FORMAT = "ba[abr<=80][protocol^=http]/ba[protocol^=http]/ba/b[height<=480]/w"
# "this page simply has no video" (a text-only post, an article): not worth telling anyone
_NO_VIDEO_RE = re.compile(r"\bno (?:video|media|downloadable|playable)|unsupported url|no suitable extractor"
                          r"|does not (?:have|contain) (?:a|any) video", re.I)


# Bilibili's own short links; most say nothing about the video until they are opened
_BILI_SHORT = ("b23.tv", "bili2233.cn", "bili22.cn", "bili33.cn", "bili23.cn", "b22.top")
_BILI_VIDEO_RE = re.compile(r"/(BV[0-9A-Za-z]{10}|av\d+)(?![0-9A-Za-z])", re.I)
_YOUTUBE_ID_RE = re.compile(r"[\w-]{11}(?![\w-])", re.A)


def _on(host: str, *sites: str) -> bool:
    return any(host == s or host.endswith("." + s) for s in sites)


def clean_url(url: str) -> str:
    """The plain address of one video: YouTube and Bilibili links come in many shapes and with playlist, position,
    sharing and tracking parameters, none of which change what is watched. Other addresses are returned as they are.
    Bilibili's ?p= stays: it says which part of a video in several parts."""
    try:
        parts = urlparse(url)
        host, query = (parts.hostname or "").lower(), parse_qs(parts.query)
    except ValueError:
        return url
    if _on(host, "youtube.com", "youtu.be", "youtube-nocookie.com"):
        steps = parts.path.strip("/").split("/")
        if host.endswith("youtu.be"):
            found = steps[0]
        elif steps[0] in ("shorts", "live", "embed", "v") and len(steps) > 1:
            found = steps[1]
        else:
            found = query.get("v", [""])[0]
        m = _YOUTUBE_ID_RE.match(found)
        if m and m[0] != "videoseries":   # /embed/videoseries?list=... is a playlist
            return f"https://www.youtube.com/watch?v={m[0]}"
    elif _on(host, "bilibili.com", *_BILI_SHORT):
        m = _BILI_VIDEO_RE.search(parts.path) or _BILI_VIDEO_RE.match("/" + query.get("bvid", [""])[0])
        if m:
            part = query.get("p", [""])[0]
            video = m[1] if m[1].lower().startswith("av") else "BV" + m[1][2:]
            return f"https://www.bilibili.com/video/{video}" + (
                f"?p={int(part)}" if part.isascii() and part.isdigit() and int(part) > 1 else "")
        if _on(host, "bilibili.com") and parts.path.startswith("/bangumi/play/"):
            return f"https://www.bilibili.com{parts.path}"
    return url


def _open_short(url: str) -> str:
    """Blocking. Where a Bilibili short link leads. Only these sites are asked, and only Bilibili is accepted."""
    for _ in range(3):
        parts = urlparse(url)
        if not _on((parts.hostname or "").lower(), *_BILI_SHORT):
            break
        line = http.client.HTTPSConnection(parts.hostname, timeout=10)
        try:
            line.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                         headers={"User-Agent": "Mozilla/5.0"})
            to = line.getresponse().getheader("Location")
        finally:
            line.close()
        if not to:
            break
        to = urljoin(url, to)
        if not _on((urlparse(to).hostname or "").lower(), "bilibili.com", *_BILI_SHORT):
            break
        url = clean_url(to)
    return url


def is_short(url: str) -> bool:
    """A link that has to be opened to know which video it is (see full_url)."""
    return _on((urlparse(url).hostname or "").lower(), *_BILI_SHORT)


def full_url(url: str) -> str:
    """Blocking. The address of the video a short link stands for; the link itself when that can't be found out."""
    try:
        return _open_short(url)
    except (OSError, http.client.HTTPException, ValueError) as e:
        log.info("短網址 %s 打不開: %s", url, e)
        return url


class VideoProblem(Exception):
    """The link is a video, but it can't be watched; the text says why."""


@dataclass
class LinkedVideo:
    url: str
    title: str
    uploader: str
    seconds: float
    description: str
    file_name: str = ""
    video: bytes = b""     # b"" = not downloaded
    sound: bytes = b""     # any container with an audio track; may be the same file as `video`
    note: str = ""         # why it was not downloaded, or that only the beginning was


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f} 分鐘"


class _Enough(Exception):
    """Enough of a long video has been downloaded."""


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


class _Log:
    """yt-dlp's messages. Each warning once: the same ones come back with every video."""

    def __init__(self):
        self._told: set[str] = set()

    def debug(self, msg: str) -> None:
        log.debug("%s", msg)

    info = debug

    def warning(self, msg: str) -> None:
        if msg not in self._told:
            self._told.add(msg)
            log.info("yt-dlp：%s", msg)

    def error(self, msg: str) -> None:
        log.debug("%s", msg)   # raised as an exception too


def _reason(e: Exception) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*(?:[\w-]+:\s*)?", "", text)
    text = re.split(r"\s+(?:Use --|See\s+https?:|You might want to)", text.split("\n")[0])[0]   # advice for the command line
    return text[:200] or type(e).__name__


def _public(url: str) -> bool:
    host = urlparse(url).hostname
    if not host:
        return False
    try:
        return not any(_ip_blocked(i[4][0]) for i in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))
    except socket.gaierror:
        return True   # unknown host: the download fails by itself


class VideoLinks:
    def __init__(self):
        self._stop = threading.Event()
        self._sites: list | None = None
        self._lock = threading.Lock()
        self._log = _Log()

    def stop(self) -> None:
        """Make running downloads give up."""
        self._stop.set()

    def knows(self, url: str) -> bool:
        """Does yt-dlp have an extractor made for this address?"""
        with self._lock:
            if self._sites is None:
                try:
                    from yt_dlp.extractor import gen_extractor_classes
                    self._sites = [ie for ie in gen_extractor_classes() if ie.IE_NAME != "generic"]
                except ImportError:
                    log.warning("沒有安裝 yt-dlp，看不了影片連結；執行 1-install.cmd 就會裝好")
                    self._sites = []
        return any(ie.suitable(url) for ie in self._sites)

    def fetch(self, url: str, want_video: bool, want_sound: bool, max_seconds: float) -> LinkedVideo | None:
        """The video behind a link, or None when there is no single video there (channel, playlist, text post).
        Raises VideoProblem when there is one that can't be watched."""
        if self._stop.is_set():
            return None
        url = clean_url(url)
        if _on((urlparse(url).hostname or "").lower(), *_BILI_SHORT):
            try:
                url = _open_short(url)
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise VideoProblem(f"短網址打不開（{type(e).__name__}）") from e
        if not self.knows(url):
            return None
        import yt_dlp
        with tempfile.TemporaryDirectory(prefix="video_", dir=tempfiles.folder(), ignore_cleanup_errors=True) as folder:
            deadline = time.monotonic() + TIME_LIMIT
            keep = 0.0   # seconds wanted of a video that is longer than allowed; 0 = all of it

            def watch(d: dict) -> None:
                if self._stop.is_set():
                    raise yt_dlp.utils.DownloadCancelled("程式正在關閉")
                if keep:   # a long video: its beginning is in the first part of the file
                    f = d.get("info_dict") or {}
                    size = (d.get("total_bytes") or f.get("filesize") or d.get("total_bytes_estimate")
                            or f.get("filesize_approx") or (f.get("tbr") or 1000) * 125 * out.seconds)
                    # the rate varies: some more than its share
                    if (d.get("downloaded_bytes") or 0) >= min(size * keep / out.seconds * 1.5 + 3_000_000, MAX_DOWNLOAD):
                        raise _Enough
                if time.monotonic() > deadline:
                    raise yt_dlp.utils.DownloadCancelled("下載太久")
                if (d.get("downloaded_bytes") or 0) > MAX_DOWNLOAD:
                    raise yt_dlp.utils.DownloadCancelled("檔案太大")

            options = {
                "logger": self._log, "noprogress": True, "color": "never",
                "allowed_extractors": ["default", "-generic"],
                "noplaylist": True, "playlist_items": "1", "extract_flat": "in_playlist",
                "socket_timeout": 15, "retries": 2, "fragment_retries": 2, "extractor_retries": 1,
                "format": ",".join(f for f, want in ((VIDEO_FORMAT, want_video), (AUDIO_FORMAT, want_sound)) if want)
                          or VIDEO_FORMAT,
                "outtmpl": {"default": "%(format_id)s.%(ext)s"}, "paths": {"home": folder},
                "restrictfilenames": True, "windowsfilenames": True, "fixup": "never", "updatetime": False,
                "progress_hooks": [watch],
            }
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
                    if info and info.get("_type") in ("playlist", "multi_video"):
                        # a post holding several videos lists them in full; a channel or playlist only links to them
                        info = next((e for e in info.get("entries") or [] if e), None)
                    if not info or info.get("_type", "video") != "video":
                        return None
                    out = LinkedVideo(url=info.get("webpage_url") or url, title=info.get("title") or "影片",
                                      uploader=info.get("uploader") or info.get("channel") or "",
                                      seconds=float(info.get("duration") or 0),
                                      description=(info.get("description") or "").strip()[:DESCRIPTION_CHARS])
                    if info.get("live_status") in ("is_live", "is_upcoming") or info.get("is_live"):
                        out.note = "這是直播，你看不了，所以不知道內容；回覆時要告訴對方你不能看直播，不要猜內容"
                    if out.note or not (want_video or want_sound):
                        return out
                    picked = info.get("requested_formats") or info.get("requested_downloads") or [info]
                    if not all(_public(f["url"]) for f in picked if f.get("url")):
                        raise VideoProblem("不允許讀取本機或內部網路的網址")
                    if out.seconds > max_seconds + 1:
                        keep = max_seconds
                        self._first_part(ydl, info, Path(folder), out, want_video, want_sound, keep)
                        return out
                    done = ydl.process_ie_result(info, download=True)
            except yt_dlp.utils.DownloadCancelled as e:
                raise VideoProblem(str(e)) from e
            except yt_dlp.utils.YoutubeDLError as e:
                if _NO_VIDEO_RE.search(str(e)):
                    return None
                raise VideoProblem(_reason(e)) from e
            files = [d for d in done.get("requested_downloads") or [] if Path(d.get("filepath") or "").is_file()]
            seen = next((d for d in files if d.get("vcodec") != "none"), None) if want_video else None
            heard = next((d for d in reversed(files) if d.get("acodec") != "none"), None) if want_sound else None
            if seen:
                out.video = Path(seen["filepath"]).read_bytes()
                out.file_name = "video." + (seen.get("ext") or "mp4")
                try:   # the site's length is rounded: the file may be a fraction of a second over
                    if media_length(out.video) > max_seconds:
                        out.video, out.file_name = first_part(out.video, max_seconds), "video.mp4"
                except Exception as e:  # noqa: BLE001 - PyAV can't read it: some models still can
                    log.info("影片 %s 沒辦法檢查長度: %s", out.title, e)
            if heard:
                same = seen and heard["filepath"] == seen["filepath"]
                out.sound = out.video if same else Path(heard["filepath"]).read_bytes()
            if not (out.video or out.sound):
                raise VideoProblem("下載不到檔案")
            return out

    def _first_part(self, ydl, info: dict, folder: Path, out: LinkedVideo, want_video: bool, want_sound: bool,
                    seconds: float) -> None:
        """Only the beginning of a long video: each download is stopped when there is enough of it (see `watch`),
        then cut to length."""
        ydl.params["nopart"] = True
        for wanted, formats, kind in ((want_video, VIDEO_FORMAT, "video"), (want_sound, AUDIO_FORMAT, "sound")):
            if not wanted:
                continue
            place = folder / kind
            place.mkdir()
            ydl.params["paths"] = {"home": str(place)}
            ydl.format_selector = ydl.build_format_selector(formats)
            try:
                ydl.process_ie_result(copy.deepcopy(info), download=True)
            except _Enough:
                pass
            files = sorted((f for f in place.iterdir() if f.is_file() and f.suffix != ".ytdl"),
                           key=lambda f: f.stat().st_size)
            if not files:
                raise VideoProblem("下載不到檔案")
            try:
                data = first_part(files[-1].read_bytes(), seconds)
            except Exception as e:  # noqa: BLE001 - PyAV: the beginning alone can't be read
                raise VideoProblem(f"影片太長（{_clock(out.seconds)}），也沒辦法只看前面的部分") from e
            setattr(out, kind, data)
        out.file_name = "video.mp4"
        out.note = (f"這部影片長 {_clock(out.seconds)}，超過你能看的長度上限，所以你只看了前 {_minutes(seconds)}；"
                    f"後面的沒有看，不知道內容，不要猜。回覆時要順便告訴對方你只看了前 {_minutes(seconds)}")
