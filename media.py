"""Image preparation and speech-to-text for Discord attachments."""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import wave
from pathlib import PurePosixPath

import aiohttp
import openai
from PIL import Image

from config import ProviderConfig, TranscriptionConfig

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
                  gif: bool = False, max_bytes: float = float("inf")) -> tuple[str, list, tuple | None, str, str]:
    """Blocking (run it off the event loop): (base64 of the whole video, or "" when it is over `max_bytes`; frames,
    contact sheet, error or "", note for the model or ""). `gif`: a GIF clip (Tenor / Giphy): the sheet is labelled in
    tenths of a second, and a clip shorter than `count` seconds is sent slowed down, like prepare_animated does."""
    b64 = base64.b64encode(raw).decode() if raw and len(raw) <= max_bytes else ""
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


def media_length(raw: bytes) -> float:
    """Blocking. How many seconds an audio or video file says it lasts; 0 when it doesn't say."""
    import av  # type: ignore
    with av.open(io.BytesIO(raw)) as box:
        lengths = [float(s.duration * s.time_base) for s in (*box.streams.video, *box.streams.audio)
                   if s.duration and s.time_base]
        return max(lengths, default=(box.duration or 0) / 1_000_000)


def first_part(raw: bytes, seconds: float) -> bytes:
    """Blocking. The first `seconds` of an audio or video file, never more (model servers refuse even a fraction of a
    second over their limit), not re-encoded: an MP4 when there is a picture. The end of `raw` may be missing (a
    download that was stopped). Raises when it can't be cut."""
    import av  # type: ignore

    def cut(sound: bool) -> bytes:
        buf = io.BytesIO()
        with av.open(io.BytesIO(raw)) as box:
            picture = box.streams.video[:1]
            streams = [*picture, *(box.streams.audio[:1] if sound or not picture else ())]
            with av.open(buf, "w", format="mp4" if picture else "matroska") as out:
                to = {s.index: out.add_stream_from_template(s) for s in streams}
                done: set[int] = set()
                got = 0
                try:
                    for packet in box.demux(streams):
                        at = packet.dts if packet.dts is not None else packet.pts
                        if at is None or packet.stream.index in done:
                            continue
                        end = max(at, packet.pts or at) + (packet.duration or 0)   # when it stops being shown / heard
                        if float(end * packet.time_base) > seconds:
                            done.add(packet.stream.index)
                            if len(done) == len(streams):
                                break
                            continue
                        packet.stream = to[packet.stream.index]
                        out.mux(packet)
                        got += 1
                except (av.error.InvalidDataError, av.error.EOFError):   # where the download was stopped
                    pass
                if not got:
                    raise ValueError("沒有可以用的內容")
        return buf.getvalue()

    try:
        return cut(True)
    except Exception:  # noqa: BLE001 - e.g. a sound format MP4 can't hold; it is listened to separately anyway
        return cut(False)


PIECE_SECONDS = 600     # Basalt refuses a longer video, but takes several in one request
MAX_PIECES = 12
MAX_PIECES_BYTES = 200 * 1024 * 1024   # all of them together


def video_pieces(raw: bytes, max_bytes: float) -> list[tuple[float, float, str]]:
    """Blocking. A video that is too long or too big to send whole, as MP4s of at most PIECE_SECONDS and `max_bytes`
    each: [(start second, end second, base64)]. Not re-encoded, so every piece starts at a key frame. [] when it can
    go as it is, or can't be divided like that."""
    import av  # type: ignore
    if len(raw) <= max_bytes and media_length(raw) <= PIECE_SECONDS:
        return []
    if len(raw) > MAX_PIECES_BYTES:
        return []
    with av.open(io.BytesIO(raw)) as box:
        stream = box.streams.video[0]
        base = stream.time_base
        # runs of frames between key frames: [first dts, last end, bytes, packets]
        runs: list[list] = []
        for p in box.demux(stream):
            if p.dts is None:
                continue
            if p.is_keyframe or not runs:
                runs.append([p.dts, p.dts, 0, []])
            run = runs[-1]
            run[1] = max(run[1], max(p.dts, p.pts if p.pts is not None else p.dts) + (p.duration or 0))
            run[2] += p.size + 64   # the file's own index takes a little per frame
            run[3].append(p)

        def divide(seconds: float) -> list[list[list]]:
            groups: list[list[list]] = []
            size = 0
            for run in runs:
                if groups and float((run[1] - groups[-1][0][0]) * base) <= seconds and size + run[2] <= max_bytes:
                    groups[-1].append(run)
                    size += run[2]
                else:
                    groups.append([run])
                    size = run[2]
            return groups

        groups = divide(PIECE_SECONDS)
        # pieces of about the same length instead of full ones and a scrap at the end
        total = float((max(r[1] for r in runs) - runs[0][0]) * base)
        for share in (1.02, 1.1, 1.25):
            even = divide(min(PIECE_SECONDS, total / len(groups) * share))
            if len(even) == len(groups):
                groups = even
                break
        if len(groups) > MAX_PIECES:
            return []
        out, origin = [], runs[0][0]
        for group in groups:
            first, last, buf = group[0][0], max(r[1] for r in group), io.BytesIO()
            if float((last - first) * base) > PIECE_SECONDS:   # no key frame for that long
                return []
            with av.open(buf, "w", format="mp4") as mp4:
                to = mp4.add_stream_from_template(stream)
                for run in group:
                    for p in run[3]:
                        p.dts, p.pts = p.dts - first, (p.pts if p.pts is not None else p.dts) - first
                        p.stream = to
                        mp4.mux(p)
            if buf.tell() > max_bytes:
                return []
            out.append((float((first - origin) * base), float((last - origin) * base),
                        base64.b64encode(buf.getvalue()).decode()))
        return out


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


SOUND_RATE = 16000   # what speech models work with; mono, 16 bit
MAX_SOUND_SECONDS = 3600   # the rest of a longer recording is not listened to
ONLY_FIRST = "只聽了前"   # said, with the minutes, when a recording was longer than allowed
SILENT_RMS = 12      # quieter than this all the way through (of 32767): nothing to hear


def sound_track(raw: bytes, max_seconds: float = 0) -> tuple[bytes, bool]:
    """Blocking. (the sound of an audio or video file as 16 kHz mono 16-bit samples, b"" when it has no sound track or
    only silence; whether there was more than `max_seconds` of it, which is left out). 0 = no limit. Needs PyAV."""
    import av  # type: ignore
    most = min(max_seconds, MAX_SOUND_SECONDS) if max_seconds > 0 else MAX_SOUND_SECONDS
    enough = int((most + 1) * SOUND_RATE) * 2   # a file "10 minutes long" is often a moment more
    out = bytearray()
    with av.open(io.BytesIO(raw)) as box:
        if not box.streams.audio:
            return b"", False
        shaper = av.AudioResampler(format="s16", layout="mono", rate=SOUND_RATE)

        def take(frames) -> None:
            for f in frames:
                out.extend(bytes(f.planes[0])[: f.samples * 2])

        for packet in box.demux(box.streams.audio[0]):
            if len(out) > enough:
                break
            try:
                for frame in packet.decode():
                    take(shaper.resample(frame))
            except av.error.InvalidDataError:   # a damaged bit in the middle: the rest still counts
                continue
        take(shaper.resample(None))
    more = len(out) > enough
    pcm = bytes(out[:int(most * SOUND_RATE) * 2] if more else out)
    return pcm if _loudness(pcm) >= SILENT_RMS else b"", more


def _loudness(pcm: bytes) -> int:
    import audioop   # part of Python up to 3.12, then the audioop-lts package
    return max((audioop.rms(pcm[i:i + SOUND_RATE * 2], 2) for i in range(0, len(pcm), SOUND_RATE * 2)), default=0)


def _wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SOUND_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def sound_pieces(pcm: bytes, max_seconds: float) -> list[tuple[float, bytes]]:
    """[(start in seconds, WAV file)], each at most `max_seconds` long (0 = all in one). Cuts are made at the
    quietest moment in the last quarter of a piece, so words are rarely split."""
    import audioop
    step = SOUND_RATE * 2 // 5   # 0.2 s in bytes
    size = max(int(max_seconds * 5), 5) * step if max_seconds > 0 else len(pcm)
    out, at = [], 0
    while at < len(pcm):
        end = len(pcm)
        if end - at > size:
            tries = range(at + size * 3 // 4 // step * step, at + size, step)
            end = min(tries, key=lambda i: audioop.rms(pcm[i:i + step], 2)) + step // 4 * 2
        out.append((at / (SOUND_RATE * 2), _wav(pcm[at:end])))
        at = end
    return out


class Transcriber:
    """Sound to text, with the AI service chosen for it or faster-whisper on this computer. Whole recordings
    only: a piece is sent, the finished text comes back."""

    def __init__(self, cfg: TranscriptionConfig, provider: ProviderConfig | None = None):
        self.cfg = cfg
        self.provider = provider
        self._local_model = None
        self._client: openai.AsyncOpenAI | None = None

    @property
    def enabled(self) -> bool:
        return self.cfg.mode == "local" or (self.cfg.mode == "provider" and self.provider is not None)

    async def transcribe(self, data: bytes, max_seconds: float = 0) -> str:
        """The words in an audio or video file; "" when there is no sound or nothing was recognised.
        Only the first `max_seconds` are listened to (0 = no limit); the text ends with a remark when there was more.
        Recordings sent in several pieces get the start time in front of each."""
        if not self.enabled:
            return ""
        pcm, more = await asyncio.to_thread(sound_track, data, max_seconds)
        if not pcm:
            return ""
        limit = self.provider.audio_max_seconds if self.cfg.mode == "provider" else 0
        pieces = await asyncio.to_thread(sound_pieces, pcm, limit)
        out: list[str] = []
        for start, wav in pieces:
            try:
                if self.cfg.mode == "local":
                    text = await asyncio.to_thread(self._transcribe_local, wav)
                elif self.provider.audio_api == "chat":
                    text = await self._listen(wav)
                else:
                    text = await self._transcribe_api(wav)
            except Exception as e:  # noqa: BLE001
                if isinstance(e, openai.APITimeoutError):
                    e = TimeoutError(f"等了 {self.provider.timeout:.0f} 秒還沒聽完，先放棄（上限是「AI 服務」頁的「逾時」）")
                if not out:
                    raise e
                log.warning("語音辨識到 %s 就中斷了，只用前面的部分：%s", _clock(start), e)
                out.append(f"（{_clock(start)} 之後的聲音沒有辨識出來）")
                break
            if text:
                out.append(f"（{_clock(start)}）{text}" if len(pieces) > 1 else text)
        if out and more:
            out.append(f"（{ONLY_FIRST} {round(len(pcm) / (SOUND_RATE * 2) / 60)} 分鐘，後面的沒有聽，不知道內容）")
        return "\n".join(out)

    def _api(self) -> openai.AsyncOpenAI:
        if self._client is None:
            p = self.provider
            self._client = openai.AsyncOpenAI(api_key=p.api_key or "none", base_url=p.base_url or None,
                                              timeout=p.timeout, default_headers=dict(p.extra_headers) or None,
                                              max_retries=0)   # sound that took too long once takes as long again
        return self._client

    async def _transcribe_api(self, wav: bytes) -> str:
        kwargs: dict = {"model": self.provider.model or "whisper-1", "file": ("audio.wav", wav, "audio/wav")}
        if self.cfg.language:
            kwargs["language"] = self.cfg.language
        if self.provider.extra_body:
            kwargs["extra_body"] = dict(self.provider.extra_body)
        resp = await self._api().audio.transcriptions.create(**kwargs)
        text = getattr(resp, "text", None)
        return (text if text is not None else resp if isinstance(resp, str) else "").strip()

    async def _listen(self, wav: bytes) -> str:
        """A chat model that takes sound (`input_audio`)."""
        p = self.provider
        ask = ("把這段錄音裡說的話逐字寫下來，說什麼語言就用什麼語言寫。沒有人說話時，用一句話描述聽到的聲音（音樂、環境聲…）。"
               "只輸出結果，不要加任何說明。")
        if self.cfg.language:
            ask += f"錄音的語言是 {self.cfg.language}。"
        kwargs: dict = {"model": p.model, p.max_tokens_param: max(p.max_tokens, 4096)}
        if p.temperature is not None:
            kwargs["temperature"] = p.temperature
        if p.reasoning_effort:
            kwargs["reasoning_effort"] = p.reasoning_effort
        if p.extra_body:
            kwargs["extra_body"] = dict(p.extra_body)
        resp = await self._api().chat.completions.create(messages=[{"role": "user", "content": [
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
            {"type": "text", "text": ask}]}], **kwargs)
        text = (resp.choices[0].message.content or "") if resp.choices else ""
        return re.sub(r"<think>.*?(?:</think>|\Z)", "", text, flags=re.S | re.I).strip()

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
