# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room QGIS Plugin Lifecycle Controller & Locator Bar Filter (`plugin.py`).

Integrates `Geo Copilot` into QGIS 3.28 - 4.99 (PyQt5 & PyQt6) across Windows 10/11, macOS, and Linux:
- Dockable panel (`GeoCopilotDock`) docked to the right area by default
- Toolbar (`GeoCopilotToolbar`), Plugins menu (`Geo Copilot`), and shortcut (`Ctrl+Shift+G`)
- QGIS Locator filter (`geo <prompt>`) to trigger spatial commands directly from `Ctrl+K`
"""

from __future__ import annotations

import logging

import os
from typing import Any

from qgis.core import QgsLocatorFilter, QgsLocatorResult
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtGui import QIcon, QKeySequence
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .core.compat import qt_enum
from .core.settings import SettingsStore
from .tools import build_default_registry
from .ui.dock_panel import GeoCopilotDock
from .ui.theme import make_vector_icon


class GeoCopilotLocatorFilter(QgsLocatorFilter):
    """Lets users run `geo <spatial prompt>` directly from the QGIS Locator Bar (`Ctrl+K`)."""

    def __init__(self, on_trigger_prompt, parent=None) -> None:
        super().__init__(parent)
        self._on_trigger_prompt = on_trigger_prompt

    def name(self) -> str:
        return "geo_copilot_prompt"

    def displayName(self) -> str:
        return "Geo Copilot Spatial AI (geo <prompt>)"

    def prefix(self) -> str:
        return "geo"

    def clone(self) -> GeoCopilotLocatorFilter:
        return GeoCopilotLocatorFilter(self._on_trigger_prompt)

    def fetchResults(self, string: str, context: Any, feedback: Any) -> None:
        q = str(string or "").strip()
        if not q or (feedback is not None and feedback.isCanceled()):
            return
        res = QgsLocatorResult()
        res.filter = self
        res.displayString = f"Ask Geo Copilot: {q}"
        try:
            res.setUserData(q)
        except AttributeError:
            res.userData = q
        self.resultFetched.emit(res)

    def triggerResult(self, result: QgsLocatorResult) -> None:
        try:
            prompt = result.userData() if callable(getattr(result, "userData", None)) else result.userData
        except Exception:
            prompt = str(result.displayString or "").replace("Ask Geo Copilot: ", "", 1)
        if prompt:
            QTimer.singleShot(0, lambda p=str(prompt): self._on_trigger_prompt(p))


class GeoCopilotPlugin:
    """Main QGIS Plugin class instantiated by `classFactory(iface)` in `__init__.py`."""

    MENU_NAME = "&Geo Copilot"

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.settings = SettingsStore()
        self.registry = build_default_registry(self.settings)

        self.dock: GeoCopilotDock | None = None
        self.toolbar = None
        self.action_toggle: QAction | None = None
        self.action_folders: QAction | None = None
        self.action_data: QAction | None = None
        self.action_profiles: QAction | None = None
        self.locator_filter: GeoCopilotLocatorFilter | None = None

    def _plugin_icon(self) -> QIcon:
        for candidate in ("icon_64.png", "logo.png"):
            p = os.path.join(self.plugin_dir, "icons", candidate)
            if os.path.isfile(p):
                return QIcon(p)
        return make_vector_icon("globe", "#14B8A6", 24)

    def initGui(self) -> None:
        main_win = self.iface.mainWindow() if self.iface is not None else None
        icon = self._plugin_icon()

        self.action_toggle = QAction(icon, "Geo Copilot Panel", main_win)
        self.action_toggle.setCheckable(True)
        self.action_toggle.setShortcut(QKeySequence("Ctrl+Shift+G"))
        self.action_toggle.setToolTip("Toggle Geo Copilot Spatial AI Panel (Ctrl+Shift+G)")
        self.action_toggle.triggered.connect(self.toggle_dock)

        self.action_folders = QAction(make_vector_icon("folder", "#14B8A6", 18), "Connected Folders...", main_win)
        self.action_folders.triggered.connect(self._open_folders)

        self.action_data = QAction(make_vector_icon("database", "#14B8A6", 18), "QGIS Browser Data Connections...", main_win)
        self.action_data.triggered.connect(self._open_connections)

        self.action_profiles = QAction(make_vector_icon("shield", "#14B8A6", 18), "AI Provider Profiles...", main_win)
        self.action_profiles.triggered.connect(self._open_profiles)

        if self.iface is not None:
            self.toolbar = self.iface.addToolBar("Geo Copilot")
            if self.toolbar is not None:
                self.toolbar.setObjectName("GeoCopilotToolbar")
                self.toolbar.addAction(self.action_toggle)

            for act in (self.action_toggle, self.action_folders, self.action_data, self.action_profiles):
                self.iface.addPluginToMenu(self.MENU_NAME, act)

            # Create and dock panel on the right side
            self._ensure_dock(visible=True)

            # Register QGIS Locator filter (`geo <prompt>`) — parent MUST be None because QgsLocator owns & deletes it
            if hasattr(self.iface, "registerLocatorFilter"):
                try:
                    self.locator_filter = GeoCopilotLocatorFilter(self._run_locator_prompt)
                    self.iface.registerLocatorFilter(self.locator_filter)
                except Exception:
                    self.locator_filter = None

    def _ensure_dock(self, visible: bool = True) -> GeoCopilotDock:
        if self.dock is None:
            main_win = self.iface.mainWindow() if self.iface is not None else None
            self.dock = GeoCopilotDock(self.iface, self.settings, self.registry, main_win)
            self.dock.visibilityChanged.connect(self._sync_toggle_action)
            right_area = qt_enum(Qt, "DockWidgetArea.RightDockWidgetArea", "RightDockWidgetArea")
            if self.iface is not None and hasattr(self.iface, "addTabifiedDockWidget") and right_area is not None:
                self.iface.addTabifiedDockWidget(right_area, self.dock, raiseTab=visible)
            elif main_win is not None and right_area is not None:
                main_win.addDockWidget(right_area, self.dock)
        if visible:
            self.dock.show()
            self.dock.raise_()
        return self.dock

    def _sync_toggle_action(self, visible: bool) -> None:
        if self.action_toggle is not None:
            self.action_toggle.setChecked(bool(visible))

    def toggle_dock(self) -> None:
        if self.dock is None or not self.dock.isVisible():
            self._ensure_dock(visible=True)
        else:
            self.dock.hide()

    def _open_folders(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock.open_folders_dialog()

    def _open_connections(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock.open_connections_dialog()

    def _open_profiles(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock._provider_bar.open_profiles_dialog()

    def _run_locator_prompt(self, prompt: str) -> None:
        dock = self._ensure_dock(visible=True)
        dock.submit_external_prompt(prompt)

    def unload(self) -> None:
        if self.locator_filter is not None and self.iface is not None and hasattr(self.iface, "deregisterLocatorFilter"):
            try:
                self.iface.deregisterLocatorFilter(self.locator_filter)
            except Exception:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 183)
            self.locator_filter = None

        if self.dock is not None:
            try:
                self.dock.shutdown_dock()
            except Exception:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 190)
            if self.iface is not None:
                try:
                    self.iface.removeDockWidget(self.dock)
                except Exception:
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 195)
            self.dock.deleteLater()
            self.dock = None

        if self.iface is not None:
            for act in (self.action_toggle, self.action_folders, self.action_data, self.action_profiles):
                if act is not None:
                    try:
                        self.iface.removePluginMenu(self.MENU_NAME, act)
                    except Exception:
                        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 205)

        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None
