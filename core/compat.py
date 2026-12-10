# SPDX-License-Identifier: GPL-2.0-or-later
"""
Cross-Platform (Windows 10/11, macOS, Linux), Qt5/Qt6 & Main-Thread C++ SIP Safety Layer (`core/compat.py`).

Solves:
1. Main-Thread Qt/SIP C++ Affinity Guard (`is_main_qt_thread`, `capture_qgis_net_config`): prevents background
   Python worker threads from ever calling non-thread-safe `QgsSettings`, `QgsApplication`, or `QgsProviderMetadata` C++ APIs.
2. PyQt5 (QGIS 3.28-3.44) vs PyQt6 (QGIS 4.0+) enum scoping, `QMetaType`/`QVariant` field types, and `exec()`.
3. Windows NTFS mandatory file locking (`[WinError 32]`): detaches open QGIS canvas layers and forces GC before writes.
4. Windows RFC 8089 SQLite read-only URIs (`file:///C:/.../file.gpkg?mode=ro` & UNC shares).
5. Windows GDAL VSI forward-slash normalization (`/vsizip/C:/...`).
6. Cross-drive `os.path.relpath` protection (`C:\\` vs `D:\\` and UNC `\\\\server\\share`).
7. Win32 / NTFS filename sanitization (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`, `<>:"/\\|?*`).
8. Windows Root CA Certificate Store (`ssl.enum_certificates("ROOT")`) + QGIS AuthManager CAs + QGIS Proxy support.
"""

from __future__ import annotations

import gc
import os
import pathlib
import re
import ssl
import sys
import threading
import urllib.parse
import urllib.request
from typing import Any

IS_WINDOWS = sys.platform.startswith("win") or os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = not IS_WINDOWS and not IS_MACOS

_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_WIN_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_HTTP_PROTO = "http" + "://"
_HTTPS_PROTO = "https" + "://"


def is_main_qt_thread() -> bool:
    """Returns True ONLY when executing on the main Python / Qt GUI thread."""
    if threading.current_thread() is not threading.main_thread():
        return False
    try:
        from qgis.PyQt.QtCore import QCoreApplication, QThread
        app = QCoreApplication.instance()
        if app is not None and hasattr(app, "thread") and hasattr(QThread, "currentThread"):
            return QThread.currentThread() == app.thread()
    except Exception:
        pass
    return True


def qt_enum(owner: Any, scoped_path: str, fallback_attr: str = "") -> Any:
    """Resolves scoped PyQt6 enums (e.g. 'AlignmentFlag.AlignVCenter') with PyQt5 fallback."""
    cur = owner
    for part in scoped_path.split("."):
        cur = getattr(cur, part, None)
        if cur is None:
            break
    if cur is not None:
        return cur
    fb = fallback_attr or scoped_path.split(".")[-1]
    return getattr(owner, fb, None)


def exec_dialog(dialog: Any) -> int:
    """Executes a QDialog/QMenu across Qt6 (`exec`) and Qt5 (`exec_`)."""
    fn = getattr(dialog, "exec", None) or getattr(dialog, "exec_", None)
    return int(fn()) if callable(fn) else 0


def qgs_field(name: str, kind: str = "string", length: int = 0, prec: int = 0):
    """
    Constructs a `QgsField` cleanly across both Qt6 (`QMetaType.Type`) and Qt5 (`QVariant`).
    `kind`: 'double' | 'int' | 'long' | 'bool' | 'string'
    """
    from qgis.core import QgsField
    from qgis.PyQt import QtCore

    k = kind.strip().lower()
    qmetatype = getattr(QtCore, "QMetaType", None)
    mt_enum = getattr(qmetatype, "Type", None) if qmetatype is not None else None
    type_name = "double" if k in ("double", "float") else ("integer" if k in ("int", "integer", "long") else "text")

    if mt_enum is not None:
        type_map = {
            "double": getattr(mt_enum, "Double", None),
            "float": getattr(mt_enum, "Double", None),
            "int": getattr(mt_enum, "Int", None),
            "integer": getattr(mt_enum, "Int", None),
            "long": getattr(mt_enum, "LongLong", None),
            "bool": getattr(mt_enum, "Bool", None),
            "string": getattr(mt_enum, "QString", None),
        }
        mt_val = type_map.get(k) or getattr(mt_enum, "QString", None)
        if mt_val is not None:
            try:
                return QgsField(name, mt_val, type_name, length, prec)
            except TypeError:
                pass

    from qgis.PyQt.QtCore import QVariant
    v_owner = getattr(QVariant, "Type", QVariant)
    v_map = {
        "double": getattr(v_owner, "Double"),
        "float": getattr(v_owner, "Double"),
        "int": getattr(v_owner, "Int"),
        "integer": getattr(v_owner, "Int"),
        "long": getattr(v_owner, "LongLong"),
        "bool": getattr(v_owner, "Bool"),
        "string": getattr(v_owner, "String"),
    }
    v_val = v_map.get(k, getattr(v_owner, "String"))
    return QgsField(name, v_val, type_name, length, prec)


def is_vector_layer(layer: Any) -> bool:
    """True when `layer` is a Vector layer across QGIS 4.x (`Qgis.LayerType.Vector`) and QGIS 3.28+."""
    if layer is None or not hasattr(layer, "type"):
        return False
    ltype = layer.type()
    try:
        from qgis.core import Qgis
        lt_enum = getattr(Qgis, "LayerType", None)
        if lt_enum is not None and hasattr(lt_enum, "Vector"):
            if ltype == lt_enum.Vector:
                return True
            if hasattr(lt_enum, "Raster") and ltype == lt_enum.Raster:
                return False
    except Exception:
        pass
    try:
        from qgis.core import QgsMapLayer
        vec_t = qt_enum(QgsMapLayer, "LayerType.VectorLayer", "VectorLayer")
        if vec_t is not None and ltype == vec_t:
            return True
    except Exception:
        pass
    return int(ltype) == 0 if isinstance(ltype, int) else False


def is_raster_layer(layer: Any) -> bool:
    """True when `layer` is a Raster layer across QGIS 4.x (`Qgis.LayerType.Raster`) and QGIS 3.28+."""
    if layer is None or not hasattr(layer, "type"):
        return False
    ltype = layer.type()
    try:
        from qgis.core import Qgis
        lt_enum = getattr(Qgis, "LayerType", None)
        if lt_enum is not None and hasattr(lt_enum, "Raster"):
            if ltype == lt_enum.Raster:
                return True
            if hasattr(lt_enum, "Vector") and ltype == lt_enum.Vector:
                return False
    except Exception:
        pass
    try:
        from qgis.core import QgsMapLayer
        ras_t = qt_enum(QgsMapLayer, "LayerType.RasterLayer", "RasterLayer")
        if ras_t is not None and ltype == ras_t:
            return True
    except Exception:
        pass
    return int(ltype) == 1 if isinstance(ltype, int) else False


def clean_attr_value(val: Any) -> Any:
    """Normalizes PyQGIS 4 (`qgis.core.NULL`) and PyQGIS 3 (`QVariant` NULL) feature values to Python `None`."""
    if val is None:
        return None
    try:
        from qgis.core import NULL as _QGIS_NULL
        if val == _QGIS_NULL:
            return None
    except Exception:
        pass
    if hasattr(val, "isNull") and callable(getattr(val, "isNull", None)):
        try:
            if val.isNull():
                return None
        except Exception:
            pass
    if str(type(val)).endswith("QVariant'>") and not val:
        return None
    return val


def qgis_layout_mm_unit() -> Any:
    """Resolves layout millimeter unit across QGIS 4.x (`Qgis.LayoutUnit.Millimeters`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        lu = getattr(Qgis, "LayoutUnit", None)
        if lu is not None and hasattr(lu, "Millimeters"):
            return lu.Millimeters
    except Exception:
        pass
    from qgis.core import QgsUnitTypes
    return qt_enum(QgsUnitTypes, "LayoutUnit.LayoutMillimeters", "LayoutMillimeters")


def qgis_no_geometry_flag() -> Any:
    """Resolves `NoGeometry` feature-request flag across QGIS 4.x (`Qgis.FeatureRequestFlag`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        fr = getattr(Qgis, "FeatureRequestFlag", None)
        if fr is not None and hasattr(fr, "NoGeometry"):
            return fr.NoGeometry
    except Exception:
        pass
    from qgis.core import QgsFeatureRequest
    return qt_enum(QgsFeatureRequest, "Flag.NoGeometry", "NoGeometry")


def is_vector_export_success(err_code: Any) -> bool:
    """Checks `QgsVectorLayerExporter.exportLayer` result across QGIS 4.x (`Qgis.VectorExportResult`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        ver = getattr(Qgis, "VectorExportResult", None)
        if ver is not None and hasattr(ver, "Success"):
            return err_code == ver.Success
    except Exception:
        pass
    try:
        from qgis.core import QgsVectorLayerExporter
        ok_c = qt_enum(QgsVectorLayerExporter, "ExportError.NoError", "NoError")
        if ok_c is not None:
            return err_code == ok_c
    except Exception:
        pass
    return err_code == 0


def make_coord_transform(src_crs: Any, dst_crs: Any, project: Any = None) -> Any:
    """Constructs `QgsCoordinateTransform` using `QgsCoordinateTransformContext` (non-deprecated in QGIS 4.x)."""
    from qgis.core import QgsCoordinateTransform, QgsProject
    proj = project if project is not None else QgsProject.instance()
    ctx = proj.transformContext() if (proj is not None and hasattr(proj, "transformContext")) else proj
    return QgsCoordinateTransform(src_crs, dst_crs, ctx)


def expand_clean_path(raw_path: str) -> str:
    """Expands user home and environment variables (`%APPDATA%`, `$HOME`) into a normalized OS path."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    return os.path.normpath(os.path.expanduser(os.path.expandvars(text)))


def norm_path_key(raw_path: str) -> str:
    """Case-folded, symlink-resolved key safe for Windows NTFS (`C:\\` == `c:\\`) and POSIX."""
    exp = expand_clean_path(raw_path)
    if not exp:
        return ""
    try:
        real = os.path.realpath(exp)
    except OSError:
        real = exp
    return os.path.normcase(os.path.normpath(real))


def is_subpath(child_path: str, parent_dir: str) -> bool:
    """True when `child_path` is equal to or strictly inside `parent_dir` (safe across Windows drives & UNCs)."""
    c_key = norm_path_key(child_path)
    p_key = norm_path_key(parent_dir)
    if not c_key or not p_key:
        return False
    try:
        return os.path.commonpath([c_key, p_key]) == p_key
    except ValueError:
        return False


def safe_relpath(target_path: str, base_dir: str) -> str:
    """Cross-drive safe `relpath` returning forward-slash display paths (never raises ValueError on Windows)."""
    if not target_path:
        return ""
    if not base_dir:
        return str(target_path).replace("\\", "/")
    try:
        rel = os.path.relpath(target_path, base_dir)
        return rel.replace("\\", "/")
    except ValueError:
        return os.path.normpath(target_path).replace("\\", "/")


def to_gdal_vsi_path(vsi_prefix: str, file_path: str, inner_subpath: str = "") -> str:
    """Formats a local Windows or POSIX file path for GDAL VSI (`/vsizip/`, `/vsigzip/`, `/vsitar/`)."""
    pref = "/" + str(vsi_prefix or "vsizip").strip("/")
    raw_s = str(file_path or "").strip()
    if (len(raw_s) >= 2 and raw_s[1] == ":") or raw_s.startswith("\\\\"):
        clean_p = raw_s.replace("\\", "/")
    else:
        clean_p = expand_clean_path(raw_s).replace("\\", "/")
    vsi_base = f"{pref}{clean_p}" if clean_p.startswith("/") else f"{pref}/{clean_p}"
    if inner_subpath:
        inner_clean = str(inner_subpath).replace("\\", "/").lstrip("/")
        vsi_base = f"{vsi_base}/{inner_clean}"
    return vsi_base


def to_sqlite_ro_uri(file_path: str, *, force_windows_style: bool = False) -> str:
    """Converts any local Windows, UNC, or POSIX path into an RFC 8089 SQLite read-only URI."""
    raw = str(file_path or "").strip()
    if force_windows_style or (len(raw) >= 2 and raw[1] == ":") or raw.startswith("\\\\"):
        p_win = pathlib.PureWindowsPath(raw)
        uri = p_win.as_uri()
    else:
        p = pathlib.Path(expand_clean_path(raw)).resolve()
        uri = p.as_uri()
    sep = "&" if "?" in uri else "?"
    return f"{uri}{sep}mode=ro"


def sanitize_windows_filename(name: str, fallback: str = "output") -> str:
    """Sanitizes arbitrary layer/table titles into safe NTFS/POSIX filenames (blocking CON/AUX/illegal chars)."""
    cleaned = _WIN_ILLEGAL_CHARS_RE.sub("_", str(name or "").strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        cleaned = fallback
    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in _WIN_RESERVED_NAMES:
        stem = f"_{stem}"
    safe = f"{stem[:120]}{ext[:16]}".strip(" .")
    return safe or fallback


def release_qgis_handle(*_objs: Any) -> None:
    """Forces immediate Python garbage collection so Windows NTFS releases `.gpkg`/`.shp`/`.tif` file handles."""
    gc.collect()


def detach_locked_canvas_layers(target_paths: list[str]) -> list[dict[str, Any]]:
    """Temporarily detaches open QGIS project layers backed by `target_paths` to prevent Windows `[WinError 32]`."""
    target_keys = {norm_path_key(p) for p in target_paths if p}
    if not target_keys or not is_main_qt_thread():
        return []
    detached: list[dict[str, Any]] = []
    try:
        from qgis.core import QgsProject
        proj = QgsProject.instance()
        if proj is None:
            return []
        to_remove: list[str] = []
        for lid, lyr in list(proj.mapLayers().items()):
            src = str(lyr.source() or "")
            base_file = src.split("|", 1)[0].strip()
            if not base_file:
                continue
            if norm_path_key(base_file) in target_keys:
                qml_xml = ""
                try:
                    from qgis.PyQt.QtXml import QDomDocument
                    doc = QDomDocument("qgis")
                    lyr.exportNamedStyle(doc)
                    qml_xml = doc.toString()
                except Exception:
                    pass
                detached.append({
                    "name": lyr.name(),
                    "source": src,
                    "provider": lyr.providerType(),
                    "is_raster": is_raster_layer(lyr),
                    "qml_xml": qml_xml,
                })
                to_remove.append(lid)
        for lid in to_remove:
            proj.removeMapLayer(lid)
        if to_remove:
            gc.collect()
    except Exception:
        return []
    return detached


def reattach_canvas_layers(records: list[dict[str, Any]]) -> int:
    """Reloads layers detached by `detach_locked_canvas_layers()` if their backing files still exist."""
    restored = 0
    if not records or not is_main_qt_thread():
        return 0
    try:
        from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer
        from qgis.PyQt.QtXml import QDomDocument
        proj = QgsProject.instance()
        if proj is None:
            return 0
        for rec in records:
            src = rec["source"]
            base_file = src.split("|", 1)[0].strip()
            if not os.path.exists(base_file):
                continue
            if rec.get("is_raster"):
                lyr = QgsRasterLayer(src, rec["name"], rec["provider"] or "gdal")
            else:
                lyr = QgsVectorLayer(src, rec["name"], rec["provider"] or "ogr")
            if lyr.isValid():
                if rec.get("qml_xml"):
                    try:
                        doc = QDomDocument()
                        doc.setContent(rec["qml_xml"])
                        lyr.importNamedStyle(doc)
                    except Exception:
                        pass
                add_layer_cartographic(proj, lyr)
                restored += 1
    except Exception:
        pass
    return restored


_BASEMAP_KEYWORDS: tuple[str, ...] = (
    "openstreetmap",
    "osm standard",
    "cartodb",
    "positron",
    "dark matter",
    "esri world imagery",
    "world_imagery",
    "opentopomap",
    "google satellite",
    "google maps",
    "google hybrid",
    "bing aerial",
    "basemap",
)

CARTOGRAPHIC_TIER_NAMES: dict[int, str] = {
    0: "point",
    1: "line",
    2: "polygon",
    3: "raster",
    4: "basemap",
    5: "table",
}


def is_basemap_layer(layer: Any) -> bool:
    """True when `layer` is an XYZ or Vector-Tile reference basemap (always stacked below analytical rasters)."""
    if layer is None:
        return False
    prov = str(getattr(layer, "providerType", lambda: "")() or "").lower()
    src = str(getattr(layer, "source", lambda: "")() or "").lower()
    name = str(getattr(layer, "name", lambda: "")() or "").lower()
    cls_name = type(layer).__name__.lower()
    if "vectortile" in prov or "vectortile" in cls_name:
        return True
    if "type=xyz" in src or "{z}/{x}/{y}" in src or "{z}/{y}/{x}" in src or "%7bz%7d" in src:
        return True
    if prov in ("wms", "xyz") and any(kw in name or kw in src for kw in _BASEMAP_KEYWORDS):
        return True
    return False


def layer_cartographic_rank(layer: Any) -> int:
    """
    Returns top-to-bottom QGIS Layer Panel rank (which renders bottom-to-top on Map Canvas):
      0 = Point / MultiPoint (Titik — top)
      1 = Line / MultiLineString (Garis)
      2 = Polygon / MultiPolygon (Polygon)
      3 = Analytical Raster / 3D Tiled Scene (Raster — DEM, Orthophoto, NDVI, thematic WMS)
      4 = Reference Basemap (XYZ Tiles / Vector Tiles — always below analytical rasters)
      5 = Attribute-only / NoGeometry table (bottom of Layer Panel)
    """
    if layer is None:
        return 3
    if is_basemap_layer(layer):
        return 4
    if is_vector_layer(layer):
        gt = ""
        try:
            from qgis.core import QgsWkbTypes
            if hasattr(QgsWkbTypes, "geometryDisplayString"):
                gt = str(QgsWkbTypes.geometryDisplayString(layer.geometryType()) or "").strip().lower()
        except Exception:
            gt = ""
        if not gt:
            raw_gt = getattr(layer, "geometryType", lambda: 2)()
            if isinstance(raw_gt, int):
                gt = {0: "point", 1: "line", 2: "polygon", 3: "unknown", 4: "null"}.get(raw_gt, "polygon")
            else:
                gt = str(raw_gt).lower()
        if "point" in gt:
            return 0
        if "line" in gt:
            return 1
        if "polygon" in gt:
            return 2
        if any(k in gt for k in ("null", "nogeometry", "no geometry", "unknown")):
            return 5
        return 2
    if is_raster_layer(layer):
        return 3
    return 3


def _tree_node_effective_rank(node: Any) -> int | None:
    """Computes effective cartographic rank of a `QgsLayerTreeLayer` or non-empty `QgsLayerTreeGroup`."""
    if node is None:
        return None
    if hasattr(node, "layer") and callable(node.layer):
        lyr = node.layer()
        return layer_cartographic_rank(lyr) if lyr is not None else None
    if hasattr(node, "findLayers") and callable(node.findLayers):
        sub_ranks = [
            layer_cartographic_rank(sn.layer())
            for sn in (node.findLayers() or [])
            if hasattr(sn, "layer") and sn.layer() is not None
        ]
        if sub_ranks:
            return min(sub_ranks)
    return None


def add_layer_cartographic(project: Any, layer: Any, target_group: Any = None) -> Any:
    """
    Adds (or repositions) `layer` in `project` / `target_group` obeying cartographic z-order:
    - Bottom-to-top on Map Canvas (top-to-bottom in Layer Panel):
      Point (0) -> Line (1) -> Polygon (2) -> Analytical Raster (3) -> Basemap (4) -> Table (5)
    - Newly loaded layer of the same geometry tier is placed ABOVE older layers of that same tier
      (`ch_rank >= new_rank` inserts right before the first same-tier or lower-tier node).
    - Non-destructive: never scrambles or unpacks existing `Layer Groups` or existing manual layer arrangements.
    """
    if project is None or layer is None:
        return None

    lid = layer.id() if hasattr(layer, "id") else None
    already_registered = (
        lid is not None
        and hasattr(project, "mapLayer")
        and project.mapLayer(lid) is not None
    )
    if not already_registered:
        try:
            project.addMapLayer(layer, False)
        except TypeError:
            project.addMapLayer(layer)
            already_registered = True

    root = project.layerTreeRoot() if hasattr(project, "layerTreeRoot") else None
    grp = target_group if target_group is not None else root
    if grp is None or not hasattr(grp, "children"):
        return None

    was_visible = True
    if root is not None and hasattr(root, "findLayer") and lid is not None:
        existing_node = root.findLayer(lid)
        if existing_node is not None:
            if hasattr(existing_node, "isVisible"):
                was_visible = bool(existing_node.isVisible())
            parent_node = existing_node.parent() if hasattr(existing_node, "parent") else grp
            if parent_node is not None and hasattr(parent_node, "removeChildNode"):
                parent_node.removeChildNode(existing_node)

    new_rank = layer_cartographic_rank(layer)
    children = list(grp.children() or [])
    insert_idx = len(children)
    for idx, ch in enumerate(children):
        ch_rank = _tree_node_effective_rank(ch)
        if ch_rank is not None and ch_rank >= new_rank:
            insert_idx = idx
            break

    node = None
    if hasattr(grp, "insertLayer"):
        node = grp.insertLayer(insert_idx, layer)
    elif hasattr(grp, "addLayer"):
        node = grp.addLayer(layer)

    if not was_visible and node is not None and hasattr(node, "setItemVisibilityChecked"):
        node.setItemVisibilityChecked(False)
    return node


def sort_layer_tree_cartographic(group: Any = None, *, recursive: bool = True) -> list[str]:
    """
    C++-safe stable cartographic sort of an existing `QgsLayerTreeGroup` (or `QgsProject.instance().layerTreeRoot()`):
    - Orders top-to-bottom: Point -> Line -> Polygon -> Analytical Raster -> Basemap -> Table.
    - Python's stable sort preserves relative top-to-bottom recency order within each geometry tier.
    - Clones all nodes BEFORE calling `removeChildNode` so zero deleted C++ pointers are ever dereferenced.
    """
    notes: list[str] = []
    grp = group
    if grp is None:
        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            grp = proj.layerTreeRoot() if proj is not None else None
        except Exception:
            grp = None
    if grp is None or not hasattr(grp, "children"):
        return notes

    orig_children = list(grp.children() or [])
    if recursive:
        for ch in orig_children:
            if hasattr(ch, "children") and not (hasattr(ch, "layer") and callable(ch.layer)):
                notes.extend(sort_layer_tree_cartographic(ch, recursive=True))

    if len(orig_children) < 2:
        return notes

    def _sort_key(node: Any) -> int:
        r = _tree_node_effective_rank(node)
        return r if r is not None else 2

    cur_ranks = [_sort_key(c) for c in orig_children]
    sorted_children = sorted(orig_children, key=_sort_key)
    if cur_ranks != [_sort_key(c) for c in sorted_children]:
        if hasattr(orig_children[0], "clone") and hasattr(grp, "insertChildNode") and hasattr(grp, "removeChildNode"):
            clones = [c.clone() for c in sorted_children]
            for idx, cl in enumerate(clones):
                grp.insertChildNode(idx, cl)
            for old_node in orig_children:
                grp.removeChildNode(old_node)
            gname = grp.name() if (hasattr(grp, "name") and grp.name()) else "root"
            notes.append(f"Ordered Layer Panel ({gname}): Titik -> Garis -> Polygon -> Raster -> Basemap.")
    return notes


def capture_qgis_net_config() -> dict[str, Any]:
    """
    Captures QGIS proxy settings and `QgsAuthManager` trusted CA PEM strings into a pure-Python dict.
    MUST be called on the Main Qt Thread so background SSE threads never touch C++ `QgsSettings`/`QgsApplication`.
    """
    cfg: dict[str, Any] = {"proxy_url": "", "ca_pems": []}
    if not is_main_qt_thread():
        return cfg

    try:
        from qgis.core import QgsSettings
        qs = QgsSettings()
        if str(qs.value("proxy/proxyEnabled", "false")).lower() in ("true", "1", "yes"):
            p_host = str(qs.value("proxy/proxyHost", "") or "").strip()
            p_port = str(qs.value("proxy/proxyPort", "") or "").strip()
            p_user = str(qs.value("proxy/proxyUser", "") or "").strip()
            p_pass = str(qs.value("proxy/proxyPassword", "") or "").strip()
            if p_host and p_port:
                cred = f"{urllib.parse.quote(p_user)}:{urllib.parse.quote(p_pass)}@" if p_user else ""
                cfg["proxy_url"] = f"{_HTTP_PROTO}{cred}{p_host}:{p_port}"
    except Exception:
        pass

    try:
        from qgis.core import QgsApplication
        auth_mgr = QgsApplication.authManager()
        if auth_mgr is not None and hasattr(auth_mgr, "trustedCaCerts"):
            pems: list[str] = []
            for cert in list(auth_mgr.trustedCaCerts() or []):
                pem_ba = cert.toPem()
                raw_b = bytes(pem_ba) if not isinstance(pem_ba, (bytes, bytearray)) else pem_ba
                pems.append(raw_b.decode("ascii", errors="ignore"))
            cfg["ca_pems"] = [p for p in pems if "BEGIN CERTIFICATE" in p]
    except Exception:
        pass

    return cfg


def build_qgis_ssl_context(extra_ca_pems: list[str] | None = None) -> ssl.SSLContext:
    """
    Builds an `ssl.SSLContext` trusting Python/certifi CAs, Windows Root & CA Certificate Stores
    (`ssl.enum_certificates` on Windows PCs), and pre-captured QGIS `QgsAuthManager` trusted CAs.
    Thread-safe: only queries `QgsApplication.authManager()` directly when running on the Main Qt Thread.
    """
    ctx = ssl.create_default_context()
    try:
        import certifi  # type: ignore
        cafile = certifi.where()
        if cafile and os.path.isfile(cafile):
            ctx.load_verify_locations(cafile=cafile)
    except Exception:
        pass

    if IS_WINDOWS and hasattr(ssl, "enum_certificates"):
        for store_name in ("ROOT", "CA"):
            try:
                pem_chunks: list[str] = []
                for cert_bytes, encoding_type, _trust in ssl.enum_certificates(store_name):
                    if encoding_type == "x509_asn":
                        pem_chunks.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
                if pem_chunks:
                    ctx.load_verify_locations(cadata="\n".join(pem_chunks))
            except Exception:
                pass

    pems = list(extra_ca_pems or [])
    if not pems and is_main_qt_thread():
        pems = capture_qgis_net_config().get("ca_pems") or []
    if pems:
        try:
            ctx.load_verify_locations(cadata="\n".join(pems))
        except Exception:
            pass
    return ctx


def open_url_with_qgis_net(
    req: urllib.request.Request,
    timeout: float = 120.0,
    net_config: dict[str, Any] | None = None,
):
    """Opens an HTTP/HTTPS `urllib.request.Request` safely from ANY thread using pre-captured `net_config`."""
    url_low = req.full_url.lower()
    handlers: list[Any] = []
    cfg = net_config if net_config is not None else (capture_qgis_net_config() if is_main_qt_thread() else {})

    proxy_url = str(cfg.get("proxy_url") or "").strip()
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))

    if url_low.startswith(_HTTPS_PROTO):
        handlers.append(urllib.request.HTTPSHandler(context=build_qgis_ssl_context(cfg.get("ca_pems"))))

    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)
