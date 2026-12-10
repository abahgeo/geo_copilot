# SPDX-License-Identifier: GPL-2.0-or-later
"""
Main `GeoCopilotDock` (`QgsDockWidget`) Panel for Geo Copilot (`ui/dock_panel.py`).

Layout:
1. Top `ProviderBar`: `[● Profile Selector] [☑ Image Vision] [API Profiles]`
2. Header Bar: `[+ New Chat] [Thread Selector] [Undo Checkpoint]`
3. Main Area:
   - `EmptyState` Start Screen (when thread is empty): Geo Copilot Hero + `Folders (N)` & `Data (N)` pills (zero `Examples`!).
   - Scrollable Chat Stream (when conversation is active): User bubbles, streaming Assistant Markdown cards
     (with 1-click conditional Next-Action Chips), collapsible Tool cards, Permission Approval cards, and `ask_user` cards.
4. `ComposerCard`:
   - Attachment chips (files, pasted images, `@layer` mentions)
   - Multi-line input (`Enter` to send, `Shift+Enter` for newline, `@` layer picker, `Ctrl+V`/`Cmd+V` image paste)
   - Bottom toolbar: `[+]`, `[Permission: Ask / Careful / Autopilot]`, `[Effort: Low / Medium / High]`, `[Send / Stop]`
"""

from __future__ import annotations

import base64
import mimetypes
import os
from typing import Any

from qgis.PyQt.QtCore import QBuffer, QIODevice, QTimer, Qt
from qgis.PyQt.QtGui import QGuiApplication, QIcon, QKeyEvent, QKeySequence
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

try:
    from qgis.gui import QgsDockWidget as _BaseDockWidget
except Exception:
    from qgis.PyQt.QtWidgets import QDockWidget as _BaseDockWidget

from ..core.checkpoints import CheckpointManager
from ..core.compat import exec_dialog, qt_enum
from ..core.connected_folders import ConnectedFolderStore
from ..core.connected_sources import ConnectedSourceStore
from ..core.session import GeoCopilotSession
from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry
from ..tools.project_tools import collect_live_project_context
from .chat_widgets import (
    MAX_ACTIVE_QUOTES,
    ApprovalRequestCard,
    AskUserQuestionCard,
    AssistantMessageCard,
    ToolExecutionCard,
    UserMessageBubble,
    append_quote_bounded,
)
from .connections_dialog import BrowserConnectionsDialog
from .folders_dialog import ConnectedFoldersDialog
from .profiles_dialog import ProviderBar
from .theme import ThemePalette, build_dock_stylesheet, detect_qgis_theme, make_vector_icon


class ComposerTextEdit(QPlainTextEdit):
    """Multi-line chat composer supporting `Enter` to send, `@` layer popup, and clipboard image paste."""

    def __init__(
        self,
        on_send,
        on_at_trigger,
        on_paste_image,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ComposerInput")
        self._on_send = on_send
        self._on_at_trigger = on_at_trigger
        self._on_paste_image = on_paste_image
        self.setPlaceholderText(
            "Ask Geo Copilot to analyze layers, reproject, query PostGIS/OGC, style maps, or export GeoPackage... (@ to attach layer)"
        )
        self.setMinimumHeight(58)
        self.setMaximumHeight(130)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        key = event.key()
        k_ret = qt_enum(Qt, "Key.Key_Return", "Key_Return")
        k_ent = qt_enum(Qt, "Key.Key_Enter", "Key_Enter")
        shift_mod = qt_enum(Qt, "KeyboardModifier.ShiftModifier", "ShiftModifier")

        if key in (k_ret, k_ent):
            mods = event.modifiers()
            has_shift = bool(mods & shift_mod) if shift_mod is not None else False
            if not has_shift:
                event.accept()
                self._on_send()
                return

        super().keyPressEvent(event)
        if event.text() == "@":
            QTimer.singleShot(0, self._on_at_trigger)

    def insertFromMimeData(self, source) -> None:  # type: ignore[override]
        if source is not None and source.hasImage():
            cb = QGuiApplication.clipboard()
            img = cb.image() if cb is not None else None
            if img is not None and not img.isNull():
                buf = QBuffer()
                write_only = qt_enum(QIODevice, "OpenModeFlag.WriteOnly", "WriteOnly")
                if write_only is not None and buf.open(write_only):
                    img.save(buf, "PNG")
                    b64 = bytes(buf.data().toBase64()).decode("ascii")
                    buf.close()
                    if b64:
                        self._on_paste_image(b64)
                        return
        super().insertFromMimeData(source)


class GeoCopilotDock(_BaseDockWidget):
    """Primary Geo Copilot Dockable Panel inside QGIS."""

    def __init__(
        self,
        iface: Any,
        settings: SettingsStore,
        registry: ToolRegistry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("Geo Copilot", parent)
        self.setObjectName("GeoCopilotDock")
        self._iface = iface
        self._settings = settings
        self._registry = registry
        self._checkpoints = CheckpointManager()
        self._palette: ThemePalette = detect_qgis_theme()

        self._threads: list[tuple[str, str]] = [("thread-1", "Chat 1")]
        self._thread_counter = 1
        self._current_thread_id = "thread-1"
        self._thread_has_messages: dict[str, bool] = {"thread-1": False}
        self._attachments: list[dict[str, Any]] = []
        self._quotes: list[dict[str, str]] = []
        self._stream_cards: dict[str, list[QWidget]] = {"thread-1": []}
        self._active_assistant_cards: dict[str, AssistantMessageCard] = {}
        self._active_tool_cards: dict[str, ToolExecutionCard] = {}

        self._session = GeoCopilotSession(
            settings=self._settings,
            registry=self._registry,
            context_provider=collect_live_project_context,
            on_before_first_write=self._capture_auto_checkpoint,
            parent=self,
        )
        self._wire_session_signals()
        self._build_ui()
        self.apply_theme()
        self.refresh_counts()

    @property
    def session(self) -> GeoCopilotSession:
        return self._session

    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("GeoCopilotRoot")
        self.setWidget(root)

        main_lay = QVBoxLayout(root)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        self._provider_bar = ProviderBar(self._settings, root)
        main_lay.addWidget(self._provider_bar)

        hdr = QFrame(root)
        hdr.setObjectName("HeaderBar")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(10, 6, 10, 6)
        hdr_lay.setSpacing(6)

        self._btn_new = QPushButton("New Chat", hdr)
        self._btn_new.setToolTip("Start a fresh spatial conversation thread")
        self._btn_new.clicked.connect(self._start_new_thread)
        hdr_lay.addWidget(self._btn_new)

        self._cb_threads = QComboBox(hdr)
        self._cb_threads.addItem("Chat 1", "thread-1")
        self._cb_threads.currentIndexChanged.connect(self._on_thread_switched)
        hdr_lay.addWidget(self._cb_threads, 1)

        self._btn_undo = QPushButton("Undo", hdr)
        self._btn_undo.setToolTip("Restore the QGIS project snapshot captured before the last AI write operation")
        self._btn_undo.setEnabled(False)
        self._btn_undo.clicked.connect(self._on_undo_clicked)
        hdr_lay.addWidget(self._btn_undo)
        main_lay.addWidget(hdr)

        self._stack = QStackedWidget(root)
        self._empty_page = self._build_empty_state(root)
        self._stack.addWidget(self._empty_page)

        self._thread_views: dict[str, tuple[QScrollArea, QWidget, QVBoxLayout]] = {}
        self._chat_host = QStackedWidget(root)
        self._stack.addWidget(self._chat_host)
        self._ensure_thread_stream("thread-1")
        main_lay.addWidget(self._stack, 1)

        status_wrap = QHBoxLayout()
        status_wrap.setContentsMargins(12, 2, 12, 2)
        self._lbl_status = QLabel("Ready", root)
        self._lbl_status.setProperty("muted", True)
        status_wrap.addWidget(self._lbl_status, 1)
        main_lay.addLayout(status_wrap)

        composer_outer = QVBoxLayout()
        composer_outer.setContentsMargins(10, 4, 10, 10)
        self._composer_card = QFrame(root)
        self._composer_card.setObjectName("ComposerCard")
        c_lay = QVBoxLayout(self._composer_card)
        c_lay.setContentsMargins(8, 6, 8, 6)
        c_lay.setSpacing(4)

        self._quote_col = QVBoxLayout()
        self._quote_col.setContentsMargins(2, 0, 2, 2)
        self._quote_col.setSpacing(3)
        self._quote_wrap = QWidget(self._composer_card)
        self._quote_wrap.setLayout(self._quote_col)
        self._quote_wrap.setVisible(False)
        c_lay.addWidget(self._quote_wrap)

        self._att_row = QHBoxLayout()
        self._att_row.setContentsMargins(2, 0, 2, 0)
        self._att_row.setSpacing(4)
        self._att_wrap = QWidget(self._composer_card)
        self._att_wrap.setLayout(self._att_row)
        self._att_wrap.setVisible(False)
        c_lay.addWidget(self._att_wrap)

        if hasattr(self, "addAction"):
            self._act_quote_shortcut = QAction("Quote Selection", self)
            self._act_quote_shortcut.setShortcut(QKeySequence("Ctrl+Shift+Q"))
            self._act_quote_shortcut.triggered.connect(self._quote_active_selection_shortcut)
            self.addAction(self._act_quote_shortcut)

        self._input = ComposerTextEdit(
            on_send=self._on_send_or_stop,
            on_at_trigger=self._show_layer_mention_menu,
            on_paste_image=self._attach_pasted_png,
            parent=self._composer_card,
        )
        c_lay.addWidget(self._input)

        ctrl = QHBoxLayout()
        ctrl.setContentsMargins(0, 0, 0, 0)
        ctrl.setSpacing(6)

        self._btn_plus = QToolButton(self._composer_card)
        self._btn_plus.setText("+")
        self._btn_plus.setToolTip("Attach files, project layers, Connected Folders, or QGIS Browser Data Connections")
        self._btn_plus.clicked.connect(self._open_plus_menu)
        ctrl.addWidget(self._btn_plus)

        self._cb_perm = QComboBox(self._composer_card)
        self._cb_perm.setToolTip("AI Permission Mode: Ask (Read-Only) · Careful (Confirm Writes) · Autopilot")
        self._cb_perm.addItem("Ask (RO)", "ask")
        self._cb_perm.addItem("Careful", "careful")
        self._cb_perm.addItem("Autopilot", "autopilot")
        p_idx = max(0, self._cb_perm.findData(self._settings.permission_mode))
        self._cb_perm.setCurrentIndex(p_idx)
        self._cb_perm.currentIndexChanged.connect(self._on_perm_changed)
        ctrl.addWidget(self._cb_perm)

        self._cb_effort = QComboBox(self._composer_card)
        self._cb_effort.setToolTip("Kedalaman & Kuota Task Sekali Jalan: Low (maks 4 step / 2 task) · Medium (maks 10 step / 4 task) · High (maks 18 step / 6 task)")
        self._cb_effort.addItem("Low", "low")
        self._cb_effort.addItem("Medium", "medium")
        self._cb_effort.addItem("High", "high")
        e_idx = max(0, self._cb_effort.findData(self._settings.effort_level))
        self._cb_effort.setCurrentIndex(e_idx)
        self._cb_effort.currentIndexChanged.connect(self._on_effort_changed)
        ctrl.addWidget(self._cb_effort)

        ctrl.addStretch(1)

        self._btn_send = QPushButton("Send", self._composer_card)
        self._btn_send.setProperty("accent", True)
        self._btn_send.clicked.connect(self._on_send_or_stop)
        ctrl.addWidget(self._btn_send)

        c_lay.addLayout(ctrl)
        composer_outer.addWidget(self._composer_card)
        main_lay.addLayout(composer_outer)

    def _build_empty_state(self, parent: QWidget) -> QWidget:
        page = QWidget(parent)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(18, 24, 18, 18)
        outer.addStretch(1)

        hero = QFrame(page)
        hero.setObjectName("EmptyHeroCard")
        h_lay = QVBoxLayout(hero)
        h_lay.setContentsMargins(20, 22, 20, 22)
        h_lay.setSpacing(10)

        align_center = qt_enum(Qt, "AlignmentFlag.AlignCenter", "AlignCenter")

        logo_lbl = QLabel(hero)
        icon_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "icons", "icon_64.png")
        if os.path.isfile(icon_path):
            logo_lbl.setPixmap(QIcon(icon_path).pixmap(48, 48))
        else:
            logo_lbl.setPixmap(make_vector_icon("globe", self._palette.accent, 44).pixmap(44, 44))
        if align_center is not None:
            logo_lbl.setAlignment(align_center)
        h_lay.addWidget(logo_lbl)

        title = QLabel("<b style='font-size:16px;'>Geo Copilot</b>", hero)
        if align_center is not None:
            title.setAlignment(align_center)
        h_lay.addWidget(title)

        sub = QLabel(
            "Spatial Analysis, OGC Geoprocessing & Cartographic Assistant for QGIS.\n"
            "Connect your local GIS workspace folders or enable existing QGIS Browser connections below.",
            hero,
        )
        sub.setProperty("muted", True)
        sub.setWordWrap(True)
        if align_center is not None:
            sub.setAlignment(align_center)
        h_lay.addWidget(sub)

        pills = QHBoxLayout()
        pills.setSpacing(10)
        pills.addStretch(1)

        self._btn_hero_folders = QPushButton("Folders", hero)
        self._btn_hero_folders.setProperty("pill", True)
        self._btn_hero_folders.setToolTip("Mount and toggle Read-Only / Read & Write local GIS workspace folders")
        self._btn_hero_folders.clicked.connect(self.open_folders_dialog)
        pills.addWidget(self._btn_hero_folders)

        self._btn_hero_data = QPushButton("Data", hero)
        self._btn_hero_data.setProperty("pill", True)
        self._btn_hero_data.setToolTip(
            "Enable existing QGIS Browser connections (PostgreSQL/PostGIS, MS SQL, Oracle, STAC, WMS/WMTS, WFS/OGC API, Vector/XYZ Tiles, ArcGIS REST, Cloud, Scenes, SensorThings)"
        )
        self._btn_hero_data.clicked.connect(self.open_connections_dialog)
        pills.addWidget(self._btn_hero_data)

        pills.addStretch(1)
        h_lay.addLayout(pills)

        outer.addWidget(hero)
        outer.addStretch(1)
        return page

    def apply_theme(self) -> None:
        self._palette = detect_qgis_theme()
        root = self.widget()
        if root is not None:
            root.setStyleSheet(build_dock_stylesheet(self._palette))
        self._btn_new.setIcon(make_vector_icon("plus", self._palette.accent, 15))
        self._btn_undo.setIcon(make_vector_icon("undo", self._palette.text_muted, 15))
        self._btn_hero_folders.setIcon(make_vector_icon("folder", self._palette.accent, 16))
        self._btn_hero_data.setIcon(make_vector_icon("database", self._palette.accent, 16))
        self._update_send_button_visual(self._session.is_running())

    def refresh_counts(self) -> None:
        act_folders = len(ConnectedFolderStore(self._settings).active_folders())
        act_conns = len(ConnectedSourceStore(self._settings).active_connections())
        self._btn_hero_folders.setText(f"Folders ({act_folders})" if act_folders else "Folders")
        self._btn_hero_data.setText(f"Data ({act_conns})" if act_conns else "Data")
        ckpts = self._checkpoints.list_checkpoints()
        self._btn_undo.setEnabled(bool(ckpts))
        self._btn_undo.setText(f"Undo ({len(ckpts)})" if ckpts else "Undo")

    def open_folders_dialog(self) -> None:
        dlg = ConnectedFoldersDialog(self._settings, self)
        if exec_dialog(dlg):
            self.refresh_counts()

    def open_connections_dialog(self) -> None:
        dlg = BrowserConnectionsDialog(self._settings, self)
        if exec_dialog(dlg):
            self.refresh_counts()

    def _ensure_thread_stream(self, thread_id: str) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
        if thread_id in self._thread_views:
            return self._thread_views[thread_id]
        scroll = QScrollArea(self._chat_host)
        scroll.setWidgetResizable(True)
        container = QWidget(scroll)
        vlay = QVBoxLayout(container)
        vlay.setContentsMargins(10, 10, 10, 10)
        vlay.setSpacing(8)
        vlay.addStretch(1)
        scroll.setWidget(container)
        self._chat_host.addWidget(scroll)
        self._thread_views[thread_id] = (scroll, container, vlay)
        return (scroll, container, vlay)

    def _wire_card_quote_signals(self, widget: QWidget) -> None:
        if hasattr(widget, "quote_requested"):
            widget.quote_requested.connect(self.add_quote_to_composer)
        if hasattr(widget, "act_on_selection_requested"):
            widget.act_on_selection_requested.connect(self.act_on_quoted_selection)

    def _append_stream_widget(self, widget: QWidget, thread_id: str | None = None) -> None:
        tid = thread_id or self._current_thread_id
        scroll, _cont, vlay = self._ensure_thread_stream(tid)
        self._thread_has_messages[tid] = True
        self._stream_cards.setdefault(tid, []).append(widget)
        if tid == self._current_thread_id:
            self._stack.setCurrentIndex(1)
            self._chat_host.setCurrentWidget(scroll)
        idx = max(0, vlay.count() - 1)
        vlay.insertWidget(idx, widget)
        QTimer.singleShot(25, lambda s=scroll: s.verticalScrollBar().setValue(s.verticalScrollBar().maximum()))

    def _start_new_thread(self) -> None:
        if self._session.is_running():
            self._session.cancel_run()
        self._thread_counter += 1
        tid = f"thread-{self._thread_counter}"
        title = f"Chat {self._thread_counter}"
        self._threads.append((tid, title))
        self._thread_has_messages[tid] = False
        self._ensure_thread_stream(tid)
        self._cb_threads.addItem(title, tid)
        self._cb_threads.setCurrentIndex(self._cb_threads.count() - 1)

    def _on_thread_switched(self, idx: int) -> None:
        if idx < 0:
            return
        tid = str(self._cb_threads.itemData(idx) or "")
        if not tid:
            return
        self._current_thread_id = tid
        scroll, _, _ = self._ensure_thread_stream(tid)
        self._chat_host.setCurrentWidget(scroll)
        has_msg = self._thread_has_messages.get(tid, False)
        self._stack.setCurrentIndex(1 if has_msg else 0)

    def _capture_auto_checkpoint(self, label: str) -> None:
        self._checkpoints.capture(label)
        QTimer.singleShot(0, self.refresh_counts)

    def _on_undo_clicked(self) -> None:
        ok, msg = self._checkpoints.restore()
        self.refresh_counts()
        if ok:
            self._lbl_status.setText(msg)
        else:
            QMessageBox.information(self, "Geo Copilot — Undo", msg)

    def _open_plus_menu(self) -> None:
        menu = QMenu(self)
        act_file = menu.addAction("Add Files or Images...")
        act_file.triggered.connect(self._pick_local_files)

        layer_menu = menu.addMenu("Attach QGIS Project Layer")
        ctx = collect_live_project_context()
        layers = ctx.get("layers") or []
        if not layers:
            empty_act = layer_menu.addAction("(No layers loaded in project)")
            empty_act.setEnabled(False)
        else:
            for lyr in layers[:35]:
                lname = str(lyr.get("name") or "Layer")
                lcrs = str(lyr.get("crs") or "")
                act_l = layer_menu.addAction(f"{lname}  [{lcrs}]")
                act_l.triggered.connect(lambda _c=False, rec=lyr: self._attach_layer_record(rec))

        menu.addSeparator()
        act_folders = len(ConnectedFolderStore(self._settings).active_folders())
        a_f = menu.addAction(f"Folders ({act_folders} active)...")
        a_f.setIcon(make_vector_icon("folder", self._palette.accent, 15))
        a_f.triggered.connect(self.open_folders_dialog)

        act_conns = len(ConnectedSourceStore(self._settings).active_connections())
        a_d = menu.addAction(f"Data Connections ({act_conns} active)...")
        a_d.setIcon(make_vector_icon("database", self._palette.accent, 15))
        a_d.triggered.connect(self.open_connections_dialog)

        pos = self._btn_plus.mapToGlobal(self._btn_plus.rect().topLeft())
        fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
        if callable(fn):
            fn(pos)

    def _show_layer_mention_menu(self) -> None:
        ctx = collect_live_project_context()
        layers = ctx.get("layers") or []
        if not layers:
            return
        menu = QMenu(self)
        for lyr in layers[:30]:
            lname = str(lyr.get("name") or "")
            if not lname:
                continue
            act = menu.addAction(f"@{lname}  ({lyr.get('crs', '')})")
            act.triggered.connect(lambda _c=False, rec=lyr: self._insert_layer_mention(rec))
        pos = self._input.mapToGlobal(self._input.cursorRect().bottomLeft())
        fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
        if callable(fn):
            fn(pos)

    def _insert_layer_mention(self, rec: dict[str, Any]) -> None:
        lname = str(rec.get("name") or "")
        cur = self._input.textCursor()
        cur.insertText(f"{lname} ")
        self._input.setTextCursor(cur)
        self._attach_layer_record(rec)

    def _attach_layer_record(self, rec: dict[str, Any]) -> None:
        lname = str(rec.get("name") or "Layer")
        if any(a.get("kind") == "qgis_layer" and a.get("layer_id") == rec.get("id") for a in self._attachments):
            return
        self._attachments.append({
            "kind": "qgis_layer",
            "name": f"Layer: {lname}",
            "layer_id": rec.get("id"),
            "crs": rec.get("crs"),
            "geometry": rec.get("geometry"),
            "features": rec.get("features"),
        })
        self._render_attachment_chips()

    def _attach_pasted_png(self, b64_png: str) -> None:
        idx = sum(1 for a in self._attachments if str(a.get("mime", "")).startswith("image/")) + 1
        self._attachments.append({
            "kind": "image",
            "name": f"Clipboard_Image_{idx}.png",
            "mime": "image/png",
            "data_base64": b64_png,
        })
        self._render_attachment_chips()

    def _pick_local_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Attach Geospatial Metadata, Documents, or Reference Images",
            "",
            "All Supported (*.png *.jpg *.jpeg *.webp *.geojson *.json *.csv *.qml *.sld *.sql *.py *.txt *.md *.gpkg *.shp *.tif);;All Files (*)",
        )
        for p in paths[:6]:
            if not p or not os.path.isfile(p):
                continue
            mime, _ = mimetypes.guess_type(p)
            mime = mime or "application/octet-stream"
            bname = os.path.basename(p)
            size_b = os.path.getsize(p)
            item: dict[str, Any] = {"kind": "file", "name": bname, "path": p, "mime": mime, "size_bytes": size_b}
            if mime.startswith("image/") and size_b <= 6 * 1024 * 1024:
                with open(p, "rb") as fh:
                    item["data_base64"] = base64.b64encode(fh.read()).decode("ascii")
            elif size_b <= 48 * 1024 and os.path.splitext(p)[1].lower() in (".geojson", ".json", ".csv", ".qml", ".sld", ".sql", ".py", ".txt", ".md"):
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as fh:
                        item["preview_text"] = fh.read(12000)
                except Exception:
                    pass
            self._attachments.append(item)
        self._render_attachment_chips()

    def _render_attachment_chips(self) -> None:
        while self._att_row.count():
            it = self._att_row.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()

        if not self._attachments:
            self._att_wrap.setVisible(False)
            return

        for idx, att in enumerate(self._attachments):
            btn = QPushButton(f"{att.get('name', 'item')}  ✕", self._att_wrap)
            btn.setToolTip("Click to remove attachment")
            btn.clicked.connect(lambda _c=False, i=idx: self._remove_attachment(i))
            self._att_row.addWidget(btn)
        self._att_row.addStretch(1)
        self._att_wrap.setVisible(True)

    def _remove_attachment(self, idx: int) -> None:
        if 0 <= idx < len(self._attachments):
            self._attachments.pop(idx)
            self._render_attachment_chips()

    def _render_quote_chips(self) -> None:
        while self._quote_col.count():
            it = self._quote_col.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()

        if not self._quotes:
            self._quote_wrap.setVisible(False)
            return

        for idx, q in enumerate(self._quotes):
            one_line = " ".join(str(q.get("text") or "").split())
            src = str(q.get("source") or "Assistant")
            preview = (one_line[:44] + "…") if len(one_line) > 44 else one_line
            btn = QPushButton(f"❝ [{src}] {preview}   ✕", self._quote_wrap)
            btn.setToolTip(f"[{src}]\n{q.get('text', '')}\n\n(Klik untuk menghapus kutipan)")
            btn.clicked.connect(lambda _c=False, i=idx: self._remove_quote(i))
            self._quote_col.addWidget(btn)
        self._quote_wrap.setVisible(True)

    def _remove_quote(self, idx: int) -> None:
        if 0 <= idx < len(self._quotes):
            self._quotes.pop(idx)
            self._render_quote_chips()

    def add_quote_to_composer(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        added = append_quote_bounded(self._quotes, payload, max_quotes=MAX_ACTIVE_QUOTES)
        self._render_quote_chips()
        self._input.setFocus()
        if added:
            self._lbl_status.setText(f"Quote ditambahkan ({len(self._quotes)}/{MAX_ACTIVE_QUOTES}) — ketik instruksi atau tekan Enter")
        else:
            self._lbl_status.setText("Kutipan tersebut sudah ada di kotak input")

    def act_on_quoted_selection(self, payload: object) -> None:
        if not isinstance(payload, dict) or not str(payload.get("text") or "").strip():
            return
        if self._session.is_running():
            self._lbl_status.setText("Tunggu proses aktif selesai sebelum menjalankan kutipan.")
            return
        self._dispatch_prompt(
            "Tindak lanjuti dan kerjakan poin yang dikutip ini sesuai konteks project aktif.",
            explicit_quotes=[dict(payload)],
            consume_composer=False,
        )

    def _quote_active_selection_shortcut(self) -> None:
        cards = list(self._stream_cards.get(self._current_thread_id) or [])
        for card in reversed(cards):
            if hasattr(card, "current_quote_payload"):
                payload = card.current_quote_payload()
                if payload:
                    self.add_quote_to_composer(payload)
                    return
        self._lbl_status.setText("Blok potongan teks di kartu jawaban atau detail tool dulu untuk mengutip (Cmd/Ctrl+Shift+Q)")

    def _on_perm_changed(self, idx: int) -> None:
        if idx >= 0:
            self._settings.permission_mode = str(self._cb_perm.itemData(idx) or "careful")

    def _on_effort_changed(self, idx: int) -> None:
        if idx >= 0:
            self._settings.effort_level = str(self._cb_effort.itemData(idx) or "medium")

    def _update_send_button_visual(self, running: bool) -> None:
        if running:
            self._btn_send.setText("Stop")
            self._btn_send.setIcon(make_vector_icon("stop", "#FFFFFF", 14))
        else:
            self._btn_send.setText("Send")
            self._btn_send.setIcon(make_vector_icon("send", "#FFFFFF", 14))

    def _on_send_or_stop(self) -> None:
        if self._session.is_running():
            self._session.cancel_run()
            self._lbl_status.setText("Stopping current run...")
            return
        txt = self._input.toPlainText().strip()
        if not txt and not self._attachments and not self._quotes:
            return
        self._dispatch_prompt(txt, consume_composer=True)

    def submit_external_prompt(self, text: str) -> None:
        """Submits a prompt from the composer, a clickable Action Chip, or QGIS Locator (`geo <prompt>`)."""
        if self._session.is_running():
            return
        self._dispatch_prompt(str(text or "").strip(), consume_composer=True)

    def _dispatch_prompt(
        self,
        text: str,
        *,
        explicit_quotes: list[dict[str, str]] | None = None,
        consume_composer: bool = True,
    ) -> None:
        if self._session.is_running():
            return
        prompt = str(text or "").strip()
        atts = list(self._attachments) if consume_composer else []
        quotes = list(explicit_quotes) if explicit_quotes is not None else list(self._quotes)
        if not prompt and not atts and not quotes:
            return
        if not prompt and quotes:
            prompt = "Jelaskan atau tindak lanjuti bagian yang dikutip ini sesuai konteks project."

        if consume_composer:
            self._attachments.clear()
            self._render_attachment_chips()
            if explicit_quotes is None:
                self._quotes.clear()
                self._render_quote_chips()
            self._input.clear()

        tid = self._current_thread_id
        if not self._thread_has_messages.get(tid, False):
            short_t = (prompt[:28] + "…") if len(prompt) > 28 else (prompt or "Quote")
            cur_i = self._cb_threads.currentIndex()
            if cur_i >= 0:
                self._cb_threads.setItemText(cur_i, short_t)

        bubble = UserMessageBubble(prompt or "(Attachments)", atts, self._palette, quotes=quotes)
        self._append_stream_widget(bubble, tid)

        self._update_send_button_visual(True)
        perm = str(self._cb_perm.currentData() or self._settings.permission_mode)
        eff = str(self._cb_effort.currentData() or self._settings.effort_level)
        self._session.send_message(
            prompt,
            thread_id=tid,
            attachments=atts,
            quotes=quotes,
            permission_mode=perm,
            effort=eff,
        )

    def _wire_session_signals(self) -> None:
        self._session.status_changed.connect(self._on_status_changed)
        self._session.token_received.connect(self._on_token_received)
        self._session.tool_started.connect(self._on_tool_started)
        self._session.tool_finished.connect(self._on_tool_finished)
        self._session.approval_needed.connect(self._on_approval_needed)
        self._session.question_needed.connect(self._on_question_needed)
        self._session.run_completed.connect(self._on_run_completed)
        self._session.error_occurred.connect(self._on_error_occurred)

    def _on_status_changed(self, _run_id: str, status_line: str) -> None:
        self._lbl_status.setText(status_line)

    def _on_token_received(self, run_id: str, delta: str) -> None:
        card = self._active_assistant_cards.get(run_id)
        if card is None:
            card = AssistantMessageCard(self._palette)
            card.action_chip_clicked.connect(self.submit_external_prompt)
            self._wire_card_quote_signals(card)
            self._active_assistant_cards[run_id] = card
            self._append_stream_widget(card)
        card.append_delta(delta)

    def _on_tool_started(self, run_id: str, tc_id: str, tool_name: str, args: object) -> None:
        self._active_assistant_cards.pop(run_id, None)
        parsed = args if isinstance(args, dict) else {}
        tcard = ToolExecutionCard(tool_name, parsed, self._palette)
        self._wire_card_quote_signals(tcard)
        self._active_tool_cards[tc_id] = tcard
        self._append_stream_widget(tcard)
        self._lbl_status.setText(f"Running {tool_name}...")

    def _on_tool_finished(self, _run_id: str, tc_id: str, tool_name: str, result: object) -> None:
        tcard = self._active_tool_cards.get(tc_id)
        if tcard is not None:
            tcard.mark_finished(result)
        self._lbl_status.setText(f"Finished {tool_name}")
        self.refresh_counts()

    def _on_approval_needed(self, _run_id: str, tc_id: str, tool_name: str, args: object, danger: str) -> None:
        parsed = args if isinstance(args, dict) else {}
        acard = ApprovalRequestCard(tc_id, tool_name, parsed, danger)
        acard.decision_submitted.connect(self._session.submit_approval)
        self._append_stream_widget(acard)
        self._lbl_status.setText(f"Waiting for approval: {tool_name}")

    def _on_question_needed(self, _run_id: str, tc_id: str, args: object) -> None:
        parsed = args if isinstance(args, dict) else {}
        qcard = AskUserQuestionCard(tc_id, parsed)
        qcard.answer_submitted.connect(self._session.submit_question_answer)
        self._append_stream_widget(qcard)
        self._lbl_status.setText("Waiting for your answer...")

    def _on_run_completed(self, run_id: str, status: str, final_text: str, stats: object) -> None:
        st_dict = stats if isinstance(stats, dict) else {}
        chips = st_dict.get("next_actions") if isinstance(st_dict.get("next_actions"), list) else []
        card = self._active_assistant_cards.pop(run_id, None)
        if card is None and (final_text.strip() or chips):
            card = AssistantMessageCard(self._palette)
            card.action_chip_clicked.connect(self.submit_external_prompt)
            self._wire_card_quote_signals(card)
            self._append_stream_widget(card)
        if card is not None:
            card.finalize_response(final_text, chips, status, st_dict)
        self._update_send_button_visual(False)
        if status == "done":
            s_used = int(st_dict.get("steps_used") or 0)
            s_max = int(st_dict.get("max_steps") or 0)
            self._lbl_status.setText(f"Ready ({s_used}/{s_max} step)" if (s_used and s_max) else "Ready")
        elif status == "step_limit_reached":
            s_used = int(st_dict.get("steps_used") or 0)
            s_max = int(st_dict.get("max_steps") or 0)
            self._lbl_status.setText(f"Batas {s_used}/{s_max} step tercapai — klik chip untuk lanjut")
        else:
            self._lbl_status.setText(f"Stopped ({status})")
        self.refresh_counts()

    def _on_error_occurred(self, _run_id: str, err_msg: str) -> None:
        ecard = AssistantMessageCard(self._palette)
        self._wire_card_quote_signals(ecard)
        ecard.set_markdown(f"**Connection / Execution Error**\n\n`{err_msg}`")
        self._append_stream_widget(ecard)
        self._lbl_status.setText("Error — check message above")
