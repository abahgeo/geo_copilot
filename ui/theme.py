# SPDX-License-Identifier: GPL-2.0-or-later
"""
Adaptive Dark/Light Theme Tokens, QSS Stylesheet, and Crisp QPainter Vector Icons (`ui/theme.py`).

Compatible with PyQt5 (QGIS 3.28-3.44) and PyQt6 (QGIS 4.0+) across Windows 10/11, macOS, and Linux.
"""

from __future__ import annotations

import logging

from dataclasses import dataclass

from qgis.PyQt.QtCore import QPointF, QRectF, Qt
from qgis.PyQt.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap

from ..core.compat import qt_enum


@dataclass(frozen=True)
class ThemePalette:
    is_dark: bool
    bg: str
    surface: str
    surface_alt: str
    surface_hover: str
    border: str
    border_strong: str
    text: str
    text_muted: str
    accent: str
    accent_hover: str
    accent_soft: str
    accent_fg: str
    success: str
    warning: str
    danger: str
    user_bubble: str
    code_bg: str


DARK_THEME = ThemePalette(
    is_dark=True,
    bg="#12161C",
    surface="#181E26",
    surface_alt="#1F2732",
    surface_hover="#26303D",
    border="#2B3645",
    border_strong="#3B4A5E",
    text="#E7EDF5",
    text_muted="#94A3B8",
    accent="#14B8A6",
    accent_hover="#0D9488",
    accent_soft="#153233",
    accent_fg="#FFFFFF",
    success="#22C55E",
    warning="#F59E0B",
    danger="#EF4444",
    user_bubble="#1B363B",
    code_bg="#0E1217",
)

LIGHT_THEME = ThemePalette(
    is_dark=False,
    bg="#F8FAFC",
    surface="#FFFFFF",
    surface_alt="#F1F5F9",
    surface_hover="#E2E8F0",
    border="#CBD5E1",
    border_strong="#94A3B8",
    text="#0F172A",
    text_muted="#475569",
    accent="#0D9488",
    accent_hover="#0F766E",
    accent_soft="#CCFBF1",
    accent_fg="#FFFFFF",
    success="#16A34A",
    warning="#D97706",
    danger="#DC2626",
    user_bubble="#E6FFFA",
    code_bg="#F1F5F9",
)


def detect_qgis_theme() -> ThemePalette:
    """Detects whether QGIS is currently running a Dark or Light Qt palette."""
    try:
        app = QGuiApplication.instance()
        if app is not None:
            pal = app.palette()
            win_role = qt_enum(QPalette, "ColorRole.Window", "Window")
            col = pal.color(win_role) if win_role is not None else pal.window().color()
            lum = 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()
            if lum < 132:
                return DARK_THEME
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 95)
    return LIGHT_THEME


def build_dock_stylesheet(t: ThemePalette) -> str:
    """Builds cross-platform QSS (Windows Segoe UI, macOS SF, Linux Inter/Roboto)."""
    return f"""
    QWidget#GeoCopilotRoot {{
        background-color: {t.bg};
        color: {t.text};
        font-family: "Segoe UI", "Inter", -apple-system, BlinkMacSystemFont, "Roboto", sans-serif;
        font-size: 12.5px;
    }}
    QLabel {{
        color: {t.text};
        background: transparent;
    }}
    QLabel[muted="true"] {{
        color: {t.text_muted};
    }}
    QFrame#ProviderBar, QFrame#HeaderBar {{
        background-color: {t.surface};
        border-bottom: 1px solid {t.border};
    }}
    QFrame#ComposerCard {{
        background-color: {t.surface};
        border: 1px solid {t.border_strong};
        border-radius: 10px;
    }}
    QFrame#EmptyHeroCard {{
        background-color: {t.surface};
        border: 1px solid {t.border};
        border-radius: 12px;
    }}
    QFrame#UserBubble {{
        background-color: {t.user_bubble};
        border: 1px solid {t.border};
        border-radius: 10px;
    }}
    QFrame#AssistantCard {{
        background-color: {t.surface};
        border: 1px solid {t.border};
        border-radius: 10px;
    }}
    QFrame#ToolCard {{
        background-color: {t.surface_alt};
        border: 1px solid {t.border};
        border-radius: 8px;
    }}
    QFrame#ApprovalCard {{
        background-color: {t.surface_alt};
        border: 1.5px solid {t.warning};
        border-radius: 9px;
    }}
    QFrame#QuestionCard {{
        background-color: {t.surface_alt};
        border: 1.5px solid {t.accent};
        border-radius: 9px;
    }}
    QPushButton, QToolButton {{
        background-color: {t.surface_alt};
        color: {t.text};
        border: 1px solid {t.border};
        border-radius: 6px;
        padding: 4px 10px;
        font-weight: 500;
    }}
    QPushButton:hover, QToolButton:hover {{
        background-color: {t.surface_hover};
        border-color: {t.border_strong};
    }}
    QPushButton[accent="true"], QToolButton[accent="true"] {{
        background-color: {t.accent};
        color: {t.accent_fg};
        border: 1px solid {t.accent};
        font-weight: 600;
    }}
    QPushButton[accent="true"]:hover, QToolButton[accent="true"]:hover {{
        background-color: {t.accent_hover};
    }}
    QPushButton[pill="true"] {{
        background-color: {t.surface};
        border: 1px solid {t.border_strong};
        border-radius: 15px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    QPushButton[pill="true"]:hover {{
        border-color: {t.accent};
        background-color: {t.surface_hover};
    }}
    QPushButton[danger="true"] {{
        background-color: {t.danger};
        color: #FFFFFF;
        border: 1px solid {t.danger};
    }}
    QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox {{
        background-color: {t.surface_alt};
        color: {t.text};
        border: 1px solid {t.border};
        border-radius: 6px;
        padding: 4px 8px;
        selection-background-color: {t.accent};
        selection-color: {t.accent_fg};
    }}
    QPlainTextEdit#ComposerInput {{
        background-color: transparent;
        border: none;
        padding: 4px;
        font-size: 13px;
    }}
    QScrollArea {{
        background-color: {t.bg};
        border: none;
    }}
    QTableWidget {{
        background-color: {t.surface};
        alternate-background-color: {t.surface_alt};
        color: {t.text};
        gridline-color: {t.border};
        border: 1px solid {t.border};
        border-radius: 6px;
    }}
    QHeaderView::section {{
        background-color: {t.surface_alt};
        color: {t.text};
        border: none;
        border-bottom: 1px solid {t.border};
        padding: 6px;
        font-weight: 600;
    }}
    """


def make_vector_icon(kind: str, color_hex: str = "#14B8A6", size: int = 18) -> QIcon:
    """Draws crisp resolution-independent vector icons using `QPainter` (zero external SVG asset dependency)."""
    pm = QPixmap(size, size)
    transparent = qt_enum(Qt, "GlobalColor.transparent", "transparent")
    pm.fill(transparent)

    painter = QPainter(pm)
    aa = qt_enum(QPainter, "RenderHint.Antialiasing", "Antialiasing")
    if aa is not None:
        painter.setRenderHint(aa, True)

    col = QColor(color_hex)
    pen = QPen(col, max(1.6, size / 10.5))
    round_cap = qt_enum(Qt, "PenCapStyle.RoundCap", "RoundCap")
    round_join = qt_enum(Qt, "PenJoinStyle.RoundJoin", "RoundJoin")
    if round_cap is not None:
        pen.setCapStyle(round_cap)
    if round_join is not None:
        pen.setJoinStyle(round_join)
    painter.setPen(pen)

    s = float(size)
    k = kind.lower()

    if k == "folder":
        path = QPainterPath()
        path.moveTo(s * 0.14, s * 0.28)
        path.lineTo(s * 0.40, s * 0.28)
        path.lineTo(s * 0.48, s * 0.38)
        path.lineTo(s * 0.86, s * 0.38)
        path.lineTo(s * 0.86, s * 0.78)
        path.lineTo(s * 0.14, s * 0.78)
        path.closeSubpath()
        painter.drawPath(path)
    elif k == "database":
        painter.drawEllipse(QRectF(s * 0.18, s * 0.16, s * 0.64, s * 0.20))
        painter.drawLine(QPointF(s * 0.18, s * 0.26), QPointF(s * 0.18, s * 0.74))
        painter.drawLine(QPointF(s * 0.82, s * 0.26), QPointF(s * 0.82, s * 0.74))
        painter.drawArc(QRectF(s * 0.18, s * 0.40, s * 0.64, s * 0.20), 180 * 16, 180 * 16)
        painter.drawArc(QRectF(s * 0.18, s * 0.64, s * 0.64, s * 0.20), 180 * 16, 180 * 16)
    elif k == "send":
        path = QPainterPath()
        path.moveTo(s * 0.16, s * 0.50)
        path.lineTo(s * 0.84, s * 0.18)
        path.lineTo(s * 0.56, s * 0.84)
        path.lineTo(s * 0.46, s * 0.56)
        path.closeSubpath()
        painter.drawPath(path)
    elif k == "stop":
        painter.setBrush(col)
        painter.drawRoundedRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52), 2.5, 2.5)
    elif k == "plus":
        painter.drawLine(QPointF(s * 0.50, s * 0.20), QPointF(s * 0.50, s * 0.80))
        painter.drawLine(QPointF(s * 0.20, s * 0.50), QPointF(s * 0.80, s * 0.50))
    elif k == "undo":
        painter.drawArc(QRectF(s * 0.22, s * 0.26, s * 0.56, s * 0.52), 30 * 16, 240 * 16)
        painter.drawLine(QPointF(s * 0.24, s * 0.24), QPointF(s * 0.24, s * 0.46))
        painter.drawLine(QPointF(s * 0.24, s * 0.46), QPointF(s * 0.46, s * 0.46))
    elif k == "layers":
        for dy in (0.0, 0.16, 0.32):
            p = QPainterPath()
            p.moveTo(s * 0.50, s * (0.18 + dy))
            p.lineTo(s * 0.84, s * (0.34 + dy))
            p.lineTo(s * 0.50, s * (0.50 + dy))
            p.lineTo(s * 0.16, s * (0.34 + dy))
            p.closeSubpath()
            painter.drawPath(p)
    elif k == "check":
        painter.drawLine(QPointF(s * 0.20, s * 0.54), QPointF(s * 0.42, s * 0.74))
        painter.drawLine(QPointF(s * 0.42, s * 0.74), QPointF(s * 0.80, s * 0.26))
    elif k == "shield":
        p = QPainterPath()
        p.moveTo(s * 0.50, s * 0.14)
        p.lineTo(s * 0.82, s * 0.26)
        p.lineTo(s * 0.76, s * 0.62)
        p.lineTo(s * 0.50, s * 0.86)
        p.lineTo(s * 0.24, s * 0.62)
        p.lineTo(s * 0.18, s * 0.26)
        p.closeSubpath()
        painter.drawPath(p)
    else:  # globe / copilot compass
        painter.drawEllipse(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68))
        painter.drawLine(QPointF(s * 0.16, s * 0.50), QPointF(s * 0.84, s * 0.50))
        painter.drawEllipse(QRectF(s * 0.34, s * 0.16, s * 0.32, s * 0.68))

    painter.end()
    return QIcon(pm)
