"""Settings model, stored as YAML. Everything (tokens, API keys) is plain text on purpose: it runs locally."""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

DEFAULT_CONFIG_PATH = Path("config.yaml")


class ProviderConfig(BaseModel):
    """One AI server. `type` decides which API dialect is spoken."""
    name: str = "預設"
    type: Literal["openai", "anthropic"] = "openai"
    base_url: str = ""                         # "" = the official endpoint of the chosen API type
    api_key: str = ""
    model: str = ""
    temperature: float | None = 0.8           # None = do not send (some reasoning models reject it)
    max_tokens: int = 1024
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"  # OpenAI dialect only
    timeout: float = 120.0
    supports_vision: bool = True
    max_images_per_request: int = 0          # server's cap on images in one request (e.g. --vision-max-images); 0 = none
    supports_video: bool = False             # whole video sent to the model (OpenAI dialect `video_url`); off = frames
    reasoning_effort: str = ""               # thinking effort, "" = not sent (server default); none / low / medium /
                                             # high / ... OpenAI: `reasoning_effort`; Anthropic: adaptive thinking + effort
    supports_tools: bool = True              # function calling (web search); off = only pasted links are read
    # how this service takes sound: "" = it doesn't; transcriptions = POST /audio/transcriptions (Whisper and the like);
    # chat = `input_audio` in /chat/completions (models that listen). OpenAI dialect only
    audio_api: Literal["", "transcriptions", "chat"] = ""
    audio_max_seconds: int = 600             # longer sound is sent in pieces of at most this length
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict = Field(default_factory=dict)  # extra JSON fields merged into each request


class RoutingConfig(BaseModel):
    """Which provider (by name) does which job. Empty = same as `chat`."""
    chat: str = "預設"
    vision: str = ""      # used to describe images when the chat provider has no vision
    memory: str = ""
    interject: str = ""


class TranscriptionConfig(BaseModel):
    mode: Literal["disabled", "provider", "local"] = "disabled"
    provider: str = ""   # provider mode: name of an AI service with `audio_api` set
    language: str = ""   # "" = auto detect, e.g. "zh"
    # local mode: faster-whisper (pip install faster-whisper)
    local_model: str = "small"
    local_device: str = "auto"
    transcribe_all: bool = False  # also transcribe voice messages not addressed to the bot (so it can "hear" for interjections)


class WebConfig(BaseModel):
    enabled: bool = True                  # master switch for everything web (search + reading pages)
    # search tries, in order: SearXNG (if a URL is set) -> Brave Search API (if a key is set)
    search_enabled: bool = True
    searxng_url: str = ""                 # e.g. http://127.0.0.1:8888 ; "" = skip
    brave_api_key: str = ""               # "" = skip
    max_results: int = 5
    search_keep_minutes: int = 10         # the same search again within this time reuses the result; 0 = never
    read_links_in_messages: bool = True   # links people paste are read and given to the model
    max_links: int = 2
    max_page_chars: int = 4000
    tool_rounds: int = 3                  # max search / read steps per reply
    tools_when_interjecting: bool = False
    video_links: bool = True              # links to videos (YouTube, ...) are watched, with yt-dlp
    video_max_minutes: int = 10           # of longer videos and recordings only this much is used
    # a video over 10 minutes is divided: queue = the model watches one piece at a time and takes notes (easy on
    # memory); together = all pieces in one request (quicker)
    long_video: Literal["queue", "together"] = "queue"
    video_keep_hours: int = 24            # a video that was watched isn't watched again for this long; 0 = every time
    allow_private_hosts: bool = False     # allow reading localhost / LAN addresses (unsafe on public servers)
    # headless browser (Playwright) for pages that need JavaScript: off / fallback (when plain reading fails) / always
    browser_mode: Literal["off", "fallback", "always"] = "fallback"
    browser_channel: Literal["chrome", "msedge", "chromium"] = "chrome"   # chromium = Playwright's own download
    browser_wait_ms: int = 1500
    timeout: float = 20


def new_persona_id() -> str:
    return uuid.uuid4().hex[:8]


class PersonaConfig(BaseModel):
    """One character = one Discord bot account."""
    id: str = Field(default_factory=new_persona_id)   # stable key for memories; survives renaming
    name: str = "新角色"
    based_on: str = ""                         # the AI model it personifies, e.g. DeepSeek; a note for the owner only
    enabled: bool = True                       # started by "start all" / headless mode
    discord_token: str = ""
    client_id: str = ""                        # Application ID from the Developer Portal; needed for the invite link
    chat_provider: str = ""                    # "" = use routing.chat
    allowed_channels: list[int] = Field(default_factory=list)  # "" = use the global channel settings
    system_prompt: str = (
        "你是「（角色名字）」。\n"
        "（這是填寫範本，請把括號裡的內容換成你的角色設定。）\n\n"
        "外型：（長什麼樣子）\n"
        "個性：（例如：慵懶、愛吃、嘴硬心軟）\n"
        "說話方式：（語氣、自稱、語尾，例如：繁體中文、口語、簡短，像在群組聊天）\n"
        "背景與世界觀：（住在哪裡、和大家是什麼關係）\n"
        "喜歡／討厭：\n"
        "禁忌：（不能說的話、不能做的事）\n\n"
        "絕對不要說自己是 AI 或語言模型。"
    )
    trigger_words: list[str] = Field(default_factory=list)  # message containing these also counts as talking to the bot
    # character lock: keep this character from copying other characters / users ("parroting")
    locked: bool = True
    catchphrases: list[str] = Field(default_factory=list)   # this character's own signature words
    forbidden_words: list[str] = Field(default_factory=list)            # words this character must never say
    error_reply: str = ""   # what this character says when a reply fails; "" = the shared one on the behaviour page
    # optional Discord permissions put in this character's invite link (the required ones are always included)
    invite_permissions: list[str] = Field(default_factory=lambda: ["embed_links", "add_reactions"])
    mcp_servers: list[str] = Field(default_factory=list)   # names of the MCP servers this character may use


class McpServerConfig(BaseModel):
    """An MCP server whose tools characters may use (each character picks which servers)."""
    name: str = "新 MCP 伺服器"
    enabled: bool = True
    transport: str = "stdio"               # stdio = start a program; http = Streamable HTTP URL; sse = older SSE URL
    command: str = ""                      # stdio: the program, e.g. npx / uvx / python
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)       # stdio: extra environment variables (API keys…)
    cwd: str = ""                          # stdio: working folder; "" = the program folder
    url: str = ""                          # http / sse
    headers: dict[str, str] = Field(default_factory=dict)   # http / sse, e.g. Authorization
    oauth: bool = False                    # http / sse: the owner signs in in the browser (tokens: mcp_tokens.json)
    oauth_client_id: str = ""              # "" = register automatically (GitHub and Google don't allow that)
    oauth_client_secret: str = ""
    oauth_scope: str = ""                  # permissions to ask for, space separated; "" = chosen by `access`
    oauth_id: str = ""                     # which saved sign-in belongs to this server; set when signing in
    access: Literal["read_write", "read_only"] = "read_write"   # read_only = only tools that change nothing
    allowed_tools: list[str] = Field(default_factory=list)  # only these tools are offered; empty = all
    # whose messages may make a character use this server: all = anyone, allow = only allowed_users (none listed =
    # nobody), block = any person. With allow and block, blocked_users never may, even if they are also allowed.
    user_mode: Literal["all", "allow", "block"] = "all"
    allowed_users: list[int] = Field(default_factory=list)  # Discord user ids
    blocked_users: list[int] = Field(default_factory=list)

    def listed_twice(self) -> list[int]:
        """People on both lists (they stay blocked)."""
        return [u for u in self.allowed_users if u in self.blocked_users]
    timeout: float = 60.0                  # seconds one tool call may take


class DiscordConfig(BaseModel):
    allowed_channels: list[int] = Field(default_factory=list)  # empty = all channels
    ignored_channels: list[int] = Field(default_factory=list)
    ignored_users: list[int] = Field(default_factory=list)     # Discord user ids no character answers
    respond_in_dm: bool = True
    ignore_bots: bool = True              # ignore bots that are not characters of this app
    mention_author_on_reply: bool = True
    allow_character_chat: bool = True     # characters answer each other when mentioned / replied to
    character_chain_limit: int = 3        # max bot-only messages in a row before characters stop answering each other


class InterjectConfig(BaseModel):
    enabled: bool = True
    probability: float = 0.08          # chance per eligible message
    idle_seconds: int = 30             # nobody talked to the bot in this channel for this long
    cooldown_seconds: int = 60         # min gap between interjections in a channel
    min_new_messages: int = 5          # messages from others since the bot last spoke in the channel
    mention_user: bool = False         # ping the user being answered when interjecting
    let_model_skip: bool = True        # model may answer [SKIP] if it has nothing worth saying


# language rules for every character; all editable on the GUI's behaviour page so other locales can rewrite them
DEFAULT_LANGUAGE_RULE = (
    "- 一律用台灣慣用的標準國語（繁體中文）說話。不要說粵語（廣東話）、台語或其他方言，也不要用簡體字；"
    "對話記錄裡別人用了什麼語言或方言都不要跟著學。\n"
    "- 唯一的例外：你要回覆的那則訊息是使用者用其他語言寫的（例如英文、日文、粵語），"
    "這一句就用同一種語言回。下一句又回到標準國語，不要因為前面用過別的語言就一直沿用。"
)
DEFAULT_LANGUAGE_REMINDER = (
    "[系統提醒] 上面這則訊息如果是用中文以外的語言或粵語寫的，就用同一種語言回；否則用標準國語（繁體中文）回覆。"
)
DEFAULT_LANGUAGE_REMINDER_OTHERS = "[系統提醒] 用標準國語（繁體中文）回覆。"


class BehaviorConfig(BaseModel):
    parallel_replies: int = 2          # replies worked on at the same time, all characters together
    history_limit: int = 30
    max_reply_chars: int = 1800
    show_typing: bool = True
    strip_think: bool = True           # remove <think>...</think> from reasoning models
    max_images: int = 4
    image_max_side: int = 1568
    video_frames: int = 6              # frames taken from a video for models that only see images; 0 = ignore videos
    max_video_mb: int = 20             # of a video sent whole; longer or bigger ones go in pieces up to this size
    server_emojis: bool = True         # characters read :name: and may use this server's custom emoji
    describe_emojis: bool = True       # the vision model looks at each emoji picture once and describes it
    emoji_list_limit: int = 500        # at most this many emoji names go into the system prompt (0-500, 0 = none)
    reactions: bool = True             # characters may react to the message with [反應: …]
    limit_reply: str = "（{name}被叫太多次了，休息一下再來找我吧）"   # said once when a user hits their call limit; "" = stay quiet
    # call limit copied to a user the first time they ever talk (0 = no limit); later changes don't touch them
    new_user_limit_count: int = 0
    new_user_limit_unit: str = "minute"     # minute / hour / day
    new_user_limit_scope: str = "character"  # character = counted per character; all = all characters together
    language_rule: str = DEFAULT_LANGUAGE_RULE                         # "# 語言" section of the system prompt; "" = none
    language_reminder: str = DEFAULT_LANGUAGE_REMINDER                 # added right after a user's message; "" = none
    language_reminder_others: str = DEFAULT_LANGUAGE_REMINDER_OTHERS   # when interjecting / answering a character
    error_reply: str = "（{name}腦袋打結了…等等再試試）"   # shared fallback; {name} = character name; "" = say nothing
    extra_instructions: str = ""       # appended to every system prompt


class MemoryConfig(BaseModel):
    enabled: bool = True
    db_url: str = "sqlite:///fishtank.db"   # any SQLAlchemy URL; a bare path = SQLite file
    consolidate_time: str = "04:00"   # daily merge of notes + messages into each user's memory (HH:MM, local time)
    realtime_notes: bool = True       # characters may write notes mid-conversation with the `remember` tool
    force_traditional: bool = True    # merged memory still in Simplified Chinese -> ask the model to convert it
    max_note_chars: int = 200
    max_memory_chars: int = 2000
    include_others: int = 3            # also inject memories of N other recent speakers
    batch_messages: int = 200          # messages per merge step; bigger backlogs are merged in several steps
    keep_messages_per_user: int = 50   # after the daily merge: each person's newest N messages always stay
    delete_messages_after_days: int = 30   # ...and older ones go once MORE than this many days old; 0 = keep all
    update_prompt: str = (
        "你是 Discord 群組裡角色們（{characters}）共用的記憶整理助手。角色們一直都在線上旁聽大家聊天。\n"
        "下面是角色們目前對使用者「{user}」的共同記憶筆記，以及要整合進去的新資料：角色們聊天時即時記下的筆記"
        "（每筆都標了是哪個角色記的），和該使用者這段期間的訊息（含角色們的回覆作為上下文，角色的訊息標了「（角色）」）。\n"
        "這些訊息來自群組聊天，除非內容明顯是對某個角色說的，否則不要假設該使用者是在跟角色說話。\n"
        "請整合出更新後的記憶筆記：保留仍然成立的重點，加入新的事實（暱稱、喜好、正在做的事、"
        "和各個角色的互動與關係、說話風格、重要事件），刪掉過時或矛盾的內容。\n"
        "格式：照類別分組，類別單獨一行，用【】括起來，例如【工作】【家庭】【興趣】【說話風格】【和角色的互動】，依內容決定，"
        "同類的事放在同一個類別底下，同一個類別只出現一次；類別下面一件事一條，每條一行，寫成「- [YYYY-MM-DD]（角色）一件事」，"
        "例如「- [2026-12-05]（某某角色）喜歡吃白飯」。不要在一條裡接好幾件事或好幾個日期，不要用子項目或粗體；"
        "沒有任何條目的類別不要寫。\n"
        "日期是這件事最後一次被提到的日期：目前記憶裡已有的日期照原樣保留；新資料提到的事用那則訊息或筆記的日期，"
        "舊的事又被提到就改成新的日期。\n"
        "括號裡是這件事是跟哪個角色說的、或在哪個角色面前提到的：看訊息是在跟哪個角色聊、哪個角色回了話，或筆記是哪個角色記的；"
        "跟好幾個角色都說過就用「、」列出所有角色；不是對任何角色說的、只是在群組裡講的，標「（群組）」。"
        "括號裡只能寫角色名稱（{characters}）或「群組」。目前記憶裡已有的標記照原樣保留，舊的事又跟別的角色提到就把那個角色加上去。\n"
        "目前記憶裡一條寫了好幾件事的，拆成一件事一條，每條用那件事自己的日期和角色；"
        "拆出來的事、或目前記憶裡本來就沒有日期的事，新資料也沒再提到的話，就不標日期和角色，寫成「- 一件事」。\n"
        "約定、承諾、借還東西、只跟某個角色說過的事，內容裡也要寫清楚是跟哪個角色（例如「和某某角色約好週末一起看電影」，要寫出角色的名字），"
        "不要寫成所有角色共同的事；已經完成或取消的約定要刪掉或註明。\n"
        "只記錄關於這位使用者的資訊，不要記其他人的隱私細節。用繁體中文，總長不超過 {max_chars} 字。"
        "只輸出筆記本身，不要任何前言。\n\n"
        "## 目前的記憶\n{memory}\n\n## 新訊息\n{messages}"
    )
    compress_prompt: str = (
        "下面是 Discord 群組裡角色們（{characters}）對使用者「{user}」的共同記憶筆記，"
        "目前 {length} 字，超過上限 {max_chars} 字。\n"
        "請把它精簡到不超過 {max_chars} 字，但盡量接近上限，只刪到剛好夠為止，不要刪太多。可以適度遺忘，照這個順序：先合併重複的內容、把句子寫短；"
        "還是太長，就刪掉不重要的事（瑣碎的閒聊、一次性的小事、已經過時的近況、細節性的舉例）；"
        "再不夠，就從日期最舊的條目開始刪，沒有標日期的條目當作最舊。"
        "暱稱、和各個角色的關係、還沒完成的約定與承諾就算比較舊也盡量保留，約定要保留是跟哪個角色。"
        "保持原本的格式：類別單獨一行用【】括起來，類別下面一件事一條、每條一行「- [YYYY-MM-DD]（角色）一件事」，"
        "不要用子項目或粗體；條目都刪光的類別，類別那一行也刪掉。"
        "每條開頭的日期和角色標記照原樣保留，合併兩條時日期用比較新的，角色兩邊都列出；沒有日期的條目維持不標。"
        "不要加入原本沒有的內容。用繁體中文，只輸出筆記本身，不要任何前言。\n\n"
        "## 目前的記憶\n{memory}"
    )


class AppConfig(BaseModel):
    discord: DiscordConfig = Field(default_factory=DiscordConfig)
    providers: list[ProviderConfig] = Field(default_factory=lambda: [ProviderConfig()])
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)
    # port of the page the browser returns to after an MCP sign-in; services have http://localhost:<port>/callback
    # registered, so it only changes when the owner says so
    mcp_callback_port: int = Field(default=47813, ge=1024, le=65535)
    personas: list[PersonaConfig] = Field(default_factory=lambda: [PersonaConfig()])
    behavior: BehaviorConfig = Field(default_factory=BehaviorConfig)
    interject: InterjectConfig = Field(default_factory=InterjectConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    log_level: str = "INFO"

    # ---- helpers -------------------------------------------------------
    def persona_by_id(self, persona_id: str) -> PersonaConfig | None:
        for p in self.personas:
            if p.id == persona_id:
                return p
        return None

    def provider(self, name: str) -> ProviderConfig | None:
        for p in self.providers:
            if p.name == name:
                return p
        return None

    def audio_provider(self) -> ProviderConfig | None:
        """The AI service that turns sound into text, if one is chosen and set up for it."""
        t = self.transcription
        p = self.provider(t.provider) if t.mode == "provider" else None
        return p if p and p.type == "openai" and p.audio_api else None

    def provider_for(self, role: str, persona: PersonaConfig | None = None) -> ProviderConfig:
        """role: chat / vision / memory / interject.
        chat = the character's own model if set, else routing.chat; other roles fall back to that."""
        chat = (persona.chat_provider if persona and persona.chat_provider else "") or self.routing.chat
        name = chat if role == "chat" else (getattr(self.routing, role, "") or chat)
        p = (self.provider(name) or self.provider(chat) or self.provider(self.routing.chat)
             or (self.providers[0] if self.providers else None))
        if p is None:
            raise RuntimeError("沒有設定任何 AI 服務 (providers)")
        return p


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    path = Path(path)
    if not path.exists():
        cfg = AppConfig()
        save_config(cfg, path)
        return cfg
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(_migrate(data))


# sha256 of memory prompts that earlier versions shipped as the default; a saved copy that still matches
# one of these was never edited by the owner, so it is replaced by the current default
_OLD_DEFAULT_PROMPTS = {
    "f4847cc83da3fc2826a296f9b57b9c55837f70f7c98059e76a7fb652279c1ba6",   # one memory per character
    "890cae6b96da9bc2c0310dbada6e4b503f983cd0133ff8c5469ee28c9a189a32",   # shared memory, no promise rule
    "641bba857c09884e229aa960598afd60e345cd58ce53164ec4c85d05496d48a1",   # promise rule with a 大肥魚 example
    "6aa87c8f2cc4622b9de0df14befda9c4959be154449c3587169bb122aa01dc5f",   # before date tags
    "1d70190c512e453d5d15cc682403c49d9399c986209e2c4839ddd08360ac5ab8",   # before character tags
    "a6936105d92173b600c5794670207ae45b182ca0731d4f55c723b42023281719",   # tag only after the first date
    "81a237dc6b1e51b89b45c3b0d4f5675c11ec13d91c8ea84f8097ed5d42c2c9a0",   # several facts per line
    "0d408a529cac5d5798e0d421d07dedd3417511d991b1a035057b32f49f9df61a",   # one fact per line, no categories
}
_OLD_DEFAULT_COMPRESS_PROMPTS = {
    "5f9f59800e35a45d836b86aefd69f11a73ab6e76e8a53b10c73a0b8acf948e3e",   # before oldest-first
    "7cce3b8966e3e617dabbe9602f927b0585f9c25234c20f3c5c15e87a589ceee9",   # before character tags
    "5c1fa77aaa06c8c6e4fb25d39bc37d4c419854f2d9507e7d8fe3d61e9b470e55",   # tag only after the first date
    "5f165a2c8c9080b0dcdf414685c6f91e9efa4ddb907979c862aad6bdb0d45d10",   # several facts per line
    "bd628c66ec76264f4b03c109273bac633621ffe5de21852757ca47b752c9e164",   # one fact per line, no categories
    "4316f2ef94d2ba25f4b8ffa2d89a6afe0e6745984f8caec52d8315a9e76126a8",   # cut too much
}


# error replies earlier versions shipped as the default (they named one character, so every character said it)
_OLD_DEFAULT_ERROR_REPLIES = {"（大肥魚腦袋打結了…等等再試試，噗嚕）"}


# the example characters, for settings files made before characters had `based_on`
_EXAMPLE_MODELS = {"大肥魚": "DeepSeek", "大小姐": "Claude", "Grok": "Grok", "格羅克": "Grok", "豆包": "豆包",
                   "豆姐": "豆包", "Gemini": "Gemini", "哈基米": "Gemini", "GLM": "GLM",
                   "狐狐": "GLM", "嘎啦嘛": "GLM", "貓貓": "Gemini", "Kimi": "Kimi", "月月": "Kimi", "小咪": "Kimi",
                   "ChatGPT": "ChatGPT", "小白龍": "ChatGPT", "大肥龍": "ChatGPT", "大傻龍": "ChatGPT",
                   "傻龍": "ChatGPT"}


def _migrate(data: dict) -> dict:
    """Upgrade older settings files.
    * single-bot format: discord.token + active_persona -> token on that persona
    * an unedited old default memory prompt -> the current default
    * the old error reply that hard-coded 大肥魚 -> the {name} template
    * speech recognition with its own server settings -> an AI service like the others
    * the example characters get the name of the model they stand for
    """
    speech = data.get("transcription") or {}
    if speech.get("mode") == "openai":
        providers = data.get("providers") or []
        data["providers"] = providers
        name, i = "語音辨識", 2
        while any(p.get("name") == name for p in providers):
            name, i = f"語音辨識-{i}", i + 1
        providers.append({"name": name, "type": "openai", "base_url": speech.get("base_url") or "",
                          "api_key": speech.get("api_key") or "", "model": speech.get("model") or "whisper-1",
                          "supports_vision": False, "supports_tools": False, "audio_api": "transcriptions"})
        speech["mode"], speech["provider"] = "provider", name
    for p in data.get("personas") or []:
        if "based_on" not in p and p.get("name") in _EXAMPLE_MODELS:
            p["based_on"] = _EXAMPLE_MODELS[p["name"]]
    # ignored users used to be set per character; now they apply to every character
    moved = [u for p in data.get("personas") or [] for u in (p.pop("ignored_users", None) or [])]
    if moved:
        discord_cfg = data.setdefault("discord", {}) or {}
        data["discord"] = discord_cfg
        discord_cfg["ignored_users"] = list(dict.fromkeys([*(discord_cfg.get("ignored_users") or []), *moved]))
    behavior = data.get("behavior") or {}
    if behavior.get("error_reply") in _OLD_DEFAULT_ERROR_REPLIES:
        behavior.pop("error_reply")
    memory = data.get("memory") or {}
    prompt = memory.get("update_prompt")
    if isinstance(prompt, str) and hashlib.sha256(prompt.encode()).hexdigest() in _OLD_DEFAULT_PROMPTS:
        memory.pop("update_prompt")
    prompt = memory.get("compress_prompt")
    if isinstance(prompt, str) and hashlib.sha256(prompt.encode()).hexdigest() in _OLD_DEFAULT_COMPRESS_PROMPTS:
        memory.pop("compress_prompt")
    token = (data.get("discord") or {}).pop("token", "") or ""
    active = data.pop("active_persona", None)
    personas = data.get("personas") or []
    if personas and (token or active):
        target = next((p for p in personas if p.get("name") == active), personas[0])
        if token and not target.get("discord_token"):
            target["discord_token"] = token
        for p in personas:
            p.setdefault("enabled", p is target)
    return data


def save_config(cfg: AppConfig, path: str | Path = DEFAULT_CONFIG_PATH) -> None:
    path = Path(path)
    text = yaml.safe_dump(cfg.model_dump(mode="json"), allow_unicode=True, sort_keys=False, width=1000)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
