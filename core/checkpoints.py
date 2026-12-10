# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Project Checkpoint & One-Click Undo Manager for Geo Copilot.

Captures lightweight `.qgz` project snapshots (and optional backed-up file copies)
before mutating agent runs so the user can revert any change in one click on Windows, macOS, and Linux.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .compat import detach_locked_canvas_layers, release_qgis_handle


@dataclass
class CheckpointRecord:
    id: str
    label: str
    created_at: float
    qgz_snapshot_path: str
    original_project_path: str
    layer_ids_before: list[str]


class CheckpointManager:
    MAX_CHECKPOINTS = 12

    def __init__(self) -> None:
        self._root = os.path.join(tempfile.gettempdir(), f"geo_copilot_ckpts_{os.getpid()}")
        os.makedirs(self._root, exist_ok=True)
        self._items: list[CheckpointRecord] = []

    def list_checkpoints(self) -> list[CheckpointRecord]:
        return list(reversed(self._items))

    def capture(self, label: str = "Before AI action") -> CheckpointRecord | None:
        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            if proj is None:
                return None
            cid = f"ckpt-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            snap_dir = os.path.join(self._root, cid)
            os.makedirs(snap_dir, exist_ok=True)
            snap_qgz = os.path.join(snap_dir, "snapshot.qgz")

            orig_file = str(proj.fileName() or "")
            was_dirty = proj.isDirty()
            layer_ids = list(proj.mapLayers().keys())

            proj.write(snap_qgz)
            if orig_file != snap_qgz:
                proj.setFileName(orig_file)
            proj.setDirty(was_dirty)

            rec = CheckpointRecord(
                id=cid,
                label=str(label or "Before AI action")[:80],
                created_at=time.time(),
                qgz_snapshot_path=snap_qgz,
                original_project_path=orig_file,
                layer_ids_before=layer_ids,
            )
            self._items.append(rec)
            if len(self._items) > self.MAX_CHECKPOINTS:
                oldest = self._items.pop(0)
                old_dir = os.path.dirname(oldest.qgz_snapshot_path)
                if os.path.isdir(old_dir):
                    shutil.rmtree(old_dir, ignore_errors=True)
            return rec
        except Exception:
            return None

    def restore(self, checkpoint_id: str = "") -> tuple[bool, str]:
        if not self._items:
            return (False, "No checkpoints captured in this session yet.")
        target = None
        if checkpoint_id:
            target = next((c for c in self._items if c.id == checkpoint_id), None)
        else:
            target = self._items[-1]
        if target is None or not os.path.isfile(target.qgz_snapshot_path):
            return (False, "Checkpoint snapshot file is no longer available.")

        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            detach_locked_canvas_layers([])
            release_qgis_handle()
            ok = proj.read(target.qgz_snapshot_path)
            if not ok:
                return (False, "QGIS failed to read checkpoint snapshot.")
            proj.setFileName(target.original_project_path)
            return (True, f"Restored project checkpoint: {target.label}")
        except Exception as exc:
            return (False, f"Restore failed: {exc}")
