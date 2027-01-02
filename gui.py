"""PySide6 settings editor + bot control panel."""
from __future__ import annotations

import asyncio
import html
import logging
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml
from functools import partial

from PySide6.QtCore import QEventLoop, QObject, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QCursor, QDrag, QFont, QIcon, QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout,
    QFileDialog, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QStyle, QTimeEdit, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from bot import next_scheduled_time, update_memories
from log_setup import setup_logging
from config import (AppConfig, BehaviorConfig, McpServerConfig, MemoryConfig, PersonaConfig, ProviderConfig,
                    TranscriptionConfig, load_config, new_persona_id, save_config)
from mcp_tools import probe as mcp_probe
import mcp_oauth
from llm import LLMClient, LLMPool, strip_think, text_part
from media import Transcriber
from runner import AsyncJob, BotRunner, FutureBridge
from memory_export import ImportError_, export_memories, load_json
from store import BACKENDS, LIMIT_UNIT_NAMES, Store, build_url, explain_db_error, normalize_url, parse_url, safe_url

log = logging.getLogger("fishtank.gui")


# ---------------------------------------------------------------- helpers ----
class QtLogHandler(logging.Handler, QObject):
    record = Signal(str)

    def __init__(self):
        logging.Handler.__init__(self)
        QObject.__init__(self)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401 - logging API
        try:
            self.record.emit(self.format(record))
        except RuntimeError:
            pass  # window already destroyed


def ids_to_text(ids: list[int]) -> str:
    return ", ".join(str(i) for i in ids)


def text_to_ids(text: str) -> list[int]:
    out = []
    for tok in text.replace("\n", ",").replace(" ", ",").replace("，", ",").replace("、", ",").split(","):
        tok = tok.strip()
        if tok.isdigit():
            out.append(int(tok))
    return out


# Discord permission bits for the invite link (same as the permission table in docs/DISCORD.md)
REQUIRED_PERMS = (1 << 10) | (1 << 11) | (1 << 16)   # View Channels, Send Messages, Read Message History
OPTIONAL_PERMS = (   # (config key, name as the Discord portal shows it, bit)
    ("threads", "在討論串中傳送訊息", 1 << 38),
    ("embed_links", "嵌入連結", 1 << 14),
    ("add_reactions", "新增反應", 1 << 6),
)


def invite_permissions(optional: list[str]) -> int:
    return REQUIRED_PERMS | sum(bit for key, _, bit in OPTIONAL_PERMS if key in optional)


def invite_url(client_id: int, permissions: int) -> str:
    return f"https://discord.com/oauth2/authorize?client_id={client_id}&permissions={permissions}&scope=bot"


def spin(lo: int, hi: int, step: int = 1, suffix: str = "") -> QSpinBox:
    w = QSpinBox()
    w.setRange(lo, hi)
    w.setSingleStep(step)
    if suffix:
        w.setSuffix(suffix)
    return w


def dspin(lo: float, hi: float, step: float, decimals: int = 2, suffix: str = "") -> QDoubleSpinBox:
    w = QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setSingleStep(step)
    w.setDecimals(decimals)
    if suffix:
        w.setSuffix(suffix)
    return w


def secret_field() -> tuple[QWidget, QLineEdit]:
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    edit = QLineEdit()
    edit.setEchoMode(QLineEdit.Password)
    show = QCheckBox("顯示")
    show.toggled.connect(lambda on: edit.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
    lay.addWidget(edit, 1)
    lay.addWidget(show)
    box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
    return box, edit


def scrolled(page: QWidget) -> QScrollArea:
    """Let a settings page scroll instead of forcing the whole window wider / taller than the screen."""
    area = QScrollArea()
    area.setWidget(page)
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.NoFrame)
    return area


def mono(widget: QPlainTextEdit) -> QPlainTextEdit:
    f = QFont("Consolas")
    f.setStyleHint(QFont.Monospace)
    widget.setFont(f)
    return widget


def hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color: gray;")
    return lbl


def brief(text, limit: int = 1200, lines: int = 20) -> str:
    """Text from outside, short enough that a message box still fits the screen with its button."""
    out = "\n".join(str(text).splitlines()[:lines])[:limit]
    return out if out == str(text).strip() else out.rstrip() + "\n…"


class ListDialog(QDialog):
    """A result with a long list, scrollable (a message box would grow taller than the screen)."""

    def __init__(self, parent, title: str, summary: str, text: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(640, 480)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(summary))
        box = QPlainTextEdit(text)
        box.setReadOnly(True)
        lay.addWidget(box, 1)
        buttons = QDialogButtonBox()
        buttons.addButton("確定", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        lay.addWidget(buttons)


def side_by_side(*items) -> QWidget:
    """One form row with several fields: strings become labels, (widget, stretch) sets how much room it takes."""
    box = QWidget()
    box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)   # spare height must not spread the rows apart
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    for item in items:
        widget, stretch = item if isinstance(item, tuple) else (item, 0)
        lay.addWidget(QLabel(widget) if isinstance(widget, str) else widget, stretch)
    return box


class GoogleDialog(QDialog):
    """Choose Google services to add with one sign-in."""

    def __init__(self, parent, client_id: str, client_secret: str):
        super().__init__(parent)
        self.setWindowTitle("一次登入所有Google服務")
        self.setMinimumWidth(480)
        form = QFormLayout(self)
        form.addRow(hint("勾選的服務會各加一個 MCP 伺服器，共用一次登入。每個服務的 API 都要先在 Google Cloud 啟用。\n"
                         "清單裡已經有的服務會改用這次的登入和存取方式。\n"
                         f"建立 OAuth client 時，回呼網址填 {mcp_oauth.redirect_uri()}，"
                         "並勾「Use this client for an AI-powered agent」。"))
        self.client_id = QLineEdit(client_id)
        form.addRow("Client ID", self.client_id)
        self.client_secret = QLineEdit(client_secret)
        self.client_secret.setEchoMode(QLineEdit.Password)
        form.addRow("Client secret", self.client_secret)
        self.access = access_combo()
        self.access.setCurrentIndex(self.access.findData("read_only"))
        form.addRow("存取方式", self.access)
        self.services = {}
        for name, host, _scopes in mcp_oauth.GOOGLE_SERVICES:
            box = self.services[host] = QCheckBox(name)
            box.setChecked(True)
            form.addRow("", box)
        buttons = QDialogButtonBox()
        self.ok = buttons.addButton("登入", QDialogButtonBox.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.client_id.textChanged.connect(self._check)
        for box in self.services.values():
            box.toggled.connect(self._check)
        self._check()

    def _check(self, *_args) -> None:
        self.ok.setEnabled(bool(self.client_id.text().strip() and self.chosen()))

    def chosen(self) -> list[tuple[str, str]]:
        """(name, url) of the ticked services."""
        return [(name, mcp_oauth.google_url(host)) for name, host, _ in mcp_oauth.GOOGLE_SERVICES
                if self.services[host].isChecked()]


def service_presets(servers: list[McpServerConfig]) -> dict[str, McpServerConfig]:
    """The well-known services that `servers` doesn't have yet, by URL: listed ready to sign in."""
    urls, names = {mcp_oauth.service_url(m.url) for m in servers}, {m.name for m in servers}
    out = {}
    for name, url in mcp_oauth.SERVICES:
        if mcp_oauth.service_url(url) not in urls:
            unique, i = name, 2
            while unique in names:
                unique, i = f"{name}-{i}", i + 1
            names.add(unique)
            out[url] = McpServerConfig(name=unique, enabled=False, transport="http", url=url, oauth=True,
                                       access="read_only")
    return out


def service_steps(url: str) -> str:
    """What the owner must do before signing in to a well-known service (rich text), or ""."""
    url = mcp_oauth.service_url(url)
    back = f"回呼網址填 {mcp_oauth.redirect_uri()}"
    if url == "https://mcp.notion.com/mcp":
        return "不用準備，直接按「登入」。"
    if url == "https://api.githubcopilot.com/mcp":
        return ('先到 <a href="https://github.com/settings/developers">GitHub 的 OAuth Apps</a> 建立一個 app'
                f"（{back}），把 Client ID 和 Client secret 填到下面，再按「登入」。")
    if url in mcp_oauth.GOOGLE_SCOPES:
        return ('先照 <a href="https://developers.google.com/workspace/guides/configure-mcp-servers">Google 的說明</a>'
                f" 啟用這個服務的 API、建立 OAuth client（{back}），勾「Use this client for an AI-powered agent」，把 Client ID 和 Client secret 填到下面，再按「登入」。"
                "同一個 OAuth client 可以給所有 Google 服務用。")
    if url == "https://workiq.svc.cloud.microsoft/mcp":
        return ("只能用公司或學校帳號，組織管理員要先啟用 Work IQ，而且按用量計費。"
                '先在 <a href="https://entra.microsoft.com">Microsoft Entra</a> 註冊應用程式'
                f"（平台選「行動裝置與傳統型應用程式」，{back}），把應用程式識別碼填到 Client ID，再按「登入」。")
    return ""


def access_combo() -> QComboBox:
    box = QComboBox()
    box.addItem("讀寫", "read_write")
    box.addItem("只讀", "read_only")
    return box


def draggable(view: QListWidget, moved) -> None:
    """Let the owner drag the rows of a list up and down. moved(parent, start, end, parent, to) hears about it."""
    view.setDragDropMode(QAbstractItemView.InternalMove)
    view.setDefaultDropAction(Qt.MoveAction)
    view.setToolTip("上下拖動可以調整順序")
    view.model().rowsMoved.connect(moved)


def reorder(items: list, current: int, start: int, end: int, to: int) -> tuple[list, int]:
    """Rows start..end were dropped in front of row `to`: (items in the new order, where `current` is now)."""
    order = list(range(len(items)))
    moved = order[start:end + 1]
    order[start:end + 1] = []
    at = to if to <= start else to - len(moved)
    order[at:at] = moved
    return [items[i] for i in order], order.index(current) if current in order else current


class RowTable(QTableWidget):
    """A table whose rows can be dragged up and down. Qt's own way moves cells, not rows, and loses the buttons in
    them, so this only says what was dropped where; whoever listens to row_dropped puts the rows in order."""
    row_dropped = Signal(int, int)   # the row that was dragged, the row it was dropped in front of

    def __init__(self, rows: int, columns: int):
        super().__init__(rows, columns)
        self._dragged = -1
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDragDropOverwriteMode(False)
        self.setToolTip("上下拖動可以調整順序")

    def startDrag(self, _actions) -> None:
        items = self.selectedItems()
        if not items:
            return
        self._dragged = items[0].row()
        drag = QDrag(self)
        drag.setMimeData(self.mimeData(items))
        drag.exec(Qt.MoveAction)
        self._dragged = -1

    def dropEvent(self, event) -> None:
        if event.source() is not self or self._dragged < 0:
            event.ignore()
            return
        pos = event.position().toPoint()
        at = self.indexAt(pos)
        to = self.rowCount() if not at.isValid() else at.row() + (pos.y() > self.visualRect(at).center().y())
        event.acceptProposedAction()
        # after the drag is over: the rows are rebuilt, with the one being dragged among them
        QTimer.singleShot(0, partial(self.row_dropped.emit, self._dragged, to))


class UserList(QWidget):
    """A list of Discord users, one per row by name, with buttons to add and remove."""
    changed = Signal()

    def __init__(self, known_users, empty_text: str):
        """known_users() -> {user id: name}, asked when the owner presses 新增."""
        super().__init__()
        self._known_users = known_users
        self._names: dict[int, str] = {}
        self._warned: set[int] = set()
        self._ids: list[int] = []
        self._empty_text = empty_text
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        self.list.setFixedHeight(64)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        row.addWidget(self.list, 1)
        buttons = QVBoxLayout()
        for label, fn in (("新增", self._add), ("移除", self._remove)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            buttons.addWidget(b)
        buttons.addStretch(1)
        row.addLayout(buttons)
        self._draw()

    def ids(self) -> list[int]:
        return list(self._ids)

    def set_ids(self, ids: list[int]) -> None:
        self._ids = list(dict.fromkeys(ids))
        self._draw()
        self.changed.emit()

    def set_names(self, names: dict[int, str]) -> None:
        self._names = names
        self._draw()

    def warn(self, ids: set[int]) -> None:
        """Mark these people with a yellow exclamation mark."""
        self._warned = ids
        self._draw()

    def _draw(self) -> None:
        self.list.clear()
        for uid in self._ids:
            name = self._names.get(uid)
            item = QListWidgetItem(f"{name}（{uid}）" if name else str(uid))
            item.setData(Qt.UserRole, uid)
            if uid in self._warned:
                item.setIcon(self.style().standardIcon(QStyle.SP_MessageBoxWarning))
                item.setToolTip("同時在白名單和黑名單：以黑名單為準，不能使用。")
            self.list.addItem(item)
        if not self._ids:
            item = QListWidgetItem(self._empty_text)
            item.setFlags(Qt.NoItemFlags)
            self.list.addItem(item)

    def _add(self) -> None:
        known = {f"{name}（{uid}）": uid for uid, name in self._known_users().items() if uid not in self._ids}
        text, ok = QInputDialog.getItem(self, "新增使用者", "選角色見過的使用者，或直接輸入 Discord 使用者 ID：",
                                        ["", *known], 0, True)
        text = text.strip()
        if not ok or not text:
            return
        uid = known.get(text) or (int(text) if text.isascii() and text.isdigit() else None)
        if uid is None:
            QMessageBox.warning(self, "找不到這位使用者", "請從清單選，或輸入 Discord 使用者 ID（純數字）。")
            return
        self.set_ids([*self._ids, uid])

    def _remove(self) -> None:
        gone = {i.data(Qt.UserRole) for i in self.list.selectedItems()}
        if gone:
            self.set_ids([u for u in self._ids if u not in gone])


# ------------------------------------------------------------ main window ----
class MainWindow(QMainWindow):
    def __init__(self, config_path: Path, first_run: bool = False):
        super().__init__()
        self.config_path = config_path
        self.first_run = first_run
        self.cfg = load_config(config_path)
        self.runner = BotRunner()
        self.runner.status_changed.connect(self._on_status)
        self.runner.mcp_problems.connect(self._on_mcp_problems)
        self._mcp_down: dict[str, str] = {}   # MCP server name -> why running characters can't use it now

        self._providers: list[ProviderConfig] = []
        self._prov_idx = -1
        self._personas: list[PersonaConfig] = []
        self._pers_idx = -1
        self._mcps: list[McpServerConfig] = []
        self._close_deadline: float | None = None   # set while the window waits for the characters to stop
        self._mcp_presets: dict[str, McpServerConfig] = {}   # services listed though not set up (see service_presets)
        self._mcp_idx = -1
        self._loading = False
        self._status: dict[str, str] = {}   # persona id -> last status

        self.setWindowTitle(f"Discord AI 魚缸 — {config_path.resolve()}")
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        for page, title in ((self._build_run_tab(), "執行"),
                            (self._build_discord_tab(), "Discord"),
                            (self._build_provider_tab(), "AI 服務"),
                            (self._build_routing_tab(), "模型分配 / 語音"),
                            (self._build_persona_tab(), "角色"),
                            (self._build_behavior_tab(), "行為 / 插話"),
                            (self._build_web_tab(), "網路搜尋 / 影音"),
                            (self._build_mcp_tab(), "MCP"),
                            (self._build_memory_tab(), "記憶資料庫"),
                            (self._build_user_memory_tab(), "使用者限制 / 記憶")):
            self.tabs.addTab(scrolled(page), title)
        self.tabs.currentChanged.connect(self._on_tab_shown)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        save_btn = QPushButton("💾 儲存設定")
        save_btn.clicked.connect(self.save)
        reload_btn = QPushButton("從檔案重新載入")
        reload_btn.clicked.connect(self.reload)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel(f"設定檔：{config_path.resolve()}"), 1)
        bottom.addWidget(reload_btn)
        bottom.addWidget(save_btn)

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.addWidget(self.tabs, 1)
        lay.addLayout(bottom)
        self.setCentralWidget(central)
        # open at a comfortable size, but never bigger than the screen (pages scroll when it is small)
        avail = self.screen().availableGeometry()
        self.resize(min(1200, avail.width() - 40), min(820, avail.height() - 60))

        save_act = QAction(self)
        save_act.setShortcut(QKeySequence.Save)
        save_act.triggered.connect(self.save)
        self.addAction(save_act)

        self.load_into_form(self.cfg)
        self._refresh_run_table()

    # ======================================================== run tab ====
    def _build_run_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        title = QLabel("角色（每個角色是一個 Discord bot）")
        title.setStyleSheet("font-size: 16px; font-weight: bold;")
        start_all = QPushButton("▶ 啟動所有已啟用的角色")
        stop_all = QPushButton("■ 全部停止")
        start_all.clicked.connect(self.start_enabled)
        stop_all.clicked.connect(lambda: self.runner.stop_all())
        top.addWidget(title, 1)
        top.addWidget(start_all)
        top.addWidget(stop_all)
        lay.addLayout(top)

        self.run_table = RowTable(0, 4)
        self.run_table.row_dropped.connect(self._on_run_row_dropped)
        self.run_table.setHorizontalHeaderLabels(["角色", "啟用", "狀態", ""])
        hh = self.run_table.horizontalHeader()
        # 角色 / 啟用 / button: drag the header edges to resize; 狀態 takes the rest of the width
        for col, width in ((0, 220), (1, 60), (3, 110)):
            hh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.run_table.setColumnWidth(col, width)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        hh.setMinimumSectionSize(40)
        self.run_table.verticalHeader().setVisible(False)
        self.run_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.run_table.setMaximumHeight(240)
        lay.addWidget(self.run_table)
        self.mcp_warning = QLabel()
        self.mcp_warning.setTextFormat(Qt.PlainText)   # the reasons come from outside
        self.mcp_warning.setWordWrap(True)
        self.mcp_warning.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.mcp_warning.setStyleSheet("color: #b36b00; font-weight: bold;")
        self.mcp_warning.hide()
        lay.addWidget(self.mcp_warning)
        lay.addWidget(hint("啟動前會先儲存設定。執行中按「儲存設定」會即時套用；改了某個角色的 token 要重新啟動該角色，"
                           "改了資料庫 URL 要全部停止再啟動。所有角色共用對使用者的記憶，沒被點名的角色也會旁聽。"))
        row = QHBoxLayout()
        row.addWidget(QLabel("記錄"), 1)
        clear_btn = QPushButton("清除記錄")
        row.addWidget(clear_btn)
        lay.addLayout(row)
        self.log_view = mono(QPlainTextEdit())
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        clear_btn.clicked.connect(self.log_view.clear)
        lay.addWidget(self.log_view, 1)
        return w

    @staticmethod
    def _status_text(status: str) -> str:
        return {"starting": "🟡 連線中…", "running": "🟢 執行中", "stopped": "⚪ 已停止"}.get(
            status, "🔴 " + status.removeprefix("error: "))

    def _refresh_run_table(self) -> None:
        personas = self.cfg.personas
        self.run_table.setRowCount(len(personas))
        for i, p in enumerate(personas):
            status = self._status.get(p.id, "stopped")
            if status == "stopped" and not p.discord_token.strip():
                text = "⚠ 還沒填 Discord token"
            else:
                text = self._status_text(status)
            for col, val in enumerate((p.name, "✔" if p.enabled else "", text)):
                item = QTableWidgetItem(val)
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled)   # drop between rows only
                self.run_table.setItem(i, col, item)
            active = status in ("starting", "running")
            btn = QPushButton("停止" if active else "啟動")
            btn.clicked.connect(partial(self._toggle_bot, p.id, active))
            self.run_table.setCellWidget(i, 3, btn)

    def _on_run_row_dropped(self, row: int, to: int) -> None:
        """A character was dragged: the new order is saved right away, without the unsaved edits of other pages."""
        if not 0 <= row < len(self.cfg.personas) or to in (row, row + 1):
            return
        personas, at = reorder(self.cfg.personas, row, row, row, to)
        cfg = self.cfg.model_copy(update={"personas": personas})
        try:
            save_config(cfg, self.config_path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "儲存失敗", str(e))
            return
        self.cfg = cfg
        self._refresh_run_table()
        self.run_table.selectRow(at)
        # the 角色 page follows; characters added there and not saved yet keep their place
        self._commit_persona()
        shown = self._personas[self._pers_idx].id if 0 <= self._pers_idx < len(self._personas) else ""
        here = {p.id: p for p in self._personas}
        saved = {p.id for p in personas}
        order = iter([here[p.id] for p in personas if p.id in here])
        self._personas = [next(order) if p.id in saved else p for p in self._personas]
        self._loading = True
        self.a_list.clear()
        self.a_list.addItems([p.name for p in self._personas])
        self._pers_idx = next((i for i, p in enumerate(self._personas) if p.id == shown), -1)
        self.a_list.setCurrentRow(self._pers_idx)
        self._loading = False

    def _on_status(self, persona_id: str, status: str) -> None:
        self._status[persona_id] = status
        self._refresh_run_table()
        if self._mcp_down:
            self._show_mcp_problems()   # says which characters use them
        if status.startswith("error"):
            p = self.cfg.persona_by_id(persona_id)
            self.statusBar().showMessage(f"{p.name if p else persona_id}：{status.removeprefix('error: ')}", 10000)

    def _on_mcp_problems(self, problems: dict[str, str]) -> None:
        new = [name for name in problems if name not in self._mcp_down]
        self._mcp_down = problems
        self._show_mcp_problems()
        if new:
            self.statusBar().showMessage(f"目前無法使用的 MCP：{'、'.join(new)}（原因見「執行」頁）", 10000)

    def _show_mcp_problems(self) -> None:
        lines = []
        for name, why in self._mcp_down.items():
            users = [p.name for p in self.cfg.personas
                     if name in p.mcp_servers and self._status.get(p.id) in ("starting", "running")]
            why = why if len(why) <= 160 else why[:160] + "…"
            lines.append(f"・{name}：{why}" + (f"（{'、'.join(users)} 在用）" if users else ""))
        self.mcp_warning.setText("⚠ 目前無法使用的 MCP（角色照常回覆，只是用不到這些工具；程式會自動重試）\n" + "\n".join(lines))
        self.mcp_warning.setVisible(bool(lines))
        self._label_mcps()

    def append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    def _toggle_bot(self, persona_id: str, active: bool) -> None:
        if active:
            self.runner.stop(persona_id)
        elif self.save(quiet=True):
            self._start([persona_id])

    def start_enabled(self) -> None:
        if not self.save(quiet=True):
            return
        ids = [p.id for p in self.cfg.personas if p.enabled and p.discord_token.strip()]
        if not ids:
            QMessageBox.warning(self, "沒有可啟動的角色",
                                "請在「角色」頁勾選「啟用」並填入該角色的 Discord bot token。")
            self.tabs.setCurrentIndex(4)
            return
        self._start(ids)

    def _start(self, ids: list[str]) -> None:
        if self.runner.is_running and self.runner.db_url and self.runner.db_url != self.cfg.memory.db_url:
            QMessageBox.warning(self, "資料庫已變更", "資料庫 URL 改過了，請先「全部停止」再啟動。")
            return
        self.runner.start(self.cfg, ids)

    # ==================================================== discord tab ====
    def _build_discord_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.addRow(hint("每個角色的 Discord bot token 在「角色」頁設定。這裡是所有角色共用的設定。"))
        self.d_allowed = QLineEdit()
        self.d_allowed.setPlaceholderText("留空 = 所有看得到的頻道；用逗號分隔頻道 ID")
        form.addRow("允許的頻道 ID", self.d_allowed)
        self.d_ignored = QLineEdit()
        self.d_ignored.setPlaceholderText("用逗號分隔頻道 ID")
        form.addRow("忽略的頻道 ID", self.d_ignored)
        self.d_ignored_users = QLineEdit()
        self.d_ignored_users.setPlaceholderText("所有角色都不理這些使用者（不回覆、不插話）；用逗號分隔 Discord 使用者 ID")
        form.addRow("忽略的使用者 ID", self.d_ignored_users)
        self.d_dm = QCheckBox("回應私訊 (DM)")
        self.d_ignore_bots = QCheckBox("不回應其他 bot（不包含這個程式自己的角色）")
        self.d_mention_reply = QCheckBox("回覆時標記（ping）對方")
        for c in (self.d_dm, self.d_ignore_bots, self.d_mention_reply):
            form.addRow("", c)
        form.addRow(hint(
            "Bot 必須在 Discord Developer Portal → Bot 頁面開啟「MESSAGE CONTENT INTENT」。\n"
            "邀請連結權限至少需要：View Channels、Send Messages、Read Message History、Send Messages in Threads。\n"
            "頻道 ID：Discord 設定 → 進階 → 開發者模式，然後對頻道按右鍵「複製頻道 ID」。"))
        return w

    # ======================================================== MCP tab ====
    def _build_mcp_tab(self) -> QWidget:
        w = QWidget()
        outer = QHBoxLayout(w)
        left = QVBoxLayout()
        self.m_list = QListWidget()
        self.m_list.currentRowChanged.connect(self._on_mcp_row)
        draggable(self.m_list, self._on_mcp_moved)
        left.addWidget(self.m_list, 1)
        row = QHBoxLayout()
        for label, fn in (("新增", self._add_mcp), ("複製", self._dup_mcp), ("刪除", self._del_mcp)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        left.addLayout(row)
        google = QPushButton("一次登入所有Google服務")
        google.clicked.connect(self._add_google)
        left.addWidget(google)
        outer.addLayout(left, 1)

        right = QWidget()
        form = QFormLayout(right)
        self.mc_name = QLineEdit()
        self.mc_name.textEdited.connect(self._on_mcp_name_edited)
        self.mc_enabled = QCheckBox("啟用")
        form.addRow("名稱", side_by_side((self.mc_name, 1), self.mc_enabled))
        self.mc_type = QComboBox()
        self.mc_type.addItem("本機程式（stdio）", "stdio")
        self.mc_type.addItem("網址（Streamable HTTP）", "http")
        self.mc_type.addItem("網址（舊版 SSE）", "sse")
        self.mc_type.currentIndexChanged.connect(self._mcp_type_changed)
        self.mc_access = access_combo()
        self.mc_access.setToolTip("只讀：只給角色「伺服器標明不會改資料」的工具；登入 Google、Microsoft 365 時也只要求讀取權限。\n"
                                  "伺服器沒有標明的工具，只讀時不開放（Notion 用官方文件列的讀取工具）。")
        self.mc_access.currentIndexChanged.connect(self._mcp_type_changed)
        form.addRow("連線方式", side_by_side((self.mc_type, 2), "存取方式", (self.mc_access, 1)))
        self.mc_steps = QLabel()
        self.mc_steps.setWordWrap(True)
        self.mc_steps.setOpenExternalLinks(True)
        self.mc_steps.setTextInteractionFlags(Qt.TextBrowserInteraction)   # the address can be copied
        form.addRow("登入前", self.mc_steps)
        self.mc_rows = form
        self.mc_cmd = QLineEdit()
        self.mc_cmd.setPlaceholderText("例如 npx、uvx、python 或程式的完整路徑")
        form.addRow("啟動指令", self.mc_cmd)
        self.mc_args = mono(QPlainTextEdit())
        self.mc_args.setPlaceholderText("一行一個參數，例如：\n-y\n@modelcontextprotocol/server-everything")
        self.mc_args.setFixedHeight(64)
        form.addRow("參數", self.mc_args)
        self.mc_env = mono(QPlainTextEdit())
        self.mc_env.setPlaceholderText("YAML，例如：\nAPI_KEY: xxxx")
        self.mc_env.setFixedHeight(46)
        form.addRow("環境變數", self.mc_env)
        self.mc_cwd = QLineEdit()
        self.mc_cwd.setPlaceholderText("留空 = 程式所在的資料夾")
        form.addRow("工作資料夾", self.mc_cwd)
        self.mc_url = QLineEdit()
        self.mc_url.setPlaceholderText("例如 http://127.0.0.1:8000/mcp")
        form.addRow("網址", self.mc_url)
        self.mc_headers = mono(QPlainTextEdit())
        self.mc_headers.setPlaceholderText("YAML，例如：\nAuthorization: Bearer xxxx")
        self.mc_headers.setFixedHeight(46)
        form.addRow("額外 headers", self.mc_headers)
        self.mc_oauth = QCheckBox("需要登入（OAuth），例如 Notion、GitHub、Gmail")
        self.mc_oauth.toggled.connect(self._mcp_type_changed)
        form.addRow("", self.mc_oauth)
        self.mc_client_id = QLineEdit()
        self.mc_client_id.setPlaceholderText("留空 = 自動註冊")
        self.mc_client_id.setToolTip("留空會自動註冊（Notion 可以）；GitHub、Google、Microsoft 365 要填自己建立的 OAuth app。")
        self.mc_client_secret = QLineEdit()
        self.mc_client_secret.setEchoMode(QLineEdit.Password)
        self.mc_client = side_by_side((self.mc_client_id, 1), "Client secret", (self.mc_client_secret, 1))
        form.addRow("Client ID", self.mc_client)
        self.mc_scope = QLineEdit()
        self.mc_scope.setPlaceholderText("留空 = 依「存取方式」決定；不認得的服務會要求伺服器列出的全部權限")
        form.addRow("要求的權限（scope）", self.mc_scope)
        self.mc_port = QSpinBox()
        self.mc_port.setRange(1024, 65535)
        self.mc_port.setToolTip("登入時瀏覽器用這個埠回到程式，所有服務共用。通常不用改；被別的程式佔用、登入失敗時才換。")
        self.mc_port.valueChanged.connect(self._on_callback_port)
        self.mc_port_warning = QLabel()
        self.mc_port_warning.setWordWrap(True)
        self.mc_port_warning.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.mc_port_warning.setStyleSheet("color: #b36b00; font-weight: bold;")
        self.mc_port_row = side_by_side(self.mc_port, (self.mc_port_warning, 1))
        form.addRow("回呼埠", self.mc_port_row)
        self.mc_login = QPushButton("登入")
        self.mc_login.clicked.connect(self._login_mcp)
        self.mc_logout = QPushButton("登出")
        self.mc_logout.setToolTip("刪掉這台電腦上存的登入。要讓服務那邊也失效，請到該服務的網站撤銷授權。")
        self.mc_logout.clicked.connect(self._logout_mcp)
        self.mc_login_state = QLabel()
        self.mc_login_row = side_by_side(self.mc_login, self.mc_logout, (self.mc_login_state, 1))
        form.addRow("", self.mc_login_row)
        self._login_cancel: threading.Event | None = None   # set while a sign-in waits for the browser
        self.mc_tools = QLineEdit()
        self.mc_tools.setPlaceholderText("留空 = 全部開放；只想開放部分工具就填工具名稱，用逗號分隔")
        form.addRow("只開放這些工具", self.mc_tools)
        self.mc_users = QComboBox()
        self.mc_users.addItem("所有人", "all")
        self.mc_users.addItem("只有白名單上的人", "allow")
        self.mc_users.addItem("所有人，黑名單除外", "block")
        self.mc_users.setToolTip("看是誰的訊息叫角色回覆。黑名單上的人一律不能用，就算也在白名單上。\n"
                                 "選「所有人，黑名單除外」時，其他 bot（包括別的角色）的訊息也不能用，\n"
                                 "免得黑名單的人請別的角色代問。")
        self.mc_users.currentIndexChanged.connect(self._mcp_type_changed)
        form.addRow("誰可以用", self.mc_users)
        self.mc_allowed = UserList(self._load_user_names, "（沒有人，所以誰都不能用）")
        form.addRow("白名單", self.mc_allowed)
        self.mc_blocked = UserList(self._load_user_names, "（沒有人）")
        form.addRow("黑名單", self.mc_blocked)
        self.mc_twice = QLabel("⚠ 有驚嘆號的人同時在兩份名單上：以黑名單為準，不能使用。")
        self.mc_twice.setWordWrap(True)
        self.mc_twice.setStyleSheet("color: #b36b00; font-weight: bold;")
        form.addRow("", self.mc_twice)
        self._user_names: dict[int, str] | None = None   # Discord id -> name, read when first needed
        for users in (self.mc_allowed, self.mc_blocked):
            users.changed.connect(self._mark_listed_twice)
        self.mc_timeout = dspin(5, 600, 5, 0, " 秒")
        self.mc_test = QPushButton("測試連線（列出工具）")
        self.mc_test.clicked.connect(self._test_mcp)
        form.addRow("每次工具呼叫最長", side_by_side(self.mc_timeout, (self.mc_test, 1)))
        form.addRow(hint("設定好後，到「角色」頁勾選誰可以用。有角色啟動就會在背景連線，並保持連線。\n"
                         "登入的是你的帳號：預設任何人都能叫角色用它，回答整個頻道都看得到。"
                         "私人帳號或會改資料的伺服器，請設「誰可以用」和「只讀」。"))
        outer.addWidget(right, 3, Qt.AlignTop)
        self.mc_form = right
        self._mcp_type_changed()
        return w

    def _untouched(self, m: McpServerConfig) -> bool:
        """A listed service the owner hasn't set up: not saved, and not offered to characters."""
        return m.model_copy(update={"oauth_id": ""}) == self._mcp_presets.get(m.url)

    def _label_mcps(self) -> None:
        for i, m in enumerate(self._mcps[:self.m_list.count()]):
            item = self.m_list.item(i)
            why = self._mcp_down.get(m.name, "") if m.enabled else ""
            item.setText(m.name + ("（目前無法使用）" if why else
                                   "（已登入）" if m.oauth and m.transport != "stdio" and mcp_oauth.signed_in(m) else ""))
            item.setIcon(self.style().standardIcon(QStyle.SP_MessageBoxWarning) if why else QIcon())
            item.setToolTip(html.escape(why))
            item.setForeground(self.palette().text() if m.enabled else QBrush(Qt.gray))
            # listed services that aren't set up aren't saved, so they have no order: they stay at the end
            item.setFlags(item.flags() & ~Qt.ItemIsDragEnabled if self._untouched(m) else
                          item.flags() | Qt.ItemIsDragEnabled)

    def _mcp_type_changed(self, *_args) -> None:
        stdio = self.mc_type.currentData() == "stdio"
        oauth = not stdio and self.mc_oauth.isChecked()
        users = self.mc_users.currentData()
        for shown, widgets in (   # only what applies to this server
                (stdio, (self.mc_cmd, self.mc_args, self.mc_env, self.mc_cwd)),
                (not stdio, (self.mc_url, self.mc_headers, self.mc_oauth)),
                (oauth, (self.mc_client, self.mc_scope, self.mc_port_row, self.mc_login_row)),
                (users == "allow", (self.mc_allowed,)), (users != "all", (self.mc_blocked,))):
            for widget in widgets:
                self.mc_rows.setRowVisible(widget, shown)
        self._mark_listed_twice()
        self._show_login_state()

    def _mark_listed_twice(self) -> None:
        twice = set(self.mc_allowed.ids()) & set(self.mc_blocked.ids())
        self.mc_allowed.warn(twice)
        self.mc_blocked.warn(twice)
        self.mc_rows.setRowVisible(self.mc_twice, bool(twice) and self.mc_users.currentData() != "all")

    def _load_user_names(self) -> dict[int, str]:
        """Names of everyone the characters have seen, for the two lists."""
        users = self._db(lambda st: st.all_users(), "讀不到使用者名稱")
        self._user_names = {} if users is DB_FAILED else {u["user_id"]: u["name"] for u in users}
        for box in (self.mc_allowed, self.mc_blocked):
            box.set_names(self._user_names)
        return self._user_names

    def _on_tab_shown(self, index: int) -> None:
        if self.tabs.tabText(index) == "MCP" and self._user_names is None \
                and any(m.allowed_users or m.blocked_users for m in self._mcps):
            self._load_user_names()

    def _show_port_warning(self) -> None:
        changed = self.mc_port.value() != self.cfg.mcp_callback_port
        self.mc_port_warning.setText(self._port_warning() if changed else
                                     "⚠ 改了回呼埠，MCP 服務需要重新登入。")

    def _port_warning(self) -> str:
        return ("⚠ 改了回呼埠，MCP 服務需要重新登入。自己建立 OAuth app 的服務（GitHub、Google、Microsoft 365…），"
                f"要先把登記的回呼網址改成 {mcp_oauth.redirect_uri()}")

    def _on_callback_port(self, port: int) -> None:
        mcp_oauth.callback_port = port
        self._show_port_warning()
        self._show_login_state()   # the steps name the address

    def _show_login_state(self) -> None:
        oauth = self.mc_type.currentData() != "stdio" and self.mc_oauth.isChecked()
        waiting = self._login_cancel is not None
        m = self._mcps[self._mcp_idx] if 0 <= self._mcp_idx < len(self._mcps) else None
        if m:   # as edited in the form
            m = m.model_copy(update={"access": self.mc_access.currentData(), "oauth_scope": self.mc_scope.text()})
        signed_in = bool(oauth and m and mcp_oauth.signed_in(m))
        self.mc_login.setText("取消登入" if waiting else "重新登入" if signed_in else "登入")
        self.mc_login.setEnabled(oauth or waiting)
        self.mc_logout.setEnabled(signed_in and not waiting)
        self.mc_port.setEnabled(oauth and not waiting)
        steps = service_steps(m.url) if m and not signed_in else ""
        self.mc_steps.setText(steps)
        self.mc_rows.setRowVisible(self.mc_steps, bool(steps) and oauth)
        self._label_mcps()
        self.mc_login_state.setText("等你在瀏覽器登入…" if waiting else "" if not oauth
                                    else "還沒登入" if not signed_in
                                    else "已登入，但權限設定改過：按「重新登入」才會換成新的權限" if mcp_oauth.outdated(m)
                                    else "已登入")

    def _login_mcp(self) -> None:
        if self._login_cancel is not None:
            self._login_cancel.set()
            return
        try:
            self._commit_mcp()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return
        if not (0 <= self._mcp_idx < len(self._mcps)):
            return
        m = self._mcps[self._mcp_idx]
        same = [x for x in self._mcps if x is not m and m.oauth_id and x.oauth_id == m.oauth_id]
        group = [x for x in same if mcp_oauth.can_share(m, x)]
        if not m.oauth_id or len(group) < len(same):   # e.g. its URL was changed: no longer part of the shared one
            m = self._mcps[self._mcp_idx] = m.model_copy(update={"oauth_id": uuid.uuid4().hex})
            group = []
        cancel = self._login_cancel = threading.Event()
        self._show_login_state()

        def done(missing, error):
            self._login_cancel = None
            if not error:   # the listed services start out disabled
                self._mcps = [x.model_copy(update={"enabled": True}) if x.oauth_id == m.oauth_id else x
                              for x in self._mcps]
                if 0 <= self._mcp_idx < len(self._mcps) and self._mcps[self._mcp_idx].oauth_id == m.oauth_id:
                    self.mc_enabled.setChecked(True)
                self._commit_persona()
                self._refresh_persona_mcp()
            self._show_login_state()
            if error:
                if not cancel.is_set():
                    text = str(error) if isinstance(error, mcp_oauth.LoginFailed) else f"{type(error).__name__}: {error}"
                    QMessageBox.critical(self, "登入失敗", brief(text))
                return
            self.runner.retry_mcp({x.name for x in (m, *group)})
            QMessageBox.information(self, "登入成功", f"「{'、'.join(x.name for x in (m, *group))}」已登入。"
                                    "記得儲存設定，再到「角色」頁勾選，角色才會用到。\n\n"
                                    + (f"這些服務沒有拿到全部的權限，可能不能用：{'、'.join(missing)}\n\n" if missing else "")
                                    + "角色會用你登入的帳號操作。請用「誰可以用」和「只開放這些工具」限制。")

        AsyncJob(lambda: mcp_oauth.login(m, cancel, group), done)

    def _add_google(self) -> None:
        if self._login_cancel is not None:
            QMessageBox.information(self, "正在登入", "先完成或取消目前的登入。")
            return
        try:
            self._commit_mcp()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return
        known = next((m for m in self._mcps if m.oauth_client_id and m.url.strip().rstrip("/") in mcp_oauth.GOOGLE_SCOPES),
                     McpServerConfig())
        dialog = GoogleDialog(self, known.oauth_client_id, known.oauth_client_secret)
        if dialog.exec() != QDialog.Accepted:
            return
        shared = {"transport": "http", "oauth": True, "oauth_client_id": dialog.client_id.text().strip(),
                  "oauth_client_secret": dialog.client_secret.text().strip(), "oauth_scope": "",
                  "oauth_id": uuid.uuid4().hex, "access": dialog.access.currentData()}
        row, before = None, {m.oauth_id for m in self._mcps}
        for name, url in dialog.chosen():
            at = next((i for i, m in enumerate(self._mcps) if m.url.strip().rstrip("/") == url), None)
            if at is None:
                self._add_mcp(McpServerConfig(name=name, url=url, **shared))
                at = self._mcp_idx
            else:
                self._mcps[at] = self._mcps[at].model_copy(update={"url": url, **shared})
                if at == self._mcp_idx:
                    self._mcp_to_form(self._mcps[at])
            row = at if row is None else row
        for oauth_id in before - {m.oauth_id for m in self._mcps}:
            mcp_oauth.forget(oauth_id)   # replaced by the shared one
        self.m_list.setCurrentRow(row)
        self._login_mcp()

    def _logout_mcp(self) -> None:
        if not (0 <= self._mcp_idx < len(self._mcps)):
            return
        m = self._mcps[self._mcp_idx]
        others = [x.name for x in self._mcps if x is not m and x.oauth_id == m.oauth_id]
        if others and QMessageBox.question(self, "登出", "這些服務共用同一次登入，會一起登出："
                                           f"{'、'.join([m.name, *others])}。要登出嗎？") != QMessageBox.Yes:
            return
        mcp_oauth.forget(m.oauth_id)
        self._show_login_state()

    def _mcp_from_form(self) -> McpServerConfig:
        def parse_yaml(edit: QPlainTextEdit, what: str) -> dict:
            txt = edit.toPlainText().strip()
            if not txt:
                return {}
            data = yaml.safe_load(txt)
            if not isinstance(data, dict):
                raise ValueError(f"{what} 必須是 YAML 的 key: value 格式")
            return {str(k): str(v) for k, v in data.items()}

        return McpServerConfig(
            name=self.mc_name.text().strip() or "未命名",
            enabled=self.mc_enabled.isChecked(),
            transport=self.mc_type.currentData(),
            command=self.mc_cmd.text().strip(),
            args=[a.strip() for a in self.mc_args.toPlainText().splitlines() if a.strip()],
            env=parse_yaml(self.mc_env, "環境變數"),
            cwd=self.mc_cwd.text().strip(),
            url=self.mc_url.text().strip(),
            headers=parse_yaml(self.mc_headers, "額外 headers"),
            oauth=self.mc_oauth.isChecked(),
            oauth_client_id=self.mc_client_id.text().strip(),
            oauth_client_secret=self.mc_client_secret.text().strip(),
            oauth_scope=self.mc_scope.text().strip(),
            oauth_id=self._mcps[self._mcp_idx].oauth_id if 0 <= self._mcp_idx < len(self._mcps) else "",
            access=self.mc_access.currentData(),
            allowed_tools=[t.strip() for t in self.mc_tools.text().replace("，", ",").split(",") if t.strip()],
            user_mode=self.mc_users.currentData(),
            allowed_users=self.mc_allowed.ids(),
            blocked_users=self.mc_blocked.ids(),
            timeout=self.mc_timeout.value(),
        )

    def _mcp_to_form(self, m: McpServerConfig | None) -> None:
        self.mc_form.setEnabled(m is not None)
        m = m or McpServerConfig(name="")
        self.mc_name.setText(m.name)
        self.mc_enabled.setChecked(m.enabled)
        self.mc_type.setCurrentIndex(max(0, self.mc_type.findData(m.transport)))
        self.mc_cmd.setText(m.command)
        self.mc_args.setPlainText("\n".join(m.args))
        self.mc_env.setPlainText(yaml.safe_dump(m.env, allow_unicode=True) if m.env else "")
        self.mc_cwd.setText(m.cwd)
        self.mc_url.setText(m.url)
        self.mc_headers.setPlainText(yaml.safe_dump(m.headers, allow_unicode=True) if m.headers else "")
        self.mc_oauth.setChecked(m.oauth)
        self.mc_client_id.setText(m.oauth_client_id)
        self.mc_client_secret.setText(m.oauth_client_secret)
        self.mc_scope.setText(m.oauth_scope)
        self.mc_access.setCurrentIndex(max(0, self.mc_access.findData(m.access)))
        self.mc_tools.setText(", ".join(m.allowed_tools))
        self.mc_users.setCurrentIndex(max(0, self.mc_users.findData(m.user_mode)))
        self.mc_allowed.set_ids(m.allowed_users)
        self.mc_blocked.set_ids(m.blocked_users)
        self.mc_timeout.setValue(m.timeout)
        self._mcp_type_changed()

    def _commit_mcp(self) -> None:
        if 0 <= self._mcp_idx < len(self._mcps):
            self._mcps[self._mcp_idx] = self._mcp_from_form()

    def _on_mcp_row(self, row: int) -> None:
        if self._loading:
            return
        try:
            self._commit_mcp()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
        self._mcp_idx = row
        self._mcp_to_form(self._mcps[row] if 0 <= row < len(self._mcps) else None)

    def _on_mcp_moved(self, _parent, start: int, end: int, _dest, to: int) -> None:
        self._mcps, self._mcp_idx = reorder(self._mcps, self._mcp_idx, start, end, to)
        QTimer.singleShot(0, self._settle_mcps)   # the list is still busy with the drop

    def _settle_mcps(self) -> None:
        """Servers first, then the listed services that aren't set up: the order they have after a restart."""
        try:
            self._commit_mcp()   # the one in the form may have been set up just now
        except Exception:  # noqa: BLE001 - half-written YAML: said when the owner leaves the form
            pass
        order = sorted(range(len(self._mcps)), key=lambda i: self._untouched(self._mcps[i]))
        self._loading = True
        self._mcps = [self._mcps[i] for i in order]
        if self._mcp_idx in order:
            self._mcp_idx = order.index(self._mcp_idx)
        for i, m in enumerate(self._mcps):
            self.m_list.item(i).setText(m.name)
        self.m_list.setCurrentRow(self._mcp_idx)
        self._loading = False
        self._label_mcps()
        self._commit_persona()
        self._refresh_persona_mcp()

    def _on_mcp_name_edited(self, text: str) -> None:
        if 0 <= self._mcp_idx < len(self._mcps):
            old, new = self._mcps[self._mcp_idx].name, text.strip()
            self._mcps[self._mcp_idx] = self._mcps[self._mcp_idx].model_copy(update={"name": new})
            self._commit_persona()   # characters that use it follow the new name
            self._personas = [p.model_copy(update={"mcp_servers": [new if n == old else n for n in p.mcp_servers]})
                              for p in self._personas]
            self._refresh_persona_mcp()
            self._label_mcps()

    def _add_mcp(self, m: McpServerConfig | None = None) -> None:
        self._commit_mcp()
        names = {x.name for x in self._mcps}
        m = m or McpServerConfig()
        base, i = m.name, 2
        while m.name in names:
            m = m.model_copy(update={"name": f"{base}-{i}"})
            i += 1
        # behind the other servers, before the listed services that aren't set up
        at = max((i + 1 for i, x in enumerate(self._mcps) if not self._untouched(x)), default=0)
        self._loading = True
        self._mcps.insert(at, m)
        self.m_list.insertItem(at, m.name)
        self._loading = False
        self._mcp_idx = -1   # what the form showed is committed above
        self.m_list.setCurrentRow(at)
        self._on_mcp_row(at)
        self._commit_persona()
        self._refresh_persona_mcp()

    def _dup_mcp(self) -> None:
        if 0 <= self._mcp_idx < len(self._mcps):
            self._commit_mcp()
            # the copy signs in by itself (it may be meant for another account)
            self._add_mcp(self._mcps[self._mcp_idx].model_copy(deep=True, update={"oauth_id": ""}))

    def _del_mcp(self) -> None:
        row = self._mcp_idx
        if not (0 <= row < len(self._mcps)):
            return
        name = self._mcps[row].name
        if self._untouched(self._mcp_from_form()):
            QMessageBox.information(self, "內建的服務", f"「{name}」是列出來方便登入的，還沒設定，不用刪除。沒登入就不會存進設定，角色也用不到。")
            return
        if QMessageBox.question(self, "刪除", f"刪除 MCP 伺服器「{name}」？\n用它的角色會自動取消勾選。") != QMessageBox.Yes:
            return
        if not any(m.oauth_id == self._mcps[row].oauth_id for i, m in enumerate(self._mcps) if i != row):
            mcp_oauth.forget(self._mcps[row].oauth_id)
        self._loading = True
        del self._mcps[row]
        self.m_list.takeItem(row)
        for url, preset in service_presets(self._mcps).items():   # a deleted service is listed again, not set up
            if not any(m.url == url for m in self._mcps):
                self._mcp_presets[url] = preset
                self._mcps.insert(row, preset.model_copy(deep=True))
                self.m_list.insertItem(row, preset.name)
        self._loading = False
        self._mcp_idx = -1
        self.m_list.setCurrentRow(min(row, len(self._mcps) - 1))
        self._on_mcp_row(self.m_list.currentRow())
        self._commit_persona()
        self._personas = [p.model_copy(update={"mcp_servers": [n for n in p.mcp_servers if n != name]})
                          for p in self._personas]
        self._refresh_persona_mcp()

    def _test_mcp(self) -> None:
        try:
            m = self._mcp_from_form()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return

        def done(result, error):
            self.mc_test.setEnabled(True)
            self.mc_test.setText("測試連線（列出工具）")
            if error:
                QMessageBox.critical(self, "連線失敗", brief(f"{type(error).__name__}: {error}"))
                return
            tools, err = result
            if err:
                QMessageBox.critical(self, "連線失敗", brief(err))
                return
            lines = [f"{'•' if on else '✕（不開放）'} {n}" + (f"：{d}" if d else "")
                     for n, d, on in sorted(tools, key=lambda t: not t[2])]
            shown = [n for n, _, on in tools if on]
            ListDialog(self, "連線成功", f"有 {len(tools)} 個工具，開放給角色的有 {len(shown)} 個：", "\n".join(lines)).exec()

        self.mc_test.setEnabled(False)
        self.mc_test.setText("正在連線…")
        AsyncJob(lambda: mcp_probe(m), done)

    def _refresh_persona_mcp(self) -> None:
        """The character page's MCP checklist: one item per server, checked for the current character."""
        current = set(self._personas[self._pers_idx].mcp_servers) if 0 <= self._pers_idx < len(self._personas) else set()
        self.a_mcp.blockSignals(True)
        self.a_mcp.clear()
        servers = [m for m in self._mcps if not self._untouched(m)]
        for m in servers:
            item = QListWidgetItem(m.name if m.enabled else f"{m.name}（未啟用）")
            item.setData(Qt.UserRole, m.name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if m.name in current else Qt.Unchecked)
            self.a_mcp.addItem(item)
        self.a_mcp.blockSignals(False)
        self.a_mcp_empty.setVisible(not servers)

    # =================================================== provider tab ====
    def _build_provider_tab(self) -> QWidget:
        w = QWidget()
        outer = QHBoxLayout(w)
        left = QVBoxLayout()
        self.p_list = QListWidget()
        self.p_list.currentRowChanged.connect(self._on_provider_row)
        draggable(self.p_list, self._on_provider_moved)
        left.addWidget(self.p_list, 1)
        row = QHBoxLayout()
        for label, fn in (("新增", self._add_provider), ("複製", self._dup_provider), ("刪除", self._del_provider)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        left.addLayout(row)
        outer.addLayout(left, 1)

        right = QWidget()
        form = QFormLayout(right)
        self.p_name = QLineEdit()
        self.p_name.textEdited.connect(self._on_provider_name_edited)
        form.addRow("名稱", self.p_name)
        can = QHBoxLayout()
        self.p_chat = QCheckBox("對話")
        self.p_chat.setToolTip("聊天、回話。只用來把聲音變成文字的模型（Whisper、Qwen-ASR）不要勾。")
        self.p_vision = QCheckBox("看圖片")
        self.p_vision.setToolTip("圖片是跟著對話一起送的，所以勾這個會一起勾「對話」。\n"
                                 "勾「對話」不代表會拿它聊天；哪個功能用哪個服務，在「模型分配 / 語音」頁選。")
        self.p_video = QCheckBox("看整段影片")
        self.p_video.setToolTip("Gemini、Qwen-VL（vLLM）、Basalt、TensorFold v1.4.1 以上（/v1/models 的 input_types 有 video）\n"
                                "等支援 video_url 的伺服器才勾，而且要能看圖片、是 OpenAI 類型。\n"
                                "大部分本機伺服器不收影片，不勾就好：影片會截幾張畫面當圖片送。\n"
                                "勾了但伺服器拒收時，會自動改送截圖重試。\n"
                                "這裡只管畫面。影片的聲音另外轉成文字，由使用中的聽聲音服務處理。")
        self.p_hear = QCheckBox("聽聲音")
        self.p_hear.setToolTip("能把聲音變成文字（只有 OpenAI 類型）。錄音整段送出，不需要支援串流。\n"
                               "只勾這個：伺服器要有 /v1/audio/transcriptions，例如 Whisper、Qwen-ASR。\n"
                               "和「對話」一起勾：同一個模型兩種都會，伺服器的 /v1/chat/completions 要收 input_audio。\n"
                               "同一家雲端但語音是另一個模型：按「複製」多一筆，只勾「聽聲音」，再填語音模型。")
        # `clicked`, not `toggled`: filling the form is not the owner changing it
        for box, fn in ((self.p_chat, self._on_provider_chat), (self.p_vision, self._on_provider_vision),
                        (self.p_video, self._on_provider_video), (self.p_hear, self._on_provider_hear)):
            box.clicked.connect(fn)
            can.addWidget(box)
        can.addStretch(1)
        form.addRow("這個模型能", can)
        self.p_type = QComboBox()
        self.p_type.addItem("OpenAI 相容 (/v1/chat/completions)", "openai")
        self.p_type.addItem("Anthropic 相容 (/v1/messages)", "anthropic")
        self.p_type.activated.connect(self._on_provider_type)
        form.addRow("API 類型", self.p_type)
        self.p_url = QLineEdit()
        self.p_url.setPlaceholderText("留空 = 官方網址；本機伺服器例如 http://127.0.0.1:8080/v1")
        form.addRow("伺服器位置 (base URL)", self.p_url)
        box, self.p_key = secret_field()
        form.addRow("API Key", box)
        mrow = QHBoxLayout()
        self.p_model = QComboBox()
        self.p_model.setEditable(True)
        fetch = QPushButton("抓取模型清單")
        fetch.clicked.connect(self._fetch_models)
        mrow.addWidget(self.p_model, 1)
        mrow.addWidget(fetch)
        form.addRow("模型", mrow)
        arow = QHBoxLayout()
        self.p_audio_max = spin(5, 3600, 30, " 秒")
        self.p_audio_max.setToolTip("錄音比這個長時，切成幾段依序送出（在安靜的地方切）。\n"
                                    "模型一次只能聽 30 秒就填 30；不知道就留 600。")
        self.p_audio_test = QPushButton("測試聲音…")
        self.p_audio_test.setToolTip("選一個音訊檔或影片檔，看它聽寫出什麼。")
        self.p_audio_test.clicked.connect(self._test_audio)
        arow.addWidget(self.p_audio_max, 1)
        arow.addWidget(self.p_audio_test)
        form.addRow("每段最長", arow)
        self.p_audio_hint = hint("這是把聲音切成幾段送，不是影片長度上限。要改最長能看幾分鐘，到「網路搜尋 / 影音」頁的「影片、錄音最長」。")
        form.addRow("", self.p_audio_hint)
        urow = QHBoxLayout()
        self.p_audio_state = QLabel()
        self.p_audio_use = QPushButton("用這個聽聲音")
        self.p_audio_use.setToolTip("所有角色都改用這個服務聽語音訊息、音訊檔和影片的聲音，按「儲存設定」後生效。\n"
                                    "和在「模型分配 / 語音」頁選它是一樣的。")
        self.p_audio_use.clicked.connect(self._use_provider_audio)
        urow.addWidget(self.p_audio_state, 1)
        urow.addWidget(self.p_audio_use)
        form.addRow("使用狀態", urow)
        self.p_layout = form
        self.p_audio_rows = (arow, self.p_audio_hint, urow)
        self.p_temp = dspin(-0.05, 2.0, 0.05)
        self.p_temp.setSpecialValueText("不傳送")
        form.addRow("Temperature", self.p_temp)
        self.p_max_tokens = spin(16, 200000, 128)
        form.addRow("最大輸出 tokens", self.p_max_tokens)
        self.p_max_param = QComboBox()
        self.p_max_param.addItems(["max_tokens", "max_completion_tokens"])
        form.addRow("max tokens 參數名 (OpenAI)", self.p_max_param)
        self.p_reason = QComboBox()
        self.p_reason.setEditable(True)
        self.p_reason.addItems(["", "none", "minimal", "low", "medium", "high", "xhigh", "max"])
        self.p_reason.lineEdit().setPlaceholderText("留空 = 不傳送，用伺服器預設")
        self.p_reason.setToolTip("OpenAI 類型送 reasoning_effort；Anthropic 類型送 adaptive thinking＋effort"
                                 "（none = 不思考，minimal 當成 low）。\n本機伺服器多半在啟動時就決定好，留空即可。")
        form.addRow("思考強度", self.p_reason)
        self.p_timeout = dspin(5, 3600, 5, 0, " 秒")
        form.addRow("逾時", self.p_timeout)
        self.p_max_img = spin(0, 64, 1, " 張")
        self.p_max_img.setSpecialValueText("不限")
        self.p_max_img.setToolTip("伺服器一次請求最多收幾張圖（例如本機伺服器的 --vision-max-images）。\n"
                                  "影片截圖超過時會拼成一張；不知道就留「不限」，伺服器拒收時會自動照它說的上限重送。")
        form.addRow("每次最多幾張圖", self.p_max_img)
        self.p_tools = QCheckBox("支援工具呼叫 / function calling（上網搜尋需要）")
        form.addRow("", self.p_tools)
        self.p_headers = mono(QPlainTextEdit())
        self.p_headers.setPlaceholderText("YAML，例如：\nX-Custom: value")
        self.p_headers.setMaximumHeight(46)
        form.addRow("額外 HTTP headers", self.p_headers)
        self.p_body = mono(QPlainTextEdit())
        self.p_body.setPlaceholderText("YAML，會合併進每個請求的 JSON，例如：\ntop_p: 0.9")
        self.p_body.setMaximumHeight(46)
        form.addRow("額外請求參數", self.p_body)
        test = QPushButton("測試連線（送一句話）")
        test.clicked.connect(self._test_provider)
        form.addRow("", test)
        about = hint("推理模型的思考內容也會吃掉輸出 tokens；如果回覆常常是空的，把「最大輸出 tokens」調大，"
                         "或把思考強度設成 low / none。\n"
                         "模型和思考強度主要是雲端服務才需要挑；本機伺服器通常啟動時就固定好了，模型留空、思考強度留空即可。")
        form.addRow(about)
        # what only a chat model has; a speech service doesn't show these
        self.p_chat_rows = (self.p_temp, self.p_max_tokens, self.p_max_param, self.p_reason, self.p_tools, test, about)
        self._update_provider_rows()
        side = QVBoxLayout()
        side.addWidget(right)
        side.addStretch(1)   # few rows stay together at the top
        outer.addLayout(side, 3)
        self.p_form = right
        return w

    def _provider_from_form(self) -> ProviderConfig:
        def parse_yaml(edit: QPlainTextEdit, what: str) -> dict:
            txt = edit.toPlainText().strip()
            if not txt:
                return {}
            data = yaml.safe_load(txt)
            if not isinstance(data, dict):
                raise ValueError(f"{what} 必須是 YAML 的 key: value 格式")
            return data

        sees, watches = self._provider_sight()
        return ProviderConfig(
            name=self.p_name.text().strip() or "unnamed",
            type=self.p_type.currentData(),
            base_url=self.p_url.text().strip(),
            api_key=self.p_key.text().strip(),
            model=self.p_model.currentText().strip(),
            temperature=None if self.p_temp.value() < 0 else round(self.p_temp.value(), 2),
            max_tokens=self.p_max_tokens.value(),
            max_tokens_param=self.p_max_param.currentText(),
            reasoning_effort=self.p_reason.currentText().strip(),
            timeout=self.p_timeout.value(),
            supports_vision=sees,
            supports_video=watches,
            max_images_per_request=self.p_max_img.value(),
            audio_api=self._audio_api(),
            audio_max_seconds=self.p_audio_max.value(),
            supports_tools=self.p_tools.isChecked(),
            extra_headers={str(k): str(v) for k, v in parse_yaml(self.p_headers, "額外 headers").items()},
            extra_body=parse_yaml(self.p_body, "額外請求參數"),
        )

    def _provider_to_form(self, p: ProviderConfig | None) -> None:
        self.p_form.setEnabled(p is not None)
        p = p or ProviderConfig(name="")
        self.p_name.setText(p.name)
        self.p_type.setCurrentIndex(max(0, self.p_type.findData(p.type)))
        self.p_url.setText(p.base_url)
        self.p_key.setText(p.api_key)
        self.p_model.clear()
        self.p_model.setEditText(p.model)
        self.p_temp.setValue(-0.05 if p.temperature is None else p.temperature)
        self.p_max_tokens.setValue(p.max_tokens)
        self.p_max_param.setCurrentText(p.max_tokens_param)
        self.p_reason.setEditText(p.reasoning_effort)
        self.p_timeout.setValue(p.timeout)
        chats = p.audio_api != "transcriptions"
        self.p_vision.setChecked(chats and p.supports_vision)
        self.p_video.setChecked(chats and p.supports_video)
        self.p_max_img.setValue(p.max_images_per_request)
        self.p_chat.setChecked(chats)
        self.p_hear.setChecked(bool(p.audio_api))
        self.p_audio_max.setValue(p.audio_max_seconds)
        self.p_tools.setChecked(p.supports_tools)
        self.p_headers.setPlainText(yaml.safe_dump(p.extra_headers, allow_unicode=True) if p.extra_headers else "")
        self.p_body.setPlainText(yaml.safe_dump(p.extra_body, allow_unicode=True) if p.extra_body else "")
        self._update_provider_rows()

    def _update_provider_rows(self) -> None:
        """Only the rows that matter for what this model can do, and whether it is the one listening."""
        api = self._audio_api()
        speech = api == "transcriptions"
        for row in self.p_audio_rows:
            self.p_layout.setRowVisible(row, bool(api))
        for row in self.p_chat_rows:
            self.p_layout.setRowVisible(row, not speech)
        self.p_layout.setRowVisible(self.p_max_img, not speech and self.p_vision.isChecked())
        takes_all = self.p_type.currentData() == "openai"   # the other kind takes neither; what is on can be turned off
        self.p_video.setEnabled(takes_all or self.p_video.isChecked())
        self.p_hear.setEnabled(takes_all or self.p_hear.isChecked())
        self.p_layout.setRowVisible(self.p_type, not speech or self.p_type.currentData() != "openai")
        self.p_body.setPlaceholderText("YAML，一般留空；會合併進每個請求" if speech else
                                       "YAML，會合併進每個請求的 JSON，例如：\ntop_p: 0.9")
        if hasattr(self, "t_mode"):   # the other tab is built later
            used = self.t_provider.currentData() if self.t_mode.currentData() == "provider" else ""
            p = self._providers[self._prov_idx] if 0 <= self._prov_idx < len(self._providers) else None
            mine, works = bool(p and used == p.name), bool(p and p.type == "openai")
            self.p_audio_state.setText("只有 OpenAI 相容的服務能聽聲音" if not works else
                                       "使用中：所有角色都用這個聽聲音" if mine else
                                       f"還沒使用，目前用「{used}」聽聲音" if used else
                                       "還沒使用，目前用本機 faster-whisper" if self.t_mode.currentData() == "local" else
                                       "還沒使用，角色現在聽不到聲音")
            self.p_audio_use.setVisible(bool(api) and works and not mine)   # in a hidden row it would float over the rest

    def _use_provider_audio(self) -> None:
        if 0 <= self._prov_idx < len(self._providers):
            self._refresh_routing()
            self._set_combo_data(self.t_provider, self._providers[self._prov_idx].name)
            self._set_combo_data(self.t_mode, "provider")
            self._update_speech_rows()

    def _on_provider_type(self) -> None:
        if not self._loading and 0 <= self._prov_idx < len(self._providers):
            self._providers[self._prov_idx] = self._providers[self._prov_idx].model_copy(
                update={"type": self.p_type.currentData()})
            self._refresh_routing()

    def _commit_provider(self) -> None:
        if 0 <= self._prov_idx < len(self._providers):
            self._providers[self._prov_idx] = self._provider_from_form()

    def _on_provider_row(self, row: int) -> None:
        if self._loading:
            return
        try:
            self._commit_provider()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
        self._prov_idx = row
        self._provider_to_form(self._providers[row] if 0 <= row < len(self._providers) else None)

    def _on_provider_moved(self, _parent, start: int, end: int, _dest, to: int) -> None:
        self._providers, self._prov_idx = reorder(self._providers, self._prov_idx, start, end, to)
        self._refresh_routing()

    def _on_provider_name_edited(self, text: str) -> None:
        item = self.p_list.currentItem()
        if item:
            item.setText(text)
        if 0 <= self._prov_idx < len(self._providers):
            old = self._providers[self._prov_idx].name
            self._providers[self._prov_idx] = self._providers[self._prov_idx].model_copy(update={"name": text})
            self._refresh_routing(rename=(old, text))

    def _audio_api(self) -> str:
        """How this service takes sound: one that can also chat gets it in the chat, others have an address for it."""
        return "" if not self.p_hear.isChecked() else "chat" if self.p_chat.isChecked() else "transcriptions"

    def _provider_sight(self) -> tuple[bool, bool]:
        """(sees pictures, watches videos). Both go with a chat, so without 對話 the boxes are off; what they were is
        kept in the service and comes back with 對話."""
        if not self.p_chat.isChecked() and 0 <= self._prov_idx < len(self._providers):
            p = self._providers[self._prov_idx]
            return p.supports_vision, p.supports_video
        return self.p_vision.isChecked(), self.p_video.isChecked()

    def _on_provider_chat(self) -> None:
        if not self.p_chat.isChecked() and not self.p_hear.isChecked():   # a model that can do nothing is no use
            (self.p_hear if self.p_hear.isEnabled() else self.p_chat).setChecked(True)
        if 0 <= self._prov_idx < len(self._providers):
            p = self._providers[self._prov_idx]
            if self.p_chat.isChecked():
                sees, watches = (self.p_vision.isChecked() or p.supports_vision, self.p_video.isChecked() or p.supports_video)
            else:
                self._providers[self._prov_idx] = p.model_copy(update={
                    "supports_vision": self.p_vision.isChecked(), "supports_video": self.p_video.isChecked()})
                sees = watches = False
            self.p_vision.setChecked(sees)
            self.p_video.setChecked(watches)
        self._provider_abilities_changed()

    def _on_provider_hear(self) -> None:
        if not self.p_hear.isChecked():
            self.p_chat.setChecked(True)
        self._provider_abilities_changed()

    def _on_provider_vision(self) -> None:
        if not self.p_vision.isChecked():
            self.p_video.setChecked(False)   # a video is only sent to a model that sees
        self._sight_needs_chat()

    def _on_provider_video(self) -> None:
        if self.p_video.isChecked():
            self.p_vision.setChecked(True)
        self._sight_needs_chat()

    def _sight_needs_chat(self) -> None:
        if self.p_vision.isChecked():
            self.p_chat.setChecked(True)   # pictures and videos are sent along with what is said
        self._provider_abilities_changed()

    def _provider_abilities_changed(self) -> None:
        if 0 <= self._prov_idx < len(self._providers):
            self._providers[self._prov_idx] = self._providers[self._prov_idx].model_copy(
                update={"audio_api": self._audio_api()})
            self._refresh_routing()
        self._update_provider_rows()

    def _test_audio(self) -> None:
        try:
            p = self._provider_from_form()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return
        if p.type != "openai":
            QMessageBox.warning(self, "不能聽聲音", "只有 OpenAI 類型的服務能送聲音。")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "選一個音訊檔或影片檔", "",
            "音訊 / 影片 (*.mp3 *.wav *.ogg *.opus *.m4a *.flac *.aac *.mp4 *.mov *.mkv *.webm *.avi);;所有檔案 (*)")
        if not path:
            return
        language = self.t_lang.text().strip()

        async def job():
            t = Transcriber(TranscriptionConfig(mode="provider", language=language), p)
            try:
                started = datetime.now()
                text = await t.transcribe(await asyncio.to_thread(Path(path).read_bytes))
                return text, (datetime.now() - started).total_seconds()
            finally:
                await t.close()

        def done(result, error):
            self.p_audio_test.setEnabled(True)
            self.p_audio_test.setText("測試聲音…")
            if error:
                QMessageBox.critical(self, "聲音測試失敗", brief(f"{type(error).__name__}: {error}"))
            elif not result[0]:
                QMessageBox.warning(self, "沒有文字", "檔案裡沒有聲音，或模型沒有聽出任何文字。")
            else:
                QMessageBox.information(self, "聽寫結果", f"{brief(result[0])}\n\n（{result[1]:.1f} 秒）")

        self.p_audio_test.setEnabled(False)
        self.p_audio_test.setText("辨識中…")
        AsyncJob(job, done)

    def _add_provider(self, p: ProviderConfig | None = None) -> None:
        self._commit_provider()
        names = {x.name for x in self._providers}
        p = p or ProviderConfig(name="new")
        base, i = p.name, 2
        while p.name in names:
            p = p.model_copy(update={"name": f"{base}-{i}"})
            i += 1
        self._providers.append(p)
        self.p_list.addItem(p.name)
        self.p_list.setCurrentRow(len(self._providers) - 1)
        self._refresh_routing()

    def _dup_provider(self) -> None:
        if 0 <= self._prov_idx < len(self._providers):
            self._commit_provider()
            self._add_provider(self._providers[self._prov_idx].model_copy(deep=True))

    def _del_provider(self) -> None:
        row = self._prov_idx
        if not (0 <= row < len(self._providers)):
            return
        if QMessageBox.question(self, "刪除", f"刪除 AI 服務「{self._providers[row].name}」？") != QMessageBox.Yes:
            return
        self._loading = True
        del self._providers[row]
        self.p_list.takeItem(row)
        self._loading = False
        self._prov_idx = -1
        self.p_list.setCurrentRow(min(row, len(self._providers) - 1))
        self._on_provider_row(self.p_list.currentRow())
        self._refresh_routing()

    def _test_provider(self) -> None:
        try:
            p = self._provider_from_form()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return

        async def job():
            client = LLMClient(p)
            try:
                started = datetime.now()
                out = await client.complete("你是一個測試助手。", [
                    {"role": "user", "content": [text_part("用一句繁體中文跟我打招呼。")]}])
                return strip_think(out), (datetime.now() - started).total_seconds()
            finally:
                await client.close()

        def done(result, error):
            if error:
                QMessageBox.critical(self, "連線失敗", brief(f"{type(error).__name__}: {error}"))
            elif not result[0]:
                QMessageBox.warning(self, "回覆是空的",
                                    "連得上，但模型沒有輸出文字（可能 tokens 都用在思考上了），試著調大最大輸出 tokens。")
            else:
                QMessageBox.information(self, "連線成功", f"{brief(result[0])}\n\n（{result[1]:.1f} 秒）")

        AsyncJob(job, done)

    def _fetch_models(self) -> None:
        try:
            p = self._provider_from_form()
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "格式錯誤", str(e))
            return

        async def job():
            client = LLMClient(p)
            try:
                page = await client._client.models.list()
                return [m.id async for m in page]
            finally:
                await client.close()

        def done(result, error):
            if error:
                QMessageBox.critical(self, "抓取失敗", brief(f"{type(error).__name__}: {error}"))
                return
            current = self.p_model.currentText()
            self.p_model.clear()
            self.p_model.addItems(result)
            self.p_model.setEditText(current if current in result or not result else result[0])
            self.p_model.showPopup()

        AsyncJob(job, done)

    # ==================================================== routing tab ====
    def _build_routing_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        g = QGroupBox("各功能使用哪個 AI 服務")
        form = QFormLayout(g)
        self.r_chat = QComboBox()
        self.r_vision = QComboBox()
        self.r_memory = QComboBox()
        self.r_interject = QComboBox()
        form.addRow("對話（角色沒指定模型時）", self.r_chat)
        form.addRow("看圖（對話模型不支援圖片時用來描述圖片）", self.r_vision)
        form.addRow("整理使用者記憶", self.r_memory)
        form.addRow("插話", self.r_interject)
        lay.addWidget(g)

        t = QGroupBox("語音辨識（語音訊息、音訊檔、影片的聲音）")
        tf = self.t_form = QFormLayout(t)
        tf.addRow(hint("這裡的設定會套用到所有角色，不用每個角色分別設定。\n"
                       "超過「網路搜尋 / 影音」頁「影片、錄音最長」的部分不會送去辨識。"))
        self.t_mode = QComboBox()
        self.t_mode.addItem("停用", "disabled")
        self.t_mode.addItem("用「AI 服務」頁的服務", "provider")
        self.t_mode.addItem("本機 faster-whisper（需 pip install faster-whisper）", "local")
        tf.addRow("模式", self.t_mode)
        self.t_mode.currentIndexChanged.connect(self._update_speech_rows)
        self.t_provider = QComboBox()
        self.t_provider.currentIndexChanged.connect(self._update_speech_rows)
        tf.addRow("AI 服務", self.t_provider)
        self.t_none = hint("還沒有能聽聲音的服務：到「AI 服務」頁新增或選一個，勾「聽聲音」。")
        tf.addRow("", self.t_none)
        self.t_lang = QLineEdit()
        self.t_lang.setPlaceholderText("留空自動偵測，例如 zh")
        tf.addRow("語言", self.t_lang)
        self.t_local_model = QLineEdit()
        tf.addRow("本機模型大小", self.t_local_model)
        self.t_local_device = QComboBox()
        self.t_local_device.addItems(["auto", "cpu", "cuda"])
        tf.addRow("本機裝置", self.t_local_device)
        self.t_all = QCheckBox("也辨識沒有對 bot 說的語音訊息（插話時能「聽到」，但比較耗資源）")
        tf.addRow("", self.t_all)
        lay.addWidget(t)
        lay.addStretch(1)
        self._update_speech_rows()
        return w

    def _update_speech_rows(self) -> None:
        """Only the rows the chosen way of speech recognition uses."""
        mode = self.t_mode.currentData()
        for widget, shown in ((self.t_provider, mode == "provider"),
                              (self.t_none, mode == "provider" and not self.t_provider.currentData()),
                              (self.t_lang, mode != "disabled"), (self.t_all, mode != "disabled"),
                              (self.t_local_model, mode == "local"), (self.t_local_device, mode == "local")):
            self.t_form.setRowVisible(widget, shown)
        self._update_provider_rows()

    def _refresh_routing(self, rename: tuple[str, str] | None = None) -> None:
        # a speech service can't chat: only offered where it is chosen already
        chats = {p.name for p in self._providers if p.audio_api != "transcriptions"}
        names = [p.name for p in self._providers]
        cur = self.t_provider.currentData() or ""
        if rename and cur == rename[0]:
            cur = rename[1]
        self.t_provider.blockSignals(True)
        self.t_provider.clear()
        self.t_provider.addItem("（請選擇）", "")
        for p in self._providers:
            if p.audio_api and p.type == "openai":
                self.t_provider.addItem(p.name, p.name)
        self._set_combo_data(self.t_provider, cur)
        self.t_provider.blockSignals(False)
        self._update_speech_rows()
        for combo, allow_empty in ((self.r_chat, False), (self.r_vision, True),
                                   (self.r_memory, True), (self.r_interject, True)):
            cur = combo.currentData()
            if rename and cur == rename[0]:
                cur = rename[1]
            combo.blockSignals(True)
            combo.clear()
            if allow_empty:
                combo.addItem("（同對話）", "")
            for n in names:
                if n in chats or n == cur or not chats:
                    combo.addItem(n, n)
            idx = combo.findData(cur)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
        if hasattr(self, "a_provider"):
            cur = self.a_provider.currentData()
            if rename and cur == rename[0]:
                cur = rename[1]
            self.a_provider.blockSignals(True)
            self.a_provider.clear()
            self.a_provider.addItem("（用「模型分配」頁的對話模型）", "")
            for n in names:
                if n in chats or n == cur:
                    self.a_provider.addItem(n, n)
            idx = self.a_provider.findData(cur)
            self.a_provider.setCurrentIndex(idx if idx >= 0 else 0)
            self.a_provider.blockSignals(False)

    def _set_service(self, combo: QComboBox, name: str) -> None:
        if name and combo.findData(name) < 0 and any(p.name == name for p in self._providers):
            combo.addItem(name, name)   # a speech service someone chose anyway: show it, don't change it
        self._set_combo_data(combo, name)

    def _set_combo_data(self, combo: QComboBox, value) -> None:
        idx = combo.findData(value)
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    # ==================================================== persona tab ====
    def _build_persona_tab(self) -> QWidget:
        w = QWidget()
        outer = QHBoxLayout(w)
        left = QVBoxLayout()
        self.a_list = QListWidget()
        self.a_list.currentRowChanged.connect(self._on_persona_row)
        draggable(self.a_list, self._on_persona_moved)
        left.addWidget(self.a_list, 1)
        row = QHBoxLayout()
        for label, fn in (("新增", self._add_persona), ("複製", self._dup_persona), ("刪除", self._del_persona)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        left.addLayout(row)
        outer.addLayout(left, 1)

        right = QWidget()
        form = QFormLayout(right)
        self.a_name = QLineEdit()
        self.a_name.textEdited.connect(self._on_persona_name_edited)
        form.addRow("角色名稱", self.a_name)
        self.a_based_on = QLineEdit()
        self.a_based_on.setPlaceholderText("例如 DeepSeek；沒有就留空")
        self.a_based_on.setToolTip("這個角色原本代表哪個 AI 模型。只是給你看的備註，不影響回覆，也不會改變它用的對話模型。")
        form.addRow("代表模型", self.a_based_on)
        self.a_enabled = QCheckBox("啟用（「啟動所有已啟用的角色」與 --headless 會啟動它）")
        form.addRow("", self.a_enabled)
        self.a_client_id = QLineEdit()
        self.a_client_id.setPlaceholderText("Developer Portal → General Information → Application ID（必填，產生邀請連結用）")
        self.a_client_id.textChanged.connect(self._update_invite)
        form.addRow("Client ID", self.a_client_id)
        box, self.a_token = secret_field()
        form.addRow("Discord bot token", box)
        self.a_token.textChanged.connect(self._update_invite)
        perm_box = QWidget()
        perm_lay = QHBoxLayout(perm_box)
        perm_lay.setContentsMargins(0, 0, 0, 0)
        self.a_perms: dict[str, QCheckBox] = {}
        for key, label, _ in OPTIONAL_PERMS:
            cb = QCheckBox(label)
            cb.toggled.connect(self._update_invite)
            perm_lay.addWidget(cb)
            self.a_perms[key] = cb
        perm_lay.addStretch(1)
        form.addRow("Bot 權限（選用）", perm_box)
        invite_box = QWidget()
        invite_lay = QHBoxLayout(invite_box)
        invite_lay.setContentsMargins(0, 0, 0, 0)
        self.a_invite = QLineEdit()
        self.a_invite.setReadOnly(True)
        self.a_invite_copy = QPushButton("複製")
        self.a_invite_copy.clicked.connect(lambda: QApplication.clipboard().setText(self.a_invite.text()))
        invite_lay.addWidget(self.a_invite, 1)
        invite_lay.addWidget(self.a_invite_copy)
        form.addRow("邀請連結", invite_box)
        self.a_perm_hint = hint("")
        form.addRow("", self.a_perm_hint)
        self.a_provider = QComboBox()
        form.addRow("對話模型", self.a_provider)
        self.a_channels = QLineEdit()
        self.a_channels.setPlaceholderText("留空 = 用「Discord」頁的頻道設定；用逗號分隔頻道 ID")
        form.addRow("負責的頻道 ID", self.a_channels)
        self.a_triggers = QLineEdit()
        self.a_triggers.setPlaceholderText("訊息中出現這些詞也算在跟角色說話，用逗號分隔，例如角色的暱稱")
        form.addRow("呼叫關鍵字", self.a_triggers)
        self.a_locked = QCheckBox("鎖定角色：不學其他角色或使用者的語氣、口頭禪，不照抄別人的話")
        form.addRow("", self.a_locked)
        self.a_catch = QLineEdit()
        self.a_catch.setPlaceholderText("這個角色專屬的口頭禪 / 招牌用語，用逗號分隔；其他角色會被禁止使用")
        form.addRow("口頭禪", self.a_catch)
        self.a_forbid = QLineEdit()
        self.a_forbid.setPlaceholderText("這個角色絕對不能說的詞，用逗號分隔")
        form.addRow("禁止用語", self.a_forbid)
        self.a_error = QLineEdit()
        self.a_error.setPlaceholderText("留空 = 用「行為 / 插話」頁的共用句子（{name} 會換成角色名字）")
        form.addRow("出錯時說的話", self.a_error)
        self.a_mcp = QListWidget()
        self.a_mcp.setMaximumHeight(90)
        self.a_mcp.setToolTip("勾選的 MCP 伺服器的工具，這個角色被叫到時可以用（伺服器在「MCP」頁設定）")
        form.addRow("可用的 MCP 伺服器", self.a_mcp)
        self.a_mcp_empty = hint("還沒有可用的 MCP 伺服器，到「MCP」頁登入服務或新增。")
        form.addRow("", self.a_mcp_empty)
        self.a_prompt = QPlainTextEdit()
        form.addRow("角色描述\n（system prompt）", self.a_prompt)
        form.addRow(hint("鎖定時，回覆送出前會檢查：用了別人的口頭禪、禁止用語，或照抄別人最近說的話（連續 12 字以上，英文一個單字算一字），"
                         "就請模型重寫一次；重寫後還有別人的口頭禪就直接拿掉。"))
        form.addRow(hint("寫下角色的外型、個性、口頭禪、說話方式、世界觀、禁忌等。程式會自動在後面附上聊天環境、"
                         "其他角色、對使用者的記憶與當下任務，不用自己寫。\n"
                         "每個角色要用不同的 Discord bot（Developer Portal 各建一個 Application），頭像與名字在那裡設定。"))
        outer.addWidget(right, 3)
        self.a_form = right
        return w

    def _reset_language(self) -> None:
        d = BehaviorConfig()
        self.b_lang_rule.setPlainText(d.language_rule)
        self.b_lang_remind.setPlainText(d.language_reminder)
        self.b_lang_remind_others.setPlainText(d.language_reminder_others)

    def _reset_memory_prompts(self) -> None:
        d = MemoryConfig()
        self.m_prompt.setPlainText(d.update_prompt)
        self.m_compress.setPlainText(d.compress_prompt)

    def _persona_from_form(self) -> PersonaConfig:
        pid = self._personas[self._pers_idx].id if 0 <= self._pers_idx < len(self._personas) else new_persona_id()
        return PersonaConfig(
            id=pid,
            name=self.a_name.text().strip() or "未命名",
            based_on=self.a_based_on.text().strip(),
            enabled=self.a_enabled.isChecked(),
            discord_token=self.a_token.text().strip(),
            client_id=self.a_client_id.text().strip(),
            chat_provider=self.a_provider.currentData() or "",
            allowed_channels=text_to_ids(self.a_channels.text()),
            system_prompt=self.a_prompt.toPlainText(),
            trigger_words=[t.strip() for t in self.a_triggers.text().replace("，", ",").split(",") if t.strip()],
            locked=self.a_locked.isChecked(),
            error_reply=self.a_error.text().strip(),
            catchphrases=[t.strip() for t in self.a_catch.text().replace("，", ",").replace("、", ",").split(",") if t.strip()],
            forbidden_words=[t.strip() for t in self.a_forbid.text().replace("，", ",").replace("、", ",").split(",") if t.strip()],
            invite_permissions=[key for key, cb in self.a_perms.items() if cb.isChecked()],
            mcp_servers=[self.a_mcp.item(i).data(Qt.UserRole) for i in range(self.a_mcp.count())
                         if self.a_mcp.item(i).checkState() == Qt.Checked])

    def _persona_to_form(self, p: PersonaConfig | None) -> None:
        self.a_form.setEnabled(p is not None)
        p = p or PersonaConfig(name="", system_prompt="")
        self.a_name.setText(p.name)
        self.a_based_on.setText(p.based_on)
        self.a_enabled.setChecked(p.enabled)
        self.a_token.setText(p.discord_token)
        self.a_client_id.setText(p.client_id)
        self._set_service(self.a_provider, p.chat_provider)
        self.a_channels.setText(ids_to_text(p.allowed_channels))
        self.a_prompt.setPlainText(p.system_prompt)
        self.a_triggers.setText(", ".join(p.trigger_words))
        self.a_locked.setChecked(p.locked)
        self.a_error.setText(p.error_reply)
        self.a_catch.setText(", ".join(p.catchphrases))
        self.a_forbid.setText(", ".join(p.forbidden_words))
        for key, cb in self.a_perms.items():
            cb.blockSignals(True)
            cb.setChecked(key in p.invite_permissions)
            cb.blockSignals(False)
        self._update_invite()
        self.a_mcp.blockSignals(True)
        for i in range(self.a_mcp.count()):
            item = self.a_mcp.item(i)
            item.setCheckState(Qt.Checked if item.data(Qt.UserRole) in p.mcp_servers else Qt.Unchecked)
        self.a_mcp.blockSignals(False)

    def _update_invite(self) -> None:
        perms = invite_permissions([key for key, cb in self.a_perms.items() if cb.isChecked()])
        typed = self.a_client_id.text().strip()
        client_id = int(typed) if typed.isdigit() and 15 <= len(typed) <= 25 else None
        source = "Client ID 格式不對：應該是 17～20 位數字。" if typed and client_id is None else ""
        ready = client_id is not None and bool(self.a_token.text().strip())
        self.a_invite.setText(invite_url(client_id, perms) if ready else "")
        self.a_invite.setPlaceholderText("Client ID 和 Discord bot token 都填了，才會產生這個角色的邀請連結")
        self.a_invite_copy.setEnabled(ready)
        self.a_perm_hint.setText(
            source +
            f"必要權限（檢視頻道、傳送訊息、讀取訊息歷史記錄）一定會包含；權限整數 {perms}。"
            "用這個連結把 bot 加進伺服器。已經在伺服器裡的 bot 改了勾選，要用新連結再授權一次，"
            "或直接到伺服器設定改它的身分組。")

    def _commit_persona(self) -> None:
        if 0 <= self._pers_idx < len(self._personas):
            self._personas[self._pers_idx] = self._persona_from_form()

    def _on_persona_row(self, row: int) -> None:
        if self._loading:
            return
        self._commit_persona()
        self._pers_idx = row
        self._persona_to_form(self._personas[row] if 0 <= row < len(self._personas) else None)

    def _on_persona_moved(self, _parent, start: int, end: int, _dest, to: int) -> None:
        self._personas, self._pers_idx = reorder(self._personas, self._pers_idx, start, end, to)

    def _on_persona_name_edited(self, text: str) -> None:
        item = self.a_list.currentItem()
        if item:
            item.setText(text)
        if 0 <= self._pers_idx < len(self._personas):
            self._personas[self._pers_idx] = self._personas[self._pers_idx].model_copy(update={"name": text})

    def _add_persona(self, p: PersonaConfig | None = None) -> None:
        self._commit_persona()
        p = p or PersonaConfig()   # blank character with the fill-in template
        names = {x.name for x in self._personas}
        base, i = p.name, 2
        while p.name in names:
            p = p.model_copy(update={"name": f"{base} {i}"})
            i += 1
        self._personas.append(p)
        self.a_list.addItem(p.name)
        self.a_list.setCurrentRow(len(self._personas) - 1)

    def _dup_persona(self) -> None:
        if 0 <= self._pers_idx < len(self._personas):
            self._commit_persona()
            # a copy is a new character: new id, and it needs its own bot token
            self._add_persona(self._personas[self._pers_idx].model_copy(
                deep=True, update={"id": new_persona_id(), "discord_token": ""}))

    def _del_persona(self) -> None:
        row = self._pers_idx
        if not (0 <= row < len(self._personas)) or len(self._personas) <= 1:
            return
        if QMessageBox.question(self, "刪除", f"刪除角色「{self._personas[row].name}」？") != QMessageBox.Yes:
            return
        self._loading = True
        del self._personas[row]
        self.a_list.takeItem(row)
        self._loading = False
        self._pers_idx = -1
        self.a_list.setCurrentRow(min(row, len(self._personas) - 1))
        self._on_persona_row(self.a_list.currentRow())

    # =================================================== behavior tab ====
    def _build_behavior_tab(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)   # three columns that fit the default window without scrolling: keep the texts short

        g = QGroupBox("回覆")
        f = QFormLayout(g)
        self.b_parallel = spin(1, 20, 1, " 個")
        self.b_parallel.setToolTip("所有角色共用。例如填 2：兩個人同時發問會一起處理，第三個人先排隊。\n"
                                   "同一個人在同一個頻道連續問同一個角色時，一定照順序一個一個回。\n"
                                   "不要超過本機模型能同時處理的數量（例如 Basalt 的 --max-running）。")
        f.addRow("同時回答幾個問題", self.b_parallel)
        f.addRow("", hint("所有角色共用，超過的先排隊。不要超過本機模型能同時處理的數量。"))
        self.b_history = spin(0, 200)
        f.addRow("參考最近幾則訊息", self.b_history)
        self.b_max_chars = spin(50, 20000, 100, " 字")
        f.addRow("回覆長度上限", self.b_max_chars)
        self.b_typing = QCheckBox("回覆前顯示「正在輸入…」")
        f.addRow("", self.b_typing)
        self.b_think = QCheckBox("移除 <think>…</think> 思考內容")
        f.addRow("", self.b_think)
        self.b_max_images = spin(0, 10)
        self.b_max_images.setSuffix(" 張")
        self.b_max_images.setToolTip("每則訊息最多讀幾張圖。")
        self.b_img_side = spin(256, 4096, 64, " px")
        self.b_img_side.setToolTip("圖片較長的那一邊超過這個大小，就等比例縮小再送給模型；比較小的圖不會放大。\n"
                                   "調大看得清楚小字，但模型比較慢。影片截圖最多 1024，GIF 轉成的影片最多 720；\n"
                                   "直接送給模型的影片不縮小。")
        f.addRow("圖片張數／最大解析度", side_by_side((self.b_max_images, 1), (self.b_img_side, 1)))
        self.b_video_frames = spin(0, 16, 1, " 張")
        self.b_video_frames.setSpecialValueText("不看影片")
        self.b_video_frames.setToolTip("只能看圖的模型會收到平均分布的幾張截圖；能直接看影片的模型收到整段影片。\n"
                                       "GIF 動圖（附件、Tenor / Giphy、GIF 貼圖）也照這個張數看；\n"
                                       "設成「不看影片」時，動圖只看第一格。")
        self.b_video_mb = spin(1, 500, 5, " MB")
        self.b_video_mb.setToolTip("送給模型的影片每段最多這麼大，超過就切成幾段；\n沒辦法切時改送截圖。")
        f.addRow("影片截圖／大小上限", side_by_side((self.b_video_frames, 1), (self.b_video_mb, 1)))
        self.b_emoji = QCheckBox("角色看得懂、也會用伺服器的自訂表情")
        f.addRow("", self.b_emoji)
        self.b_emoji_desc = QCheckBox("用讀圖模型看懂表情圖案")
        self.b_emoji_desc.setToolTip("每個表情只看一次，存進資料庫。\n用「讀圖」用途的 AI 服務；沒有能讀圖的服務時，角色只看得到表情名字。")
        f.addRow("", self.b_emoji_desc)
        self.b_emoji_limit = spin(0, 500, 10, " 個")
        self.b_emoji_limit.setSpecialValueText("不列出")
        self.b_emoji_limit.setToolTip("可設 0～500 個，預設 500。0 = 不列出，角色就不知道伺服器有哪些表情。\n"
                                      "表情比上限多時，照伺服器表情的順序只列前面幾個；\n"
                                      "數字越大，角色能挑的表情越多，但每次回覆的提示詞也越長。")
        f.addRow("提示裡最多列幾個表情", self.b_emoji_limit)
        self.b_react = QCheckBox("角色可以對訊息按表情反應")
        self.b_react.setToolTip("需要「新增反應」權限。")
        f.addRow("", self.b_react)
        self.b_error = QLineEdit()
        self.b_error.setPlaceholderText("留空 = 出錯時不說話；{name} 會換成角色名字；角色頁可以替每個角色另外設定")
        f.addRow("出錯時的回覆", self.b_error)
        self.b_limit_reply = QLineEdit()
        self.b_limit_reply.setPlaceholderText("留空 = 超過時安靜不回；{name} 會換成角色名字。上限在「使用者限制 / 記憶」頁設定")
        f.addRow("超過呼叫次數時的回覆", self.b_limit_reply)
        self.b_extra = QPlainTextEdit()
        self.b_extra.setPlaceholderText("附加在每次 system prompt 最後的額外規則（所有角色共用）")
        self.b_extra.setMinimumHeight(60)
        f.addRow("額外指示", self.b_extra)
        lay.addWidget(g, 4)

        g2 = QGroupBox("角色對話與插話")
        f2 = QFormLayout(g2)
        self.d_char_chat = QCheckBox("角色之間被點名 / 回覆時可以互相對話")
        f2.addRow("", self.d_char_chat)
        self.d_chain = spin(1, 50)
        f2.addRow("角色連續對話上限（則）", self.d_chain)
        f2.addRow("", hint("頻道最後連續幾則都是 bot 發言時，角色就不再回應其他角色，避免兩個 bot 無限對聊。"))
        self.i_enabled = QCheckBox("啟用插話（沒人找它時自己開口）")
        f2.addRow("", self.i_enabled)
        self.i_prob = dspin(0, 1, 0.01, 2)
        f2.addRow("每則訊息插話機率", self.i_prob)
        self.i_idle = spin(0, 86400, 30, " 秒")
        f2.addRow("多久沒人跟它聊才插話", self.i_idle)
        self.i_cooldown = spin(0, 86400, 60, " 秒")
        f2.addRow("同頻道插話冷卻", self.i_cooldown)
        self.i_min_msgs = spin(0, 500)
        f2.addRow("距上次發言至少幾則新訊息", self.i_min_msgs)
        self.i_mention = QCheckBox("插話時標記（ping）使用者")
        f2.addRow("", self.i_mention)
        self.i_skip = QCheckBox("讓模型自己判斷沒梗時不插話 ([SKIP])")
        f2.addRow("", self.i_skip)
        f2.addRow(hint("被 @、被回覆、私訊時一定會回覆；只提到呼叫關鍵字時，由關鍵字最先出現的那個角色回覆"
                       "（只看真人的訊息，角色之間要 @ 或回覆才會對話）。\n"
                       "插話只會在「多久沒人跟它聊」的時間過後、冷卻結束、而且頻道累積足夠新訊息時，依機率觸發。"))
        lay.addWidget(g2, 4)

        g3 = QGroupBox("語言")
        f3 = QFormLayout(g3)
        f3.setRowWrapPolicy(QFormLayout.WrapAllRows)   # labels above the boxes: the texts get the whole column
        self.b_lang_rule = QPlainTextEdit()
        self.b_lang_rule.setPlaceholderText("留空 = 不加語言規則")
        f3.addRow("語言規則", self.b_lang_rule)
        self.b_lang_remind = QPlainTextEdit()
        self.b_lang_remind.setMaximumHeight(80)
        self.b_lang_remind.setPlaceholderText("留空 = 不提醒")
        f3.addRow("回覆使用者前的提醒", self.b_lang_remind)
        self.b_lang_remind_others = QPlainTextEdit()
        self.b_lang_remind_others.setMaximumHeight(80)
        self.b_lang_remind_others.setPlaceholderText("留空 = 不提醒")
        f3.addRow("插話、回覆角色前的提醒", self.b_lang_remind_others)
        lang_reset = QPushButton("恢復預設")
        lang_reset.clicked.connect(self._reset_language)
        f3.addRow(lang_reset)
        self.b_lang_rule.setToolTip("會放進每個角色的 system prompt（「# 語言」段落）。")
        for box in (self.b_lang_remind, self.b_lang_remind_others):
            box.setToolTip("加在要回覆的那則訊息後面，離模型最近、最有效：\n"
                           "回覆使用者時用第一個；插話或回覆其他角色時用第二個。")
        f3.addRow(hint("預設：平常用標準國語；使用者用其他語言發問時，只有那一句用同一種語言回。\n"
                       "其他語系的人可以把這三段裡的「標準國語」換成自己的語言。"))
        lay.addWidget(g3, 4)
        return w

    # ======================================================== web tab ====
    def _build_web_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        g = QGroupBox("上網能力")
        f = QFormLayout(g)
        self.w_enabled = QCheckBox("啟用上網（讀網頁、讀使用者貼的連結）")
        f.addRow("", self.w_enabled)
        self.w_search = QCheckBox("允許上網搜尋")
        f.addRow("", self.w_search)
        self.w_searx = QLineEdit()
        self.w_searx.setPlaceholderText("留空 = 不用；例如 http://127.0.0.1:8888（需在 SearXNG settings.yml 開啟 json 格式）")
        f.addRow("① SearXNG 網址", self.w_searx)
        box, self.w_brave = secret_field()
        self.w_brave.setPlaceholderText("留空 = 不用")
        f.addRow("② Brave Search API key", box)
        f.addRow(hint("搜尋時依序嘗試 ① → ②，沒設定或失敗就換下一個；兩個都沒設定時，角色不會有搜尋功能，只能讀網頁。"))
        self.w_max_results = spin(1, 20)
        f.addRow("每次搜尋取幾筆結果", self.w_max_results)
        self.w_search_keep = spin(0, 1440, 5, " 分鐘")
        self.w_search_keep.setSpecialValueText("不保留")
        self.w_search_keep.setToolTip("這段時間內搜尋一樣的關鍵字，直接用上次的結果，不重新搜；所有角色共用。\n"
                                      "調到 0 就是不保留，但同時搜一樣的還是只搜一次。")
        f.addRow("搜尋結果保留多久", self.w_search_keep)
        self.w_rounds = spin(1, 10)
        f.addRow("每次回覆最多搜尋 / 讀網頁幾次", self.w_rounds)
        self.w_interject = QCheckBox("插話時也可以上網")
        f.addRow("", self.w_interject)
        lay.addWidget(g)

        g2 = QGroupBox("使用者貼的連結")
        f2 = QFormLayout(g2)
        self.w_links = QCheckBox("自動讀取訊息裡的連結，把內容交給角色")
        f2.addRow("", self.w_links)
        self.w_max_links = spin(0, 10)
        f2.addRow("每則訊息最多讀幾個連結", self.w_max_links)
        self.w_video = QCheckBox("看影片連結（YouTube、Bilibili、X 等，用 yt-dlp 下載後看畫面、聽聲音）")
        self.w_video.setToolTip("畫面照「行為 / 插話」頁的影片設定看；聲音要先在「模型分配 / 語音」頁設定語音辨識。\n"
                                "不登入任何帳號，要登入才能看的影片看不到。")
        f2.addRow("", self.w_video)
        self.w_video_min = spin(1, 60, 5, " 分鐘")
        self.w_video_min.setToolTip("影片連結、上傳的影片、語音訊息、音訊檔都適用。比這個長時，只看（聽）前面這麼多分鐘，後面的不送。\n"
                                    "超過 10 分鐘的影片會自動切成幾段送給模型（Basalt 每段最長只收 10 分鐘）。")
        f2.addRow("影片、錄音最長", self.w_video_min)
        f2.addRow("", hint("超過的部分會截掉，只送前面這段給模型。按「儲存設定」後馬上套用，不用重新啟動。\n"
                               "超過 10 分鐘的影片會自動分段送；影片越長，回覆越慢。"))
        self.w_long_video = QComboBox()
        self.w_long_video.addItem("一段一段看（建議，較省記憶體）", "queue")
        self.w_long_video.addItem("一次全部送（較快，較吃記憶體）", "together")
        self.w_long_video.setToolTip("影片超過 10 分鐘會切成幾段，只影響能直接看影片的模型。\n"
                                     "一段一段看：模型每次只看一段、先記下內容，全部看完再回答；同時有好幾支影片也會排隊。\n"
                                     "一次全部送：所有段落放在同一次請求，模型能直接對照前後畫面。")
        f2.addRow("長影片怎麼看", self.w_long_video)
        self.w_video_keep = spin(0, 168, 1, " 小時")
        self.w_video_keep.setSpecialValueText("不保留")
        self.w_video_keep.setToolTip("這段時間內再問同一支影片，直接用上次看過的結果，不重新下載、不重看；所有角色共用。\n"
                                     "影片連結和上傳的影片都適用。關掉程式就會清掉。")
        f2.addRow("看過的影片保留多久", self.w_video_keep)
        self.w_page_chars = spin(500, 50000, 500, " 字")
        f2.addRow("每個網頁最多取多少字", self.w_page_chars)
        self.w_timeout = dspin(3, 120, 1, 0, " 秒")
        f2.addRow("逾時", self.w_timeout)
        self.w_private = QCheckBox("允許讀取本機 / 內網網址（不建議，Discord 上的人可藉此讀到你電腦上的服務）")
        f2.addRow("", self.w_private)
        lay.addWidget(g2)

        g3 = QGroupBox("無頭瀏覽器（Playwright，讀需要 JavaScript 的網頁）")
        f3 = QFormLayout(g3)
        self.w_browser_mode = QComboBox()
        self.w_browser_mode.addItem("一般讀取失敗或內容太少時才用（建議）", "fallback")
        self.w_browser_mode.addItem("一律用瀏覽器讀", "always")
        self.w_browser_mode.addItem("不用瀏覽器", "off")
        f3.addRow("使用時機", self.w_browser_mode)
        self.w_browser_channel = QComboBox()
        self.w_browser_channel.addItem("電腦上的 Google Chrome", "chrome")
        self.w_browser_channel.addItem("電腦上的 Microsoft Edge", "msedge")
        self.w_browser_channel.addItem("Playwright 內建 Chromium（需先執行 playwright install chromium）", "chromium")
        f3.addRow("瀏覽器", self.w_browser_channel)
        self.w_browser_wait = spin(0, 15000, 500, " 毫秒")
        f3.addRow("載入後等待", self.w_browser_wait)
        f3.addRow(hint("每次都開全新、沒登入任何帳號的臨時瀏覽器，只讀文字，不會用到你平常的 Chrome 設定檔。"
                       "網站要求人機驗證或登入時，角色會直接說看不到。"))
        lay.addWidget(g3)
        lay.addWidget(hint("上網由這個程式代替模型執行（不需要瀏覽器或擴充功能）。模型必須支援工具呼叫，"
                           "請在「AI 服務」頁勾選；不支援時仍會自動讀取使用者貼的連結。"))
        lay.addStretch(1)
        return w

    # ===================================================== memory tab ====
    def _build_memory_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(self._build_database_box())
        g = QGroupBox("記憶設定")
        f = QFormLayout(g)
        self.m_enabled = QCheckBox("啟用使用者記憶")
        f.addRow("", self.m_enabled)
        self.m_time = QTimeEdit()
        self.m_time.setDisplayFormat("HH:mm")
        self.m_time.timeChanged.connect(self._update_next_merge_hint)
        f.addRow("每天幾點整理記憶", self.m_time)
        self.m_next = hint("")
        f.addRow("", self.m_next)
        self.m_notes = QCheckBox("角色聊天時可以即時記下重要的事（remember 工具，所有角色立刻看得到）")
        f.addRow("", self.m_notes)
        self.m_traditional = QCheckBox("整理好的記憶如果是簡體中文，請模型再轉成繁體（會多呼叫一次模型）")
        f.addRow("", self.m_traditional)
        self.m_note_chars = spin(20, 2000, 20, " 字")
        f.addRow("每筆即時筆記長度上限", self.m_note_chars)
        self.m_batch = spin(20, 2000, 20, " 則")
        f.addRow("整理時每批處理幾則訊息", self.m_batch)
        self.m_max_chars = spin(100, 20000, 100, " 字")
        f.addRow("每人記憶長度上限", self.m_max_chars)
        self.m_others = spin(0, 20)
        f.addRow("另外帶入幾位近期發言者的記憶", self.m_others)
        self.m_keep_days = spin(0, 3650, 1, " 天")
        self.m_keep_days.setSpecialValueText("不刪")
        self.m_keep_days.setToolTip("每天整理記憶後，刪掉比這個天數更舊的訊息（剛好這個天數的不刪）。\n"
                                    "下面的「每人一定保留」和還沒整理進記憶的訊息不會刪。設 0 = 永遠不刪。")
        f.addRow("舊訊息超過幾天就刪", self.m_keep_days)
        self.m_keep_msgs = spin(0, 10000, 10, " 則")
        self.m_keep_msgs.setToolTip("每位使用者（和每個 bot）最新的這幾則訊息不管多舊都留著。")
        f.addRow("每人一定保留最新幾則訊息", self.m_keep_msgs)
        self.m_prompt = QPlainTextEdit()
        f.addRow("整理記憶的提示詞", self.m_prompt)
        self.m_compress = QPlainTextEdit()
        self.m_compress.setMaximumHeight(120)
        f.addRow("記憶超過上限時\n精簡用的提示詞", self.m_compress)
        prompt_reset = QPushButton("恢復預設")
        prompt_reset.setToolTip("把上面兩個提示詞換回程式內建的預設（新版格式：類別一行、一件事一條、標日期和角色）。")
        prompt_reset.clicked.connect(self._reset_memory_prompts)
        f.addRow("", prompt_reset)
        f.addRow(hint("提示詞可用的變數：{characters}（所有角色名字） {user} {max_chars} {memory} "
                      "{messages}（即時筆記＋這段期間的訊息，只有整理用）{length}（目前字數，只有精簡用）\n"
                      "每條記憶開頭會標上最後一次提到的日期。整理好的記憶超過長度上限時，會請模型精簡，最多試兩次："
                      "先刪不重要的事，再從最舊的條目開始刪（沒有日期的當作最舊）；還是太長，程式就從最舊的條目開始整條刪掉。"
                      "已經超過上限的記憶（例如手動改過或調低了上限），下次整理時也會精簡。\n"
                      "整理時間到時如果程式沒開，下次啟動會補做。訊息很多時會分批整理，不會漏掉。\n"
                      "要查看或手動修改每位使用者的記憶，請到「使用者限制 / 記憶」分頁。"))
        lay.addWidget(g, 1)
        return w

    # ---- database settings (part of the memory tab)
    def _build_database_box(self) -> QWidget:
        g = QGroupBox("資料庫（訊息記錄、使用者記憶、即時筆記都存在這裡）")
        f = QFormLayout(g)
        self.db_form = f
        self.db_kind = QComboBox()
        for key, info in BACKENDS.items():
            self.db_kind.addItem(info["label"], key)
        self.db_kind.addItem("自訂 SQLAlchemy 網址", "custom")
        self.db_kind.currentIndexChanged.connect(self._on_db_kind_changed)
        f.addRow("資料庫類型", self.db_kind)

        path_row = QWidget()
        pl = QHBoxLayout(path_row)
        pl.setContentsMargins(0, 0, 0, 0)
        self.db_path = QLineEdit()
        self.db_path.setPlaceholderText("fishtank.db（相對路徑會放在程式旁邊）")
        browse = QPushButton("選擇…")
        browse.clicked.connect(self._browse_db_file)
        pl.addWidget(self.db_path, 1)
        pl.addWidget(browse)
        self.db_path_row = path_row
        f.addRow("SQLite 檔案", path_row)

        self.db_host = QLineEdit()
        self.db_host.setPlaceholderText("localhost")
        f.addRow("主機", self.db_host)
        self.db_port = spin(1, 65535)
        f.addRow("連接埠", self.db_port)
        self.db_name = QLineEdit()
        self.db_name.setPlaceholderText("fishtank（要先在伺服器上建立好）")
        f.addRow("資料庫名稱", self.db_name)
        self.db_user = QLineEdit()
        f.addRow("帳號", self.db_user)
        pw_box, self.db_pass = secret_field()
        self.db_pass_row = pw_box
        f.addRow("密碼", pw_box)
        self.db_custom = QLineEdit()
        self.db_custom.setPlaceholderText("例如 postgresql+psycopg://user:pass@host:5432/fishtank")
        f.addRow("網址", self.db_custom)

        self.db_preview = hint("")
        f.addRow("實際網址", self.db_preview)
        for wdg in (self.db_path, self.db_host, self.db_name, self.db_user, self.db_pass, self.db_custom):
            wdg.textChanged.connect(self._update_db_preview)
        self.db_port.valueChanged.connect(self._update_db_preview)

        btns = QWidget()
        bl = QHBoxLayout(btns)
        bl.setContentsMargins(0, 0, 0, 0)
        test = QPushButton("測試連線")
        test.clicked.connect(self._test_database)
        convert = QPushButton("把目前的資料轉換到這個資料庫…")
        convert.clicked.connect(self._convert_database)
        bl.addWidget(test)
        bl.addWidget(convert)
        bl.addStretch(1)
        f.addRow("", btns)
        f.addRow(hint("資料庫要先在伺服器上建立好（資料表會自動建立）。換資料庫時，按「轉換」把聊天記錄、記憶、"
                      "即時筆記複製過去，否則新資料庫從空的開始；存檔後要全部停止再啟動角色才會生效。"))
        self._db_prev_kind = "sqlite"
        return g

    def _db_url(self) -> str:
        kind = self.db_kind.currentData()
        if kind == "sqlite":
            return build_url("sqlite", path=self.db_path.text())
        if kind == "custom":
            return normalize_url(self.db_custom.text())
        return build_url(kind, host=self.db_host.text().strip(), port=self.db_port.value(),
                         database=self.db_name.text().strip(), user=self.db_user.text().strip(),
                         password=self.db_pass.text())

    def _set_db_url(self, url: str) -> None:
        info = parse_url(url)
        kind = info["kind"]
        for wdg in (self.db_kind, self.db_path, self.db_host, self.db_port, self.db_name, self.db_user, self.db_pass):
            wdg.blockSignals(True)
        self.db_kind.setCurrentIndex(max(0, self.db_kind.findData(kind)))
        self.db_path.setText(info.get("path", "fishtank.db"))
        self.db_host.setText(info.get("host", "localhost"))
        self.db_port.setValue(info.get("port") or (BACKENDS.get(kind) or {}).get("port") or 5432)
        self.db_name.setText(info.get("database", "fishtank"))
        self.db_user.setText(info.get("user", ""))
        self.db_pass.setText(info.get("password", ""))
        self.db_custom.setText(url if kind == "custom" else "")
        for wdg in (self.db_kind, self.db_path, self.db_host, self.db_port, self.db_name, self.db_user, self.db_pass):
            wdg.blockSignals(False)
        self._db_prev_kind = kind
        self._apply_db_kind_visibility()
        self._update_db_preview()

    def _on_db_kind_changed(self) -> None:
        kind = self.db_kind.currentData()
        if kind == "custom" and not self.db_custom.text().strip() and self._db_prev_kind != "custom":
            prev = self._db_prev_kind   # start the custom URL from what the form described a moment ago
            self.db_custom.setText(build_url("sqlite", path=self.db_path.text()) if prev == "sqlite" else
                                   build_url(prev, host=self.db_host.text().strip(), port=self.db_port.value(),
                                             database=self.db_name.text().strip(), user=self.db_user.text().strip(),
                                             password=self.db_pass.text()))
        prev_default = (BACKENDS.get(self._db_prev_kind) or {}).get("port")
        new_default = (BACKENDS.get(kind) or {}).get("port")
        if new_default and (self.db_port.value() in (prev_default, 1) or not prev_default):
            self.db_port.setValue(new_default)   # follow the default port unless the owner typed their own
        if kind not in ("sqlite", "custom") and not self.db_name.text().strip():
            self.db_name.setText("fishtank")
        self._db_prev_kind = kind
        self._apply_db_kind_visibility()
        self._update_db_preview()

    def _apply_db_kind_visibility(self) -> None:
        kind = self.db_kind.currentData()
        server = kind not in ("sqlite", "custom")
        self.db_form.setRowVisible(self.db_path_row, kind == "sqlite")
        for wdg in (self.db_host, self.db_port, self.db_name, self.db_user, self.db_pass_row):
            self.db_form.setRowVisible(wdg, server)
        self.db_form.setRowVisible(self.db_custom, kind == "custom")

    def _update_db_preview(self) -> None:
        try:
            self.db_preview.setText(safe_url(self._db_url()))
        except Exception as e:  # noqa: BLE001
            self.db_preview.setText(f"網址格式有誤：{e}")

    def _browse_db_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "SQLite 資料庫檔案", self.db_path.text() or "fishtank.db",
                                              "SQLite 資料庫 (*.db *.sqlite *.sqlite3);;所有檔案 (*)",
                                              options=QFileDialog.DontConfirmOverwrite)
        if path:
            self.db_path.setText(path)

    def _test_database(self) -> None:
        url = self._db_url()

        async def job():
            def work():
                st = Store(url)
                try:
                    return st.ping()
                finally:
                    st.close()
            return await asyncio.to_thread(work)

        def done(result, error):
            if error:
                QMessageBox.critical(self, "連線失敗", f"{safe_url(url)}\n\n{explain_db_error(error)}")
            else:
                QMessageBox.information(self, "連線成功", f"{safe_url(url)}\n\n{result}\n資料表已確認存在（沒有的話已自動建立）。")

        self.statusBar().showMessage("正在測試資料庫連線…", 5000)
        AsyncJob(job, done)

    def _convert_database(self) -> None:
        source, target = normalize_url(self.cfg.memory.db_url), self._db_url()
        if source == target:
            QMessageBox.information(self, "同一個資料庫",
                                    "上面填的就是目前使用中的資料庫。\n請先在上面選好要換過去的新資料庫，再按「轉換」。")
            return
        if self.runner.is_running:
            QMessageBox.information(self, "請先停止角色",
                                    "角色執行中會一直寫入新訊息，轉換途中的資料可能漏掉。\n"
                                    "請先到「執行」頁按「全部停止」，再回來轉換。")
            return
        if QMessageBox.question(
                self, "轉換資料庫",
                f"從目前使用中的資料庫：\n{safe_url(source)}\n\n把聊天記錄、使用者記憶、即時筆記、排程狀態複製到：\n"
                f"{safe_url(target)}\n\n新資料庫已經有的資料會跳過、不會覆蓋；原本的資料庫不會被修改或刪除。"
                "可以重複執行。要開始嗎？") != QMessageBox.Yes:
            return

        latest = [""]

        async def job():
            def work():
                src = Store(source)
                try:
                    dst = Store(target)
                    try:
                        copied = src.copy_to(dst, progress=lambda msg: latest.__setitem__(0, msg))
                        return copied, src.counts(), dst.counts()
                    finally:
                        dst.close()
                finally:
                    src.close()
            return await asyncio.to_thread(work)

        timer = QTimer(self)
        timer.timeout.connect(lambda: latest[0] and self.statusBar().showMessage(f"正在轉換資料庫… {latest[0]}"))
        timer.start(300)

        def done(result, error):
            timer.stop()
            timer.deleteLater()
            self.statusBar().clearMessage()
            if error:
                QMessageBox.critical(self, "轉換失敗", f"{explain_db_error(error)}\n\n已經複製過去的資料會保留，"
                                     "修正問題後再按一次「轉換」，會從沒複製到的地方接著做。")
                return
            copied, before, after = result
            names = {"messages": "訊息", "user_memory": "使用者記憶", "memory_notes": "即時筆記", "app_state": "排程狀態"}
            lines = "\n".join(f"{names[k]}：新增 {copied.get(k, 0)} 筆（舊資料庫 {before[k]} 筆，新資料庫現在 {after[k]} 筆）"
                              for k in names)
            if QMessageBox.question(self, "轉換完成",
                                    f"{lines}\n\n要改用新的資料庫並儲存設定嗎？\n（之後啟動角色就會用新的資料庫）"
                                    ) == QMessageBox.Yes:
                self.save()

        self.statusBar().showMessage("正在轉換資料庫…")
        AsyncJob(job, done)

    # ================================================ user memory tab ====
    def _build_user_memory_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        top = QHBoxLayout()
        self.um_search = QLineEdit()
        self.um_search.setPlaceholderText("搜尋名字或 ID…")
        self.um_search.textChanged.connect(self._fill_user_table)
        self.um_only_mem = QCheckBox("只顯示已有記憶的人")
        self.um_only_mem.toggled.connect(self._fill_user_table)
        top.addWidget(self.um_search, 1)
        top.addWidget(self.um_only_mem)
        for label, fn in (("重新整理", self.refresh_memories), ("手動新增…", self._add_user_memory),
                          ("立即整理所有人", lambda: self._run_memory_update(None)),
                          ("匯出…", self._export_memories), ("匯入…", self._import_memories)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            top.addWidget(b)
        lay.addLayout(top)

        new_row = QHBoxLayout()
        self.b_new_unit = QComboBox()
        for unit, name in LIMIT_UNIT_NAMES.items():
            self.b_new_unit.addItem(name, unit)
        self.b_new_count = spin(0, 100000, 1)
        self.b_new_count.setMinimumWidth(80)
        self.b_new_scope = QComboBox()
        self.b_new_scope.addItem("每個角色分開算", "character")
        self.b_new_scope.addItem("所有角色合起來算", "all")
        for x in (QLabel("新使用者的預設上限（0 = 不限）：每"), self.b_new_unit, QLabel("最多"), self.b_new_count,
                  QLabel("次"), self.b_new_scope):
            new_row.addWidget(x)
        new_row.addWidget(hint("只套用到之後第一次說話的人，現有使用者不受影響。按右下角「💾 儲存設定」生效。"), 1)
        lay.addLayout(new_row)

        split = QSplitter(Qt.Horizontal)
        self.um_table = QTableWidget(0, 6)
        self.um_table.setHorizontalHeaderLabels(["使用者", "ID", "記憶", "待整理訊息", "即時筆記", "最後出現"])
        hh = self.um_table.horizontalHeader()
        # every border can be dragged; the last column takes what's left. Sized from the text on the first fill
        for col in range(6):
            hh.setSectionResizeMode(col, QHeaderView.Interactive)
        hh.setStretchLastSection(True)
        hh.setMinimumSectionSize(40)
        self.um_table.setColumnWidth(0, 200)
        self._um_sized = False
        self.um_table.verticalHeader().setVisible(False)
        self.um_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.um_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.um_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.um_table.itemSelectionChanged.connect(self._on_user_selected)
        split.addWidget(self.um_table)

        right = QSplitter(Qt.Vertical)
        editor_box = QWidget()
        el = QVBoxLayout(editor_box)
        el.setContentsMargins(0, 0, 0, 0)
        self.um_header = QLabel("選擇左邊的使用者")
        self.um_header.setStyleSheet("font-size: 15px; font-weight: bold;")
        el.addWidget(self.um_header)
        lim_row = QHBoxLayout()
        self.um_lim_count = spin(0, 100000, 1)
        self.um_lim_count.setMinimumWidth(80)
        self.um_lim_unit = QComboBox()
        for unit, name in LIMIT_UNIT_NAMES.items():
            self.um_lim_unit.addItem(name, unit)
        self.um_lim_scope = QComboBox()
        self.um_lim_scope.addItem("每個角色分開算", "character")
        self.um_lim_scope.addItem("所有角色合起來算", "all")
        self.um_lim_save = QPushButton("儲存上限")
        self.um_lim_save.clicked.connect(self._save_user_limit)
        for x in (QLabel("呼叫次數上限（0 = 不限）：每"), self.um_lim_unit, QLabel("最多"), self.um_lim_count,
                  QLabel("次"), self.um_lim_scope, self.um_lim_save):
            lim_row.addWidget(x)
        lim_row.addStretch(1)
        el.addLayout(lim_row)
        self.um_editor = QPlainTextEdit()
        self.um_editor.setPlaceholderText("這裡是所有角色共用的、對這位使用者的記憶筆記。可以直接修改，按「儲存」生效。")
        self.um_editor.textChanged.connect(self._on_memory_edited)
        el.addWidget(self.um_editor, 1)
        row = QHBoxLayout()
        self.um_count = QLabel("")
        row.addWidget(self.um_count, 1)
        self.um_save = QPushButton("💾 儲存記憶")
        self.um_revert = QPushButton("還原")
        self.um_delete = QPushButton("刪除記憶")
        self.um_update = QPushButton("只整理這位")
        self.um_save.clicked.connect(self._save_memory)
        self.um_revert.clicked.connect(self._revert_memory)
        self.um_delete.clicked.connect(self._delete_memory)
        self.um_update.clicked.connect(lambda: self._run_memory_update(self._mem_uid))
        for b in (self.um_update, self.um_delete, self.um_revert, self.um_save):
            row.addWidget(b)
        el.addLayout(row)
        right.addWidget(editor_box)

        notes_box = QWidget()
        nl = QVBoxLayout(notes_box)
        nl.setContentsMargins(0, 0, 0, 0)
        nrow = QHBoxLayout()
        nrow.addWidget(QLabel("即時筆記（角色聊天時記下的，還沒整理進上面的記憶）"), 1)
        self.um_note_delete = QPushButton("刪除選取的筆記")
        self.um_note_delete.clicked.connect(self._delete_note)
        nrow.addWidget(self.um_note_delete)
        nl.addLayout(nrow)
        self.um_notes = QListWidget()
        self.um_notes.setWordWrap(True)
        nl.addWidget(self.um_notes, 1)
        right.addWidget(notes_box)

        msg_box = QWidget()
        ml = QVBoxLayout(msg_box)
        ml.setContentsMargins(0, 0, 0, 0)
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("這位使用者最近的訊息（角色拿來當對話上下文，也會整理進記憶）"), 1)
        self.um_msg_delete = QPushButton("刪除選取的訊息")
        self.um_msg_delete.setToolTip("可以按住 Ctrl 或 Shift 一次選好幾則")
        self.um_msg_delete.clicked.connect(self._delete_messages)
        self.um_msg_delete_all = QPushButton("刪除這位的所有訊息")
        self.um_msg_delete_all.clicked.connect(self._delete_all_messages)
        mrow.addWidget(self.um_msg_delete)
        mrow.addWidget(self.um_msg_delete_all)
        ml.addLayout(mrow)
        self.um_messages = QListWidget()
        self.um_messages.setWordWrap(True)
        self.um_messages.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.um_messages.itemSelectionChanged.connect(
            lambda: self.um_msg_delete.setEnabled(bool(self.um_messages.selectedItems())))
        ml.addWidget(self.um_messages, 1)
        right.addWidget(msg_box)

        names_box = QWidget()
        nml = QVBoxLayout(names_box)
        nml.setContentsMargins(0, 0, 0, 0)
        nml.addWidget(QLabel("用過的暱稱（由新到舊）"))
        self.um_names = QPlainTextEdit()
        self.um_names.setReadOnly(True)
        nml.addWidget(self.um_names, 1)
        right.addWidget(names_box)
        right.setSizes([380, 150, 200, 90])
        split.addWidget(right)
        split.setSizes([420, 680])
        lay.addWidget(split, 1)
        lay.addWidget(hint("記憶由所有角色共用。手動修改後，之後 AI 自動整理時會以你改過的內容為基礎繼續更新。"
                           "刪除記憶後，下次整理會從這位使用者的訊息重新整理。"))

        self._users: list[dict] = []
        self._view: list[dict] = []
        self._mem_uid: int | None = None
        self._mem_original = ""
        self._mem_expected: str | None = None
        self._mem_dirty = False
        self._mem_loading = False
        self._set_editor_enabled(False)
        return w

    # ---- helpers
    def _active_db_url(self) -> str:
        """The database the characters use: the running one, else the saved setting (not unsaved form edits)."""
        return self.runner.db_url or self.cfg.memory.db_url

    def _db(self, work, failed_title: str = "資料庫錯誤"):
        """Run `work(store)` on the GUI's own database thread and return its result.

        The window keeps repainting and stays movable while it waits (a slow or unreachable database server no
        longer freezes it); its controls are disabled meanwhile so nothing else starts halfway. The connection
        is opened in that thread and reused. On failure a plain-language message is shown and DB_FAILED is
        returned."""
        url = self._active_db_url()
        if not hasattr(self, "_db_pool"):
            self._db_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gui-db")
            self._db_store: Store | None = None
            self._db_store_url: str | None = None

        def run():
            if self._db_store_url != url:
                if self._db_store is not None:
                    self._db_store.close()
                self._db_store, self._db_store_url = None, None
                self._db_store, self._db_store_url = Store(url), url
            return work(self._db_store)

        fut = self._db_pool.submit(run)
        if not fut.done():
            loop, timer = QEventLoop(), QTimer()
            timer.timeout.connect(lambda: fut.done() and loop.quit())
            slow = QTimer(singleShot=True)
            central = self.centralWidget()

            def show_busy():   # only for waits long enough to notice
                central.setEnabled(False)
                QApplication.setOverrideCursor(QCursor(Qt.BusyCursor))
                self.statusBar().showMessage(f"正在等資料庫回應…（{safe_url(url)}）")
            slow.timeout.connect(show_busy)
            slow.start(250)
            timer.start(15)
            try:
                if not fut.done():
                    loop.exec()
            finally:
                timer.stop()
                slow.stop()
                if not central.isEnabled():
                    central.setEnabled(True)
                    QApplication.restoreOverrideCursor()
                    self.statusBar().clearMessage()
        try:
            return fut.result()
        except Exception as e:  # noqa: BLE001
            log.warning("資料庫操作失敗: %s", e)
            QMessageBox.warning(self, failed_title, f"{safe_url(url)}\n\n{explain_db_error(e)}")
            return DB_FAILED

    def _close_db(self) -> None:
        if hasattr(self, "_db_pool"):
            store = self._db_store
            self._db_pool.submit(lambda: store and store.close())
            self._db_pool.shutdown(wait=False)
            del self._db_pool

    def _export_memories(self) -> None:
        if self._mem_dirty and QMessageBox.question(
                self, "尚未儲存", "正在編輯的記憶還沒儲存，匯出的會是資料庫裡的版本。要繼續嗎？") != QMessageBox.Yes:
            return
        got = self._db(lambda st: (st.memories_for_export(), safe_url(st.url)), "匯出失敗")
        if got is DB_FAILED:
            return
        users, source = got
        if not users:
            QMessageBox.information(self, "沒有記憶", "資料庫裡還沒有任何使用者記憶或即時筆記。")
            return
        default = Path(self.config_path).resolve().parent / f"記憶匯出_{datetime.now():%Y%m%d_%H%M}.json"
        path, chosen = QFileDialog.getSaveFileName(
            self, "匯出使用者記憶", str(default),
            "JSON（完整資料，可備份或給其他程式用） (*.json);;Markdown（方便閱讀） (*.md)")
        if not path:
            return
        path = Path(path)
        if not path.suffix:
            path = path.with_suffix(".md" if "Markdown" in chosen else ".json")
        try:
            export_memories(users, path, source)
        except OSError as e:
            QMessageBox.warning(self, "匯出失敗", f"寫不進檔案：{e}")
            return
        notes = sum(len(u["notes"]) for u in users)
        QMessageBox.information(self, "匯出完成", f"已匯出 {len(users)} 位使用者的記憶、{notes} 則即時筆記到：\n{path}")

    def _import_memories(self) -> None:
        if not self._confirm_discard():
            return
        path, _ = QFileDialog.getOpenFileName(self, "匯入使用者記憶", str(Path(self.config_path).resolve().parent),
                                              "記憶匯出檔 JSON (*.json);;所有檔案 (*)")
        if not path:
            return
        try:
            users = load_json(Path(path))
        except ImportError_ as e:
            QMessageBox.warning(self, "無法匯入", str(e))
            return
        except OSError as e:
            QMessageBox.warning(self, "無法匯入", f"讀不到檔案：{e}")
            return
        if not users:
            QMessageBox.information(self, "沒有資料", "這個檔案裡沒有任何使用者記憶。")
            return
        got = self._db(lambda st: ({u["user_id"]: u["memory"] for u in st.memories_for_export()}, safe_url(st.url)),
                       "無法匯入")
        if got is DB_FAILED:
            return
        current, target = got
        clash = [u for u in users if u["memory"].strip() and current.get(u["user_id"], "").strip()
                 and current[u["user_id"]] != u["memory"]]
        n_mem = sum(1 for u in users if u["memory"].strip())
        n_notes = sum(len(u["notes"]) for u in users)
        msg = (f"檔案裡有 {len(users)} 位使用者：{n_mem} 份記憶、{n_notes} 則即時筆記。\n"
               f"匯入到：{target}\n\n即時筆記會加進去（已經有的同一則會跳過）。")
        overwrite = False
        if clash:
            names = "、".join(u["user_name"] for u in clash[:8]) + ("…" if len(clash) > 8 else "")
            box = QMessageBox(QMessageBox.Question, "匯入記憶",
                              f"{msg}\n\n其中 {len(clash)} 位在資料庫裡已經有不一樣的記憶：{names}\n"
                              "這些人要怎麼處理？", parent=self)
            keep_btn = box.addButton("保留資料庫裡的", QMessageBox.AcceptRole)
            over_btn = box.addButton("用檔案的覆蓋", QMessageBox.DestructiveRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(keep_btn)
            box.exec()
            if box.clickedButton() not in (keep_btn, over_btn):
                return
            overwrite = box.clickedButton() is over_btn
        elif QMessageBox.question(self, "匯入記憶", f"{msg}\n\n要開始嗎？") != QMessageBox.Yes:
            return
        result = self._db(lambda st: st.import_memories(users, overwrite=overwrite), "匯入失敗（沒有寫入任何資料）")
        if result is DB_FAILED:
            return
        self._mem_dirty = False
        self.refresh_memories()
        QMessageBox.information(self, "匯入完成",
                                f"新增記憶 {result['added']} 份、覆蓋 {result['replaced']} 份、"
                                f"保留原本的 {result['kept']} 份；新增即時筆記 {result['notes']} 則。")

    def _set_editor_enabled(self, on: bool) -> None:
        for wdg in (self.um_editor, self.um_save, self.um_revert, self.um_delete, self.um_update):
            wdg.setEnabled(on)

    def _confirm_discard(self) -> bool:
        """If the memory editor has unsaved changes, ask what to do. False = stay where we are."""
        if not self._mem_dirty:
            return True
        name = self._current_user()["name"] if self._current_user() else ""
        ans = QMessageBox.question(self, "尚未儲存", f"對「{name}」的記憶還沒儲存，要儲存嗎？",
                                   QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if ans == QMessageBox.Save:
            return self._save_memory()
        if ans == QMessageBox.Discard:
            self._mem_dirty = False
            return True
        return False

    def _current_user(self) -> dict | None:
        return next((u for u in self._users if u["user_id"] == self._mem_uid), None)

    # ---- list
    def refresh_memories(self) -> None:
        if not self._confirm_discard():
            return
        users = self._db(lambda st: st.all_users(), "無法讀取使用者記憶")
        if users is DB_FAILED:
            return
        # keep people added by hand that have no memory yet
        manual = [u for u in self._users if u.get("manual") and u["user_id"] not in {x["user_id"] for x in users}]
        self._users = manual + users
        self._fill_user_table()

    def _fill_user_table(self) -> None:
        q = self.um_search.text().strip().lower()
        only = self.um_only_mem.isChecked()
        self._view = [u for u in self._users
                      if (not q or q in u["name"].lower() or q in str(u["user_id"]))
                      and (not only or u["memory"] is not None)]
        self.um_table.blockSignals(True)
        self.um_table.setRowCount(len(self._view))
        select_row = -1
        for i, u in enumerate(self._view):
            mem = u["memory"]
            when = datetime.fromtimestamp(u["last_seen"]).strftime("%m-%d %H:%M") if u["last_seen"] else ""
            vals = (u["name"], str(u["user_id"]), f"{len(mem.memory)} 字" if mem and mem.memory.strip() else "—",
                    str(u["pending"]) if u["pending"] else "", str(u["notes"]) if u["notes"] else "", when)
            for j, val in enumerate(vals):
                self.um_table.setItem(i, j, QTableWidgetItem(val))
            if u["user_id"] == self._mem_uid:
                select_row = i
        if select_row >= 0:
            self.um_table.selectRow(select_row)
        else:
            self.um_table.clearSelection()
        self.um_table.blockSignals(False)
        # size the small columns from the actual text: the Windows 11 style adds cell padding that
        # Qt's automatic sizing leaves out, which made them collapse to "..."
        # (only once, so widths the user dragged stay put when the list is refreshed)
        if not self._um_sized and self.um_table.rowCount():
            self._um_sized = True
            fm = self.um_table.fontMetrics()
            for col in range(self.um_table.columnCount()):
                texts = [self.um_table.horizontalHeaderItem(col).text()]
                texts += [self.um_table.item(r, col).text() for r in range(self.um_table.rowCount())]
                width = max(fm.horizontalAdvance(t) for t in texts) + 36
                self.um_table.horizontalHeader().resizeSection(col, min(max(width, 140), 260) if col == 0 else width)
        if select_row < 0 and self._mem_uid is not None and not self._mem_dirty:
            self._show_user(None)
        elif select_row >= 0 and not self._mem_dirty:
            self._show_user(self._view[select_row])

    def _on_user_selected(self) -> None:
        rows = self.um_table.selectionModel().selectedRows()
        user = self._view[rows[0].row()] if rows else None
        if user and user["user_id"] == self._mem_uid:
            return
        if not self._confirm_discard():
            # go back to the user being edited
            self.um_table.blockSignals(True)
            for i, u in enumerate(self._view):
                if u["user_id"] == self._mem_uid:
                    self.um_table.selectRow(i)
            self.um_table.blockSignals(False)
            return
        self._show_user(user)

    def _show_user(self, user: dict | None) -> None:
        self._mem_loading = True
        self._mem_uid = user["user_id"] if user else None
        self._mem_original = user["memory"].memory if user and user["memory"] else ""
        # what the database held when editing started (None = no note yet); checked again when saving
        self._mem_expected = user["memory"].memory if user and user["memory"] else None
        self.um_editor.setPlainText(self._mem_original)
        self._mem_dirty = False
        self._mem_loading = False
        self._set_editor_enabled(user is not None)
        self._update_memory_labels()
        self.um_messages.clear()
        self.um_msg_delete.setEnabled(False)
        self.um_msg_delete_all.setEnabled(False)
        self.um_notes.clear()
        self.um_note_delete.setEnabled(False)
        self._show_user_limit(None)
        self.um_names.setPlainText("")
        if not user:
            return
        names = self._db(lambda st: st.name_history(user["user_id"]), "無法讀取這位使用者的暱稱記錄")
        if names is not DB_FAILED and self._mem_uid == user["user_id"]:
            def when(ts):
                return f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}" if ts else "時間不明"
            parts = []
            for i, n in enumerate(names):
                end = "現在使用中" if i == len(names) - 1 else when(names[i + 1].get("since"))
                parts.append(f"[{when(n.get('since'))} - {end}] {n['name']}")
            parts.reverse()
            self.um_names.setPlainText("\n".join(parts) if parts else "（還沒有記錄）")
        lim = self._db(lambda st: st.get_user_limit(user["user_id"]), "無法讀取這位使用者的呼叫次數上限")
        if lim is not DB_FAILED and self._mem_uid == user["user_id"]:
            self._show_user_limit(lim, enabled=True)
        got = self._db(lambda st: (st.messages_by_author(user["user_id"], 50), st.notes_for(user["user_id"])),
                       "無法讀取這位使用者的資料")
        if got is DB_FAILED or self._mem_uid != user["user_id"]:
            return
        msgs, notes = got
        for n in notes:
            item = QListWidgetItem(f"[{datetime.fromtimestamp(n.created_at):%m-%d %H:%M}]（{n.written_by}記下）{n.note}")
            item.setData(Qt.UserRole, n.id)
            self.um_notes.addItem(item)
        self.um_note_delete.setEnabled(bool(notes))
        self._fill_messages(msgs)

    def _show_user_limit(self, lim: dict | None, enabled: bool = False) -> None:
        self.um_lim_count.setValue(lim["count"] if lim else 0)
        self.um_lim_unit.setCurrentIndex(max(0, self.um_lim_unit.findData(lim["unit"] if lim else "minute")))
        self.um_lim_scope.setCurrentIndex(max(0, self.um_lim_scope.findData(lim["scope"] if lim else "character")))
        for x in (self.um_lim_count, self.um_lim_unit, self.um_lim_scope, self.um_lim_save):
            x.setEnabled(enabled)

    def _save_user_limit(self) -> None:
        uid = self._mem_uid
        if uid is None:
            return
        count, unit, scope = self.um_lim_count.value(), self.um_lim_unit.currentData(), self.um_lim_scope.currentData()
        if self._db(lambda st: st.set_user_limit(uid, count, unit, scope), "無法儲存呼叫次數上限") is DB_FAILED:
            return
        if count:
            how = "每個角色分開算" if scope == "character" else "所有角色合起來算"
            msg = f"已設定上限：每{LIMIT_UNIT_NAMES[unit]}最多 {count} 次（{how}）。"
        else:
            msg = "已取消這位使用者的呼叫次數上限。"
        QMessageBox.information(self, "呼叫次數上限", msg + "執行中的角色馬上生效，不用重開。")

    def _fill_messages(self, msgs) -> None:
        self.um_messages.clear()
        for m in msgs:
            item = QListWidgetItem(f"[{datetime.fromtimestamp(m.created_at):%m-%d %H:%M}] {m.content}")
            item.setData(Qt.UserRole, m.message_id)
            self.um_messages.addItem(item)
        if not msgs:
            placeholder = QListWidgetItem("（資料庫裡沒有這位的訊息）")
            placeholder.setFlags(Qt.NoItemFlags)
            self.um_messages.addItem(placeholder)
        self.um_msg_delete.setEnabled(False)
        self.um_msg_delete_all.setEnabled(bool(msgs))
        self.um_messages.scrollToBottom()

    def _after_messages_deleted(self, uid: int) -> None:
        """Show the messages left and the new 待整理訊息 count, without touching an open memory edit."""
        got = self._db(lambda st: (st.messages_by_author(uid, 50), st.all_users()), "無法重新讀取")
        if got is DB_FAILED or self._mem_uid != uid:
            return
        msgs, users = got
        fresh = {u["user_id"]: u for u in users}
        for u in self._users:
            if u["user_id"] in fresh:
                u["pending"] = fresh[u["user_id"]]["pending"]
        self._fill_messages(msgs)
        self._fill_user_table()

    def _delete_messages(self) -> None:
        user = self._current_user()
        items = [i for i in self.um_messages.selectedItems() if i.data(Qt.UserRole)]
        if not user or not items:
            return
        preview = "\n".join(i.text()[:80] for i in items[:5]) + ("\n…" if len(items) > 5 else "")
        if QMessageBox.question(self, "刪除訊息", f"刪除選取的 {len(items)} 則訊息？\n\n{preview}\n\n"
                                "刪除後角色不會再拿它們當上下文，也不會整理進記憶；已經整理進記憶的內容"
                                "要在上面的記憶裡自己改。只刪這個程式資料庫裡的記錄，不會刪 Discord 上的訊息。"
                                ) != QMessageBox.Yes:
            return
        ids = [i.data(Qt.UserRole) for i in items]
        if self._db(lambda st: st.delete_messages(ids), "刪除失敗") is not DB_FAILED:
            self._after_messages_deleted(user["user_id"])

    def _delete_all_messages(self) -> None:
        user = self._current_user()
        if not user:
            return
        if QMessageBox.question(self, "刪除所有訊息", f"刪除資料庫裡「{user['name']}」的所有訊息？\n\n"
                                "包含上面列表沒顯示的舊訊息；角色回覆這位的訊息會保留。刪除後無法復原。"
                                "只刪這個程式資料庫裡的記錄，不會刪 Discord 上的訊息。") != QMessageBox.Yes:
            return
        n = self._db(lambda st: st.delete_messages_by_author(user["user_id"]), "刪除失敗")
        if n is not DB_FAILED:
            self._after_messages_deleted(user["user_id"])
            QMessageBox.information(self, "刪除完成", f"刪除了 {n} 則訊息。")

    def _on_memory_edited(self) -> None:
        if self._mem_loading:
            return
        self._mem_dirty = self.um_editor.toPlainText() != self._mem_original
        self._update_memory_labels()

    def _update_memory_labels(self) -> None:
        user = self._current_user()
        if not user:
            self.um_header.setText("選擇左邊的使用者")
            self.um_count.setText("")
            return
        mem = user["memory"]
        when = datetime.fromtimestamp(mem.updated_at).strftime("%Y-%m-%d %H:%M") if mem and mem.updated_at else "還沒有記憶"
        star = "　● 未儲存" if self._mem_dirty else ""
        self.um_header.setText(f"{user['name']}（ID {user['user_id']}）　最後更新：{when}{star}")
        n, limit = len(self.um_editor.toPlainText()), self.m_max_chars.value()
        self.um_count.setText(f"{n} / {limit} 字" + ("（超過上限，下次整理時會精簡到上限內）" if n > limit else ""))

    # ---- actions
    def _save_memory(self) -> bool:
        """Save the edited note, unless it changed in the database since editing started
        (e.g. the AI consolidated it meanwhile); then ask instead of silently overwriting."""
        user = self._current_user()
        if not user:
            return False
        text, expected = self.um_editor.toPlainText(), self._mem_expected

        def try_save(st):
            ok = st.save_memory_if_unchanged(user["user_id"], user["name"], text, expected)
            return ok, None if ok else st.get_memory(user["user_id"])
        got = self._db(try_save, "儲存失敗")
        if got is DB_FAILED:
            return False
        ok, latest = got
        if not ok:
            choice = self._ask_memory_conflict(user["name"], latest.memory if latest else None)
            if choice == "overwrite":
                if self._db(lambda st: st.save_memory(user["user_id"], user["name"], text), "儲存失敗") is DB_FAILED:
                    return False
                ok = True
        if not ok:
            if choice == "reload":
                self._mem_dirty = False
                user["memory"] = latest
                self._show_user(user)
                self.statusBar().showMessage(f"已載入「{user['name']}」最新的記憶，你的修改沒有儲存", 6000)
                return True    # the edit was deliberately dropped, so moving on is fine
            return False
        self._mem_dirty = False
        self.statusBar().showMessage(f"已儲存對「{user['name']}」的記憶", 4000)
        user.pop("manual", None)
        self.refresh_memories()
        return True

    def _ask_memory_conflict(self, name: str, latest: str | None) -> str:
        """The note changed while you were editing. Returns "reload", "overwrite" or "cancel"."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("記憶已經被更新")
        if latest is None:
            box.setText(f"你編輯的這段期間，對「{name}」的記憶已經被刪除了。")
        else:
            box.setText(f"你編輯的這段期間，對「{name}」的記憶已經被更新了（可能是 AI 剛整理過）。\n"
                        "要怎麼處理你的修改？")
            box.setDetailedText(f"資料庫裡最新的內容：\n\n{latest}")
        reload_btn = box.addButton("載入最新內容（放棄我的修改）", QMessageBox.AcceptRole)
        overwrite_btn = box.addButton("用我的修改覆蓋", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        return "reload" if clicked is reload_btn else "overwrite" if clicked is overwrite_btn else "cancel"

    def _delete_note(self) -> None:
        item = self.um_notes.currentItem()
        if item is None:
            return
        if QMessageBox.question(self, "刪除筆記", f"刪除這筆即時筆記？\n\n{item.text()}") != QMessageBox.Yes:
            return
        note_id = item.data(Qt.UserRole)
        if self._db(lambda st: st.delete_note(note_id), "刪除失敗") is not DB_FAILED:
            self.um_notes.takeItem(self.um_notes.row(item))
            self.um_note_delete.setEnabled(self.um_notes.count() > 0)
            user = self._current_user()
            if user:
                user["notes"] = self.um_notes.count()
            self._fill_user_table()

    def _revert_memory(self) -> None:
        self._mem_loading = True
        self.um_editor.setPlainText(self._mem_original)
        self._mem_loading = False
        self._mem_dirty = False
        self._update_memory_labels()

    def _delete_memory(self) -> None:
        user = self._current_user()
        if not user or not user["memory"]:
            if user and user.get("manual"):
                self._users.remove(user)
                self._mem_dirty = False
                self._fill_user_table()
            return
        if QMessageBox.question(self, "刪除記憶", f"刪除對「{user['name']}」的記憶？\n"
                                "刪除後無法復原；下次整理時會從這位使用者的訊息重新整理。") != QMessageBox.Yes:
            return
        if self._db(lambda st: st.delete_memory(user["user_id"]), "刪除失敗") is not DB_FAILED:
            self._mem_dirty = False
            self.refresh_memories()

    def _add_user_memory(self) -> None:
        if not self._confirm_discard():
            return
        uid_text, ok = QInputDialog.getText(self, "手動新增", "Discord 使用者 ID（在 Discord 對使用者按右鍵 →「複製使用者 ID」）：")
        if not ok:
            return
        uid_text = uid_text.strip()
        if not uid_text.isdigit():
            QMessageBox.warning(self, "ID 格式不對", "使用者 ID 應該是一串數字。")
            return
        uid = int(uid_text)
        existing = next((u for u in self._users if u["user_id"] == uid), None)
        if existing is None:
            name, ok = QInputDialog.getText(self, "手動新增", "這位使用者的名字（顯示用）：")
            if not ok:
                return
            existing = {"user_id": uid, "name": name.strip() or uid_text, "messages": 0, "last_seen": None,
                        "pending": 0, "memory": None, "manual": True}
            self._users.insert(0, existing)
        self.um_search.clear()
        self.um_only_mem.setChecked(False)
        self._mem_uid = uid
        self._fill_user_table()
        self._show_user(existing)
        self.um_editor.setFocus()

    def _run_memory_update(self, only_user: int | None) -> None:
        if not self._confirm_discard():
            return
        cfg = self.collect()
        if cfg is None:
            return
        who = self._current_user()["name"] if only_user is not None and self._current_user() else "所有人"

        def done(result, error):
            if error:
                QMessageBox.critical(self, "整理記憶失敗", brief(f"{type(error).__name__}: {error}"))
            elif result is None:
                QMessageBox.information(self, "正在整理中",
                                        "目前已經有記憶整理在進行（可能是每日排程整理），這次沒有執行。\n"
                                        "等它完成後再按一次就好。")
            elif not result:
                QMessageBox.information(self, "完成", f"{who}沒有需要整理的新訊息或筆記。")
            else:
                QMessageBox.information(self, "完成", f"已更新 {result} 位使用者的記憶。")
            self.refresh_memories()

        self.statusBar().showMessage(f"正在用 AI 整理{who}的記憶…", 10000)
        fut = self.runner.submit(lambda hub: hub.update_memories(only_user=only_user))
        if fut is not None:   # bots are running: use their loop and LLM clients
            FutureBridge(fut, done, self)
            return

        names = [p.name for p in cfg.personas if p.enabled] or [p.name for p in cfg.personas]

        async def job():
            store, pool = Store(self._active_db_url()), LLMPool()
            try:
                return await update_memories(store, cfg, pool, names, only_user=only_user)
            finally:
                await pool.close()
                store.close()

        AsyncJob(job, done)

    # ========================================== form <-> config mapping ====
    def load_into_form(self, cfg: AppConfig) -> None:
        self._loading = True
        d = cfg.discord
        self.d_allowed.setText(ids_to_text(d.allowed_channels))
        self.d_ignored.setText(ids_to_text(d.ignored_channels))
        self.d_ignored_users.setText(ids_to_text(d.ignored_users))
        self.d_dm.setChecked(d.respond_in_dm)
        self.d_ignore_bots.setChecked(d.ignore_bots)
        self.d_mention_reply.setChecked(d.mention_author_on_reply)
        self.d_char_chat.setChecked(d.allow_character_chat)
        self.d_chain.setValue(d.character_chain_limit)

        self._providers = [p.model_copy(deep=True) for p in cfg.providers]
        self.p_list.clear()
        self.p_list.addItems([p.name for p in self._providers])
        self._prov_idx = -1

        self.mc_port.setValue(cfg.mcp_callback_port)
        self._on_callback_port(cfg.mcp_callback_port)
        self._mcps = [m.model_copy(deep=True) for m in cfg.mcp_servers]
        self._mcp_presets = service_presets(self._mcps)
        self._mcps += [m.model_copy(deep=True) for m in self._mcp_presets.values()]
        self.m_list.clear()
        self.m_list.addItems([m.name for m in self._mcps])
        self._mcp_idx = -1
        self._refresh_persona_mcp()

        self._personas = [p.model_copy(deep=True) for p in cfg.personas]
        self.a_list.clear()
        self.a_list.addItems([p.name for p in self._personas])
        self._pers_idx = -1
        self._loading = False
        self._refresh_routing()

        self.p_list.setCurrentRow(0 if self._providers else -1)
        self._on_provider_row(self.p_list.currentRow())
        self.m_list.setCurrentRow(0 if self._mcps else -1)
        self._on_mcp_row(self.m_list.currentRow())
        self.a_list.setCurrentRow(0 if self._personas else -1)
        self._on_persona_row(self.a_list.currentRow())

        self._refresh_routing()
        self._set_service(self.r_chat, cfg.routing.chat)
        self._set_service(self.r_vision, cfg.routing.vision)
        self._set_service(self.r_memory, cfg.routing.memory)
        self._set_service(self.r_interject, cfg.routing.interject)

        t = cfg.transcription
        self._set_combo_data(self.t_mode, t.mode)
        self._set_combo_data(self.t_provider, t.provider)
        self._update_speech_rows()
        self.t_lang.setText(t.language)
        self.t_local_model.setText(t.local_model)
        self.t_local_device.setCurrentText(t.local_device)
        self.t_all.setChecked(t.transcribe_all)

        b = cfg.behavior
        self.b_parallel.setValue(b.parallel_replies)
        self.b_history.setValue(b.history_limit)
        self.b_max_chars.setValue(b.max_reply_chars)
        self.b_typing.setChecked(b.show_typing)
        self.b_think.setChecked(b.strip_think)
        self.b_max_images.setValue(b.max_images)
        self.b_img_side.setValue(b.image_max_side)
        self.b_video_frames.setValue(b.video_frames)
        self.b_video_mb.setValue(b.max_video_mb)
        self.b_emoji.setChecked(b.server_emojis)
        self.b_emoji_desc.setChecked(b.describe_emojis)
        self.b_emoji_limit.setValue(b.emoji_list_limit)
        self.b_react.setChecked(b.reactions)
        self.b_lang_rule.setPlainText(b.language_rule)
        self.b_lang_remind.setPlainText(b.language_reminder)
        self.b_lang_remind_others.setPlainText(b.language_reminder_others)
        self.b_error.setText(b.error_reply)
        self.b_limit_reply.setText(b.limit_reply)
        self.b_limit_reply.setCursorPosition(0)   # show its beginning, not its end
        self.b_new_count.setValue(b.new_user_limit_count)
        self.b_new_unit.setCurrentIndex(max(0, self.b_new_unit.findData(b.new_user_limit_unit)))
        self.b_new_scope.setCurrentIndex(max(0, self.b_new_scope.findData(b.new_user_limit_scope)))
        self.b_extra.setPlainText(b.extra_instructions)

        i = cfg.interject
        self.i_enabled.setChecked(i.enabled)
        self.i_prob.setValue(i.probability)
        self.i_idle.setValue(i.idle_seconds)
        self.i_cooldown.setValue(i.cooldown_seconds)
        self.i_min_msgs.setValue(i.min_new_messages)
        self.i_mention.setChecked(i.mention_user)
        self.i_skip.setChecked(i.let_model_skip)

        wc = cfg.web
        self.w_enabled.setChecked(wc.enabled)
        self.w_search.setChecked(wc.search_enabled)
        self.w_searx.setText(wc.searxng_url)
        self.w_brave.setText(wc.brave_api_key)
        self.w_max_results.setValue(wc.max_results)
        self.w_search_keep.setValue(wc.search_keep_minutes)
        self.w_rounds.setValue(wc.tool_rounds)
        self.w_interject.setChecked(wc.tools_when_interjecting)
        self.w_links.setChecked(wc.read_links_in_messages)
        self.w_max_links.setValue(wc.max_links)
        self.w_video.setChecked(wc.video_links)
        self.w_video_min.setValue(wc.video_max_minutes)
        self._set_combo_data(self.w_long_video, wc.long_video)
        self.w_video_keep.setValue(wc.video_keep_hours)
        self.w_page_chars.setValue(wc.max_page_chars)
        self.w_timeout.setValue(wc.timeout)
        self.w_private.setChecked(wc.allow_private_hosts)
        self._set_combo_data(self.w_browser_mode, wc.browser_mode)
        self._set_combo_data(self.w_browser_channel, wc.browser_channel)
        self.w_browser_wait.setValue(wc.browser_wait_ms)

        m = cfg.memory
        self.m_enabled.setChecked(m.enabled)
        self._set_db_url(m.db_url)
        hh_, mm_ = (m.consolidate_time.split(":") + ["0"])[:2]
        self.m_time.setTime(QTime(int(hh_) if hh_.isdigit() else 4, int(mm_) if mm_.isdigit() else 0))
        self.m_notes.setChecked(m.realtime_notes)
        self.m_traditional.setChecked(m.force_traditional)
        self.m_note_chars.setValue(m.max_note_chars)
        self.m_batch.setValue(m.batch_messages)
        self._update_next_merge_hint()
        self.m_max_chars.setValue(m.max_memory_chars)
        self.m_keep_days.setValue(m.delete_messages_after_days)
        self.m_keep_msgs.setValue(m.keep_messages_per_user)
        self.m_others.setValue(m.include_others)
        self.m_prompt.setPlainText(m.update_prompt)
        self.m_compress.setPlainText(m.compress_prompt)
        self._log_level = cfg.log_level

    def collect(self) -> AppConfig | None:
        """Build an AppConfig from the form; shows an error and returns None if invalid."""
        try:
            self._commit_provider()
            self._commit_persona()
            self._commit_mcp()
            mnames = [m.name for m in self._mcps]
            mdup = {n for n in mnames if mnames.count(n) > 1}
            if mdup:
                raise ValueError(f"MCP 伺服器名稱重複：{', '.join(mdup)}")
            names = [p.name for p in self._providers]
            dup = {n for n in names if names.count(n) > 1}
            if dup:
                raise ValueError(f"AI 服務名稱重複：{', '.join(dup)}")
            pnames = [p.name for p in self._personas]
            if len(set(pnames)) != len(pnames):
                raise ValueError("角色名稱不能重複")
            tokens = [p.discord_token for p in self._personas if p.discord_token]
            if len(set(tokens)) != len(tokens):
                raise ValueError("不同角色不能用同一個 Discord bot token")
            cfg = AppConfig.model_validate({
                "discord": {
                    "allowed_channels": text_to_ids(self.d_allowed.text()),
                    "ignored_channels": text_to_ids(self.d_ignored.text()),
                    "ignored_users": text_to_ids(self.d_ignored_users.text()),
                    "respond_in_dm": self.d_dm.isChecked(),
                    "ignore_bots": self.d_ignore_bots.isChecked(),
                    "mention_author_on_reply": self.d_mention_reply.isChecked(),
                    "allow_character_chat": self.d_char_chat.isChecked(),
                    "character_chain_limit": self.d_chain.value(),
                },
                "providers": [p.model_dump() for p in self._providers],
                "routing": {
                    "chat": self.r_chat.currentData() or "",
                    "vision": self.r_vision.currentData() or "",
                    "memory": self.r_memory.currentData() or "",
                    "interject": self.r_interject.currentData() or "",
                },
                "transcription": {
                    "mode": self.t_mode.currentData(),
                    "provider": self.t_provider.currentData() or "",
                    "language": self.t_lang.text().strip(),
                    "local_model": self.t_local_model.text().strip() or "small",
                    "local_device": self.t_local_device.currentText(),
                    "transcribe_all": self.t_all.isChecked(),
                },
                "personas": [p.model_dump() for p in self._personas],
                "mcp_callback_port": self.mc_port.value(),
                "mcp_servers": [m.model_dump() for m in self._mcps if not self._untouched(m)],
                "web": {
                    "enabled": self.w_enabled.isChecked(),
                    "search_enabled": self.w_search.isChecked(),
                    "searxng_url": self.w_searx.text().strip(),
                    "brave_api_key": self.w_brave.text().strip(),
                    "max_results": self.w_max_results.value(),
                    "search_keep_minutes": self.w_search_keep.value(),
                    "tool_rounds": self.w_rounds.value(),
                    "tools_when_interjecting": self.w_interject.isChecked(),
                    "read_links_in_messages": self.w_links.isChecked(),
                    "max_links": self.w_max_links.value(),
                    "video_links": self.w_video.isChecked(),
                    "video_max_minutes": self.w_video_min.value(),
                    "long_video": self.w_long_video.currentData(),
                    "video_keep_hours": self.w_video_keep.value(),
                    "max_page_chars": self.w_page_chars.value(),
                    "timeout": self.w_timeout.value(),
                    "allow_private_hosts": self.w_private.isChecked(),
                    "browser_mode": self.w_browser_mode.currentData(),
                    "browser_channel": self.w_browser_channel.currentData(),
                    "browser_wait_ms": self.w_browser_wait.value(),
                },
                "behavior": {
                    "parallel_replies": self.b_parallel.value(),
                    "history_limit": self.b_history.value(),
                    "max_reply_chars": self.b_max_chars.value(),
                    "show_typing": self.b_typing.isChecked(),
                    "strip_think": self.b_think.isChecked(),
                    "max_images": self.b_max_images.value(),
                    "image_max_side": self.b_img_side.value(),
                    "video_frames": self.b_video_frames.value(),
                    "max_video_mb": self.b_video_mb.value(),
                    "server_emojis": self.b_emoji.isChecked(),
                    "describe_emojis": self.b_emoji_desc.isChecked(),
                    "emoji_list_limit": self.b_emoji_limit.value(),
                    "reactions": self.b_react.isChecked(),
                    "language_rule": self.b_lang_rule.toPlainText().strip(),
                    "language_reminder": self.b_lang_remind.toPlainText().strip(),
                    "language_reminder_others": self.b_lang_remind_others.toPlainText().strip(),
                    "error_reply": self.b_error.text(),
                    "limit_reply": self.b_limit_reply.text(),
                    "new_user_limit_count": self.b_new_count.value(),
                    "new_user_limit_unit": self.b_new_unit.currentData(),
                    "new_user_limit_scope": self.b_new_scope.currentData(),
                    "extra_instructions": self.b_extra.toPlainText(),
                },
                "interject": {
                    "enabled": self.i_enabled.isChecked(),
                    "probability": self.i_prob.value(),
                    "idle_seconds": self.i_idle.value(),
                    "cooldown_seconds": self.i_cooldown.value(),
                    "min_new_messages": self.i_min_msgs.value(),
                    "mention_user": self.i_mention.isChecked(),
                    "let_model_skip": self.i_skip.isChecked(),
                },
                "memory": {
                    "enabled": self.m_enabled.isChecked(),
                    "db_url": self._db_url(),
                    "consolidate_time": self.m_time.time().toString("HH:mm"),
                    "realtime_notes": self.m_notes.isChecked(),
                    "force_traditional": self.m_traditional.isChecked(),
                    "max_note_chars": self.m_note_chars.value(),
                    "batch_messages": self.m_batch.value(),
                    "max_memory_chars": self.m_max_chars.value(),
                    "delete_messages_after_days": self.m_keep_days.value(),
                    "keep_messages_per_user": self.m_keep_msgs.value(),
                    "include_others": self.m_others.value(),
                    "update_prompt": self.m_prompt.toPlainText(),
                    "compress_prompt": self.m_compress.toPlainText(),
                },
                "log_level": self._log_level,
            })
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "設定有誤", str(e))
            return None
        return cfg

    def save(self, quiet: bool = False) -> bool:
        cfg = self.collect()
        if cfg is None:
            return False
        try:
            save_config(cfg, self.config_path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "儲存失敗", str(e))
            return False
        port_changed = cfg.mcp_callback_port != self.cfg.mcp_callback_port
        self.cfg = cfg
        self._show_port_warning()
        if port_changed and not quiet and any(m.oauth for m in cfg.mcp_servers):
            QMessageBox.warning(self, "改了回呼埠", self._port_warning())
        log.info("設定已儲存到 %s", self.config_path)
        self._refresh_run_table()
        if self.runner.is_running:
            self.runner.apply_config(cfg)
            changed = [p.name for p in cfg.personas
                       if p.id in self.runner.tokens and self.runner.tokens[p.id] != p.discord_token]
            notes = []
            if changed:
                notes.append(f"這些角色的 token 改了，要重新啟動該角色才生效：{'、'.join(changed)}")
            if self.runner.db_url and self.runner.db_url != cfg.memory.db_url:
                notes.append("資料庫 URL 改了，要全部停止再啟動才生效。")
            if notes and not quiet:
                QMessageBox.information(self, "需要重新啟動", "\n".join(notes))
        twice = [f"「{m.name}」：" + "、".join((self._user_names or {}).get(u, str(u)) for u in m.listed_twice())
                 for m in cfg.mcp_servers if m.user_mode != "all" and m.listed_twice()]
        if twice and not quiet:
            QMessageBox.warning(self, "同時在白名單和黑名單", "設定已儲存，但這些人同時在 MCP 伺服器的兩份名單上，"
                                "以黑名單為準，不能使用：\n\n" + "\n".join(twice))
        if not quiet:
            self.statusBar().showMessage("設定已儲存", 3000)
        return True

    def reload(self) -> None:
        try:
            self.cfg = load_config(self.config_path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "讀取失敗", str(e))
            return
        self.load_into_form(self.cfg)
        self.statusBar().showMessage("已重新載入設定檔", 3000)

    def _close_when_stopped(self) -> None:
        if self.runner.is_running and time.monotonic() < self._close_deadline:
            QTimer.singleShot(100, self._close_when_stopped)
        else:
            self.close()

    def _update_next_merge_hint(self) -> None:
        nxt = next_scheduled_time(self.m_time.time().toString("HH:mm"))
        self.m_next.setText(f"下次整理：{nxt:%Y-%m-%d %H:%M}（儲存設定後生效，執行中也會即時套用）")

    def _on_tab_changed(self, index: int) -> None:
        if self.tabs.tabText(index) == "使用者限制 / 記憶":
            self.refresh_memories()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._close_deadline is None:
            if not self._confirm_discard():
                event.ignore()
                return
            if self._login_cancel is not None:
                self._login_cancel.set()
            if self.runner.is_running:
                if QApplication.instance().isSavingSession():   # Windows is shutting down: it won't come back to us
                    self.runner.stop_all(wait=8)
                else:   # the window stays alive until the characters have stopped, then closes itself
                    self._close_deadline = time.monotonic() + 8
                    self.centralWidget().setEnabled(False)
                    self.statusBar().showMessage("正在停止角色，完成後會自動關閉…")
                    self.runner.stop_all()
                    QTimer.singleShot(100, self._close_when_stopped)
        if self._close_deadline is not None and self.runner.is_running and time.monotonic() < self._close_deadline:
            event.ignore()
            return
        self._close_db()
        super().closeEvent(event)


DB_FAILED = object()   # what MainWindow._db returns when the database call failed (the owner was told)

# ---------------------------------------------------------------- entry ----
def run_gui(config_path: Path) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Discord AI 魚缸")
    handler = QtLogHandler()
    first_run = not config_path.exists()
    level = load_config(config_path).log_level   # creates a blank default file on first run
    setup_logging(level, handler)
    win = MainWindow(config_path, first_run=first_run)
    handler.record.connect(win.append_log)
    win.show()
    if first_run:
        win.tabs.setCurrentIndex(4)
        QMessageBox.information(win, "第一次使用", f"已建立空白設定檔：\n{config_path}\n\n"
                                "請在「角色」頁為每個角色填入各自的 Discord bot token，"
                                "在「AI 服務」頁設定 AI 伺服器與 API key，按「儲存設定」，再到「執行」頁啟動。")
    return app.exec()
