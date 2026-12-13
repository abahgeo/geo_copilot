# SPDX-License-Identifier: GPL-2.0-or-later
"""
GIS-Smart Connected Folder Workspace Tools (Clean-Room, Windows NTFS & Cross-Drive Hardened).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import sqlite3
import stat
import zipfile
from typing import Any

_LOG = logging.getLogger("geo_copilot")

from ..core.compat import (
    add_layer_cartographic,
    detach_locked_canvas_layers,
    is_vector_layer,
    reattach_canvas_layers,
    release_qgis_handle,
    safe_relpath,
    sanitize_windows_filename,
    sync_canvas_after_layer_load,
    to_gdal_vsi_path,
    to_sqlite_ro_uri,
)
from ..core.connected_folders import is_sensitive_path, resolve_in_connected_folders
from ..core.settings import SettingsStore
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

_SHP_SIDECARS = frozenset({".shx", ".dbf", ".prj", ".cpg", ".qpj", ".sbn", ".sbx", ".qix", ".fix"})
_RASTER_SIDECARS = frozenset({".tfw", ".wld", ".ovr", ".aux.xml", ".IMD", ".RPB"})
_VECTOR_EXTS = frozenset({".shp", ".gpkg", ".geojson", ".json", ".fgb", ".kml", ".gml", ".tab", ".mif", ".dxf", ".csv"})
_RASTER_EXTS = frozenset({".tif", ".tiff", ".img", ".asc", ".jp2", ".ecw", ".SID", ".vrt", ".nc"})
_TEXT_EXTS = frozenset({".py", ".sql", ".qml", ".sld", ".qpt", ".md", ".txt", ".json", ".geojson", ".csv", ".yaml", ".yml", ".xml", ".html", ".ini", ".prj", ".cpg"})
_MAX_TEXT_BYTES = 2 * 1024 * 1024  # 2 MB cap


def _delete_dir_tree(dir_path: str) -> None:
    """Safely deletes a verified directory inside a Connected Folder bottom-up (Windows NTFS friendly)."""
    for dp, dns, fns in os.walk(dir_path, topdown=False):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                os.chmod(fp, stat.S_IRUSR | stat.S_IWUSR)
            except OSError as exc:
                _LOG.debug("chmod owner-rw skipped before unlink: %s", exc)
            os.unlink(fp)
        for dn in dns:
            os.rmdir(os.path.join(dp, dn))
    os.rmdir(dir_path)


def _peek_gpkg_sublayers(gpkg_path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(to_sqlite_ro_uri(gpkg_path), uri=True)
        try:
            rows = conn.execute(
                "SELECT table_name, data_type, srs_id FROM gpkg_contents ORDER BY table_name LIMIT 40"
            ).fetchall()
            for tbl, dtype, srs_id in rows:
                out.append({"table": tbl, "type": dtype, "srs_id": srs_id})
        finally:
            conn.close()
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 72)
    return out


def _peek_zip_gis_members(zip_path: str) -> list[str]:
    members: list[str] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                ext = os.path.splitext(name)[1].lower()
                if ext in (".shp", ".gpkg", ".geojson", ".fgb", ".kml", ".tif", ".tiff"):
                    members.append(name)
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 85)
    return members[:30]


def _bundle_dataset_files(primary_path: str) -> list[str]:
    """Collects primary GIS file plus all companion Shapefile/raster sidecars in the same folder."""
    if os.path.isdir(primary_path):
        return [primary_path]
    folder = os.path.dirname(primary_path)
    base = os.path.basename(primary_path)
    stem, ext = os.path.splitext(base)
    ext_low = ext.lower()
    files = [primary_path]
    if ext_low in (".shp", ".tif", ".tiff") and os.path.isdir(folder):
        for fn in os.listdir(folder):
            if fn == base:
                continue
            _f_stem, f_ext = os.path.splitext(fn)
            if fn.lower().startswith(stem.lower() + ".") and (
                f_ext.lower() in _SHP_SIDECARS
                or f_ext.lower() in _RASTER_SIDECARS
                or fn.lower().endswith(".aux.xml")
            ):
                files.append(os.path.join(folder, fn))
    return files


def _list_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("folder_path") or args.get("path") or "").strip()
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.isdir(target):
        return tool_error(f"Not a directory: {target}")

    recursive = bool(args.get("recursive", False))
    pattern = str(args.get("pattern") or "").strip().lower()
    max_items = max(1, min(300, int(args.get("max_items") or 120)))

    entries: list[dict[str, Any]] = []

    def _scan_one_dir(dpath: str) -> None:
        try:
            names = sorted(os.listdir(dpath))
        except OSError:
            return
        stems_with_shp = {os.path.splitext(n)[0].lower() for n in names if n.lower().endswith(".shp")}
        stems_with_tif = {os.path.splitext(n)[0].lower() for n in names if n.lower().endswith((".tif", ".tiff"))}

        for fn in names:
            if len(entries) >= max_items:
                return
            if fn.startswith(".") or fn in ("__pycache__", "node_modules"):
                continue
            full = os.path.join(dpath, fn)
            if is_sensitive_path(full):
                continue

            rel = safe_relpath(full, cf.path if cf else dpath)
            if os.path.isdir(full):
                if fn.lower().endswith(".gdb"):
                    if not pattern or fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                        entries.append({"name": fn, "relative_path": rel, "kind": "file_geodatabase"})
                else:
                    if not pattern or fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                        entries.append({"name": fn, "relative_path": rel, "kind": "folder"})
                    if recursive:
                        _scan_one_dir(full)
                continue

            stem, ext = os.path.splitext(fn)
            ext_low = ext.lower()
            if ext_low in _SHP_SIDECARS and stem.lower() in stems_with_shp:
                continue
            if (ext_low in _RASTER_SIDECARS or fn.lower().endswith(".aux.xml")) and any(
                fn.lower().startswith(ts + ".") for ts in stems_with_tif
            ):
                continue
            if pattern and not fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                continue

            try:
                sz = os.path.getsize(full)
            except OSError:
                sz = 0

            kind = (
                "vector_dataset" if ext_low in _VECTOR_EXTS
                else ("raster_dataset" if ext_low in _RASTER_EXTS
                      else ("style" if ext_low in (".qml", ".sld")
                            else ("archive" if ext_low == ".zip" else "file")))
            )
            item: dict[str, Any] = {"name": fn, "relative_path": rel, "kind": kind, "size_bytes": sz}
            if ext_low == ".shp":
                sidecars = [os.path.basename(p) for p in _bundle_dataset_files(full) if p != full]
                item["sidecars_bundled"] = sidecars
                item["has_prj"] = any(s.lower().endswith(".prj") for s in sidecars)
            elif ext_low == ".gpkg":
                item["sublayers"] = _peek_gpkg_sublayers(full)
            elif ext_low == ".zip":
                item["gis_members"] = _peek_zip_gis_members(full)
            entries.append(item)

    _scan_one_dir(target)
    return {
        "connected_folder": cf.label if cf else "",
        "access": cf.mode_label if cf else "Read-Only",
        "folder_path": target,
        "count": len(entries),
        "items": entries,
    }


def _read_file(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("file_path") or args.get("path") or "").strip()
    if not raw_p:
        return tool_error("Provide `file_path` inside an active Connected Folder.")
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.isfile(target):
        return tool_error(f"File not found: {target}")

    ext = os.path.splitext(target)[1].lower()
    if ext == ".gpkg":
        return {"file_path": target, "kind": "geopackage", "sublayers": _peek_gpkg_sublayers(target)}
    if ext == ".zip":
        return {
            "file_path": target,
            "kind": "zip_archive",
            "gis_members": _peek_zip_gis_members(target),
            "vsi_example": to_gdal_vsi_path("vsizip", target),
        }

    sz = os.path.getsize(target)
    if sz > _MAX_TEXT_BYTES:
        return tool_error(f"File '{os.path.basename(target)}' is {sz:,} bytes (> 2 MB text read cap). Load it as a GIS layer or use `workspace_search_text`.")

    start_line = max(1, int(args.get("start_line") or 1))
    end_line = max(start_line, min(start_line + 499, int(args.get("end_line") or (start_line + 199))))

    with open(target, "r", encoding="utf-8", errors="replace") as fh:
        all_lines = fh.readlines()
    sliced = all_lines[start_line - 1 : end_line]
    numbered = "".join(f"{idx}: {line}" for idx, line in enumerate(sliced, start=start_line))
    return {
        "file_path": target,
        "connected_folder": cf.label if cf else "",
        "total_lines": len(all_lines),
        "start_line": start_line,
        "end_line": min(end_line, len(all_lines)),
        "content": numbered,
    }


def _search_text(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("folder_path") or args.get("path") or "").strip()
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    query = str(args.get("query") or "").strip()
    if not query:
        return tool_error("Search `query` cannot be empty.")

    is_regex = bool(args.get("is_regex", False))
    rx = re.compile(query, re.IGNORECASE) if is_regex else re.compile(re.escape(query), re.IGNORECASE)
    hits: list[dict[str, Any]] = []

    for dp, dns, fns in os.walk(target):
        dns[:] = [d for d in dns if not d.startswith(".") and d not in ("__pycache__", "node_modules")]
        for fn in sorted(fns):
            if len(hits) >= 60:
                break
            full = os.path.join(dp, fn)
            if is_sensitive_path(full):
                continue
            if os.path.splitext(fn)[1].lower() not in _TEXT_EXTS:
                continue
            try:
                if os.path.getsize(full) > _MAX_TEXT_BYTES:
                    continue
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    for lno, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append({
                                "file": safe_relpath(full, cf.path if cf else target),
                                "line": lno,
                                "snippet": line.strip()[:220],
                            })
                            if len(hits) >= 60:
                                break
            except OSError:
                logging.getLogger("geo_copilot").debug("Skipped item on fallback in %s:%d", __name__, 277)
                continue
    return {"query": query, "matches_count": len(hits), "matches": hits}


def _write_file(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("file_path") or args.get("path") or "").strip()
    if not raw_p:
        return tool_error("Provide `file_path` inside a Read & Write Connected Folder.")
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")
    if os.path.isdir(target):
        return tool_error(f"Target '{target}' is a directory, not a file path.")

    mode = str(args.get("mode") or "write").strip().lower()
    os.makedirs(os.path.dirname(target), exist_ok=True)

    if mode == "replace_text":
        if not os.path.isfile(target):
            return tool_error(f"Cannot replace_text: file does not exist: {target}")
        old_t = str(args.get("old_text") or "")
        new_t = str(args.get("new_text") or "")
        with open(target, "r", encoding="utf-8") as fh:
            cur = fh.read()
        if old_t not in cur:
            return tool_error("`old_text` not found in target file; read the file first with `workspace_read_file`.")
        updated = cur.replace(old_t, new_t, 1)
        tmp_p = f"{target}.tmp_{os.getpid()}"
        with open(tmp_p, "w", encoding="utf-8") as fh:
            fh.write(updated)
        os.replace(tmp_p, target)
        return {"status": "ok", "mode": "replace_text", "file_path": target, "bytes_written": len(updated.encode("utf-8"))}

    content = str(args.get("content") or "")
    if mode == "append":
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(content)
    else:
        tmp_p = f"{target}.tmp_{os.getpid()}"
        with open(tmp_p, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_p, target)

    return {"status": "ok", "mode": mode, "file_path": target, "connected_folder": cf.label if cf else ""}


def _manage_files(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    src_raw = str(args.get("source_path") or args.get("path") or "").strip()
    src, _, err = resolve_in_connected_folders(src_raw, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    if action == "mkdir":
        os.makedirs(src, exist_ok=True)
        return {"status": "ok", "action": "mkdir", "path": src}

    if not os.path.exists(src):
        return tool_error(f"Source path does not exist: {src}")

    bundled = _bundle_dataset_files(src)

    if action == "delete":
        detached = detach_locked_canvas_layers(bundled)
        try:
            release_qgis_handle()
            for p in bundled:
                if os.path.isdir(p):
                    _delete_dir_tree(p)
                elif os.path.exists(p):
                    os.unlink(p)
        finally:
            reattach_canvas_layers(detached)
        return {"status": "ok", "action": "delete", "deleted_files": [os.path.basename(p) for p in bundled]}

    dst_raw = str(args.get("destination_path") or "").strip()
    dst, _, d_err = resolve_in_connected_folders(dst_raw, require_write=True, settings=settings)
    if d_err:
        return tool_error(d_err, code="FOLDER_PERMISSION_DENIED")

    overwrite = bool(args.get("overwrite", False))
    if os.path.exists(dst) and not os.path.isdir(dst) and not overwrite:
        return tool_error(f"Destination '{dst}' already exists. Pass `overwrite=True` to replace it.")

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    dst_dir = dst if os.path.isdir(dst) else os.path.dirname(dst)
    dst_stem = os.path.splitext(os.path.basename(src))[0] if os.path.isdir(dst) else os.path.splitext(os.path.basename(dst))[0]
    src_stem = os.path.splitext(os.path.basename(src))[0]

    detached = detach_locked_canvas_layers(bundled + [dst])
    moved_files: list[str] = []
    try:
        release_qgis_handle()
        for p in bundled:
            base = os.path.basename(p)
            suffix = base[len(src_stem) :] if base.lower().startswith(src_stem.lower()) else os.path.splitext(base)[1]
            out_p = os.path.join(dst_dir, dst_stem + suffix)
            if action == "copy":
                if os.path.isdir(p):
                    shutil.copytree(p, out_p, dirs_exist_ok=overwrite)
                else:
                    shutil.copy2(p, out_p)
            elif action in ("move", "rename"):
                if overwrite and os.path.isfile(out_p):
                    os.unlink(out_p)
                shutil.move(p, out_p)
            moved_files.append(os.path.basename(out_p))
    finally:
        reattach_canvas_layers(detached)

    return {"status": "ok", "action": action, "affected_files": moved_files}


def _load_to_canvas(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    import qgis.utils
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    src_raw = str(args.get("source_path") or args.get("path") or "").strip()
    src_path, cf, err = resolve_in_connected_folders(src_raw, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.exists(src_path):
        return tool_error(f"Path not found: {src_path}")

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    recursive = bool(args.get("recursive", True))
    pattern = str(args.get("pattern") or "").strip().lower()
    auto_qml = bool(args.get("auto_apply_qml", True))
    max_layers = max(1, min(100, int(args.get("max_layers") or 40)))

    candidates: list[tuple[str, str, list[str], bool]] = []
    total_raster_bytes = 0

    def _ensure_group(parts: list[str]):
        cur = root
        for p in parts:
            if not p:
                continue
            nxt = cur.findGroup(p)
            cur = nxt if nxt is not None else cur.addGroup(p)
        return cur

    def _enqueue_file(fpath: str, grp_parts: list[str]) -> None:
        nonlocal total_raster_bytes
        if len(candidates) >= max_layers:
            return
        fn = os.path.basename(fpath)
        stem, ext = os.path.splitext(fn)
        ext_low = ext.lower()
        if pattern and not fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
            return
        if ext_low == ".gpkg":
            subs = _peek_gpkg_sublayers(fpath)
            req_subs = {s.lower() for s in (args.get("sublayers") or [])}
            for sub in subs:
                tbl = sub["table"]
                if req_subs and tbl.lower() not in req_subs:
                    continue
                is_r = str(sub.get("type") or "").lower() in ("tiles", "2d-gridded-coverage")
                candidates.append((f"{fpath}|layername={tbl}", tbl, grp_parts, is_r))
        elif ext_low == ".zip":
            for mem in _peek_zip_gis_members(fpath):
                vsi_uri = to_gdal_vsi_path("vsizip", fpath, mem)
                is_r = os.path.splitext(mem)[1].lower() in _RASTER_EXTS
                candidates.append((vsi_uri, os.path.splitext(os.path.basename(mem))[0], grp_parts, is_r))
        elif ext_low in _VECTOR_EXTS:
            candidates.append((fpath, stem, grp_parts, False))
        elif ext_low in _RASTER_EXTS:
            try:
                total_raster_bytes += os.path.getsize(fpath)
            except OSError:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 449)
            candidates.append((fpath, stem, grp_parts, True))

    top_grp = str(args.get("root_group_name") or "").strip()
    if os.path.isfile(src_path):
        _enqueue_file(src_path, [top_grp] if top_grp else [])
    else:
        root_lbl = top_grp or os.path.basename(src_path.rstrip("/\\")) or (cf.label if cf else "Workspace")
        for dp, dns, fns in os.walk(src_path):
            dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in ("__pycache__", "node_modules"))
            rel_d = safe_relpath(dp, src_path)
            rel_parts = [] if rel_d in (".", "") else [p for p in rel_d.split("/") if p]
            g_parts = [root_lbl, *rel_parts]
            for fn in sorted(fns):
                _enqueue_file(os.path.join(dp, fn), g_parts)
            if not recursive:
                break

    pause_vis = (len(candidates) > 20 or total_raster_bytes > 1024 * 1024 * 1024) and not bool(args.get("force_visible", False))
    loaded: list[dict[str, Any]] = []

    for uri, dname, g_parts, is_r in candidates[:max_layers]:
        lyr = QgsRasterLayer(uri, dname, "gdal") if is_r else QgsVectorLayer(uri, dname, "ogr")
        if not lyr.isValid():
            continue
        base_f = uri.split("|", 1)[0]
        if auto_qml and not base_f.startswith("/vsi"):
            stem_p = os.path.splitext(base_f)[0]
            if os.path.isfile(stem_p + ".qml"):
                lyr.loadNamedStyle(stem_p + ".qml")
            elif os.path.isfile(stem_p + ".sld"):
                lyr.loadSldStyle(stem_p + ".sld")

        grp = _ensure_group(g_parts)
        node = add_layer_cartographic(proj, lyr, target_group=grp)
        if pause_vis and node is not None:
            node.setItemVisibilityChecked(False)
        loaded.append({"name": lyr.name(), "id": lyr.id(), "crs": lyr.crs().authid(), "group": "/".join(g_parts)})

    canvas_sync = {"refreshed": False, "zoomed": False}
    if loaded:
        first_lyr = proj.mapLayer(loaded[0]["id"])
        if first_lyr is not None:
            canvas_sync = sync_canvas_after_layer_load(
                first_lyr,
                zoom_if_needed=True,
                force_zoom=bool(args.get("zoom_to_loaded", True)),
            )

    return {
        "status": "ok",
        "loaded_count": len(loaded),
        "visibility_paused_for_performance": pause_vis,
        "layers": loaded,
        "canvas_sync": canvas_sync,
    }


def _export_to_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject, QgsVectorFileWriter

    raw_out = str(args.get("output_path") or args.get("path") or "").strip()
    out_path, cf, err = resolve_in_connected_folders(raw_out, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    fmt = str(args.get("format") or "gpkg").strip().lower().lstrip(".")
    refs = [str(x).strip() for x in (args.get("layers") or []) if str(x).strip()]
    proj = QgsProject.instance()
    layers = [resolve_qgis_layer(r) for r in refs if resolve_qgis_layer(r) is not None] if refs else [
        l for l in proj.mapLayers().values() if is_vector_layer(l)
    ]
    if not layers:
        return tool_error("No matching vector layers found to export.")

    tcrs_s = str(args.get("target_crs") or "").strip()
    tcrs = QgsCoordinateReferenceSystem(f"EPSG:{tcrs_s}" if tcrs_s.isdigit() else tcrs_s) if tcrs_s else None
    drv_map = {"gpkg": "GPKG", "geojson": "GeoJSON", "shp": "ESRI Shapefile", "fgb": "FlatGeobuf", "csv": "CSV"}
    driver = drv_map.get(fmt, "GPKG")

    is_single_gpkg = fmt == "gpkg" and (out_path.lower().endswith(".gpkg") or len(layers) > 1)
    if is_single_gpkg and not out_path.lower().endswith(".gpkg"):
        out_path = os.path.join(out_path, "exported_layers.gpkg")

    os.makedirs(os.path.dirname(out_path) if os.path.splitext(out_path)[1] else out_path, exist_ok=True)
    written: list[str] = []

    detached = detach_locked_canvas_layers([out_path])
    try:
        if is_single_gpkg and os.path.exists(out_path) and bool(args.get("overwrite", True)):
            release_qgis_handle()
            try:
                os.remove(out_path)
            except OSError:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 540)

        for idx, lyr in enumerate(layers):
            if not is_vector_layer(lyr):
                continue
            safe_name = sanitize_windows_filename(lyr.name(), fallback=f"layer_{idx+1}")
            dst_file = out_path if is_single_gpkg else (
                out_path if os.path.splitext(out_path)[1] else os.path.join(out_path, f"{safe_name}.{fmt}")
            )
            opts = QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName = driver
            opts.fileEncoding = "UTF-8"
            opts.onlySelectedFeatures = bool(args.get("selected_only", False))
            if is_single_gpkg:
                opts.layerName = safe_name.lower()
                opts.actionOnExistingFile = (
                    QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
                    if (idx > 0 and os.path.exists(dst_file))
                    else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
                )
            if tcrs is not None and tcrs.isValid() and tcrs != lyr.crs():
                opts.ct = QgsCoordinateTransform(lyr.crs(), tcrs, proj.transformContext())

            rc, msg, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, dst_file, proj.transformContext(), opts)
            if rc != QgsVectorFileWriter.WriterError.NoError:
                return tool_error(f"Export failed for '{lyr.name()}': {msg}")
            if bool(args.get("save_qml_style", True)) and not is_single_gpkg:
                lyr.saveNamedStyle(os.path.splitext(dst_file)[0] + ".qml")
            if dst_file not in written:
                written.append(dst_file)
    finally:
        reattach_canvas_layers(detached)

    return {"status": "ok", "connected_folder": cf.label if cf else "", "files_written": written}


def register_workspace_folder_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="workspace_list_folder",
        category="workspace",
        danger="read",
        description="Browse files, subfolders, atomic GIS datasets (auto-grouping Shapefile/raster sidecars), and .gpkg/.gdb/.zip sub-layers inside active Connected Folders.",
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {"type": "string", "description": "Folder path or Connected Folder label (omit if only 1 folder is active)."},
                "recursive": {"type": "boolean", "description": "Include nested subfolders (default false)."},
                "pattern": {"type": "string", "description": "Optional filename filter (e.g. 'blok', '*.shp')."},
                "max_items": {"type": "integer", "minimum": 1, "maximum": 300, "description": "Max entries (default 120)."},
            },
        },
        handler=lambda a: _list_folder(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_read_file",
        category="workspace",
        danger="read",
        description="Read line-numbered text, scripts, SQL, QML/SLD styles, Markdown, JSON, or CSV headers (<= 2 MB) or peek GeoPackage/ZIP GIS contents inside an active Connected Folder.",
        parameters={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "File path inside an active Connected Folder."},
                "start_line": {"type": "integer", "minimum": 1, "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "minimum": 1, "description": "1-indexed end line (default 200)."},
            },
            "required": ["file_path"],
        },
        handler=lambda a: _read_file(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_search_text",
        category="workspace",
        danger="read",
        description="Search literal strings or regular expressions across scripts, SQL, QML/SLD styles, Markdown, JSON, and CSV files inside active Connected Folders.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text or regex pattern."},
                "folder_path": {"type": "string", "description": "Optional target Connected Folder label or path."},
                "is_regex": {"type": "boolean", "description": "Treat query as regular expression (default false)."},
            },
            "required": ["query"],
        },
        handler=lambda a: _search_text(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_write_file",
        category="workspace",
        danger="write",
        description="Create, overwrite, append, or surgically replace text in a script, SQL, QML/SLD style, Markdown, JSON, or CSV file inside a Read & Write Connected Folder.",
        parameters={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Target file path inside a Read & Write Connected Folder."},
                "mode": {"type": "string", "enum": ["write", "append", "replace_text"], "description": "Write mode (default 'write')."},
                "content": {"type": "string", "description": "Full text for 'write' or 'append'."},
                "old_text": {"type": "string", "description": "Exact substring to replace when mode='replace_text'."},
                "new_text": {"type": "string", "description": "Replacement substring when mode='replace_text'."},
            },
            "required": ["file_path"],
        },
        handler=lambda a: _write_file(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_manage_files",
        category="workspace",
        danger="write",
        dynamic_danger=lambda a: "destructive" if str(a.get("action") or "").lower() == "delete" else "write",
        description="Create directories or copy, move, rename, or delete files/GIS datasets inside Read & Write Connected Folders with automatic Shapefile/raster sidecar bundling and Windows NTFS file-lock protection.",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["mkdir", "copy", "move", "rename", "delete"], "description": "File management operation."},
                "source_path": {"type": "string", "description": "Source path (or directory to create for 'mkdir')."},
                "destination_path": {"type": "string", "description": "Destination path for copy/move/rename."},
                "overwrite": {"type": "boolean", "description": "Overwrite destination if it exists (default false)."},
            },
            "required": ["action", "source_path"],
        },
        handler=lambda a: _manage_files(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_load_to_canvas",
        category="workspace",
        danger="write",
        description="Load a GIS dataset, .gpkg/.gdb/.zip archive, or an entire subfolder tree from an active Connected Folder onto the QGIS canvas, mirroring subfolder groups, applying .qml/.sld styles, and pausing visibility on huge batches.",
        parameters={
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Dataset or folder path inside an active Connected Folder."},
                "recursive": {"type": "boolean", "description": "Recurse subfolders as Layer Groups (default true)."},
                "pattern": {"type": "string", "description": "Optional filename filter."},
                "sublayers": {"type": "array", "items": {"type": "string"}, "description": "Optional specific table names for .gpkg."},
                "root_group_name": {"type": "string", "description": "Optional top-level Layer Group name."},
                "auto_apply_qml": {"type": "boolean", "description": "Auto-apply matching .qml/.sld style files (default true)."},
                "zoom_to_loaded": {"type": "boolean", "description": "Zoom canvas to loaded layers (default true)."},
                "force_visible": {"type": "boolean", "description": "Force initial visibility even above 20 layers / 1 GB."},
                "max_layers": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max layers to load (default 40)."},
            },
            "required": ["source_path"],
        },
        handler=lambda a: _load_to_canvas(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_export_to_folder",
        category="workspace",
        danger="write",
        description="Export one or more QGIS vector layers to a Read & Write Connected Folder (.gpkg, .geojson, .shp, .fgb, .csv) with optional CRS reprojection, .qml style sidecars, and Windows NTFS lock protection.",
        parameters={
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Destination file or folder path inside a Read & Write Connected Folder."},
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Optional list of layer names/IDs (defaults to all vector layers)."},
                "format": {"type": "string", "enum": ["gpkg", "geojson", "shp", "fgb", "csv"], "description": "Export format (default 'gpkg')."},
                "target_crs": {"type": "string", "description": "Optional target EPSG code."},
                "selected_only": {"type": "boolean", "description": "Export selected features only (default false)."},
                "save_qml_style": {"type": "boolean", "description": "Save companion .qml style on standalone exports (default true)."},
                "overwrite": {"type": "boolean", "description": "Allow overwriting existing output files (default true)."},
            },
            "required": ["output_path"],
        },
        handler=lambda a: _export_to_folder(a, settings),
    ))
