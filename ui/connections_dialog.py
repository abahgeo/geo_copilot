# SPDX-License-Identifier: GPL-2.0-or-later
"""
Universal QGIS Browser Connections Governance Dialog (`ui/connections_dialog.py`).

Auto-discovers existing connections configured in the user's QGIS Browser Panel across all 13 families
(PostgreSQL/PostGIS, MS SQL Server, Oracle, SpatiaLite/GeoPackage, STAC, WMS/WMTS, WCS,
WFS / OGC API - Features, XYZ Tiles, Vector Tiles, ArcGIS REST Servers, Cloud VSI, 3D Scenes, SensorThings)
without re-entering passwords (`QgsAuthManager` `authcfg` & Windows Integrated Auth preserved natively).
"""

from __future__ import annotations

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import exec_dialog, qt_enum
from ..core.connected_sources import (
    BROWSER_PROVIDER_LABELS,
    BrowserConnectionEntry,
    ConnectedSourceStore,
)
from ..core.settings import SettingsStore


class QuickRegisterServiceDialog(QDialog):
    """Optional helper to register a new OGC / STAC / Tile / REST / Cloud connection directly into QGIS."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Connection to QGIS Browser")
        self.resize(500, 250)
        self.created_key: str = ""

        lay = QVBoxLayout(self)
        form = QFormLayout()

        self._cb_type = QComboBox(self)
        for key, label in (
            ("wfs_oapif", "WFS / OGC API - Features"),
            ("wms", "WMS / WMTS"),
            ("wcs", "WCS"),
            ("stac", "STAC Catalog"),
            ("xyz", "XYZ Tiles"),
            ("vectortile", "Vector Tiles"),
            ("arcgisfeatureserver", "ArcGIS REST FeatureServer"),
            ("tiledscene", "3D Scenes (3D Tiles / I3S)"),
            ("sensorthings", "OGC SensorThings API"),
            ("cloud", "Cloud Bucket / HTTP COG (/vsicurl/, /vsis3/)"),
        ):
            self._cb_type.addItem(label, key)
        form.addRow("Service Family:", self._cb_type)

        self._ed_name = QLineEdit(self)
        self._ed_name.setPlaceholderText("e.g. Nasional OGC API or Sentinel STAC")
        form.addRow("Connection Name:", self._ed_name)

        self._ed_url = QLineEdit(self)
        self._ed_url.setPlaceholderText("Endpoint URL or /vsicurl/ path")
        form.addRow("Endpoint URL:", self._ed_url)

        self._ed_auth = QLineEdit(self)
        self._ed_auth.setPlaceholderText("Optional 7-char QGIS authcfg ID (leave blank for public)")
        form.addRow("QGIS AuthCfg ID:", self._ed_auth)

        lay.addLayout(form)

        foot = QHBoxLayout()
        foot.addStretch(1)
        b_cancel = QPushButton("Cancel", self)
        b_cancel.clicked.connect(self.reject)
        b_ok = QPushButton("Register in QGIS", self)
        b_ok.setProperty("accent", True)
        b_ok.clicked.connect(self._register)
        foot.addWidget(b_cancel)
        foot.addWidget(b_ok)
        lay.addLayout(foot)

    def _register(self) -> None:
        kind = str(self._cb_type.currentData() or "")
        name = self._ed_name.text().strip()
        url = self._ed_url.text().strip()
        auth = self._ed_auth.text().strip()
        if not name or not url:
            QMessageBox.warning(self, "Missing Fields", "Connection Name and Endpoint URL are required.")
            return
        try:
            from qgis.core import QgsSettings
            qs = QgsSettings()
            root_map = {
                "wfs_oapif": ("connections/ows/items/wfs/connections/items", "oapif"),
                "wms": ("connections/ows/items/wms/connections/items", "wms"),
                "wcs": ("connections/ows/items/wcs/connections/items", "wcs"),
                "stac": ("connections/stac/items", "stac"),
                "xyz": ("connections/xyz/items", "xyz"),
                "vectortile": ("connections/vector-tile/items", "vectortile"),
                "arcgisfeatureserver": ("connections/arcgisfeatureserver/items", "arcgisfeatureserver"),
                "tiledscene": ("connections/tiled-scene/items", "tiledscene"),
                "sensorthings": ("connections/sensorthings/items", "sensorthings"),
                "cloud": ("connections/cloud/items", "cloud"),
            }
            group_root, eff_prov = root_map[kind]
            base = f"{group_root}/{name}"
            qs.setValue(f"{base}/url", url)
            if auth:
                qs.setValue(f"{base}/authcfg", auth)
            if kind == "wfs_oapif":
                qs.setValue(f"{base}/version", "OGC_API_FEATURES")
            self.created_key = f"{eff_prov}::{name}"
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "Registration Error", f"Could not write to QgsSettings: {exc}")


class BrowserConnectionsDialog(QDialog):
    """
    Modal governance manager opened via the `Data` button on the Geo Copilot start screen and `+` menu.
    """

    def __init__(self, settings: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Geo Copilot — QGIS Browser Data & Database Connections")
        self.resize(840, 500)
        self._store = ConnectedSourceStore(settings)
        self._entries: list[BrowserConnectionEntry] = []
        self._policies: dict[str, tuple[bool, bool]] = {}

        root = QVBoxLayout(self)
        intro = QLabel(
            "Geo Copilot automatically detects connections configured in your QGIS Browser Panel "
            "(PostgreSQL/PostGIS, MS SQL Server, Oracle, GeoPackage/SpatiaLite, STAC, WMS/WMTS, WCS, "
            "WFS / OGC API - Features, Vector/XYZ Tiles, ArcGIS REST, Cloud, 3D Scenes, SensorThings).\n"
            "• Credentials stay securely inside QGIS (`QgsAuthManager` / Windows Trusted Auth) and are NEVER sent to the AI.\n"
            "• Toggle 'Active' to grant AI access; Databases default to 'Read-Only' SQL/spatial pushdown unless switched to 'Read & Write'."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        fbar = QHBoxLayout()
        self._cb_provider = QComboBox(self)
        self._cb_provider.addItem("All Connection Families", "")
        for p_key, p_lbl in BROWSER_PROVIDER_LABELS.items():
            self._cb_provider.addItem(p_lbl, p_key)
        self._cb_provider.currentIndexChanged.connect(self._render_table)
        fbar.addWidget(QLabel("Family:"))
        fbar.addWidget(self._cb_provider)

        self._ed_search = QLineEdit(self)
        self._ed_search.setPlaceholderText("Filter by connection name or host/URL...")
        self._ed_search.textChanged.connect(self._render_table)
        fbar.addWidget(self._ed_search, 1)

        btn_refresh = QPushButton("Refresh from QGIS Browser", self)
        btn_refresh.clicked.connect(lambda: self._reload_from_qgis(force_refresh=True))
        fbar.addWidget(btn_refresh)
        root.addLayout(fbar)

        self._table = QTableWidget(0, 5, self)
        self._table.setHorizontalHeaderLabels(["Active", "Family", "Connection Name", "Endpoint (Redacted)", "AI Access"])
        sel_rows = qt_enum(QAbstractItemView, "SelectionBehavior.SelectRows", "SelectRows")
        if sel_rows is not None:
            self._table.setSelectionBehavior(sel_rows)
        hdr = self._table.horizontalHeader()
        if hdr is not None:
            stretch = qt_enum(QHeaderView, "ResizeMode.Stretch", "Stretch")
            resize_contents = qt_enum(QHeaderView, "ResizeMode.ResizeToContents", "ResizeToContents")
            if resize_contents is not None:
                hdr.setSectionResizeMode(0, resize_contents)
                hdr.setSectionResizeMode(1, resize_contents)
                hdr.setSectionResizeMode(4, resize_contents)
            if stretch is not None:
                hdr.setSectionResizeMode(3, stretch)
        root.addWidget(self._table, 1)

        abar = QHBoxLayout()
        btn_add_svc = QPushButton("+ Add OGC / STAC / Tile Service...", self)
        btn_add_svc.clicked.connect(self._on_quick_add_service)
        btn_en_sel = QPushButton("Enable Visible", self)
        btn_en_sel.clicked.connect(lambda: self._set_visible_enabled(True))
        btn_dis_all = QPushButton("Disable All", self)
        btn_dis_all.clicked.connect(self._disable_all)
        abar.addWidget(btn_add_svc)
        abar.addWidget(btn_en_sel)
        abar.addWidget(btn_dis_all)
        abar.addStretch(1)
        root.addLayout(abar)

        foot = QHBoxLayout()
        self._lbl_count = QLabel("", self)
        foot.addWidget(self._lbl_count)
        foot.addStretch(1)
        btn_cancel = QPushButton("Cancel", self)
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Save & Apply", self)
        btn_save.setProperty("accent", True)
        btn_save.clicked.connect(self._on_save)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_save)
        root.addLayout(foot)

        self._reload_from_qgis(force_refresh=True)

    def _reload_from_qgis(self, force_refresh: bool = False) -> None:
        self._sync_table_into_policies()
        self._entries = self._store.list_merged_connections(force_refresh=force_refresh)
        for e in self._entries:
            if e.key not in self._policies:
                self._policies[e.key] = (bool(e.enabled), bool(e.writable and e.supports_write))
        self._render_table()

    def _sync_table_into_policies(self) -> None:
        for row in range(self._table.rowCount()):
            name_it = self._table.item(row, 2)
            if name_it is None:
                continue
            ckey = str(name_it.data(256) or "")
            if not ckey:
                continue
            chk_wrap = self._table.cellWidget(row, 0)
            chk = chk_wrap.property("chk_widget") if chk_wrap is not None else None
            cb = self._table.cellWidget(row, 4)
            en = bool(chk.isChecked()) if isinstance(chk, QCheckBox) else False
            wr = bool(cb.currentData()) if isinstance(cb, QComboBox) else False
            self._policies[ckey] = (en, wr)

    def _render_table(self) -> None:
        self._sync_table_into_policies()
        fam_filter = str(self._cb_provider.currentData() or "").strip().lower()
        q = self._ed_search.text().strip().lower()

        self._table.setRowCount(0)
        align_center = qt_enum(Qt, "AlignmentFlag.AlignCenter", "AlignCenter")
        no_edit = qt_enum(Qt, "ItemFlag.ItemIsSelectable", "ItemIsSelectable")
        item_enabled = qt_enum(Qt, "ItemFlag.ItemIsEnabled", "ItemIsEnabled")

        for entry in self._entries:
            if fam_filter and entry.provider != fam_filter:
                continue
            if q and q not in entry.name.lower() and q not in entry.endpoint_summary.lower() and q not in entry.provider_label.lower():
                continue

            row = self._table.rowCount()
            self._table.insertRow(row)
            en, wr = self._policies.get(entry.key, (entry.enabled, entry.writable))

            chk_wrap = QWidget(self._table)
            chk_lay = QHBoxLayout(chk_wrap)
            chk_lay.setContentsMargins(6, 2, 6, 2)
            if align_center is not None:
                chk_lay.setAlignment(align_center)
            chk = QCheckBox(chk_wrap)
            chk.setChecked(en)
            chk.toggled.connect(self._update_summary_label)
            chk_lay.addWidget(chk)
            chk_wrap.setProperty("chk_widget", chk)
            self._table.setCellWidget(row, 0, chk_wrap)

            fam_it = QTableWidgetItem(entry.provider_label)
            name_it = QTableWidgetItem(entry.name)
            name_it.setData(256, entry.key)
            ep_txt = entry.endpoint_summary or "(QGIS managed connection)"
            if entry.authcfg:
                ep_txt = f"[authcfg:{entry.authcfg}] {ep_txt}"
            ep_it = QTableWidgetItem(ep_txt)

            if no_edit is not None and item_enabled is not None:
                for it in (fam_it, name_it, ep_it):
                    it.setFlags(no_edit | item_enabled)

            self._table.setItem(row, 1, fam_it)
            self._table.setItem(row, 2, name_it)
            self._table.setItem(row, 3, ep_it)

            cb = QComboBox(self._table)
            cb.addItem("Read-Only", False)
            if entry.supports_write:
                cb.addItem("Read & Write", True)
                cb.setCurrentIndex(1 if wr else 0)
            else:
                cb.setEnabled(False)
            self._table.setCellWidget(row, 4, cb)

        self._update_summary_label()

    def _update_summary_label(self) -> None:
        self._sync_table_into_policies()
        total = len(self._entries)
        active = sum(1 for e in self._entries if self._policies.get(e.key, (False, False))[0])
        if total == 0:
            self._lbl_count.setText(
                "0 QGIS Browser connections found yet. Add connections in QGIS Browser (PostgreSQL, WMS, STAC, etc.) or click '+ Add OGC / STAC / Tile Service...'."
            )
        else:
            self._lbl_count.setText(f"{active} active for AI of {total} discovered QGIS Browser connection(s)")

    def _set_visible_enabled(self, state: bool) -> None:
        for row in range(self._table.rowCount()):
            chk_wrap = self._table.cellWidget(row, 0)
            chk = chk_wrap.property("chk_widget") if chk_wrap is not None else None
            if isinstance(chk, QCheckBox):
                chk.setChecked(state)
        self._update_summary_label()

    def _disable_all(self) -> None:
        for k, (_en, wr) in list(self._policies.items()):
            self._policies[k] = (False, wr)
        self._render_table()

    def _on_quick_add_service(self) -> None:
        dlg = QuickRegisterServiceDialog(self)
        if exec_dialog(dlg) and dlg.created_key:
            self._policies[dlg.created_key] = (True, False)
            self._reload_from_qgis(force_refresh=True)

    def _on_save(self) -> None:
        self._sync_table_into_policies()
        merged = {
            k: {"enabled": bool(en), "writable": bool(wr)}
            for k, (en, wr) in self._policies.items()
        }
        self._store.save_policies(merged)
        self.accept()
