# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Connected Folders Manager & Cross-Platform Security Boundary for Geo Copilot.

Supports Windows drive letters (`C:\\...`, `D:\\...`), Windows UNC shares (`\\\\NAS\\GIS\\...`),
macOS, and Linux, while strictly blocking access outside active Connected Folders and
protecting credential/keychain/dotenv files even inside connected directories.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from .compat import IS_WINDOWS, expand_clean_path, is_subpath, norm_path_key
from .settings import SettingsStore

_SENSITIVE_FILENAMES = frozenset({
    ".env", ".env.local", ".env.production", ".env.development",
    ".netrc", "_netrc", ".pgpass", "pgpass.conf",
    "id_rsa", "id_ed25519", "id_ecdsa", "credentials.json",
    "qgis-auth.db",
})
_SENSITIVE_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
_SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".azure", ".gcloud"})


def is_sensitive_path(path: str) -> str | None:
    """Returns a denial reason if `path` points to a secret, credential, or system directory."""
    clean = expand_clean_path(path)
    if not clean:
        return "Empty path."
    parts = [p.lower() for p in clean.replace("\\", "/").split("/") if p]
    base = parts[-1] if parts else ""
    if base in _SENSITIVE_FILENAMES or base.startswith(".env."):
        return f"Credential/environment file '{base}' is protected and never accessible to AI tools."
    _, ext = os.path.splitext(base)
    if ext.lower() in _SENSITIVE_EXTENSIONS:
        return f"Private key/certificate file '{base}' is protected."
    for seg in parts:
        if seg in _SENSITIVE_DIR_NAMES:
            return f"Credential directory '{seg}' is protected."

    if IS_WINDOWS:
        for env_k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)"):
            sys_dir = os.environ.get(env_k, "")
            if sys_dir and is_subpath(clean, sys_dir):
                return f"Windows system directory '{sys_dir}' cannot be mounted."
    else:
        for sys_p in ("/etc", "/private/etc", "/root", "/proc", "/sys", "/dev"):
            if clean == sys_p or clean.startswith(sys_p + "/"):
                return f"System directory '{sys_p}' cannot be mounted."
    return None


def is_folder_too_broad(folder_path: str) -> bool:
    """Rejects filesystem roots (`/`, `C:\\`) or the entire user home directory (`~`)."""
    clean = expand_clean_path(folder_path)
    if not clean:
        return True
    drive, tail = os.path.splitdrive(clean)
    if tail in ("", "/", "\\"):
        return True
    home = expand_clean_path("~")
    if home and norm_path_key(clean) == norm_path_key(home):
        return True
    return False


def validate_candidate_folder(folder_path: str) -> str | None:
    clean = expand_clean_path(folder_path)
    if not clean:
        return "Folder path cannot be empty."
    if not os.path.isdir(clean):
        return f"Folder does not exist: {clean}"
    if is_folder_too_broad(clean):
        return f"Folder '{clean}' is too broad (drive root or entire user home). Choose a specific project or data folder."
    sens = is_sensitive_path(clean)
    if sens:
        return sens
    return None


@dataclass
class ConnectedFolder:
    id: str
    path: str
    label: str = ""
    enabled: bool = True
    writable: bool = True

    def __post_init__(self) -> None:
        cid = "".join(c for c in str(self.id or "").strip().lower() if c.isalnum() or c in ("-", "_"))
        self.id = cid[:48] or f"dir-{uuid.uuid4().hex[:8]}"
        self.path = expand_clean_path(self.path) if self.path else ""
        default_lbl = os.path.basename(self.path.rstrip("/\\")) or self.path
        self.label = str(self.label or default_lbl).strip()[:80] or "Workspace"
        self.enabled = bool(self.enabled)
        self.writable = bool(self.writable)

    @property
    def exists(self) -> bool:
        return bool(self.path) and os.path.isdir(self.path)

    @property
    def mode_label(self) -> str:
        return "Read & Write" if self.writable else "Read-Only"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ConnectedFolder:
        return cls(
            id=str(raw.get("id") or f"dir-{uuid.uuid4().hex[:8]}"),
            path=str(raw.get("path") or ""),
            label=str(raw.get("label") or ""),
            enabled=bool(raw.get("enabled", True)),
            writable=bool(raw.get("writable", True)),
        )


class ConnectedFolderStore:
    STORAGE_KEY = "connected_folders_json"

    def __init__(self, settings: SettingsStore | None = None) -> None:
        self._settings = settings or SettingsStore()

    def list_folders(self) -> list[ConnectedFolder]:
        raw = str(self._settings.get(self.STORAGE_KEY, "") or "").strip()
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(items, list):
            return []
        out: list[ConnectedFolder] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            cf = ConnectedFolder.from_dict(item)
            if not cf.path:
                continue
            k = norm_path_key(cf.path)
            if k in seen:
                continue
            seen.add(k)
            out.append(cf)
        return out

    def save_folders(self, folders: list[ConnectedFolder]) -> None:
        dedup: list[ConnectedFolder] = []
        seen: set[str] = set()
        for cf in folders:
            if not cf.path:
                continue
            k = norm_path_key(cf.path)
            if k in seen:
                continue
            seen.add(k)
            dedup.append(cf)
        self._settings.set(self.STORAGE_KEY, json.dumps([f.to_dict() for f in dedup], ensure_ascii=False))

    def active_folders(self) -> list[ConnectedFolder]:
        return [f for f in self.list_folders() if f.enabled and f.exists]

    def upsert_folder(
        self,
        path: str,
        *,
        label: str = "",
        enabled: bool = True,
        writable: bool = True,
        folder_id: str = "",
    ) -> ConnectedFolder:
        err = validate_candidate_folder(path)
        if err:
            raise ValueError(err)
        clean_p = expand_clean_path(path)
        key = norm_path_key(clean_p)
        folders = self.list_folders()
        updated: ConnectedFolder | None = None

        for idx, ex in enumerate(folders):
            if (folder_id and ex.id == folder_id) or norm_path_key(ex.path) == key:
                updated = ConnectedFolder(
                    id=ex.id,
                    path=clean_p,
                    label=label or ex.label,
                    enabled=enabled,
                    writable=writable,
                )
                folders[idx] = updated
                break

        if updated is None:
            updated = ConnectedFolder(
                id=folder_id or f"dir-{uuid.uuid4().hex[:8]}",
                path=clean_p,
                label=label,
                enabled=enabled,
                writable=writable,
            )
            folders.append(updated)

        self.save_folders(folders)
        return updated

    def set_enabled(self, folder_id: str, enabled: bool) -> bool:
        folders = self.list_folders()
        for cf in folders:
            if cf.id == folder_id:
                cf.enabled = bool(enabled)
                self.save_folders(folders)
                return True
        return False

    def remove_folder(self, folder_id: str) -> bool:
        folders = self.list_folders()
        kept = [cf for cf in folders if cf.id != folder_id]
        if len(kept) == len(folders):
            return False
        self.save_folders(kept)
        return True


def resolve_in_connected_folders(
    raw_path: str,
    *,
    require_write: bool = False,
    settings: SettingsStore | None = None,
) -> tuple[str, ConnectedFolder | None, str | None]:
    """
    Validates that `raw_path` resolves strictly inside an active Connected Folder
    (safe across Windows drives, UNCs, symlinks, and non-existent new output filenames).
    """
    store = ConnectedFolderStore(settings)
    active = store.active_folders()
    if not active:
        return (
            "",
            None,
            "No active Connected Folders. Click 'Folders' on the Geo Copilot start screen (or inside the '+' menu) to connect and enable a folder first.",
        )

    text = str(raw_path or "").strip()
    if "\x00" in text:
        return ("", None, "Invalid path containing null byte.")

    if not text:
        if len(active) == 1:
            target = active[0].path
        else:
            return ("", None, "Multiple Connected Folders are active; specify the folder label or path.")
    else:
        exp = expand_clean_path(text)
        drive, _ = os.path.splitdrive(exp)
        if os.path.isabs(exp) or drive or text.startswith("\\\\"):
            target = exp
        else:
            parts = text.replace("\\", "/").split("/", 1)
            head_low = parts[0].strip().lower()
            by_lbl = [
                cf for cf in active
                if cf.label.lower() == head_low or os.path.basename(cf.path.rstrip("/\\")).lower() == head_low
            ]
            if len(by_lbl) == 1:
                tail = parts[1] if len(parts) > 1 else ""
                target = os.path.normpath(os.path.join(by_lbl[0].path, tail))
            elif len(active) == 1:
                target = os.path.normpath(os.path.join(active[0].path, text))
            else:
                cands = [
                    os.path.normpath(os.path.join(cf.path, text))
                    for cf in active
                    if os.path.exists(os.path.join(cf.path, text))
                ]
                if len(cands) == 1:
                    target = cands[0]
                else:
                    return ("", None, f"Relative path '{text}' is ambiguous across {len(active)} active Connected Folders.")

    # Resolve realpath on existing ancestor so symlinks/junctions cannot escape boundary
    probe = target
    missing_tail: list[str] = []
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        missing_tail.append(os.path.basename(probe))
        probe = parent
    real_base = os.path.realpath(probe) if (probe and os.path.exists(probe)) else target
    real_target = os.path.normpath(os.path.join(real_base, *reversed(missing_tail))) if missing_tail else real_base

    best_cf: ConnectedFolder | None = None
    best_len = -1
    for cf in active:
        if is_subpath(real_target, cf.path):
            r_len = len(norm_path_key(cf.path))
            if r_len > best_len:
                best_cf = cf
                best_len = r_len

    if best_cf is None:
        allowed = ", ".join(f"{cf.label} ({cf.path})" for cf in active)
        return ("", None, f"Access denied: '{target}' is outside active Connected Folders. Active folders: {allowed}")

    sens = is_sensitive_path(real_target)
    if sens:
        return ("", best_cf, f"Access denied: {sens}")

    if require_write and not best_cf.writable:
        return (
            "",
            best_cf,
            f"Connected Folder '{best_cf.label}' ({best_cf.path}) is set to Read-Only. Switch it to 'Read & Write' in Folders to write files there.",
        )

    return (real_target, best_cf, None)


def format_connected_folders_prompt(settings: SettingsStore | None = None) -> str:
    store = ConnectedFolderStore(settings)
    all_f = store.list_folders()
    active = [f for f in all_f if f.enabled and f.exists]
    inactive_n = len(all_f) - len(active)
    if not active:
        note = f" ({inactive_n} saved folder(s) currently disabled)" if inactive_n > 0 else ""
        return (
            f"\n\n<connected_folders status=\"none\">\n"
            f"No active Connected Folders are mounted{note}. You cannot access local disk folders outside active Connected Folders. "
            "Ask the user to click 'Folders' on the start screen (or inside the '+' menu) to connect and enable a folder.\n"
            "</connected_folders>"
        )

    lines = ["\n\n<connected_folders status=\"active\">"]
    lines.append("You have direct local workspace access ONLY to these active user-connected folders:")
    for cf in active:
        tag = "read-write" if cf.writable else "read-only"
        lines.append(f"- [{tag}] {cf.label}: {cf.path}")
    lines.append(
        "Use `workspace_list_folder`, `workspace_read_file`, `workspace_search_text`, `workspace_load_to_canvas`, "
        "`workspace_write_file`, `workspace_manage_files`, and `workspace_export_to_folder` (or `export_ogc_geopackage_bundle`) "
        "strictly inside these folders."
    )
    lines.append("</connected_folders>")
    return "\n".join(lines)
