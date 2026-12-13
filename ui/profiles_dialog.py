# SPDX-License-Identifier: GPL-2.0-or-later
"""
Top Provider Bar (`[● Profile Selector] [Image Vision] [API Profiles]`) and
Multi-Provider API Profile Configuration Dialog (`ui/profiles_dialog.py`).

Uses `open_url_with_qgis_net` so Windows Root Certificate Store, QGIS AuthManager CAs,
and QGIS Proxy settings work out of the box when fetching `/models` or testing endpoints.
"""

from __future__ import annotations

import logging

import json
import threading
import urllib.error
import urllib.request
import uuid

from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import capture_qgis_net_config, exec_dialog, open_url_with_qgis_net, qt_enum
from ..core.profiles import ProviderProfile, default_provider_profiles, scrub_secrets, validate_base_url
from ..core.settings import SettingsStore


class ProviderBar(QFrame):
    """
    Streamlined top bar:
    `[● Profile Dropdown]  [☑ Image Vision]  [API Profiles]`
    (No redundant Folders button here — `Folders` and `Data` live on the start screen and `+` menu.)
    """

    profile_changed = pyqtSignal(str)
    profiles_updated = pyqtSignal()

    def __init__(self, settings: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ProviderBar")
        self._settings = settings
        self._updating = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        self._status_dot = QLabel("●", self)
        self._status_dot.setToolTip("Profile readiness status")
        layout.addWidget(self._status_dot)

        self._combo = QComboBox(self)
        self._combo.setMinimumWidth(140)
        self._combo.currentIndexChanged.connect(self._on_combo_changed)
        layout.addWidget(self._combo, 1)

        self._vision_chk = QCheckBox("Image Vision", self)
        self._vision_chk.setToolTip(
            "When enabled, map renders and image attachments are sent visually.\n"
            "When off (e.g. text-only cheap/local models), Geo Copilot automatically runs Symbolic Cartographic QA (~80 tokens)."
        )
        self._vision_chk.toggled.connect(self._on_vision_toggled)
        layout.addWidget(self._vision_chk)

        self._btn_manage = QPushButton("API Profiles", self)
        self._btn_manage.clicked.connect(self.open_profiles_dialog)
        layout.addWidget(self._btn_manage)

        self.refresh()

    def refresh(self) -> None:
        self._updating = True
        try:
            self._combo.clear()
            profiles = self._settings.provider_profiles
            active_id = self._settings.active_profile_id
            active_idx = 0
            for idx, p in enumerate(profiles):
                label = f"{p.name} · {p.model}" if p.model else p.name
                self._combo.addItem(label, p.id)
                if p.id == active_id:
                    active_idx = idx
            if profiles:
                self._combo.setCurrentIndex(active_idx)
            cur = self._settings.active_profile()
            self._vision_chk.setChecked(bool(cur.supports_vision))
            color = "#22C55E" if cur.is_ready else "#F59E0B"
            self._status_dot.setStyleSheet(f"color: {color}; font-size: 13px;")
            self._status_dot.setToolTip(
                f"Ready: {cur.name} ({cur.model})"
                if cur.is_ready
                else f"Needs API Key / Model: click 'API Profiles' to configure '{cur.name}'"
            )
        finally:
            self._updating = False

    def _on_combo_changed(self, idx: int) -> None:
        if self._updating or idx < 0:
            return
        pid = str(self._combo.itemData(idx) or "")
        if pid:
            self._settings.active_profile_id = pid
            self.refresh()
            self.profile_changed.emit(pid)

    def _on_vision_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        prof = self._settings.active_profile()
        prof.supports_vision = bool(checked)
        self._settings.upsert_profile(prof, set_active=True)
        self.profiles_updated.emit()

    def open_profiles_dialog(self) -> None:
        dlg = ProviderProfilesDialog(self._settings, self)
        if exec_dialog(dlg):
            self.refresh()
            self.profiles_updated.emit()


class ProviderProfilesDialog(QDialog):
    """Full CRUD dialog for OpenRouter, Google Gemini, OpenAI, Local Ollama/vLLM, and Custom endpoints."""

    _async_result = pyqtSignal(str, object)

    def __init__(self, settings: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Geo Copilot — AI Provider Profiles & Custom Instructions")
        self.resize(760, 520)
        self._settings = settings
        self._profiles: list[ProviderProfile] = [
            ProviderProfile.from_dict(p.to_dict()) for p in settings.provider_profiles
        ]
        self._current_id: str = settings.active_profile_id
        self._loading = False

        root = QVBoxLayout(self)
        body = QHBoxLayout()
        root.addLayout(body, 1)

        # Left column: profile list + Add / Preset / Delete
        left = QVBoxLayout()
        left.addWidget(QLabel("Saved Profiles:"))
        self._list = QListWidget(self)
        self._list.currentRowChanged.connect(self._on_row_selected)
        left.addWidget(self._list, 1)

        row_btns = QHBoxLayout()
        btn_new = QPushButton("+ New", self)
        btn_new.clicked.connect(self._add_profile)
        btn_reset = QPushButton("+ Presets", self)
        btn_reset.clicked.connect(self._add_missing_presets)
        btn_del = QPushButton("Delete", self)
        btn_del.clicked.connect(self._delete_current)
        row_btns.addWidget(btn_new)
        row_btns.addWidget(btn_reset)
        row_btns.addWidget(btn_del)
        left.addLayout(row_btns)
        body.addLayout(left, 1)

        # Right column: profile fields
        right = QVBoxLayout()
        form = QFormLayout()

        self._ed_name = QLineEdit(self)
        self._ed_name.textEdited.connect(self._sync_current_from_fields)
        form.addRow("Profile Name:", self._ed_name)

        self._cb_kind = QComboBox(self)
        for k, lbl in (
            ("openrouter", "OpenRouter"),
            ("gemini", "Google Gemini (OpenAI-Compatible)"),
            ("openai", "OpenAI"),
            ("local", "Local Ollama / vLLM / LM Studio"),
            ("custom", "Custom OpenAI-Compatible Endpoint"),
        ):
            self._cb_kind.addItem(lbl, k)
        self._cb_kind.currentIndexChanged.connect(self._sync_current_from_fields)
        form.addRow("Provider Type:", self._cb_kind)

        self._ed_url = QLineEdit(self)
        self._ed_url.setPlaceholderText("e.g. " + "https" + "://openrouter.ai/api/v1")
        self._ed_url.textEdited.connect(self._sync_current_from_fields)
        form.addRow("Base URL:", self._ed_url)

        key_row = QHBoxLayout()
        self._ed_key = QLineEdit(self)
        pw_mode = qt_enum(QLineEdit, "EchoMode.Password", "Password")
        if pw_mode is not None:
            self._ed_key.setEchoMode(pw_mode)
        self._ed_key.setPlaceholderText("API Key (optional for localhost Ollama/vLLM)")
        self._ed_key.textEdited.connect(self._sync_current_from_fields)
        key_row.addWidget(self._ed_key, 1)
        self._btn_show = QPushButton("Show", self)
        self._btn_show.setCheckable(True)
        self._btn_show.toggled.connect(self._toggle_key_echo)
        key_row.addWidget(self._btn_show)
        form.addRow("API Key:", key_row)

        model_row = QHBoxLayout()
        self._cb_model = QComboBox(self)
        self._cb_model.setEditable(True)
        self._cb_model.editTextChanged.connect(self._sync_current_from_fields)
        model_row.addWidget(self._cb_model, 1)
        btn_fetch = QPushButton("Fetch /models", self)
        btn_fetch.clicked.connect(self._fetch_models)
        model_row.addWidget(btn_fetch)
        form.addRow("Model ID:", model_row)

        flags_row = QHBoxLayout()
        self._chk_vision = QCheckBox("Supports Image Vision", self)
        self._chk_vision.toggled.connect(self._sync_current_from_fields)
        self._chk_tools = QCheckBox("Supports Function Tools", self)
        self._chk_tools.toggled.connect(self._sync_current_from_fields)
        flags_row.addWidget(self._chk_vision)
        flags_row.addWidget(self._chk_tools)
        form.addRow("Capabilities:", flags_row)

        num_row = QHBoxLayout()
        self._sp_temp = QDoubleSpinBox(self)
        self._sp_temp.setRange(0.0, 2.0)
        self._sp_temp.setSingleStep(0.05)
        self._sp_temp.valueChanged.connect(self._sync_current_from_fields)
        self._sp_max = QSpinBox(self)
        self._sp_max.setRange(0, 131072)
        self._sp_max.setSpecialValueText("Provider Default (0)")
        self._sp_max.valueChanged.connect(self._sync_current_from_fields)
        num_row.addWidget(QLabel("Temp:"))
        num_row.addWidget(self._sp_temp)
        num_row.addWidget(QLabel("Max Tokens:"))
        num_row.addWidget(self._sp_max)
        form.addRow("Sampling:", num_row)

        right.addLayout(form)

        right.addWidget(QLabel("Custom Spatial Instructions (optional — appended to system prompt):"))
        self._ed_custom = QPlainTextEdit(self)
        self._ed_custom.setPlaceholderText(
            "Example: Default to SRGI2013 / DGN95 UTM Zone 48S (EPSG:23888 or EPSG:32748) for West Java/Sumatra datasets."
        )
        self._ed_custom.setPlainText(settings.custom_instructions)
        self._ed_custom.setMaximumHeight(90)
        right.addWidget(self._ed_custom)

        self._lbl_test = QLabel("", self)
        self._lbl_test.setWordWrap(True)
        right.addWidget(self._lbl_test)

        body.addLayout(right, 2)

        # Footer
        foot = QHBoxLayout()
        btn_test = QPushButton("Test Connection", self)
        btn_test.clicked.connect(self._test_connection)
        foot.addWidget(btn_test)
        foot.addStretch(1)
        btn_cancel = QPushButton("Cancel", self)
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Save & Set Active", self)
        btn_save.setProperty("accent", True)
        btn_save.clicked.connect(self._save_and_accept)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_save)
        root.addLayout(foot)

        self._closed = False
        self._async_result.connect(self._on_async_result)
        self.finished.connect(self._mark_closed)
        self._rebuild_list()

    def _toggle_key_echo(self, shown: bool) -> None:
        mode = qt_enum(QLineEdit, "EchoMode.Normal" if shown else "EchoMode.Password", "Normal" if shown else "Password")
        if mode is not None:
            self._ed_key.setEchoMode(mode)
        self._btn_show.setText("Hide" if shown else "Show")

    def _rebuild_list(self) -> None:
        self._loading = True
        try:
            self._list.clear()
            sel_row = 0
            for idx, p in enumerate(self._profiles):
                mark = "● " if p.is_ready else "○ "
                it = QListWidgetItem(f"{mark}{p.name} ({p.model or 'no model'})")
                it.setData(256, p.id)
                self._list.addItem(it)
                if p.id == self._current_id:
                    sel_row = idx
            if self._profiles:
                self._list.setCurrentRow(sel_row)
                self._populate_fields(self._profiles[sel_row])
        finally:
            self._loading = False

    def _on_row_selected(self, row: int) -> None:
        if self._loading or row < 0 or row >= len(self._profiles):
            return
        prof = self._profiles[row]
        self._current_id = prof.id
        self._populate_fields(prof)

    def _populate_fields(self, prof: ProviderProfile) -> None:
        self._loading = True
        try:
            self._ed_name.setText(prof.name)
            k_idx = max(0, self._cb_kind.findData(prof.provider_kind))
            self._cb_kind.setCurrentIndex(k_idx)
            self._ed_url.setText(prof.base_url)
            self._ed_key.setText(prof.api_key)
            self._cb_model.setEditText(prof.model)
            self._chk_vision.setChecked(bool(prof.supports_vision))
            self._chk_tools.setChecked(bool(prof.supports_tools))
            self._sp_temp.setValue(float(prof.temperature))
            self._sp_max.setValue(int(prof.max_tokens))
        finally:
            self._loading = False

    def _current_profile(self) -> ProviderProfile | None:
        row = self._list.currentRow()
        if 0 <= row < len(self._profiles):
            return self._profiles[row]
        return None

    def _sync_current_from_fields(self, *_args: object) -> None:
        if self._loading:
            return
        prof = self._current_profile()
        if prof is None:
            return
        prof.name = self._ed_name.text().strip() or "Custom Profile"
        prof.provider_kind = str(self._cb_kind.currentData() or "custom")
        prof.base_url = self._ed_url.text().strip()
        prof.api_key = self._ed_key.text().strip()
        prof.model = self._cb_model.currentText().strip()
        prof.supports_vision = self._chk_vision.isChecked()
        prof.supports_tools = self._chk_tools.isChecked()
        prof.temperature = float(self._sp_temp.value())
        prof.max_tokens = int(self._sp_max.value())
        row = self._list.currentRow()
        it = self._list.item(row)
        if it is not None:
            mark = "● " if prof.is_ready else "○ "
            it.setText(f"{mark}{prof.name} ({prof.model or 'no model'})")

    def _add_profile(self) -> None:
        https = "https" + "://"
        p = ProviderProfile(
            id=f"prof-{uuid.uuid4().hex[:8]}",
            name="New Profile",
            provider_kind="openrouter",
            base_url=f"{https}openrouter.ai/api/v1",
            model="google/gemini-2.5-flash",
        )
        self._profiles.append(p)
        self._current_id = p.id
        self._rebuild_list()

    def _add_missing_presets(self) -> None:
        existing_ids = {p.id for p in self._profiles}
        for preset in default_provider_profiles():
            if preset.id not in existing_ids:
                self._profiles.append(preset)
        self._rebuild_list()

    def _delete_current(self) -> None:
        if len(self._profiles) <= 1:
            QMessageBox.information(self, "Geo Copilot", "At least one AI profile must remain.")
            return
        row = self._list.currentRow()
        if 0 <= row < len(self._profiles):
            self._profiles.pop(row)
            self._current_id = self._profiles[0].id
            self._rebuild_list()

    def _mark_closed(self, *_args: object) -> None:
        self._closed = True

    def _on_async_result(self, kind: str, payload: object) -> None:
        if self._closed or not isinstance(payload, dict):
            return
        if kind == "models":
            if payload.get("error"):
                self._lbl_test.setText(str(payload["error"]))
                return
            ids = list(payload.get("ids") or [])
            pname = str(payload.get("profile_name") or "")
            cur_m = str(payload.get("cur_model") or "")
            if ids:
                self._loading = True
                try:
                    self._cb_model.clear()
                    self._cb_model.addItems(ids[:400])
                    self._cb_model.setEditText(cur_m or ids[0])
                finally:
                    self._loading = False
                self._sync_current_from_fields()
                self._lbl_test.setText(f"Fetched {len(ids)} models from {pname}.")
            else:
                self._lbl_test.setText("Connected, but endpoint returned an empty `/models` list.")
        elif kind == "test":
            self._lbl_test.setText(str(payload.get("msg") or ""))

    def _fetch_models(self) -> None:
        self._sync_current_from_fields()
        prof = self._current_profile()
        if prof is None:
            return
        err = validate_base_url(prof.base_url)
        if err:
            self._lbl_test.setText(f"URL Error: {err}")
            return
        snap = ProviderProfile.from_dict(prof.to_dict())
        net_cfg = capture_qgis_net_config()
        self._lbl_test.setText(f"Fetching `/models` from {snap.name}...")

        def _worker() -> None:
            req = urllib.request.Request(snap.models_url, headers=snap.build_headers(), method="GET")
            try:
                with open_url_with_qgis_net(req, timeout=20.0, net_config=net_cfg) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                items = data.get("data") if isinstance(data, dict) else []
                ids = sorted({str(x.get("id") or "").strip() for x in (items or []) if isinstance(x, dict) and x.get("id")})
                if not self._closed:
                    self._async_result.emit("models", {"ids": ids, "profile_name": snap.name, "cur_model": snap.model})
            except Exception as exc:
                if not self._closed:
                    self._async_result.emit("models", {"error": f"Fetch `/models` failed: {scrub_secrets(str(exc))}"})

        threading.Thread(target=_worker, name="geocopilot-fetch-models", daemon=True).start()

    def _test_connection(self) -> None:
        self._sync_current_from_fields()
        prof = self._current_profile()
        if prof is None:
            return
        err = validate_base_url(prof.base_url)
        if err:
            self._lbl_test.setText(f"Validation error: {err}")
            return
        if prof.requires_api_key and not prof.api_key:
            self._lbl_test.setText("Please enter an API Key before testing.")
            return
        snap = ProviderProfile.from_dict(prof.to_dict())
        net_cfg = capture_qgis_net_config()
        self._lbl_test.setText(f"Testing connection to {snap.name} ({snap.model})...")

        def _worker() -> None:
            payload = {
                "model": snap.model,
                "messages": [{"role": "user", "content": "Reply with OK"}],
                "max_tokens": 12,
                "stream": False,
            }
            req = urllib.request.Request(
                snap.chat_completions_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=snap.build_headers(),
                method="POST",
            )
            try:
                with open_url_with_qgis_net(req, timeout=25.0, net_config=net_cfg) as resp:
                    raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                reply = str((((raw.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
                msg = f"Connection OK ({snap.model}): {reply[:80] or '200 OK'}"
            except urllib.error.HTTPError as he:
                detail = ""
                try:
                    detail = he.read().decode("utf-8", errors="replace")[:220]
                except Exception:
                    logging.getLogger("geo_copilot").debug("HTTP error body read skipped in %s", __name__)
                msg = f"HTTP {he.code}: {scrub_secrets(detail or str(he.reason))}"
            except Exception as exc:
                msg = f"Connection error: {scrub_secrets(str(exc))}"
            if not self._closed:
                self._async_result.emit("test", {"msg": msg})

        threading.Thread(target=_worker, name="geocopilot-test-conn", daemon=True).start()

    def _save_and_accept(self) -> None:
        self._sync_current_from_fields()
        cur = self._current_profile()
        if cur is not None:
            err = validate_base_url(cur.base_url)
            if err:
                QMessageBox.warning(self, "Invalid Base URL", err)
                return
        self._settings.save_provider_profiles(self._profiles)
        if cur is not None:
            self._settings.active_profile_id = cur.id
        self._settings.custom_instructions = self._ed_custom.toPlainText().strip()
        self.accept()
