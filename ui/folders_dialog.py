# SPDX-License-Identifier: GPL-2.0-or-later
"""
Connected Folders Governance Dialog (`ui/folders_dialog.py`).

Lets the user mount, enable/disable, and toggle `Read & Write` vs `Read-Only` access
for specific local or network GIS project directories on Windows (`C:\\...`, `\\\\NAS\\...`), macOS, and Linux.
"""

from __future__ import annotations

import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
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

from ..core.compat import qt_enum
from ..core.connected_folders import ConnectedFolder, ConnectedFolderStore, validate_candidate_folder
from ..core.settings import SettingsStore


class ConnectedFoldersDialog(QDialog):
    """Modal manager for Connected Workspace Folders."""

    def __init__(self, settings: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Geo Copilot — Connected Workspace Folders")
        self.resize(740, 440)
        self._store = ConnectedFolderStore(settings)
        self._folders: list[ConnectedFolder] = [
            ConnectedFolder.from_dict(f.to_dict()) for f in self._store.list_folders()
        ]

        root = QVBoxLayout(self)
        intro = QLabel(
            "Grant Geo Copilot direct local file access ONLY to active Connected Folders below.\n"
            "• Check 'Active' to allow AI tools to inspect, load, or export GeoPackages/rasters/scripts in that folder.\n"
            "• Uncheck 'Active' at any time to disconnect a folder immediately without losing it from your list."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self._table = QTableWidget(0, 4, self)
        self._table.setHorizontalHeaderLabels(["Active", "Label", "Folder Path", "Access Mode"])
        sel_rows = qt_enum(QAbstractItemView, "SelectionBehavior.SelectRows", "SelectRows")
        if sel_rows is not None:
            self._table.setSelectionBehavior(sel_rows)
        hdr = self._table.horizontalHeader()
        if hdr is not None:
            stretch = qt_enum(QHeaderView, "ResizeMode.Stretch", "Stretch")
            resize_contents = qt_enum(QHeaderView, "ResizeMode.ResizeToContents", "ResizeToContents")
            if resize_contents is not None:
                hdr.setSectionResizeMode(0, resize_contents)
                hdr.setSectionResizeMode(3, resize_contents)
            if stretch is not None:
                hdr.setSectionResizeMode(2, stretch)
        root.addWidget(self._table, 1)

        actions = QHBoxLayout()
        btn_add = QPushButton("+ Add Folder...", self)
        btn_add.clicked.connect(self._on_add_folder)
        btn_enable_all = QPushButton("Enable All", self)
        btn_enable_all.clicked.connect(lambda: self._set_all_enabled(True))
        btn_disable_all = QPushButton("Disable All", self)
        btn_disable_all.clicked.connect(lambda: self._set_all_enabled(False))
        btn_remove = QPushButton("Remove Selected", self)
        btn_remove.clicked.connect(self._on_remove_selected)

        actions.addWidget(btn_add)
        actions.addWidget(btn_enable_all)
        actions.addWidget(btn_disable_all)
        actions.addWidget(btn_remove)
        actions.addStretch(1)
        root.addLayout(actions)

        foot = QHBoxLayout()
        self._lbl_summary = QLabel("", self)
        foot.addWidget(self._lbl_summary)
        foot.addStretch(1)
        btn_cancel = QPushButton("Cancel", self)
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Save & Apply", self)
        btn_save.setProperty("accent", True)
        btn_save.clicked.connect(self._on_save)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_save)
        root.addLayout(foot)

        self._populate_table()

    def _populate_table(self) -> None:
        self._table.setRowCount(0)
        align_center = qt_enum(Qt, "AlignmentFlag.AlignCenter", "AlignCenter")
        no_edit = qt_enum(Qt, "ItemFlag.ItemIsSelectable", "ItemIsSelectable")
        item_enabled = qt_enum(Qt, "ItemFlag.ItemIsEnabled", "ItemIsEnabled")

        for idx, cf in enumerate(self._folders):
            self._table.insertRow(idx)

            chk_wrap = QWidget(self._table)
            chk_lay = QHBoxLayout(chk_wrap)
            chk_lay.setContentsMargins(6, 2, 6, 2)
            if align_center is not None:
                chk_lay.setAlignment(align_center)
            chk = QCheckBox(chk_wrap)
            chk.setChecked(cf.enabled)
            chk.toggled.connect(self._update_summary)
            chk_lay.addWidget(chk)
            self._table.setCellWidget(idx, 0, chk_wrap)
            chk_wrap.setProperty("chk_widget", chk)

            ed_lbl = QLineEdit(cf.label, self._table)
            self._table.setCellWidget(idx, 1, ed_lbl)

            disp_path = cf.path if cf.exists else f"[Missing] {cf.path}"
            path_item = QTableWidgetItem(disp_path)
            path_item.setData(256, cf.id)
            path_item.setData(257, cf.path)
            if no_edit is not None and item_enabled is not None:
                path_item.setFlags(no_edit | item_enabled)
            self._table.setItem(idx, 2, path_item)

            cb_mode = QComboBox(self._table)
            cb_mode.addItem("Read & Write", True)
            cb_mode.addItem("Read-Only", False)
            cb_mode.setCurrentIndex(0 if cf.writable else 1)
            self._table.setCellWidget(idx, 3, cb_mode)

        self._update_summary()

    def _collect_rows(self) -> list[ConnectedFolder]:
        out: list[ConnectedFolder] = []
        for row in range(self._table.rowCount()):
            chk_wrap = self._table.cellWidget(row, 0)
            chk = chk_wrap.property("chk_widget") if chk_wrap is not None else None
            ed_lbl = self._table.cellWidget(row, 1)
            p_item = self._table.item(row, 2)
            cb_mode = self._table.cellWidget(row, 3)
            if p_item is None:
                continue
            fid = str(p_item.data(256) or "")
            raw_p = str(p_item.data(257) or "")
            lbl = ed_lbl.text().strip() if isinstance(ed_lbl, QLineEdit) else ""
            en = bool(chk.isChecked()) if isinstance(chk, QCheckBox) else True
            wr = bool(cb_mode.currentData()) if isinstance(cb_mode, QComboBox) else True
            out.append(ConnectedFolder(id=fid, path=raw_p, label=lbl, enabled=en, writable=wr))
        return out

    def _update_summary(self) -> None:
        rows = self._collect_rows()
        act = sum(1 for r in rows if r.enabled and r.exists)
        self._lbl_summary.setText(f"{act} active of {len(rows)} connected folder(s)")

    def _on_add_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select GIS Project or Data Folder to Connect")
        if not chosen:
            return
        err = validate_candidate_folder(chosen)
        if err:
            QMessageBox.warning(self, "Cannot Connect Folder", err)
            return
        self._folders = self._collect_rows()
        norm_new = os.path.normcase(os.path.normpath(chosen))
        for existing in self._folders:
            if os.path.normcase(os.path.normpath(existing.path)) == norm_new:
                existing.enabled = True
                self._populate_table()
                return
        self._folders.append(
            ConnectedFolder(
                id="",
                path=chosen,
                label=os.path.basename(chosen.rstrip("/\\")) or chosen,
                enabled=True,
                writable=True,
            )
        )
        self._populate_table()

    def _set_all_enabled(self, state: bool) -> None:
        self._folders = self._collect_rows()
        for cf in self._folders:
            cf.enabled = state
        self._populate_table()

    def _on_remove_selected(self) -> None:
        self._folders = self._collect_rows()
        sel_rows = sorted({idx.row() for idx in self._table.selectedIndexes()}, reverse=True)
        if not sel_rows:
            return
        for r in sel_rows:
            if 0 <= r < len(self._folders):
                self._folders.pop(r)
        self._populate_table()

    def _on_save(self) -> None:
        self._store.save_folders(self._collect_rows())
        self.accept()
