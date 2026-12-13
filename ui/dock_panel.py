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
   - Multi-line input (`Enter` to send, `Shift+Enter` for newline, `@` layer picker, `Ctrl+V`/`Cmd+V` image paste,
     and safe `CopyAction` Drag-and-Drop directly from the QGIS `Layers` panel inserting `@LayerName` / `@[Layer Name]`
     at the drop/cursor position while adding the layer chip above)
   - Bottom toolbar: `[+]`, `[Permission: Ask / Careful / Autopilot]`, `[Effort: Low / Medium / High / Max]`, `[Send / Stop]`
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
from typing import Any

_LOG = logging.getLogger("geo_copilot")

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
from ..core.compat import exec_dialog, is_raster_layer, is_vector_layer, qt_enum
from ..core.connected_folders import ConnectedFolderStore
from ..core.connected_sources import ConnectedSourceStore
from ..core.output_guard import detect_prompt_language, humanize_tool_call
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

QGIS_LAYER_TREE_MIME = "application/qgis.layertreemodeldata"
QGIS_URI_LIST_MIME = "application/x-vnd.qgis.qgis.uri"
MAX_DROPPED_LAYERS = 6
_XML_LAYER_ID_RE = re.compile(r"<layer-tree-layer\b[^>]*\bid=[\"']([^\"']+)[\"']", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Pure Helpers for QGIS `Layers` Panel (`QgsLayerTreeView`) Drag-and-Drop
# ---------------------------------------------------------------------------

def format_layer_mention_token(layer_name: str, *, include_at: bool = True) -> str:
    """
    Formats a QGIS layer name as an unambiguous inline mention token:
    - Single-token names -> `@PL_AR_250K_2025`
    - Multi-word names (containing spaces or brackets) -> `@[pl klhk 2025 idn]`
    """
    clean = " ".join(str(layer_name or "").strip().split())
    if not clean:
        clean = "Layer"
    needs_brackets = any(ch.isspace() or ch in ("@", ",", "[", "]") for ch in clean)
    prefix = "@" if include_at else ""
    if needs_brackets:
        safe_inner = clean.replace("[", "(").replace("]", ")")
        return f"{prefix}[{safe_inner}]"
    return f"{prefix}{clean}"


def format_dropped_layer_mentions(layer_names: list[str]) -> str:
    """Formats 1..N dropped layer names into a ready-to-insert `@LayerA, @[Layer B] ` block."""
    tokens = [format_layer_mention_token(n, include_at=True) for n in layer_names if str(n or "").strip()]
    if not tokens:
        return ""
    return ", ".join(tokens) + " "


def insert_mention_at_cursor_text(existing_text: str, cursor_pos: int, mention_block: str) -> tuple[str, int]:
    """
    Inserts `mention_block` into `existing_text` at `cursor_pos` with smart spacing so
    adjacent words never collide (`'Clip'` + drop -> `'Clip @PL_AR_250K_2025 '`) and
    double spaces are avoided when dropping inside an existing sentence.
    Returns `(new_text, new_cursor_pos)`.
    """
    txt = str(existing_text or "")
    blk = str(mention_block or "")
    if not blk:
        return txt, max(0, min(len(txt), int(cursor_pos)))

    pos = max(0, min(len(txt), int(cursor_pos)))
    before = txt[:pos]
    after = txt[pos:]

    lead_space = ""
    if before and not before[-1].isspace() and before[-1] not in ("(", "[", "{", '"', "'"):
        lead_space = " "

    core = blk.rstrip(" ")
    if after and after[0].isspace():
        inserted = f"{lead_space}{core}"
        new_txt = f"{before}{inserted}{after}"
        return new_txt, len(before) + len(inserted) + 1

    inserted = f"{lead_space}{core} "
    new_txt = f"{before}{inserted}{after}"
    return new_txt, len(before) + len(inserted)


def _walk_qdom_layer_ids(node: Any, ordered_ids: list[str], seen: set[str]) -> None:
    cur = node.firstChild() if hasattr(node, "firstChild") else None
    while cur is not None and hasattr(cur, "isNull") and not cur.isNull():
        if hasattr(cur, "isElement") and cur.isElement():
            el = cur.toElement()
            tag = str(el.tagName() or "").split(":", 1)[-1].lower()
            if tag == "layer-tree-layer":
                lid = str(el.attribute("id", "") or "").strip()
                if lid and lid not in seen:
                    seen.add(lid)
                    ordered_ids.append(lid)
            _walk_qdom_layer_ids(el, ordered_ids, seen)
        cur = cur.nextSibling()


def extract_qgis_layer_tree_ids_from_xml(raw_xml: bytes | str) -> list[str]:
    """
    Extracts ordered QGIS layer IDs from `application/qgis.layertreemodeldata` XML using Qt's
    safe C++ `QDomDocument` parser (no external DTD/entity expansion) with deterministic regex fallback.
    Traverses both top-level `<layer-tree-layer id="..."/>` nodes and nested children inside
    dragged `<layer-tree-group>` elements in exact Layer Panel order, deduplicating IDs.
    """
    if isinstance(raw_xml, (bytes, bytearray)):
        xml_text = bytes(raw_xml).decode("utf-8", errors="replace").strip("\x00").strip()
    else:
        xml_text = str(raw_xml or "").strip("\x00").strip()
    if not xml_text:
        return []

    ordered_ids: list[str] = []
    seen: set[str] = set()
    parsed_via_qdom = False
    try:
        from qgis.PyQt.QtXml import QDomDocument

        doc = QDomDocument()
        if hasattr(doc, "setContent"):
            res = doc.setContent(xml_text)
            ok = res[0] if isinstance(res, tuple) else bool(res)
            if ok:
                parsed_via_qdom = True
                _walk_qdom_layer_ids(doc, ordered_ids, seen)
    except Exception as exc:
        _LOG.debug("QDomDocument layer-tree XML fallback: %s", exc)

    if not parsed_via_qdom:
        for m in _XML_LAYER_ID_RE.finditer(xml_text):
            lid = m.group(1).strip()
            if lid and lid not in seen:
                seen.add(lid)
                ordered_ids.append(lid)
    return ordered_ids


def _read_qbytearray_bytes(qba: Any) -> bytes:
    if qba is None:
        return b""
    if isinstance(qba, (bytes, bytearray)):
        return bytes(qba)
    data_fn = getattr(qba, "data", None)
    if callable(data_fn):
        raw = data_fn()
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)
    try:
        return bytes(qba)
    except Exception:
        return b""


def _layer_obj_to_record(lyr: Any) -> dict[str, Any]:
    lid = str(lyr.id()) if hasattr(lyr, "id") else ""
    lname = str(lyr.name()) if hasattr(lyr, "name") else "Layer"
    crs_str = ""
    try:
        c = lyr.crs()
        crs_str = c.authid() if (c is not None and c.isValid()) else ""
    except Exception:
        crs_str = ""

    geom_str = "Unknown"
    feat_cnt: int | None = None
    try:
        if is_vector_layer(lyr):
            from qgis.core import QgsWkbTypes

            geom_str = QgsWkbTypes.geometryDisplayString(lyr.geometryType()) or "Vector"
            if hasattr(lyr, "featureCount"):
                feat_cnt = int(lyr.featureCount())
        elif is_raster_layer(lyr):
            geom_str = "Raster"
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 240)

    rec: dict[str, Any] = {
        "id": lid,
        "name": lname,
        "crs": crs_str,
        "geometry": geom_str,
    }
    if feat_cnt is not None:
        rec["features"] = feat_cnt
    return rec


def has_qgis_layer_tree_mime(mime_data: Any, project: Any = None) -> bool:
    """
    Returns True ONLY when `mime_data` originates from the QGIS `Layers` panel (`QgsLayerTreeView`)
    and resolves to at least one active layer in `QgsProject.instance()`.
    Ignores unloaded external Finder/Explorer files and unloaded QGIS Browser items.
    """
    if mime_data is None or not hasattr(mime_data, "hasFormat"):
        return False
    if not mime_data.hasFormat(QGIS_LAYER_TREE_MIME):
        return False
    res = extract_dropped_project_layers(mime_data, project=project, max_layers=1)
    return bool(res["records"])


def extract_dropped_project_layers(
    mime_data: Any,
    project: Any = None,
    max_layers: int = MAX_DROPPED_LAYERS,
) -> dict[str, Any]:
    """
    Resolves active `QgsProject` layers from a `Layers` panel drag payload (`application/qgis.layertreemodeldata`).
    Enforces `max_layers` (default 6) and deduplicates layers while preserving Layer Panel top-to-bottom order.
    """
    empty_out = {"records": [], "total_found": 0, "truncated": False}
    if mime_data is None or not hasattr(mime_data, "hasFormat"):
        return empty_out
    if not mime_data.hasFormat(QGIS_LAYER_TREE_MIME):
        return empty_out

    proj = project
    if proj is None:
        try:
            from qgis.core import QgsProject

            proj = QgsProject.instance()
        except Exception:
            proj = None
    if proj is None or not hasattr(proj, "mapLayer"):
        return empty_out

    raw_bytes = _read_qbytearray_bytes(mime_data.data(QGIS_LAYER_TREE_MIME))
    layer_ids = extract_qgis_layer_tree_ids_from_xml(raw_bytes)

    # Secondary lookup via QgsMimeDataUtils ONLY when `application/qgis.layertreemodeldata` is present
    if not layer_ids and mime_data.hasFormat(QGIS_URI_LIST_MIME):
        try:
            from qgis.core import QgsMimeDataUtils

            for u in QgsMimeDataUtils.decodeUriList(mime_data):
                ulid = str(getattr(u, "layerId", "") or "").strip()
                if ulid and ulid not in layer_ids:
                    layer_ids.append(ulid)
        except Exception:
            logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 306)

    all_records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for lid in layer_ids:
        if lid in seen_ids:
            continue
        lyr = proj.mapLayer(lid)
        if lyr is None:
            continue
        seen_ids.add(lid)
        all_records.append(_layer_obj_to_record(lyr))

    cap = max(1, int(max_layers))
    return {
        "records": all_records[:cap],
        "total_found": len(all_records),
        "truncated": len(all_records) > cap,
    }


def _accept_copy_drop_only(event: Any) -> None:
    """
    CRITICAL SAFETY: Explicitly forces `Qt.DropAction.CopyAction` so `QgsLayerTreeView`
    NEVER treats a drop into Geo Copilot as an internal `MoveAction` that removes/reorders
    the layer inside QGIS's Layers panel!
    """
    copy_act = qt_enum(Qt, "DropAction.CopyAction", "CopyAction")
    if copy_act is not None and hasattr(event, "setDropAction"):
        event.setDropAction(copy_act)
    event.accept()


def _drop_event_pos(event: Any) -> Any:
    """Cross-compatible Qt5 (`event.pos()`) and Qt6 (`event.position().toPoint()`) drop coordinate helper."""
    pos_fn = getattr(event, "position", None)
    if callable(pos_fn):
        p = pos_fn()
        return p.toPoint() if hasattr(p, "toPoint") else p
    return event.pos()


class ComposerTextEdit(QPlainTextEdit):
    """Multi-line chat composer supporting `Enter` to send, `@` layer popup, image paste, and QGIS `Layers` drag-and-drop."""

    def __init__(
        self,
        on_send,
        on_at_trigger,
        on_paste_image,
        on_layer_drop=None,
        on_drag_hover=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ComposerInput")
        self.setAcceptDrops(True)
        self._on_send = on_send
        self._on_at_trigger = on_at_trigger
        self._on_paste_image = on_paste_image
        self._on_layer_drop = on_layer_drop
        self._on_drag_hover = on_drag_hover
        self.setPlaceholderText("")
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

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            if callable(self._on_drag_hover):
                self._on_drag_hover(True)
            return
        if md is not None and md.hasText() and not md.hasUrls():
            super().dragEnterEvent(event)
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # type: ignore[override]
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            try:
                cur = self.cursorForPosition(_drop_event_pos(event))
                self.setTextCursor(cur)
            except Exception:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 412)
            return
        if md is not None and md.hasText() and not md.hasUrls():
            super().dragMoveEvent(event)
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:  # type: ignore[override]
        if callable(self._on_drag_hover):
            self._on_drag_hover(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # type: ignore[override]
        if callable(self._on_drag_hover):
            self._on_drag_hover(False)
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            drop_offset: int | None = None
            try:
                cur = self.cursorForPosition(_drop_event_pos(event))
                drop_offset = int(cur.position())
            except Exception:
                drop_offset = None
            if callable(self._on_layer_drop):
                self._on_layer_drop(md, drop_offset)
            return
        if md is not None and md.hasText() and not md.hasUrls():
            super().dropEvent(event)
            return
        event.ignore()

    def insertFromMimeData(self, source) -> None:  # type: ignore[override]
        if has_qgis_layer_tree_mime(source):
            if callable(self._on_layer_drop):
                self._on_layer_drop(source, None)
            return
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
        self.setAcceptDrops(True)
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
        self._last_prompt_lang: str = "id"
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
            on_layer_drop=self._handle_dropped_qgis_layers,
            on_drag_hover=self._set_layer_drag_highlight,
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
        self._cb_effort.setToolTip(
            "Kedalaman & Kuota Step Sekali Jalan: Low (6 step / 2 task) · Medium (14 step / 5 task) · High (28 step / 8 task) · Max (45 step / 12 task)"
        )
        self._cb_effort.addItem("Low", "low")
        self._cb_effort.addItem("Medium", "medium")
        self._cb_effort.addItem("High", "high")
        self._cb_effort.addItem("Max", "max")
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

    def _set_layer_drag_highlight(self, active: bool) -> None:
        if active:
            self._composer_card.setStyleSheet(
                f"QFrame#ComposerCard {{ border: 2px solid {self._palette.accent}; border-radius: 10px; }}"
            )
            msg = (
                "Lepaskan untuk menyisipkan @layer ke kalimat & menambah chip"
                if self._last_prompt_lang == "id"
                else "Drop to insert @layer at cursor & attach chip"
            )
            self._lbl_status.setText(msg)
        else:
            self._composer_card.setStyleSheet("")
            if not self._session.is_running():
                self._lbl_status.setText("Ready")

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            self._set_layer_drag_highlight(True)
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # type: ignore[override]
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:  # type: ignore[override]
        self._set_layer_drag_highlight(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # type: ignore[override]
        self._set_layer_drag_highlight(False)
        md = event.mimeData() if event is not None else None
        if has_qgis_layer_tree_mime(md):
            _accept_copy_drop_only(event)
            self._handle_dropped_qgis_layers(md, None)
            return
        event.ignore()

    def _handle_dropped_qgis_layers(self, mime_data: Any, cursor_offset: int | None = None) -> None:
        extracted = extract_dropped_project_layers(mime_data, max_layers=MAX_DROPPED_LAYERS)
        records = extracted["records"]
        if not records:
            return

        names = [str(r.get("name") or "") for r in records if str(r.get("name") or "").strip()]
        mention_block = format_dropped_layer_mentions(names)
        if mention_block:
            cur_txt = self._input.toPlainText()
            pos = int(cursor_offset) if cursor_offset is not None else int(self._input.textCursor().position())
            new_txt, new_pos = insert_mention_at_cursor_text(cur_txt, pos, mention_block)
            self._input.setPlainText(new_txt)
            cur = self._input.textCursor()
            cur.setPosition(max(0, min(len(new_txt), new_pos)))
            self._input.setTextCursor(cur)

        for rec in records:
            self._attach_layer_record(rec)

        self._input.setFocus()
        if extracted["truncated"]:
            tot = extracted["total_found"]
            self._lbl_status.setText(
                f"{len(records)} dari {tot} layer disisipkan (maks {MAX_DROPPED_LAYERS} layer sekali drop)"
            )
        else:
            self._lbl_status.setText(
                f"{len(records)} layer disisipkan ke prompt"
                if self._last_prompt_lang == "id"
                else f"Inserted {len(records)} layer(s) into prompt"
            )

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
        proj = None
        orig_file = ""
        captured_orig_file = False
        try:
            from qgis.core import QgsProject

            proj = QgsProject.instance()
            if proj is not None and hasattr(proj, "fileName"):
                orig_file = str(proj.fileName() or "")
                captured_orig_file = True
        except Exception:
            proj = None
            orig_file = ""
            captured_orig_file = False

        try:
            self._checkpoints.capture(label)
        except Exception as exc:
            _LOG.debug("Auto-checkpoint skipped: %s", exc)
        finally:
            if proj is not None and captured_orig_file and hasattr(proj, "fileName"):
                try:
                    curr_file = str(proj.fileName() or "")
                    if curr_file != orig_file:
                        _LOG.warning(
                            "QgsProject.fileName() mutated during checkpoint capture (%r -> %r); restoring original path.",
                            orig_file,
                            curr_file,
                        )
                        if hasattr(proj, "setFileName"):
                            proj.setFileName(orig_file)
                except Exception as restore_exc:
                    _LOG.debug("Failed verifying/restoring project fileName: %s", restore_exc)

        QTimer.singleShot(0, self.refresh_counts)

    def _on_undo_clicked(self) -> None:
        if hasattr(self, "_session") and self._session is not None and self._session.is_running():
            lang = str(getattr(self, "_last_prompt_lang", "id") or "id").lower()
            busy_msg = (
                "Wait for the active run to finish or click Stop before undoing."
                if lang.startswith("en")
                else "Tunggu proses aktif selesai atau klik Stop sebelum melakukan Undo."
            )
            self._lbl_status.setText(busy_msg)
            return

        ok, msg = self._checkpoints.restore()
        if ok:
            try:
                if self._iface is not None and hasattr(self._iface, "mapCanvas"):
                    mc = self._iface.mapCanvas()
                    if mc is not None:
                        if hasattr(mc, "refreshAllLayers"):
                            mc.refreshAllLayers()
                        elif hasattr(mc, "refresh"):
                            mc.refresh()
                if self._iface is not None and hasattr(self._iface, "layerTreeView"):
                    ltv = self._iface.layerTreeView()
                    if ltv is not None:
                        if hasattr(ltv, "refreshLayerSymbology"):
                            from qgis.core import QgsProject

                            proj = QgsProject.instance()
                            if proj is not None and hasattr(proj, "mapLayers"):
                                for lid in list(proj.mapLayers().keys()):
                                    try:
                                        ltv.refreshLayerSymbology(lid)
                                    except Exception as sym_exc:
                                        _LOG.debug("Layer symbology refresh skipped for %s: %s", lid, sym_exc)
                        if hasattr(ltv, "viewport") and ltv.viewport() is not None:
                            ltv.viewport().update()
            except Exception as exc:
                _LOG.debug("Canvas/layer tree refresh after undo failed: %s", exc)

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
                act_l.triggered.connect(lambda _c=False, rec=lyr: self._attach_and_mention_from_menu(rec))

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

    def _attach_and_mention_from_menu(self, rec: dict[str, Any]) -> None:
        lname = str(rec.get("name") or "")
        if lname:
            mention_blk = format_dropped_layer_mentions([lname])
            cur_txt = self._input.toPlainText()
            pos = int(self._input.textCursor().position())
            new_txt, new_pos = insert_mention_at_cursor_text(cur_txt, pos, mention_blk)
            self._input.setPlainText(new_txt)
            cur = self._input.textCursor()
            cur.setPosition(max(0, min(len(new_txt), new_pos)))
            self._input.setTextCursor(cur)
        self._attach_layer_record(rec)
        self._input.setFocus()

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
            disp_tok = format_layer_mention_token(lname, include_at=True)
            act = menu.addAction(f"{disp_tok}  ({lyr.get('crs', '')})")
            act.triggered.connect(lambda _c=False, rec=lyr: self._insert_layer_mention(rec))
        pos = self._input.mapToGlobal(self._input.cursorRect().bottomLeft())
        fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
        if callable(fn):
            fn(pos)

    def _insert_layer_mention(self, rec: dict[str, Any]) -> None:
        lname = str(rec.get("name") or "")
        tok_no_at = format_layer_mention_token(lname, include_at=False)
        cur = self._input.textCursor()
        cur.insertText(f"{tok_no_at} ")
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
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 1009)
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
        self._last_prompt_lang = detect_prompt_language(prompt, default=self._last_prompt_lang)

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

    def shutdown_dock(self) -> None:
        """Disconnects all Qt slots before widget deletion so daemon worker threads never hit freed C++ QObjects."""
        self._session.shutdown()
        for sig, slot in (
            (self._session.status_changed, self._on_status_changed),
            (self._session.token_received, self._on_token_received),
            (self._session.streaming_reset_requested, self._on_streaming_reset),
            (self._session.tool_started, self._on_tool_started),
            (self._session.tool_finished, self._on_tool_finished),
            (self._session.approval_needed, self._on_approval_needed),
            (self._session.question_needed, self._on_question_needed),
            (self._session.run_completed, self._on_run_completed),
            (self._session.error_occurred, self._on_error_occurred),
        ):
            try:
                sig.disconnect(slot)
            except Exception:
                _LOG.debug("Signal disconnect skipped during unload")

        if hasattr(self, "_checkpoints") and self._checkpoints is not None and hasattr(self._checkpoints, "cleanup"):
            try:
                self._checkpoints.cleanup()
            except Exception as exc:
                _LOG.debug("Checkpoint temp cleanup failed on dock shutdown: %s", exc)

    def _wire_session_signals(self) -> None:
        self._session.status_changed.connect(self._on_status_changed)
        self._session.token_received.connect(self._on_token_received)
        self._session.streaming_reset_requested.connect(self._on_streaming_reset)
        self._session.tool_started.connect(self._on_tool_started)
        self._session.tool_finished.connect(self._on_tool_finished)
        self._session.approval_needed.connect(self._on_approval_needed)
        self._session.question_needed.connect(self._on_question_needed)
        self._session.run_completed.connect(self._on_run_completed)
        self._session.error_occurred.connect(self._on_error_occurred)

    def _on_streaming_reset(self, run_id: str) -> None:
        card = self._active_assistant_cards.pop(run_id, None)
        if card is not None:
            for cards_list in self._stream_cards.values():
                if card in cards_list:
                    cards_list.remove(card)
            card.setVisible(False)
            card.deleteLater()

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
        tcard = ToolExecutionCard(tool_name, parsed, self._palette, lang=self._last_prompt_lang)
        self._wire_card_quote_signals(tcard)
        self._active_tool_cards[tc_id] = tcard
        self._append_stream_widget(tcard)
        human_s = humanize_tool_call(tool_name, parsed, lang=self._last_prompt_lang)
        self._lbl_status.setText(f"{human_s}...")

    def _on_tool_finished(self, _run_id: str, tc_id: str, tool_name: str, result: object) -> None:
        tcard = self._active_tool_cards.get(tc_id)
        if tcard is not None:
            tcard.mark_finished(result)
        self.refresh_counts()

    def _on_approval_needed(self, _run_id: str, tc_id: str, tool_name: str, args: object, danger: str) -> None:
        parsed = args if isinstance(args, dict) else {}
        acard = ApprovalRequestCard(tc_id, tool_name, parsed, danger, lang=self._last_prompt_lang)
        acard.decision_submitted.connect(self._session.submit_approval)
        self._append_stream_widget(acard)
        human_s = humanize_tool_call(tool_name, parsed, lang=self._last_prompt_lang)
        prefix = "Menunggu izin" if self._last_prompt_lang == "id" else "Waiting for approval"
        self._lbl_status.setText(f"{prefix}: {human_s}")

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
        elif status == "incomplete":
            self._lbl_status.setText("Belum selesai — eksekusi tool belum terverifikasi")
        else:
            self._lbl_status.setText(f"Stopped ({status})")
        self.refresh_counts()

    def _on_error_occurred(self, _run_id: str, err_msg: str) -> None:
        ecard = AssistantMessageCard(self._palette)
        self._wire_card_quote_signals(ecard)
        ecard.set_markdown(f"**Connection / Execution Error**\n\n`{err_msg}`")
        self._append_stream_widget(ecard)
        self._lbl_status.setText("Error — check message above")
