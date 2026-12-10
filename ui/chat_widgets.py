# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Chat Stream Widgets, Markdown Renderer, Contextual Multi-Quote &
1-Click Action Menus, Humanized Process Cards, Clickable Next-Action Chips,
Permission Approval Cards, and `ask_user` Cards (`ui/chat_widgets.py`).

100% compatible with PyQt5 (QGIS 3.28-3.44) and PyQt6 (QGIS 4.0+) across Windows 10/11, macOS, and Linux.
"""

from __future__ import annotations

import base64
import html
import json
import re
from typing import Any

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QGuiApplication, QPixmap
from qgis.PyQt.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import qt_enum
from ..core.output_guard import humanize_tool_call, scrub_ai_slop, summarize_tool_outcome
from ..core.profiles import scrub_payload, scrub_secrets
from .theme import ThemePalette

MAX_ACTIVE_QUOTES = 3
MAX_QUOTE_CHARS = 600

_FENCE_RE = re.compile(r"```([A-Za-z0-9_+-]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^\*\n]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^\*\n]+)\*(?!\*)")
_PROTO_RE = "(?:" + "https?" + "://|file:///)"
_LINK_RE = re.compile(rf"\[([^\]]+)\]\(({_PROTO_RE}[^\s\)]+)\)")


def clean_qt_selection(raw: str) -> str:
    """Normalizes Qt rich-text/cursor selection characters (`\\u2029`, `\\u2028`, `\\xa0`)."""
    txt = str(raw or "")
    if not txt:
        return ""
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    txt = txt.replace("\u2029", "\n").replace("\u2028", "\n").replace("\xa0", " ")
    lines = [ln.rstrip() for ln in txt.split("\n")]
    return "\n".join(lines).strip()


def build_quote_payload(selected_text: str, full_text: str, source: str = "Assistant") -> dict[str, str]:
    """
    Builds a bounded quote payload (`<= 600` chars). For short selections (`< 40` chars,
    such as a field list `BLOK, DIVISI, Luas`), attaches a ~240-char surrounding excerpt
    from the originating card so the LLM knows which layer/tool the snippet came from.
    """
    sel = clean_qt_selection(selected_text)
    if not sel:
        return {}
    full = clean_qt_selection(full_text)
    src = str(source or "Assistant").strip() or "Assistant"
    capped = (sel[:MAX_QUOTE_CHARS].rstrip() + "…") if len(sel) > MAX_QUOTE_CHARS else sel

    excerpt = ""
    if len(sel) < 40 and full:
        pos = full.find(sel)
        if pos < 0:
            pos = full.lower().find(sel.lower())
        if pos >= 0:
            start = max(0, pos - 90)
            end = min(len(full), pos + len(sel) + 130)
            window = " ".join(full[start:end].split())
            if window and window.lower() != sel.lower():
                prefix = "…" if start > 0 else ""
                suffix = "…" if end < len(full) else ""
                excerpt = f"{prefix}{window}{suffix}"[:260]
        else:
            compact_full = " ".join(full.split())
            if compact_full and compact_full.lower() != sel.lower():
                excerpt = (compact_full[:235] + "…") if len(compact_full) > 235 else compact_full

    return {
        "text": capped,
        "source": src,
        "context_excerpt": excerpt,
    }


def append_quote_bounded(
    bucket: list[dict[str, str]],
    payload: dict[str, Any],
    max_quotes: int = MAX_ACTIVE_QUOTES,
) -> bool:
    """
    Appends a quote payload to `bucket` with case-insensitive deduplication and FIFO eviction
    when `len(bucket)` reaches `max_quotes` (default 3). Returns True if added, False if skipped.
    """
    if not isinstance(payload, dict):
        return False
    txt = clean_qt_selection(str(payload.get("text") or ""))
    if not txt:
        return False
    capped = (txt[:MAX_QUOTE_CHARS].rstrip() + "…") if len(txt) > MAX_QUOTE_CHARS else txt
    norm_new = " ".join(capped.split()).lower()
    for existing in bucket:
        norm_old = " ".join(str(existing.get("text") or "").split()).lower()
        if norm_old == norm_new:
            return False

    cap = max(1, int(max_quotes or MAX_ACTIVE_QUOTES))
    while len(bucket) >= cap:
        bucket.pop(0)

    bucket.append({
        "text": capped,
        "source": str(payload.get("source") or "Assistant").strip() or "Assistant",
        "context_excerpt": " ".join(str(payload.get("context_excerpt") or "").split())[:260],
    })
    return True


def _copy_to_clipboard(text: str) -> None:
    cb = QGuiApplication.clipboard() if hasattr(QGuiApplication, "clipboard") else None
    if cb is not None and hasattr(cb, "setText"):
        cb.setText(str(text or ""))


def _exec_context_menu(menu: QMenu, global_pos: Any) -> None:
    fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
    if callable(fn):
        fn(global_pos)


def _format_inline_md(escaped_line: str, palette: ThemePalette) -> str:
    out = _INLINE_CODE_RE.sub(
        lambda m: (
            f"<code style='background-color:{palette.code_bg};padding:1px 5px;"
            f"border-radius:4px;font-family:\"Cascadia Mono\",\"Consolas\",\"SF Mono\",monospace;'>"
            f"{m.group(1)}</code>"
        ),
        escaped_line,
    )
    out = _BOLD_RE.sub(r"<b>\1</b>", out)
    out = _ITALIC_RE.sub(r"<i>\1</i>", out)
    out = _LINK_RE.sub(
        lambda m: f"<a href='{m.group(2)}' style='color:{palette.accent};text-decoration:underline;'>{m.group(1)}</a>",
        out,
    )
    return out


def markdown_to_html(text: str, palette: ThemePalette) -> str:
    """Converts common Markdown (fences, tables, headings, lists, links) to Qt RichText HTML."""
    raw = str(text or "")
    if not raw.strip():
        return ""

    blocks: list[str] = []
    pos = 0
    for m in _FENCE_RE.finditer(raw):
        before = raw[pos : m.start()]
        if before:
            blocks.append(_prose_to_html(before, palette))
        lang = html.escape(m.group(1).strip())
        code = html.escape(m.group(2).rstrip("\n"))
        hdr = f"<div style='color:{palette.text_muted};font-size:11px;margin-bottom:2px;'>{lang}</div>" if lang else ""
        blocks.append(
            f"<div style='background-color:{palette.code_bg};border:1px solid {palette.border};"
            f"border-radius:6px;padding:8px;margin:6px 0;'>{hdr}"
            f"<pre style='margin:0;white-space:pre-wrap;font-family:\"Cascadia Mono\",\"Consolas\",\"SF Mono\",monospace;"
            f"font-size:12px;color:{palette.text};'>{code}</pre></div>"
        )
        pos = m.end()

    tail = raw[pos:]
    if tail:
        blocks.append(_prose_to_html(tail, palette))

    return f"<div style='color:{palette.text};line-height:1.45;'>{''.join(blocks)}</div>"


def _prose_to_html(chunk: str, palette: ThemePalette) -> str:
    lines = chunk.splitlines()
    out: list[str] = []
    in_ul = False
    in_ol = False
    table_rows: list[list[str]] = []

    def _flush_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def _flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        t_html = [
            f"<table cellspacing='0' cellpadding='5' style='border-collapse:collapse;"
            f"border:1px solid {palette.border};margin:6px 0;width:100%;'>"
        ]
        for r_idx, row in enumerate(table_rows):
            t_html.append("<tr>")
            tag = "th" if r_idx == 0 else "td"
            bg = palette.surface_alt if r_idx == 0 else "transparent"
            for cell in row:
                c_fmt = _format_inline_md(html.escape(cell.strip()), palette)
                t_html.append(
                    f"<{tag} style='border:1px solid {palette.border};background-color:{bg};text-align:left;'>{c_fmt}</{tag}>"
                )
            t_html.append("</tr>")
        t_html.append("</table>")
        out.append("".join(t_html))
        table_rows = []

    for line in lines:
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 2:
            _flush_lists()
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(set(c) <= {"-", ":", " "} for c in cells):
                continue
            table_rows.append(cells)
            continue
        else:
            _flush_table()

        if not s:
            _flush_lists()
            out.append("<div style='height:5px;'></div>")
            continue

        esc = html.escape(line)
        if s.startswith("### "):
            _flush_lists()
            out.append(f"<div style='font-size:13.5px;font-weight:700;margin:8px 0 3px 0;'>{_format_inline_md(html.escape(s[4:]), palette)}</div>")
        elif s.startswith("## "):
            _flush_lists()
            out.append(f"<div style='font-size:14px;font-weight:700;margin:8px 0 3px 0;'>{_format_inline_md(html.escape(s[3:]), palette)}</div>")
        elif s.startswith("# "):
            _flush_lists()
            out.append(f"<div style='font-size:14.5px;font-weight:700;margin:8px 0 3px 0;'>{_format_inline_md(html.escape(s[2:]), palette)}</div>")
        elif re.match(r"^[-*•]\s+", s):
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul style='margin:4px 0 4px 18px;'>")
                in_ul = True
            item_txt = re.sub(r"^[-*•]\s+", "", s, count=1)
            out.append(f"<li style='margin:2px 0;'>{_format_inline_md(html.escape(item_txt), palette)}</li>")
        elif re.match(r"^\d+\.\s+", s):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol style='margin:4px 0 4px 20px;'>")
                in_ol = True
            item_txt = re.sub(r"^\d+\.\s+", "", s, count=1)
            out.append(f"<li style='margin:2px 0;'>{_format_inline_md(html.escape(item_txt), palette)}</li>")
        else:
            _flush_lists()
            out.append(f"<div style='margin:2px 0;'>{_format_inline_md(esc, palette)}</div>")

    _flush_lists()
    _flush_table()
    return "".join(out)


class UserMessageBubble(QFrame):
    """Displays the user's message, active quoted context pills, and attached layers/files/images."""

    def __init__(
        self,
        text: str,
        attachments: list[dict[str, Any]],
        palette: ThemePalette,
        parent: QWidget | None = None,
        quotes: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("UserBubble")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 9, 12, 9)
        lay.setSpacing(5)

        if quotes:
            q_lines: list[str] = []
            for q in quotes[:MAX_ACTIVE_QUOTES]:
                src = html.escape(str(q.get("source") or "Assistant"))
                one_line = " ".join(str(q.get("text") or "").split())
                preview = html.escape((one_line[:110] + "…") if len(one_line) > 110 else one_line)
                q_lines.append(
                    f"<div style='border-left:3px solid {palette.accent};padding:3px 8px;"
                    f"margin:1px 0;background-color:{palette.surface_alt};border-radius:4px;"
                    f"font-size:11.5px;color:{palette.text_muted};'>"
                    f"<b>❝ {src}:</b> {preview}</div>"
                )
            lbl_q = QLabel("".join(q_lines), self)
            lbl_q.setWordWrap(True)
            lay.addWidget(lbl_q)

        if attachments:
            chips = "  ".join(f"[{html.escape(str(a.get('name') or 'attachment'))}]" for a in attachments)
            lbl_att = QLabel(chips, self)
            lbl_att.setProperty("muted", True)
            lbl_att.setWordWrap(True)
            lay.addWidget(lbl_att)

        lbl = QLabel(self)
        lbl.setWordWrap(True)
        sel_flag = qt_enum(Qt, "TextInteractionFlag.TextSelectableByMouse", "TextSelectableByMouse")
        if sel_flag is not None:
            lbl.setTextInteractionFlags(sel_flag)
        lbl.setText(markdown_to_html(text, palette))
        lay.addWidget(lbl)


class AssistantMessageCard(QFrame):
    """
    Displays anti-slop Geo Copilot responses with selectable rich Markdown,
    contextual right-click `Quote ke Input` / `Kerjakan Ini` actions, and
    up to 2 conditional, project-grounded clickable Next-Action Chips.
    """

    action_chip_clicked = pyqtSignal(str)
    quote_requested = pyqtSignal(object)
    act_on_selection_requested = pyqtSignal(object)

    def __init__(self, palette: ThemePalette, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AssistantCard")
        self._palette = palette
        self._raw_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        self._body = QLabel(self)
        self._body.setWordWrap(True)
        self._body.setOpenExternalLinks(True)
        sel_text = qt_enum(Qt, "TextInteractionFlag.TextBrowserInteraction", "TextBrowserInteraction")
        if sel_text is not None:
            self._body.setTextInteractionFlags(sel_text)
        ctx_pol = qt_enum(Qt, "ContextMenuPolicy.CustomContextMenu", "CustomContextMenu")
        if ctx_pol is not None and hasattr(self._body, "setContextMenuPolicy"):
            self._body.setContextMenuPolicy(ctx_pol)
        if hasattr(self._body, "customContextMenuRequested"):
            self._body.customContextMenuRequested.connect(self._show_body_context_menu)
        lay.addWidget(self._body)

        self._chips_host = QWidget(self)
        self._chips_lay = QVBoxLayout(self._chips_host)
        self._chips_lay.setContentsMargins(0, 4, 0, 0)
        self._chips_lay.setSpacing(5)
        self._chips_host.setVisible(False)
        lay.addWidget(self._chips_host)

        self._meta = QLabel("", self)
        self._meta.setProperty("muted", True)
        self._meta.setVisible(False)
        lay.addWidget(self._meta)

    @property
    def raw_text(self) -> str:
        return self._raw_text

    def _clean_full_text(self) -> str:
        return scrub_ai_slop(self._raw_text, is_streaming=False)

    def current_quote_payload(self) -> dict[str, str]:
        """Returns a quote payload if the user currently has text highlighted in this card."""
        if hasattr(self._body, "hasSelectedText") and self._body.hasSelectedText():
            sel = clean_qt_selection(self._body.selectedText())
            if sel:
                return build_quote_payload(sel, self._clean_full_text(), "Assistant")
        return {}

    def _show_body_context_menu(self, pos: Any) -> None:
        sel_raw = ""
        if hasattr(self._body, "selectedText"):
            sel_raw = clean_qt_selection(self._body.selectedText())
        full_md = self._clean_full_text()
        link_url = self._body.linkAt(pos) if hasattr(self._body, "linkAt") else ""

        menu = QMenu(self)
        if sel_raw:
            payload = build_quote_payload(sel_raw, full_md, "Assistant")
            act_quote = menu.addAction("❝  Quote ke Input")
            act_quote.triggered.connect(lambda _c=False, p=payload: self.quote_requested.emit(p))

            act_exec = menu.addAction("▸  Kerjakan Ini")
            act_exec.triggered.connect(lambda _c=False, p=payload: self.act_on_selection_requested.emit(p))
        else:
            card_payload = build_quote_payload(full_md[:MAX_QUOTE_CHARS], full_md, "Assistant")
            act_quote_card = menu.addAction("❝  Quote Kartu Ini ke Input")
            act_quote_card.setEnabled(bool(card_payload))
            act_quote_card.triggered.connect(lambda _c=False, p=card_payload: self.quote_requested.emit(p))

            act_exec_dis = menu.addAction("▸  Kerjakan Ini (blok teks dulu)")
            act_exec_dis.setEnabled(False)

        menu.addSeparator()

        act_copy = menu.addAction("Copy")
        act_copy.setEnabled(bool(sel_raw))
        act_copy.triggered.connect(lambda _c=False, t=sel_raw: _copy_to_clipboard(t))

        act_copy_all = menu.addAction("Copy Semua Jawaban")
        act_copy_all.setEnabled(bool(full_md))
        act_copy_all.triggered.connect(lambda _c=False, t=full_md: _copy_to_clipboard(t))

        if link_url:
            act_link = menu.addAction("Copy Link Location")
            act_link.triggered.connect(lambda _c=False, u=link_url: _copy_to_clipboard(u))

        if hasattr(self._body, "setSelection"):
            menu.addSeparator()
            act_sel_all = menu.addAction("Select All")
            act_sel_all.triggered.connect(self._select_all_body)

        global_pos = self._body.mapToGlobal(pos) if hasattr(self._body, "mapToGlobal") else pos
        _exec_context_menu(menu, global_pos)

    def _select_all_body(self) -> None:
        try:
            self._body.setSelection(0, len(self._body.text()))
        except Exception:
            pass

    def append_delta(self, delta: str) -> None:
        self._raw_text += str(delta or "")
        live_clean = scrub_ai_slop(self._raw_text, is_streaming=True)
        self._body.setText(markdown_to_html(live_clean, self._palette))

    def set_markdown(self, md: str) -> None:
        self._raw_text = str(md or "")
        clean = scrub_ai_slop(self._raw_text, is_streaming=False)
        self._body.setText(markdown_to_html(clean, self._palette))

    def set_next_action_chips(self, chips: list[dict[str, str]]) -> None:
        while self._chips_lay.count():
            it = self._chips_lay.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()

        if not chips:
            self._chips_host.setVisible(False)
            return

        for chip in chips[:2]:
            label = str(chip.get("label") or "").strip()
            prompt = str(chip.get("prompt") or label).strip()
            if not label or not prompt:
                continue
            btn = QPushButton(f"▸  {label}", self._chips_host)
            btn.setProperty("pill", True)
            btn.setToolTip(prompt)
            btn.clicked.connect(lambda _c=False, p=prompt: self.action_chip_clicked.emit(p))
            self._chips_lay.addWidget(btn)

        self._chips_host.setVisible(self._chips_lay.count() > 0)

    def finalize_response(self, cleaned_md: str, chips: list[dict[str, str]], status: str, stats: dict[str, Any]) -> None:
        if cleaned_md:
            self._raw_text = cleaned_md
            self._body.setText(markdown_to_html(cleaned_md, self._palette))
        self.set_next_action_chips(chips)
        self.set_usage_footer(status, stats)

    def set_usage_footer(self, status: str, stats: dict[str, Any]) -> None:
        in_t = int(stats.get("input_tokens", 0) or 0)
        out_t = int(stats.get("output_tokens", 0) or 0)
        s_used = int(stats.get("steps_used", 0) or 0)
        s_max = int(stats.get("max_steps", 0) or 0)
        parts = []
        if s_used and s_max:
            parts.append(f"Step {s_used}/{s_max}")
        if in_t or out_t:
            parts.append(f"{in_t + out_t:,} tokens ({in_t:,} in · {out_t:,} out)")
        if status == "step_limit_reached":
            parts.append("batas step tercapai")
        elif status and status != "done":
            parts.append(status)
        if parts:
            self._meta.setText(" · ".join(parts))
            self._meta.setVisible(True)


class ToolExecutionCard(QFrame):
    """
    Human-readable geospatial process card with crisp non-emoji Qt status badges (`●` / `✓` / `!`),
    inline map preview, and full technical `Tool: <name>` + JSON/code inside `Details`.
    """

    quote_requested = pyqtSignal(object)
    act_on_selection_requested = pyqtSignal(object)

    def __init__(
        self,
        tool_name: str,
        args: dict[str, Any],
        palette: ThemePalette,
        parent: QWidget | None = None,
        lang: str = "id",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ToolCard")
        self._tool_name = tool_name
        self._args = scrub_payload(args or {})
        self._palette = palette
        self._lang = lang or "id"
        self._human_label = humanize_tool_call(tool_name, self._args, lang=self._lang)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        self._badge = QLabel("●", self)
        if hasattr(self._badge, "setStyleSheet"):
            self._badge.setStyleSheet(f"color:{palette.accent};font-weight:700;")
        hdr.addWidget(self._badge)

        self._title = QLabel(f"<b>{html.escape(self._human_label)}</b>", self)
        if hasattr(self._title, "setToolTip"):
            self._title.setToolTip(f"Tool teknis: {tool_name}")
        self._title.setWordWrap(True)
        hdr.addWidget(self._title, 1)

        self._btn_toggle = QPushButton("Details", self)
        self._btn_toggle.setCheckable(True)
        self._btn_toggle.toggled.connect(self._on_toggle)
        hdr.addWidget(self._btn_toggle)
        lay.addLayout(hdr)

        self._img_lbl = QLabel(self)
        self._img_lbl.setVisible(False)
        lay.addWidget(self._img_lbl)

        self._details = QPlainTextEdit(self)
        self._details.setReadOnly(True)
        self._details.setMaximumHeight(190)
        self._details.setVisible(False)
        self._details.setPlainText(
            f"Tool: {self._tool_name}\nArguments:\n" + json.dumps(self._args, indent=2, ensure_ascii=False, default=str)
        )
        ctx_pol = qt_enum(Qt, "ContextMenuPolicy.CustomContextMenu", "CustomContextMenu")
        if ctx_pol is not None and hasattr(self._details, "setContextMenuPolicy"):
            self._details.setContextMenuPolicy(ctx_pol)
        if hasattr(self._details, "customContextMenuRequested"):
            self._details.customContextMenuRequested.connect(self._show_details_context_menu)
        lay.addWidget(self._details)

    @property
    def human_label(self) -> str:
        return self._human_label

    @property
    def source_label(self) -> str:
        return f"Tool: {self._tool_name}"

    def current_quote_payload(self) -> dict[str, str]:
        """Returns a quote payload if text is currently highlighted inside this tool's `Details` pane."""
        if hasattr(self._details, "isVisible") and not self._details.isVisible():
            return {}
        if hasattr(self._details, "textCursor"):
            cur = self._details.textCursor()
            if cur is not None and hasattr(cur, "selectedText"):
                sel = clean_qt_selection(cur.selectedText())
                if sel:
                    return build_quote_payload(sel, self._details.toPlainText(), self.source_label)
        return {}

    def _show_details_context_menu(self, pos: Any) -> None:
        sel_raw = ""
        if hasattr(self._details, "textCursor"):
            cur = self._details.textCursor()
            if cur is not None and hasattr(cur, "selectedText"):
                sel_raw = clean_qt_selection(cur.selectedText())
        full_txt = self._details.toPlainText() if hasattr(self._details, "toPlainText") else ""

        menu = QMenu(self)
        if sel_raw:
            payload = build_quote_payload(sel_raw, full_txt, self.source_label)
            act_quote = menu.addAction("❝  Quote ke Input")
            act_quote.triggered.connect(lambda _c=False, p=payload: self.quote_requested.emit(p))

            act_exec = menu.addAction("▸  Kerjakan Ini")
            act_exec.triggered.connect(lambda _c=False, p=payload: self.act_on_selection_requested.emit(p))
        else:
            card_payload = build_quote_payload(full_txt[:MAX_QUOTE_CHARS], full_txt, self.source_label)
            act_quote_all = menu.addAction("❝  Quote Output Tool ke Input")
            act_quote_all.setEnabled(bool(card_payload))
            act_quote_all.triggered.connect(lambda _c=False, p=card_payload: self.quote_requested.emit(p))

            act_exec_dis = menu.addAction("▸  Kerjakan Ini (blok teks dulu)")
            act_exec_dis.setEnabled(False)

        menu.addSeparator()

        act_copy = menu.addAction("Copy")
        act_copy.setEnabled(bool(sel_raw))
        act_copy.triggered.connect(lambda _c=False, t=sel_raw: _copy_to_clipboard(t))

        act_copy_all = menu.addAction("Copy Semua Detail Tool")
        act_copy_all.setEnabled(bool(full_txt))
        act_copy_all.triggered.connect(lambda _c=False, t=full_txt: _copy_to_clipboard(t))

        if hasattr(self._details, "selectAll"):
            menu.addSeparator()
            act_sel_all = menu.addAction("Select All")
            act_sel_all.triggered.connect(self._details.selectAll)

        vp = self._details.viewport() if hasattr(self._details, "viewport") else self._details
        global_pos = vp.mapToGlobal(pos) if hasattr(vp, "mapToGlobal") else pos
        _exec_context_menu(menu, global_pos)

    def _on_toggle(self, expanded: bool) -> None:
        self._details.setVisible(expanded)
        self._btn_toggle.setText("Hide" if expanded else "Details")

    def mark_finished(self, result: Any) -> None:
        is_err = isinstance(result, dict) and bool(result.get("_error"))
        self._badge.setText("!" if is_err else "✓")
        if hasattr(self._badge, "setStyleSheet"):
            color = "#D97706" if is_err else "#16A34A"
            self._badge.setStyleSheet(f"color:{color};font-weight:700;")

        outcome_suffix = summarize_tool_outcome(result, lang=self._lang)
        if outcome_suffix:
            self._title.setText(
                f"<b>{html.escape(self._human_label)}</b> "
                f"<span style='color:{self._palette.text_muted};font-size:11.5px;'>· {html.escape(outcome_suffix)}</span>"
            )

        if isinstance(result, dict):
            b64_raw = str(result.get("image_base64") or result.get("png_base64") or "").strip()
            if b64_raw.startswith("data:image/"):
                b64_raw = b64_raw.split(",", 1)[-1]
            if len(b64_raw) > 200:
                try:
                    raw_bytes = base64.b64decode(b64_raw)
                    pm = QPixmap()
                    if pm.loadFromData(raw_bytes):
                        smooth = qt_enum(Qt, "TransformationMode.SmoothTransformation", "SmoothTransformation")
                        keep = qt_enum(Qt, "AspectRatioMode.KeepAspectRatio", "KeepAspectRatio")
                        if pm.width() > 360 and keep is not None and smooth is not None:
                            pm = pm.scaledToWidth(360, smooth)
                        self._img_lbl.setPixmap(pm)
                        self._img_lbl.setVisible(True)
                except Exception:
                    pass

        safe_res = scrub_payload(result)
        if isinstance(safe_res, dict):
            safe_res = {
                k: (f"[{len(str(v))} base64 chars]" if k in ("image_base64", "png_base64") and len(str(v)) > 200 else v)
                for k, v in safe_res.items()
            }
        txt = (
            f"Tool: {self._tool_name}\nArguments:\n"
            + json.dumps(self._args, indent=2, ensure_ascii=False, default=str)
            + "\n\nResult:\n"
            + scrub_secrets(json.dumps(safe_res, indent=2, ensure_ascii=False, default=str)[:8000])
        )
        self._details.setPlainText(txt)


class ApprovalRequestCard(QFrame):
    """Interactive inline confirmation card for write/destructive GIS operations in `Careful` mode."""

    decision_submitted = pyqtSignal(str, str)

    def __init__(
        self,
        tc_id: str,
        tool_name: str,
        args: dict[str, Any],
        danger: str,
        parent: QWidget | None = None,
        lang: str = "id",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ApprovalCard")
        self._tc_id = tc_id
        human_lbl = humanize_tool_call(tool_name, args or {}, lang=lang)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        hdr_prefix = "Konfirmasi Izin" if (lang or "id") == "id" else "Permission Required"
        lbl = QLabel(
            f"<b>{hdr_prefix} ({html.escape(danger.upper())})</b> — {html.escape(human_lbl)} "
            f"<span style='font-size:11px;'>(<code>{html.escape(tool_name)}</code>)</span>?",
            self,
        )
        lbl.setWordWrap(True)
        lay.addWidget(lbl)

        preview = QPlainTextEdit(self)
        preview.setReadOnly(True)
        preview.setMaximumHeight(95)
        preview.setPlainText(json.dumps(scrub_payload(args or {}), indent=2, ensure_ascii=False, default=str)[:2000])
        lay.addWidget(preview)

        btns = QHBoxLayout()
        self._b_once = QPushButton("Allow Once", self)
        self._b_once.setProperty("accent", True)
        self._b_once.clicked.connect(lambda: self._decide("allow_once", "Allowed once"))

        self._b_sess = QPushButton("Allow Tool for Session", self)
        self._b_sess.clicked.connect(lambda: self._decide("allow_session", "Allowed for session"))

        self._b_deny = QPushButton("Deny", self)
        self._b_deny.setProperty("danger", True)
        self._b_deny.clicked.connect(lambda: self._decide("deny", "Denied"))

        btns.addWidget(self._b_once)
        btns.addWidget(self._b_sess)
        btns.addWidget(self._b_deny)
        btns.addStretch(1)
        lay.addLayout(btns)

        self._status = QLabel("", self)
        self._status.setVisible(False)
        lay.addWidget(self._status)

    def _decide(self, decision: str, label: str) -> None:
        for b in (self._b_once, self._b_sess, self._b_deny):
            b.setEnabled(False)
        self._status.setText(f"Decision: {label}")
        self._status.setVisible(True)
        self.decision_submitted.emit(self._tc_id, decision)


class AskUserQuestionCard(QFrame):
    """Interactive multiple-choice + free-text clarification card when Geo Copilot calls `ask_user`."""

    answer_submitted = pyqtSignal(str, str)

    def __init__(self, tc_id: str, args: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QuestionCard")
        self._tc_id = tc_id
        question = str((args or {}).get("question") or "Please choose how to proceed:")
        options = [str(o).strip() for o in ((args or {}).get("options") or []) if str(o).strip()]

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        q_lbl = QLabel(f"<b>Clarification Needed:</b><br>{html.escape(question)}", self)
        q_lbl.setWordWrap(True)
        lay.addWidget(q_lbl)

        self._opt_buttons: list[QPushButton] = []
        for opt in options[:6]:
            btn = QPushButton(opt, self)
            btn.clicked.connect(lambda _c=False, text=opt: self._submit(text))
            lay.addWidget(btn)
            self._opt_buttons.append(btn)

        free_row = QHBoxLayout()
        self._ed_custom = QLineEdit(self)
        self._ed_custom.setPlaceholderText("Or type a custom answer...")
        self._ed_custom.returnPressed.connect(lambda: self._submit(self._ed_custom.text()))
        self._btn_send = QPushButton("Reply", self)
        self._btn_send.setProperty("accent", True)
        self._btn_send.clicked.connect(lambda: self._submit(self._ed_custom.text()))
        free_row.addWidget(self._ed_custom, 1)
        free_row.addWidget(self._btn_send)
        lay.addLayout(free_row)

    def _submit(self, text: str) -> None:
        ans = str(text or "").strip()
        if not ans:
            return
        for b in self._opt_buttons:
            b.setEnabled(False)
        self._ed_custom.setEnabled(False)
        self._btn_send.setEnabled(False)
        self.answer_submitted.emit(self._tc_id, ans)
