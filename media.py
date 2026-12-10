"""Image preparation and speech-to-text for Discord attachments."""
from __future__ import annotations

import asyncio
import base64
import io
import logging
from pathlib import PurePosixPath

import aiohttp
import openai
from PIL import Image

from config import TranscriptionConfig

log = logging.getLogger(__name__)

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi"}   # .webm is usually a voice clip unless Discord says video/
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
               ".avi": "video/x-msvideo", ".webm": "video/webm"}
AUDIO_EXT = {".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".webm"}
MAX_DOWNLOAD = 25 * 1024 * 1024


def _ext(name: str) -> str:
    return PurePosixPath(name.split("?")[0]).suffix.lower()


def is_image(filename: str, content_type: str | None) -> bool:
    return (content_type or "").startswith("image/") or _ext(filename) in IMAGE_EXT


def is_audio(filename: str, content_type: str | None) -> bool:
    if (content_type or "").startswith("video/"):
        return False
    return (content_type or "").startswith("audio/") or _ext(filename) in AUDIO_EXT


def is_video(filename: str, content_type: str | None) -> bool:
    return (content_type or "").startswith("video/") or _ext(filename) in VIDEO_EXT


def video_media_type(filename: str, content_type: str | None) -> str:
    if (content_type or "").startswith("video/"):
        return content_type.split(";")[0].strip()
    return VIDEO_TYPES.get(_ext(filename), "video/mp4")


def _encode(img: Image.Image, max_side: int) -> tuple[str, str]:
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    img = img.convert("RGBA" if has_alpha else "RGB")
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    if has_alpha:
        img.save(buf, "PNG", optimize=True)
        media_type = "image/png"
    else:
        img.save(buf, "JPEG", quality=85)
        media_type = "image/jpeg"
    return media_type, base64.b64encode(buf.getvalue()).decode()


def _clock(t: float) -> str:
    return f"{int(t) // 60}:{int(t) % 60:02d}"


def _seconds(t: float) -> str:
    return f"{t:.1f}s"


def contact_sheet(frames: list[tuple[float, str, str]], max_side: int = 1568, clock=_clock) -> tuple[str, str]:
    """All frames in one image (left to right, top to bottom), each stamped with its time: for servers that take
    only a few images per request."""
    from PIL import ImageDraw, ImageFont
    imgs = [Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB") for _, _, b64 in frames]
    cols = 1 if len(imgs) == 1 else 2 if len(imgs) <= 4 else 3
    rows = -(-len(imgs) // cols)
    cw = max(i.width for i in imgs)
    ch = max(i.height for i in imgs)
    sheet = Image.new("RGB", (cols * cw + (cols - 1) * 8, rows * ch + (rows - 1) * 8), "black")
    try:
        font = ImageFont.load_default(size=max(20, ch // 12))
    except TypeError:   # Pillow < 10.1
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(sheet)
    for k, (img, (t, _, _)) in enumerate(zip(imgs, frames)):
        x, y = (k % cols) * (cw + 8), (k // cols) * (ch + 8)
        sheet.paste(img, (x + (cw - img.width) // 2, y + (ch - img.height) // 2))
        label = f" {k + 1}. {clock(t)} "
        box = draw.textbbox((x, y), label, font=font)
        draw.rectangle(box, fill="black")
        draw.text((x, y), label, fill="yellow", font=font)
    return _encode(sheet, max_side)


def numbered_sheet(raws: list[bytes], cell: int = 160) -> tuple[str, str]:
    """Small images (e.g. emoji) in one grid, each numbered from 1, so one request can ask about all of them.
    Animated images show their first frame; transparent ones sit on grey so dark and light emoji both show."""
    from PIL import ImageDraw, ImageFont
    cols = min(4, len(raws))
    rows = -(-len(raws) // cols)
    sheet = Image.new("RGB", (cols * cell, rows * cell), (128, 128, 128))
    try:
        font = ImageFont.load_default(size=22)
    except TypeError:   # Pillow < 10.1
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(sheet)
    for k, raw in enumerate(raws):
        x, y = (k % cols) * cell, (k // cols) * cell
        try:
            img = Image.open(io.BytesIO(raw))
            img.seek(0)
            img = img.convert("RGBA")
            img.thumbnail((cell - 36, cell - 36), Image.LANCZOS)
            sheet.paste(img, (x + (cell - img.width) // 2, y + 28 + (cell - 28 - img.height) // 2), img)
        except Exception:  # noqa: BLE001 - a broken one leaves its cell empty
            pass
        label = f" {k + 1} "
        draw.rectangle(draw.textbbox((x, y), label, font=font), fill="black")
        draw.text((x, y), label, fill="yellow", font=font)
    return _encode(sheet, 1568)


def prepare_video(raw: bytes, count: int, max_side: int = 1024,
                  gif: bool = False) -> tuple[str, list, tuple | None, str, str]:
    """Blocking (run it off the event loop): (base64 of the whole video, frames, contact sheet, error or "",
    note for the model or ""). `gif`: a GIF clip (Tenor / Giphy): the sheet is labelled in tenths of a second,
    and a clip shorter than `count` seconds is sent slowed down, like prepare_animated does."""
    b64 = base64.b64encode(raw).decode()
    try:
        frames = video_frames(raw, count, max_side)
        sheet = contact_sheet(frames, clock=_seconds if gif else _clock) if len(frames) > 1 else None
    except Exception as e:  # noqa: BLE001
        return b64, [], None, str(e), ""
    note = ""
    if gif:
        try:
            b64, note = _slow_clip(raw, count, min(max_side, 720)) or (b64, "")
        except Exception as e:  # noqa: BLE001 - the clip as it is still works
            log.info("GIF 放慢失敗，照原速送: %s", e)
    return b64, frames, sheet, "", note


def video_frames(raw: bytes, count: int, max_side: int = 1024) -> list[tuple[float, str, str]]:
    """`count` evenly spaced frames of a video: [(seconds, media_type, base64)]. Needs PyAV (pip install av)."""
    try:
        import av  # type: ignore
    except ImportError as e:
        raise RuntimeError("影片截圖需要先 pip install av") from e
    out: list[tuple[float, str, str]] = []
    with av.open(io.BytesIO(raw)) as box:
        if not box.streams.video:
            raise ValueError("這個檔案沒有畫面（可能是純音訊）")
        stream = box.streams.video[0]
        stream.thread_type = "AUTO"
        if stream.duration is not None and stream.time_base is not None:
            duration = float(stream.duration * stream.time_base)
        else:
            duration = (box.duration or 0) / 1_000_000
        if duration <= 0:   # unknown length: just take the first frames that decode
            for frame in box.decode(stream):
                out.append((float(frame.time or 0), *_encode(frame.to_image(), max_side)))
                if len(out) >= count:
                    break
            return out
        count = max(1, min(count, int(duration * 2)))   # a 0.5 s clip doesn't need 6 near-identical frames
        last_t = -1.0
        for i in range(count):
            at = duration * (i + 0.5) / count   # middle of each slice: skips black first/last frames
            box.seek(int(at / stream.time_base), stream=stream, backward=True, any_frame=False)
            pick = None
            for frame in box.decode(stream):
                pick = frame                    # past the end (or a single-frame clip): keep the last one seen
                if float(frame.time or 0) + 0.001 >= at:
                    break
            if pick is None:
                break
            t = float(pick.time or 0)
            if t > last_t:                      # the same frame twice adds nothing
                out.append((t, *_encode(pick.to_image(), max_side)))
                last_t = t
    return out


def prepare_animated(raw: bytes, count: int, max_side: int = 1024) -> tuple[str, list, tuple | None, str, str] | None:
    """Blocking (run it off the event loop). An animated GIF / WebP / APNG, read like a short video:
    (base64 of it as MP4 or "" if that failed, `count` evenly spaced frames, contact sheet, error or "",
    a note for the model when the MP4 was slowed down). None when the image isn't animated: use prepare_image."""
    img = Image.open(io.BytesIO(raw))
    if not getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) <= 1:
        return None
    starts, total = [], 0
    for i in range(img.n_frames):
        img.seek(i)
        d = img.info.get("duration") or 0
        starts.append(total)
        total += 100 if d <= 10 else d   # browsers play 0–10 ms frames at 100 ms; so do we
    picks: list[int] = []
    for k in range(max(1, count)):
        at = total * (k + 0.5) / max(1, count)   # middle of each slice, like video_frames
        i = max(j for j, s in enumerate(starts) if s <= at)
        if i not in picks:
            picks.append(i)
    frames = []
    for i in picks:
        img.seek(i)
        frames.append((starts[i] / 1000, *_encode(img.copy(), max_side)))
    sheet = contact_sheet(frames, clock=_seconds) if len(frames) > 1 else None
    # Video models sample about 2 frames a second and pair them up (Qwen-VL), so a 2-second GIF would be seen
    # as ~2 moments. Stretch short GIFs to at least `count` seconds: about one moment per frame we'd have sent.
    slow = max(1.0, count * 1000 / total)

    def picture(i: int) -> Image.Image:
        img.seek(i)
        return img.copy()

    try:
        mp4 = _frames_mp4(picture, img.size, starts, total, min(max_side, 720), slow)
        b64, err, note = base64.b64encode(mp4).decode(), "", _slow_note(total, slow)
    except Exception as e:  # noqa: BLE001 - the frames still work
        b64, err, note = "", str(e), ""
    return b64, frames, sheet, err, note


def _slow_note(total_ms: float, slow: float) -> str:
    if slow <= 1.05:
        return ""
    return f"（這個動圖原本長 {total_ms / 1000:.1f} 秒，為了看清楚放慢成 {total_ms * slow / 1000:.1f} 秒）"


def _slow_clip(raw: bytes, count: int, max_side: int) -> tuple[str, str] | None:
    """A short MP4 clip (GIF from Tenor / Giphy) re-encoded `count` seconds long; None if it's long enough."""
    import av  # type: ignore
    pics: list[Image.Image] = []
    starts: list[int] = []
    with av.open(io.BytesIO(raw)) as box:
        stream = box.streams.video[0]
        for frame in box.decode(stream):
            t = int(float(frame.time or 0) * 1000)
            if starts and t <= starts[-1]:
                continue
            pic = frame.to_image()
            pic.thumbnail((max_side, max_side))
            pics.append(pic)
            starts.append(t)
            if len(pics) > 1500:   # not a short clip after all
                return None
    if len(pics) < 2:
        return None
    total = starts[-1] + (starts[-1] - starts[-2])   # the last frame lasts as long as the one before it
    slow = max(1.0, count * 1000 / total)
    if slow <= 1.05:
        return None
    mp4 = _frames_mp4(lambda i: pics[i], pics[0].size, starts, total, max_side, slow)
    return base64.b64encode(mp4).decode(), _slow_note(total, slow)


MP4_FPS = 10


def _frames_mp4(picture, size: tuple[int, int], starts: list[int], total: int, max_side: int,
                slow: float = 1.0) -> bytes:
    """Frames (`picture(i)` is frame i, shown from `starts[i]` ms) as a constant-frame-rate H.264 MP4 (MP4_FPS,
    each frame repeated for as long as it shows, everything `slow` times longer), for models that take video:
    servers sample video frames by time, and a variable frame rate confuses some of them."""
    import av  # type: ignore
    w, h = size
    scale = min(1.0, max_side / max(w, h))
    w, h = max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)   # yuv420p needs even sizes
    cache: dict[int, Image.Image] = {}

    def frame_at(ms: float) -> Image.Image:
        i = max(j for j, s in enumerate(starts) if s <= ms)
        if i not in cache:
            rgba = picture(i).convert("RGBA")
            flat = Image.new("RGB", rgba.size, "white")   # transparent parts on white, as Discord shows them
            flat.paste(rgba, mask=rgba)
            cache.clear()   # frames come in order: keep only the current one
            cache[i] = flat.resize((w, h), Image.LANCZOS)
        return cache[i]

    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as box:
        codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
        stream = box.add_stream(codec, rate=MP4_FPS)
        stream.width, stream.height, stream.pix_fmt = w, h, "yuv420p"
        if codec == "libx264":
            stream.options = {"preset": "veryfast", "crf": "23"}
        for n in range(max(2, round(total * slow * MP4_FPS / 1000))):
            vf = av.VideoFrame.from_image(frame_at(min(n * 1000 / MP4_FPS / slow, total - 1)))
            vf.pts = n
            for packet in stream.encode(vf):
                box.mux(packet)
        for packet in stream.encode():
            box.mux(packet)
    return buf.getvalue()


def prepare_image(raw: bytes, max_side: int = 1568) -> tuple[str, str]:
    """Normalise any image to JPEG/PNG within max_side. Returns (media_type, base64)."""
    img = Image.open(io.BytesIO(raw))
    img.seek(0)  # first frame of animated gif/webp
    return _encode(img, max_side)


async def download(url: str, session: aiohttp.ClientSession) -> bytes | None:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200 or (r.content_length or 0) > MAX_DOWNLOAD:
                return None
            data = await r.content.read(MAX_DOWNLOAD + 1)
            return None if len(data) > MAX_DOWNLOAD else data
    except Exception as e:  # noqa: BLE001
        log.warning("下載失敗 %s: %s", url, e)
        return None


class Transcriber:
    def __init__(self, cfg: TranscriptionConfig):
        self.cfg = cfg
        self._local_model = None
        self._client: openai.AsyncOpenAI | None = None

    @property
    def enabled(self) -> bool:
        return self.cfg.mode != "disabled"

    async def transcribe(self, data: bytes, filename: str) -> str:
        if self.cfg.mode == "openai":
            if self._client is None:
                self._client = openai.AsyncOpenAI(api_key=self.cfg.api_key or "none",
                                                  base_url=self.cfg.base_url or None, timeout=120)
            kwargs = {"model": self.cfg.model, "file": (filename, data)}
            if self.cfg.language:
                kwargs["language"] = self.cfg.language
            resp = await self._client.audio.transcriptions.create(**kwargs)
            return (getattr(resp, "text", None) or str(resp)).strip()
        if self.cfg.mode == "local":
            return await asyncio.to_thread(self._transcribe_local, data)
        return ""

    def _transcribe_local(self, data: bytes) -> str:
        if self._local_model is None:
            try:
                from faster_whisper import WhisperModel  # type: ignore
            except ImportError as e:
                raise RuntimeError("本地語音辨識需要先 pip install faster-whisper") from e
            log.info("載入 faster-whisper 模型 %s ...", self.cfg.local_model)
            self._local_model = WhisperModel(self.cfg.local_model, device=self.cfg.local_device)
        segments, _ = self._local_model.transcribe(io.BytesIO(data), language=self.cfg.language or None)
        return "".join(s.text for s in segments).strip()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
