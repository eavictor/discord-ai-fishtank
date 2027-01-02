"""Server custom emoji and reactions: readable text in, Discord markup out.

Discord sends a custom emoji as `<:name:id>` (`<a:name:id>` when animated). Models read `:name:` better, and
write `:name:` when they want one, so incoming text is shortened and outgoing text is expanded again with the
emoji the server actually has. A reply may also carry `[反應: 😂 :name:]`, which is taken out and added as reactions.
"""
from __future__ import annotations

import re
import unicodedata

CUSTOM_RE = re.compile(r"<(a?):(\w{2,32}):(\d{15,25})>")
# :name: not already inside <:name:id> / <a:name:id>, and not a time like 12:30:45
# (ASCII: Discord's names are, and Chinese right before or after one is not part of it)
_SHORT_RE = re.compile(r"(?<![<\w]):(\w{2,32}):(?![\w>])", re.ASCII)
_REACT_RE = re.compile(r"[\[［【]\s*(?:反應|reaction|react)\s*[:：]\s*([^\]］】\n]{1,80})[\]］】]", re.I)
MAX_REACTIONS = 3


def readable(text: str) -> str:
    """`<:name:id>` -> `:name:`."""
    return CUSTOM_RE.sub(r":\2:", text or "")


def without(text: str, gap: str = " ") -> str:
    """The text with every emoji, `:name:` or Unicode, replaced by `gap`."""
    text = _SHORT_RE.sub(gap, readable(text))
    # So: the pictures; Sk: skin tones; the rest joins or styles them
    return "".join(gap if unicodedata.category(c) in ("So", "Sk") or c in "\u200d\ufe0f\u20e3" else c for c in text)


def image_url(emoji_id: int, animated: bool = False) -> str:
    return f"https://cdn.discordapp.com/emojis/{emoji_id}.{'gif' if animated else 'png'}?size=128"


def found(text: str) -> list[tuple[int, str, str]]:
    """The custom emoji in raw message text, once each: (id, name, image url)."""
    out, seen = [], set()
    for animated, name, eid in CUSTOM_RE.findall(text or ""):
        if eid not in seen:
            seen.add(eid)
            out.append((int(eid), name, image_url(int(eid), bool(animated))))
    return out


def usable(emojis, limit: int = 0) -> dict[str, object]:
    """Name -> emoji for the server emoji this bot may post (available, not limited to some roles)."""
    out: dict[str, object] = {}
    for e in emojis:
        if getattr(e, "available", True) and not getattr(e, "roles", None) and e.name not in out:
            out[e.name] = e
            if limit and len(out) >= limit:
                break
    return out


def _lookup(name: str, table: dict[str, object]):
    if name in table:
        return table[name]
    low = name.lower()
    return next((e for n, e in table.items() if n.lower() == low), None)


def render(text: str, table: dict[str, object]) -> str:
    """`:name:` -> the emoji's `<:name:id>` when this server has it; anything else is left as written."""
    if not table:
        return text

    def sub(m: re.Match) -> str:
        e = _lookup(m.group(1), table)
        return str(e) if e is not None else m.group(0)

    return _SHORT_RE.sub(sub, text)


def split_reactions(text: str) -> tuple[str, list[str]]:
    """Take `[反應: …]` markers out of a reply: (text without them, the emoji tokens, at most 3, no repeats)."""
    tokens: list[str] = []

    def take(m: re.Match) -> str:
        for t in re.split(r"[\s,，、]+", m.group(1).strip()):
            if t and t not in tokens:
                tokens.append(t)
        return ""

    text = _REACT_RE.sub(take, text or "")
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    return text, tokens[:MAX_REACTIONS]


def reaction_target(token: str, table: dict[str, object]):
    """What to pass to add_reaction for one token, or None when it isn't an emoji we can use."""
    m = CUSTOM_RE.fullmatch(token)
    if m:   # a full <:name:id>: only one of this server's, the bot may not have the others
        return _lookup(m.group(2), table)
    name = token.strip(":")
    if token.startswith(":") and token.endswith(":") or name.isascii():
        return _lookup(name, table) if name else None
    return token if not any(c.isalnum() for c in token) else None   # a Unicode emoji, not a stray word
