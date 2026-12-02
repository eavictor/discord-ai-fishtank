"""Export the shared user memories to a file, and import them back.

JSON keeps every field (for backups, importing, or other programs); Markdown is for reading only.
Discord IDs are written as strings, because they are too big for JavaScript numbers.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

FORMAT_NAME = "discord-ai-fishtank/memories"
FORMAT_VERSION = 1


class ImportError_(ValueError):
    """The file is not a memory export this program can read; the message is shown to the owner."""


def _when(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


def _when_text(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def to_json(users: list[dict], source: str) -> str:
    data = {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "exported_at": _when(datetime.now().timestamp()),
        "database": source,
        "users": [{
            "user_id": str(u["user_id"]),
            "user_name": u["user_name"],
            "memory": u["memory"],
            "updated_at": _when(u["updated_at"]),
            "last_message_id": str(u["last_message_id"] or 0),
            "notes": [{"note": n.note, "written_by": n.written_by, "created_at": _when(n.created_at),
                       "message_id": str(n.message_id) if n.message_id else None} for n in u["notes"]],
        } for u in users],
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def to_markdown(users: list[dict], source: str) -> str:
    lines = ["# 使用者記憶", "", f"- 匯出時間：{_when_text(datetime.now().timestamp())}", f"- 資料庫：`{source}`",
             f"- 人數：{len(users)}", ""]
    for u in users:
        lines += [f"## {u['user_name']}（{u['user_id']}）", ""]
        if u["updated_at"]:
            lines += [f"最後整理：{_when_text(u['updated_at'])}", ""]
        lines += [u["memory"].strip() or "（還沒有整理過的記憶）", ""]
        if u["notes"]:
            lines += ["### 尚未整理的即時筆記", ""]
            lines += [f"- {n.note}（{n.written_by}記下，{_when_text(n.created_at)}）" for n in u["notes"]]
            lines.append("")
    return "\n".join(lines)


def export_memories(users: list[dict], path: Path, source: str) -> None:
    text = to_markdown(users, source) if path.suffix.lower() in (".md", ".markdown") else to_json(users, source)
    path.write_text(text, encoding="utf-8")


def _ts(value) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.astimezone()   # no offset written: read it as this computer's local time
    return dt.timestamp()


def _id(value, what: str) -> int:
    text = str(value).strip()
    if not text.isdigit():
        raise ImportError_(f"{what}「{value}」不是 Discord ID（應該是一串數字）。")
    return int(text)


def load_json(path: Path) -> list[dict]:
    """Read an export made by `to_json`. Returns users in the same shape `memories_for_export` gives,
    with notes as plain dicts. Raises ImportError_ with a readable reason."""
    if path.suffix.lower() in (".md", ".markdown"):
        raise ImportError_("Markdown 匯出檔只是給人看的，不能匯入。請選匯出時存成 JSON 的檔案。")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError:
        raise ImportError_("檔案不是 UTF-8 文字檔。") from None
    except json.JSONDecodeError as e:
        raise ImportError_(f"檔案不是正確的 JSON（第 {e.lineno} 行附近有錯）。") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT_NAME:
        raise ImportError_("這不是本程式匯出的記憶檔。")
    if int(data.get("version", 0)) > FORMAT_VERSION:
        raise ImportError_("這個記憶檔是較新版本的程式匯出的，請先更新程式。")
    users = []
    try:
        for i, u in enumerate(data.get("users") or [], 1):
            uid = _id(u["user_id"], f"第 {i} 位使用者的 ID")
            notes = [{"note": str(n["note"]), "written_by": str(n.get("written_by") or "（不明）"),
                      "created_at": _ts(n.get("created_at")),
                      "message_id": _id(n["message_id"], "筆記的訊息 ID") if n.get("message_id") else None}
                     for n in u.get("notes") or [] if str(n.get("note", "")).strip()]
            users.append({"user_id": uid, "user_name": str(u.get("user_name") or uid),
                          "memory": str(u.get("memory") or ""), "updated_at": _ts(u.get("updated_at")),
                          "last_message_id": int(str(u.get("last_message_id") or 0)), "notes": notes})
    except (KeyError, TypeError, ValueError) as e:
        if isinstance(e, ImportError_):
            raise
        raise ImportError_(f"檔案內容不完整或格式不對：{e}") from None
    return users
