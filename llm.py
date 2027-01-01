"""Provider-agnostic chat completion for OpenAI-compatible and Anthropic-compatible servers.

Internal message format:
    {"role": "user" | "assistant", "content": [part, ...]}
    part = {"type": "text", "text": str}
         | {"type": "image", "media_type": "image/jpeg", "data": "<base64>"}
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from functools import partial
from collections.abc import Awaitable, Callable

import anthropic
import openai

from config import ProviderConfig

log = logging.getLogger(__name__)

ToolHandler = Callable[[str, dict], Awaitable[str]]   # (tool name, arguments) -> result text


def _parse_args(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)

# tool calls some models (e.g. Qwen) write as plain text when no tools are offered, or when the server's parser
# misses them: <tool_call><function=web_search><parameter=queries>...</parameter></function></tool_call>
_TOOL_BLOCK_RE = re.compile(r"<tool_call>.*?(?:</tool_call>|\Z)|<function=[^>]*>.*?(?:</function>|\Z)",
                            re.DOTALL | re.IGNORECASE)
_TOOL_TAG_RE = re.compile(r"</?(?:tool_call|function|parameter)(?:=[^>]*)?>", re.IGNORECASE)
_TEXT_FUNC_RE = re.compile(r"<function=([^>\s]+)\s*>(.*?)(?:</function>|\Z)", re.DOTALL | re.IGNORECASE)
_TEXT_PARAM_RE = re.compile(r"<parameter=([^>\s]+)\s*>(.*?)(?:</parameter>|(?=<parameter=)|\Z)",
                            re.DOTALL | re.IGNORECASE)
_TEXT_JSON_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*(?:</tool_call>|\Z)", re.DOTALL | re.IGNORECASE)
# said to a model that has no tool rounds left (or never had tools) but still wants to call one
OUT_OF_TOOLS = ("[系統提示：現在不能再使用工具了（搜尋、讀網頁、記筆記都不行）。請根據上面已經有的資料直接回覆；"
                "查不到的部分就照實說，不要寫工具呼叫，也不要說「我查一下」。]")


def has_tool_markup(text: str) -> bool:
    return bool(_TOOL_TAG_RE.search(text or ""))


def strip_tool_markup(text: str) -> str:
    """Drop tool-call text a model wrote into its reply; whatever real reply is around it stays."""
    if not has_tool_markup(text):
        return text
    text = _TOOL_TAG_RE.sub("", _TOOL_BLOCK_RE.sub("", text))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _param_value(raw: str):
    raw = raw.strip()
    try:
        return json.loads(raw) if raw[:1] in "[{\"" or raw in ("true", "false", "null") or raw.isdigit() else raw
    except json.JSONDecodeError:
        return raw


def text_tool_calls(text: str, offered: set[str]) -> list[tuple[str, dict]]:
    """Tool calls the model wrote as text instead of real calls: [(name, arguments)], only for offered tools.
    Reads Qwen's XML form (<function=name><parameter=key>value</parameter></function>) and the JSON form
    (<tool_call>{"name": ..., "arguments": {...}}</tool_call>)."""
    if not has_tool_markup(text):
        return []
    calls: list[tuple[str, dict]] = []
    for name, body in _TEXT_FUNC_RE.findall(text):
        args = {k: _param_value(v) for k, v in _TEXT_PARAM_RE.findall(body)}
        calls.append((name.strip(), args))
    if not calls:
        for raw in _TEXT_JSON_CALL_RE.findall(text):
            data = _parse_args(raw)
            args = data.get("arguments", data.get("parameters", {}))
            if isinstance(args, str):
                args = _parse_args(args)
            if data.get("name"):
                calls.append((str(data["name"]), args if isinstance(args, dict) else {}))
    return [(n, a) for n, a in calls if n in offered]


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def video_part(media_type: str, data_b64: str, name: str = "", frames: list[dict] | None = None,
               sheet: dict | None = None, kind: str = "影片", note: str = "") -> dict:
    """A whole video. `frames` (image parts with time labels) stand in for it on models that cannot take video;
    `sheet` (all frames in one image) where the server takes only a few images per request.
    `kind` names it to the model: 影片, or 動圖 for an animated GIF / sticker. `note` goes along with the video
    itself (e.g. that a short GIF was slowed down). A long video also gets "pieces" (see media.video_pieces)."""
    return {"type": "video", "media_type": media_type, "data": data_b64, "name": name, "frames": frames or [],
            "sheet": sheet, "kind": kind, "note": note}


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def media_for(parts: list[dict], native_video: bool, max_images: int = 0) -> list[dict]:
    """Turn video parts into what a model can take: the video itself, its frames as images, or (when the frames
    would go over `max_images` for this message, 0 = no cap) one image with all the frames."""
    budget = (max_images - sum(p["type"] == "image" for p in parts)) if max_images > 0 else 10 ** 6
    out: list[dict] = []
    for p in parts:
        if p["type"] != "video":
            out.append(p)
            continue
        if native_video and p["data"]:
            if p.get("note"):
                out.append(text_part(p["note"]))
            if p.get("pieces"):
                name, n = f"{p.get('kind', '影片')}「{p['name']}」", len(p["pieces"])
                out.append(text_part(f"[{name}太長，依時間順序切成 {n} 段，是同一部影片：]"))
                for i, (start, end, data) in enumerate(p["pieces"], 1):
                    out.append(text_part(f"[第 {i} 段，原片的 {_clock(start)}～{_clock(end)}：]"))
                    out.append({**p, "data": data, "pieces": None})
                continue
            out.append(dict(p))   # frames stay along: used if the server refuses the video
            continue
        shots = sum(f["type"] == "image" for f in p["frames"])
        if shots and shots <= budget:
            out.append(text_part(f"[{p.get('kind', '影片')}「{p['name']}」的 {shots} 張截圖，依時間順序：]"))
            out += p["frames"]
            budget -= shots
        elif shots and p.get("sheet") and budget >= 1:
            out.append(text_part(f"[{p.get('kind', '影片')}「{p['name']}」的 {shots} 張截圖拼成一張圖，依編號（左上到右下）是時間順序，"
                                 "左上角標著時間：]"))
            out.append(p["sheet"])
            budget -= 1
        else:
            out.append(text_part(f"[這則訊息附了{p.get('kind', '影片')}「{p['name']}」，但你看不到內容；被問到就老實說看不到，不要猜。]"))
    return out


def limit_images(messages: list[dict], cap: int) -> list[dict]:
    """Keep only the newest `cap` images in the conversation (0 = no cap); older ones become a short note."""
    if cap <= 0:
        return messages
    seen = 0
    out = []
    for m in reversed(messages):
        content = []
        for p in reversed(m["content"]):
            if p["type"] == "image":
                seen += 1
                if seen > cap:
                    p = text_part("[圖片（超過模型一次能看的張數，略過）]")
            content.append(p)
        out.append({**m, "content": content[::-1]})
    return out[::-1]


_IMAGE_CAP_RE = re.compile(r"at most (\d+) images?", re.I)


def _unseen(p: dict) -> dict:
    return text_part(f"[{p.get('kind', '影片')}]" if p["type"] == "video" else "[圖片]")


def image_part(media_type: str, data_b64: str) -> dict:
    return {"type": "image", "media_type": media_type, "data": data_b64}


class CutOff(Exception):
    """The model hit its output limit, so its answer is incomplete (see complete(whole=True))."""

    def __init__(self):
        super().__init__("模型輸出到一半就到長度上限，內容不完整")


def strip_think(text: str) -> str:
    text = _THINK_RE.sub("", text)
    # unterminated reasoning block (model hit max_tokens while thinking)
    if re.match(r"\s*<think>", text, re.I):
        return ""
    return text.strip()


def _merge_turns(messages: list[dict]) -> list[dict]:
    """Merge consecutive same-role turns and make sure the conversation starts with a user turn."""
    merged: list[dict] = []
    for m in messages:
        parts = [p for p in m["content"] if p["type"] != "text" or p["text"]]
        if not parts:
            continue
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"].append(text_part("\n"))
            merged[-1]["content"].extend(parts)
        else:
            merged.append({"role": m["role"], "content": list(parts)})
    if not merged or merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": [text_part("（對話開始）")]})
    return merged


def _join_text(parts: list[dict]) -> str:
    out: list[str] = []
    for p in parts:
        if p["type"] != "text":
            continue
        if out and p["text"] != "\n" and out[-1] != "\n":
            out.append("\n")
        out.append(p["text"])
    return "".join(out)


class LLMClient:
    def __init__(self, cfg: ProviderConfig):
        self.cfg = cfg
        self._image_cap = 0   # learned from a server error ("at most N images"); 0 = not known
        headers = dict(cfg.extra_headers) or None
        if cfg.type == "anthropic":
            self._client = anthropic.AsyncAnthropic(
                api_key=cfg.api_key or "none", base_url=cfg.base_url or None,
                timeout=cfg.timeout, default_headers=headers, max_retries=1)
        else:
            self._client = openai.AsyncOpenAI(
                api_key=cfg.api_key or "none", base_url=cfg.base_url or None,
                timeout=cfg.timeout, default_headers=headers, max_retries=1)

    async def close(self) -> None:
        await self._client.close()

    async def complete(self, system: str, messages: list[dict], *, max_tokens: int | None = None,
                       temperature: float | None = None, tools: list[dict] | None = None,
                       tool_handler: ToolHandler | None = None, max_tool_rounds: int = 3,
                       whole: bool = False) -> str:
        """Generate a reply. With `tools` + `tool_handler`, the model may call tools (e.g. web search)
        up to `max_tool_rounds` times before it has to answer. `whole`: raise CutOff instead of returning an
        answer that stops half-way (for text that replaces something, such as a memory note)."""
        original = _merge_turns(messages)

        def prepare(native: bool) -> list[dict]:
            """Videos -> the video / frames / one contact sheet / a note, within the server's image cap."""
            cap = self._image_cap or self.cfg.max_images_per_request
            return limit_images([{**m, "content": [
                _unseen(p) if p["type"] != "text" and not self.cfg.supports_vision else p
                for p in media_for(m["content"], native, cap)]} for m in original], cap)

        messages = prepare(self.cfg.supports_video and self.cfg.type == "openai")
        max_tokens = max_tokens or self.cfg.max_tokens
        temperature = self.cfg.temperature if temperature is None else temperature
        if not (tools and tool_handler and self.cfg.supports_tools):
            tools, max_tool_rounds = None, 0
        run = partial(self._anthropic if self.cfg.type == "anthropic" else self._openai, whole=whole)
        has_images = any(p["type"] != "text" for m in messages for p in m["content"])
        try:
            return await run(system, messages, max_tokens, temperature, tools, tool_handler, max_tool_rounds)
        except (openai.BadRequestError, anthropic.BadRequestError) as e:
            # The server refused the request. Drop what it most likely objects to (images first, then tools)
            # and try once more, instead of failing the whole reply.
            found = _IMAGE_CAP_RE.search(str(e))
            if found and int(found.group(1)) > 0:
                # "a request may hold at most 4 images": remember the server's cap and retry within it
                self._image_cap = int(found.group(1))
                log.warning("%s 一次最多收 %d 張圖（可以在「AI 服務」頁設定），照這個上限重送", self.cfg.name,
                            self._image_cap)
                messages = prepare(False)
                try:
                    return await run(system, messages, max_tokens, temperature, tools, tool_handler, max_tool_rounds)
                except (openai.BadRequestError, anthropic.BadRequestError) as e2:
                    e = e2
            if any(p["type"] == "video" for m in messages for p in m["content"]):
                log.warning("%s 不接受影片（設定裡勾了能直接看影片，但伺服器拒收），改送截圖重試：%s", self.cfg.name, e)
                messages = prepare(False)
                try:
                    return await run(system, messages, max_tokens, temperature, tools, tool_handler, max_tool_rounds)
                except (openai.BadRequestError, anthropic.BadRequestError) as e2:
                    e = e2
            if has_images:
                log.warning("%s 不接受圖片或影片（設定裡勾了能看，但伺服器拒收），拿掉後重試：%s", self.cfg.name, e)
                messages = [{**m, "content": [p if p["type"] == "text" else
                                              text_part(f"[這裡有一{'段' + p.get('kind', '影片') if p['type'] == 'video' else '張圖片'}，"
                                                        "但目前的模型伺服器收不了，你看不到內容；被問到就老實說看不到。]")
                                              for p in m["content"]]}
                            for m in messages]
                try:
                    return await run(system, messages, max_tokens, temperature, tools, tool_handler, max_tool_rounds)
                except (openai.BadRequestError, anthropic.BadRequestError) as e2:
                    e = e2
            if not tools:
                raise e
            log.warning("%s 不接受工具呼叫，改用不帶工具的方式重試：%s", self.cfg.name, e)
            return await run(system, messages, max_tokens, temperature, None, None, 0)

    def _common_kwargs(self, max_tokens, temperature) -> dict:
        kwargs: dict = {"model": self.cfg.model}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if self.cfg.extra_body:
            kwargs["extra_body"] = dict(self.cfg.extra_body)
        return kwargs

    # ---- OpenAI dialect --------------------------------------------------
    async def _openai(self, system, messages, max_tokens, temperature, tools, tool_handler, rounds,
                      whole=False) -> str:
        conv: list[dict] = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m["role"] == "assistant" or all(p["type"] == "text" for p in m["content"]):
                # plain string content is the most widely supported form on local servers
                conv.append({"role": m["role"], "content": _join_text(m["content"])})
                continue
            content = []
            for p in m["content"]:
                if p["type"] == "text":
                    content.append({"type": "text", "text": p["text"]})
                elif p["type"] == "video":
                    content.append({"type": "video_url",
                                    "video_url": {"url": f"data:{p['media_type']};base64,{p['data']}"}})
                else:
                    content.append({"type": "image_url",
                                    "image_url": {"url": f"data:{p['media_type']};base64,{p['data']}"}})
            conv.append({"role": m["role"], "content": content})
        kwargs = self._common_kwargs(max_tokens, temperature)
        kwargs[self.cfg.max_tokens_param] = max_tokens
        if self.cfg.reasoning_effort:
            kwargs["reasoning_effort"] = self.cfg.reasoning_effort
        oa_tools = [{"type": "function", "function": t} for t in tools] if tools else None
        offered = {t["name"] for t in tools} if tools else set()

        for round_no in range(rounds + 1):
            use_tools = oa_tools if round_no < rounds else None   # last round: must answer
            if not use_tools and conv and conv[-1]["role"] == "tool":
                # Out of tool rounds. Without tools in the request a model that still wants to search writes the
                # call as text (and the reply is lost), so say plainly that it has to answer now.
                conv.append({"role": "user", "content": OUT_OF_TOOLS})
            resp = await self._client.chat.completions.create(
                messages=conv, **({"tools": use_tools} if use_tools else {}), **kwargs)
            if not resp.choices:
                return ""
            msg = resp.choices[0].message
            content = msg.content or ""
            calls = [(c.id, c.function.name, _parse_args(c.function.arguments), c.model_dump(exclude_none=True))
                     for c in msg.tool_calls or []]
            if not calls and use_tools:
                # the call came back as text (the server's parser missed it): make it the real call it meant to be
                for k, (name, args) in enumerate(text_tool_calls(_THINK_RE.sub("", content), offered)):
                    cid = f"call_text_{round_no}_{k}"
                    calls.append((cid, name, args, {"id": cid, "type": "function", "function": {
                        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}}))
                if calls:
                    log.warning("%s 把工具呼叫寫成文字了，照它寫的執行：%s", self.cfg.name,
                                "、".join(n for _, n, _, _ in calls))
                    content = strip_tool_markup(content)
            if not calls or not use_tools:
                if has_tool_markup(_THINK_RE.sub("", content)):
                    # tools are off (or used up) but it still wrote a call: tell it so and ask once more
                    log.warning("%s 沒有工具可用了還寫工具呼叫，提醒它直接回答再試一次", self.cfg.name)
                    if conv[-1].get("content") != OUT_OF_TOOLS:
                        conv.append({"role": "user", "content": OUT_OF_TOOLS})
                    resp = await self._client.chat.completions.create(messages=conv, **kwargs)
                    content = resp.choices[0].message.content or "" if resp.choices else ""
                if whole and resp.choices and resp.choices[0].finish_reason == "length":
                    raise CutOff()
                return content
            conv.append({"role": "assistant", "content": content, "tool_calls": [raw for _, _, _, raw in calls]})
            for cid, name, args, _ in calls:
                result = await tool_handler(name, args)
                conv.append({"role": "tool", "tool_call_id": cid, "content": result})
        return ""

    # ---- Anthropic dialect -----------------------------------------------
    async def _anthropic(self, system, messages, max_tokens, temperature, tools, tool_handler, rounds,
                         whole=False) -> str:
        conv = []
        for m in messages:
            content = []
            for p in m["content"]:
                if p["type"] == "text":
                    if content and content[-1]["type"] == "text":
                        content[-1]["text"] += ("" if p["text"] == "\n" else "\n") + p["text"]
                    else:
                        content.append({"type": "text", "text": p["text"]})
                else:
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": p["media_type"], "data": p["data"]}})
            conv.append({"role": m["role"], "content": content})
        kwargs = self._common_kwargs(max_tokens, temperature)
        kwargs["max_tokens"] = max_tokens
        kwargs.update(anthropic_effort(self.cfg.reasoning_effort))
        # The Anthropic SDK no longer has a `temperature` argument; Anthropic-compatible servers that still take
        # it get it in the request body. Not sent while thinking (the API rejects a custom temperature then).
        temp = kwargs.pop("temperature", None)
        if temp is not None and kwargs.get("thinking", {}).get("type", "disabled") == "disabled":
            kwargs["extra_body"] = {"temperature": temp, **kwargs.get("extra_body", {})}
        if system:
            kwargs["system"] = system
        an_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                    for t in tools] if tools else None

        for round_no in range(rounds + 1):
            extra: dict = {}
            if an_tools:
                # tools must stay declared once tool blocks are in the history; on the last round forbid new calls
                extra["tools"] = an_tools
                if round_no >= rounds:
                    extra["tool_choice"] = {"type": "none"}
            resp = await self._client.messages.create(messages=conv, **extra, **kwargs)
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            uses = [b for b in resp.content if getattr(b, "type", "") == "tool_use"]
            if whole and resp.stop_reason == "max_tokens":
                raise CutOff()
            if resp.stop_reason != "tool_use" or not uses or round_no >= rounds:
                return text
            conv.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]})
            results = []
            for b in uses:
                out = await tool_handler(b.name, b.input if isinstance(b.input, dict) else {})
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out})
            conv.append({"role": "user", "content": results})
        return ""


ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def anthropic_effort(effort: str) -> dict:
    """The thinking effort setting in the Anthropic dialect: "" = send nothing (model default), "none" = no
    thinking, otherwise adaptive thinking at that effort (OpenAI's "minimal" maps to "low")."""
    effort = effort.strip().lower()
    if not effort:
        return {}
    if effort == "none":
        return {"thinking": {"type": "disabled"}}
    effort = {"minimal": "low"}.get(effort, effort)
    if effort not in ANTHROPIC_EFFORTS:
        raise ValueError(f"Anthropic 不支援思考強度「{effort}」，可用：none、{'、'.join(ANTHROPIC_EFFORTS)}")
    return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}


class LLMPool:
    """Caches one client per provider config so connections are reused."""

    def __init__(self):
        self._clients: dict[str, tuple[ProviderConfig, LLMClient]] = {}

    def get(self, cfg: ProviderConfig) -> LLMClient:
        cached = self._clients.get(cfg.name)
        if cached and cached[0] == cfg:
            return cached[1]
        if cached:   # settings changed: close the old connection pool in the background
            try:
                asyncio.get_running_loop().create_task(cached[1].close())
            except RuntimeError:
                pass
        client = LLMClient(cfg)
        self._clients[cfg.name] = (cfg.model_copy(deep=True), client)
        return client

    async def close(self) -> None:
        for _, c in self._clients.values():
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()
