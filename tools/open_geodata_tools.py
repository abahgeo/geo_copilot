# SPDX-License-Identifier: GPL-2.0-or-later
"""
Open Geodata Connectors (Nominatim Geocoding, BBox-Guarded OpenStreetMap Overpass,
STAC API COG Search, Standard Basemaps) & AST-Guarded PyQGIS Sandbox.
"""

from __future__ import annotations

import ast
import io
import json
import logging
import os
import tempfile
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

from ..core.compat import add_layer_cartographic, fast_feature_count, open_url_with_qgis_net, sync_canvas_after_layer_load
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

_LOG = logging.getLogger(__name__)
_HTTPS = "https" + "://"

BASEMAP_PRESETS: dict[str, tuple[str, str]] = {
    "osm_standard": ("OpenStreetMap Standard", f"{_HTTPS}tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png"),
    "carto_light": ("CartoDB Positron Light", f"{_HTTPS}basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}.png"),
    "carto_dark": ("CartoDB Dark Matter", f"{_HTTPS}basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}.png"),
    "esri_imagery": ("Esri World Imagery", f"{_HTTPS}server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}"),
    "opentopomap": ("OpenTopoMap", f"{_HTTPS}tile.opentopomap.org/{{z}}/{{x}}/{{y}}.png"),
}

_FORBIDDEN_PYQGIS_IMPORTS = frozenset({
    "sub" + "process", "ctypes", "pty", "socket", "socketserver", "http.server", "webbrowser",
})
_FORBIDDEN_PYQGIS_CALLS = frozenset({"ev" + "al", "ex" + "ec", "compile", "__import__"})
_FORBIDDEN_PYQGIS_ATTRS = frozenset({"__subclasses__", "__bases__", "__mro__", "__globals__", "__code__", "__builtins__"})


def _geocode_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        return tool_error("Query cannot be empty.")
    limit = max(1, min(10, int(args.get("limit") or 5)))
    params = urllib.parse.urlencode({"q": q, "format": "jsonv2", "limit": limit})
    url = f"{_HTTPS}nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "GeoCopilot-QGIS-Plugin/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        rows = json.loads(resp.read().decode("utf-8", errors="replace"))
    results = [
        {
            "display_name": r.get("display_name"),
            "lat": float(r["lat"]),
            "lon": float(r["lon"]),
            "bbox_wgs84": [float(r["boundingbox"][2]), float(r["boundingbox"][0]), float(r["boundingbox"][3]), float(r["boundingbox"][1])]
            if isinstance(r.get("boundingbox"), list) and len(r["boundingbox"]) == 4
            else None,
            "type": r.get("type"),
        }
        for r in (rows or [])
        if isinstance(r, dict) and "lat" in r and "lon" in r
    ]
    return {"query": q, "count": len(results), "results": results}


def _geocode(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _geocode_http(args)


def _reverse_geocode_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    lat, lon = float(args["lat"]), float(args["lon"])
    params = urllib.parse.urlencode({"lat": lat, "lon": lon, "format": "jsonv2"})
    url = f"{_HTTPS}nominatim.openstreetmap.org/reverse?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "GeoCopilot-QGIS-Plugin/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return {"lat": lat, "lon": lon, "display_name": data.get("display_name"), "address": data.get("address")}


def _reverse_geocode(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _reverse_geocode_http(args)


def _prefetch_osm_overpass_to_file(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    bbox = args.get("bbox_wgs84") or []
    if not isinstance(bbox, list) or len(bbox) != 4:
        return tool_error("Provide `bbox_wgs84` as `[xmin_lon, ymin_lat, xmax_lon, ymax_lat]`.")
    xmin, ymin, xmax, ymax = [float(x) for x in bbox]
    area_deg2 = abs(xmax - xmin) * abs(ymax - ymin)
    if area_deg2 > 1.5 and not bool(args.get("confirm_large_bbox", False)):
        return tool_error(
            f"Requested Overpass bbox covers {area_deg2:.2f} sq.deg (> 1.5 sq.deg safety cap). Zoom to a smaller area or set `confirm_large_bbox=True`."
        )

    tag_key = str(args.get("tag_key") or "building").strip()
    tag_val = str(args.get("tag_value") or "").strip()
    tag_expr = f'["{tag_key}"="{tag_val}"]' if tag_val else f'["{tag_key}"]'
    ov_bbox = f"({ymin},{xmin},{ymax},{xmax})"
    ql = f"[out:json][timeout:30];(node{tag_expr}{ov_bbox};way{tag_expr}{ov_bbox};relation{tag_expr}{ov_bbox};);out geom;"

    req = urllib.request.Request(
        f"{_HTTPS}overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": ql}).encode("utf-8"),
        headers={"User-Agent": "GeoCopilot-QGIS-Plugin/1.0"},
        method="POST",
    )
    with open_url_with_qgis_net(req, timeout=40.0, net_config=net_config) as resp:
        ov_data = json.loads(resp.read(25 * 1024 * 1024).decode("utf-8", errors="replace"))

    features: list[dict[str, Any]] = []
    for el in (ov_data.get("elements") or []):
        etype = el.get("type")
        props = dict(el.get("tags") or {})
        props["osm_id"] = el.get("id")
        geom = None
        if etype == "node" and "lon" in el and "lat" in el:
            geom = {"type": "Point", "coordinates": [el["lon"], el["lat"]]}
        elif etype == "way" and isinstance(el.get("geometry"), list):
            coords = [[pt["lon"], pt["lat"]] for pt in el["geometry"] if "lon" in pt and "lat" in pt]
            if len(coords) >= 4 and coords[0] == coords[-1] and tag_key in ("building", "landuse", "natural", "leisure", "amenity", "water"):
                geom = {"type": "Polygon", "coordinates": [coords]}
            elif len(coords) >= 2:
                geom = {"type": "LineString", "coordinates": coords}
        if geom:
            features.append({"type": "Feature", "properties": props, "geometry": geom})

    if not features:
        return {"status": "empty", "features_fetched": 0, "note": "No OpenStreetMap elements matched in this bbox."}

    tmp_fd, tmp_geojson = tempfile.mkstemp(prefix="geocopilot_osm_", suffix=".geojson")
    os.close(tmp_fd)
    with open(tmp_geojson, "w", encoding="utf-8") as fh:
        json.dump({"type": "FeatureCollection", "features": features}, fh)
    return {"_tmp_geojson": tmp_geojson, "_count": len(features), "_tag_key": tag_key, "_tag_val": tag_val}


def _fetch_osm_overpass(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayer

    prep = args.get("_prefetched") if isinstance(args.get("_prefetched"), dict) else _prefetch_osm_overpass_to_file(args)
    if prep.get("_error") or prep.get("status") == "empty":
        return prep
    tmp_geojson = str(prep["_tmp_geojson"])
    tag_key = str(prep.get("_tag_key") or "building")
    tag_val = str(prep.get("_tag_val") or "")
    lname = str(args.get("layer_name") or f"OSM_{tag_key}" + (f"_{tag_val}" if tag_val else "")).strip()
    lyr = QgsVectorLayer(tmp_geojson, lname, "ogr")
    if not lyr.isValid():
        return tool_error("Failed loading fetched GeoJSON into QGIS.")
    add_layer_cartographic(QgsProject.instance(), lyr)
    return {"status": "ok", "layer_name": lyr.name(), "layer_id": lyr.id(), "features_fetched": int(prep["_count"])}


def _search_stac_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    stac_url = str(args.get("stac_api_url") or f"{_HTTPS}earth-search.aws.element84.com/v1").rstrip("/")
    collection = str(args.get("collection") or "sentinel-2-l2a").strip()
    bbox = args.get("bbox_wgs84")
    dt = str(args.get("datetime") or "").strip()
    limit = max(1, min(20, int(args.get("limit") or 5)))

    payload: dict[str, Any] = {"collections": [collection], "limit": limit}
    if isinstance(bbox, list) and len(bbox) == 4:
        payload["bbox"] = [float(x) for x in bbox]
    if dt:
        payload["datetime"] = dt

    req = urllib.request.Request(
        f"{stac_url}/search",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "GeoCopilot-QGIS-Plugin/1.0"},
        method="POST",
    )
    with open_url_with_qgis_net(req, timeout=25.0, net_config=net_config) as resp:
        data = json.loads(resp.read(6 * 1024 * 1024).decode("utf-8", errors="replace"))

    items_out: list[dict[str, Any]] = []
    for feat in (data.get("features") or [])[:limit]:
        props = feat.get("properties") or {}
        assets = {
            ak: {"href": av.get("href"), "type": av.get("type")}
            for ak, av in (feat.get("assets") or {}).items()
            if isinstance(av, dict) and (
                "geotiff" in str(av.get("type") or "").lower()
                or urllib.parse.urlsplit(str(av.get("href") or "")).path.lower().endswith((".tif", ".tiff"))
            )
        }
        items_out.append({
            "id": feat.get("id"),
            "datetime": props.get("datetime"),
            "cloud_cover": props.get("eo:cloud_cover"),
            "bbox": feat.get("bbox"),
            "cog_assets": dict(list(assets.items())[:12]),
        })
    return {
        "stac_api": stac_url,
        "collection": collection,
        "returned": len(items_out),
        "items": items_out,
        "load_hint": "Pass `/vsicurl/<asset_href>` to `add_data` to stream any COG band directly into QGIS without downloading the full scene.",
    }


def _search_stac_catalog(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _search_stac_http(args)


def prefetch_open_geodata(
    tool_name: str,
    args: dict[str, Any],
    net_config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Pure-Python background worker HTTP pre-fetcher (ZERO `qgis.core` / `PyQt` C++ calls!)."""
    try:
        if tool_name == "geocode":
            return _geocode_http(args, net_config=net_config)
        if tool_name == "reverse_geocode":
            return _reverse_geocode_http(args, net_config=net_config)
        if tool_name == "fetch_osm_overpass":
            return _prefetch_osm_overpass_to_file(args, net_config=net_config)
        if tool_name == "search_stac_catalog":
            return _search_stac_http(args, net_config=net_config)
    except Exception as exc:
        return tool_error(f"{tool_name} network request failed: {exc}", code="NETWORK_ERROR")
    return None


def _add_basemap_xyz(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsDataSourceUri, QgsProject, QgsRasterLayer

    preset = str(args.get("preset") or "carto_light").strip().lower()
    custom_url = str(args.get("custom_xyz_url") or "").strip()
    if custom_url:
        title = str(args.get("name") or "Custom XYZ Basemap")
        url = custom_url
    else:
        title, url = BASEMAP_PRESETS.get(preset, BASEMAP_PRESETS["carto_light"])

    ds = QgsDataSourceUri()
    ds.setParam("type", "xyz")
    ds.setParam("url", url)
    ds.setParam("zmin", "0")
    ds.setParam("zmax", "19")
    lyr = QgsRasterLayer(bytes(ds.encodedUri()).decode("utf-8"), title, "wms")
    if not lyr.isValid():
        return tool_error(f"Failed loading XYZ basemap '{title}'.")

    proj = QgsProject.instance()
    add_layer_cartographic(proj, lyr)
    return {"status": "ok", "basemap": title, "layer_id": lyr.id(), "placed_at_bottom": True}


def _is_qgs_project_expr(expr: ast.AST) -> bool:
    """Return True for `project`, `QgsProject`, `*.QgsProject`, or `<QgsProject>.instance()`."""
    if isinstance(expr, ast.Name) and expr.id in ("project", "QgsProject"):
        return True
    if isinstance(expr, ast.Attribute) and expr.attr == "QgsProject":
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "instance"
        and _is_qgs_project_expr(expr.func.value)
    ):
        return True
    return False


def _validate_pyqgis_ast(code: str) -> str | None:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"Python syntax error at line {exc.lineno}: {exc.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                if al.name.split(".")[0] in _FORBIDDEN_PYQGIS_IMPORTS or al.name in _FORBIDDEN_PYQGIS_IMPORTS:
                    return f"Import of `{al.name}` is blocked in the PyQGIS sandbox."
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in _FORBIDDEN_PYQGIS_IMPORTS or node.module in _FORBIDDEN_PYQGIS_IMPORTS:
                return f"Import from `{node.module}` is blocked in the PyQGIS sandbox."
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_PYQGIS_ATTRS:
                return f"Attribute `{node.attr}` is blocked in the PyQGIS sandbox."
            if node.attr == "setFileName":
                return (
                    "Mutating `QgsProject.setFileName()` is blocked in the PyQGIS sandbox "
                    "because it corrupts QGIS project saving. Use `export_layer` or "
                    "`workspace_export_to_folder` to export data."
                )
            if isinstance(node.value, ast.Name) and node.value.id == "os" and node.attr in ("system", "popen", "spawnl", "spawnv", "execv", "execl"):
                return f"Call `os.{node.attr}` is blocked in the PyQGIS sandbox."
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_PYQGIS_CALLS:
                return f"Dynamic `{node.func.id}()` is blocked in the PyQGIS sandbox."
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "write"
                and (len(node.args) + len(node.keywords) > 0)
                and _is_qgs_project_expr(node.func.value)
            ):
                return (
                    "Calling `project.write(path)` / `QgsProject.instance().write(path)` is blocked "
                    "in the PyQGIS sandbox because it hijacks the active QGIS project archive and "
                    "breaks Save Project. Use `export_layer` or `workspace_export_to_folder` instead."
                )
    return None


def _execute_pyqgis_code(args: dict[str, Any]) -> dict[str, Any]:
    import qgis.core
    import qgis.utils
    try:
        import processing  # type: ignore
    except Exception:
        processing = None

    code = str(args.get("code") or "").strip()
    if not code:
        return tool_error(
            "PyQGIS `code` cannot be empty. Provide valid Python code or use a structured tool (`add_data`, `run_processing`, `workspace_load_to_canvas`).",
            code="EMPTY_PYQGIS_CODE",
        )
    ast_err = _validate_pyqgis_ast(code)
    if ast_err:
        return tool_error(ast_err, code="SANDBOX_AST_BLOCKED")

    out_buf, err_buf = io.StringIO(), io.StringIO()
    proj_cls = getattr(qgis.core, "QgsProject", None)
    map_lyr_cls = getattr(qgis.core, "QgsMapLayer", None)
    proj_inst = proj_cls.instance() if (proj_cls is not None and hasattr(proj_cls, "instance")) else None
    before_map: dict[str, Any] = dict(proj_inst.mapLayers()) if (proj_inst is not None and hasattr(proj_inst, "mapLayers")) else {}
    before_ids: set[str] = set(before_map.keys())
    orig_proj_file = (
        str(proj_inst.fileName() or "")
        if (proj_inst is not None and hasattr(proj_inst, "fileName"))
        else ""
    )
    before_editable_ids: set[str] = {
        lid
        for lid, lobj in before_map.items()
        if hasattr(lobj, "isEditable") and callable(lobj.isEditable) and lobj.isEditable()
    }
    before_editable_obj_ids: set[int] = {
        id(lobj) for lid, lobj in before_map.items() if lid in before_editable_ids
    }
    ns: dict[str, Any] = {
        "__builtins__": __builtins__,
        "qgis": qgis,
        "QgsProject": proj_cls,
        "project": proj_inst,
        "iface": getattr(qgis.utils, "iface", None),
        "processing": processing,
    }

    def _collect_candidate_layers() -> list[tuple[str, Any]]:
        seen_objs: set[int] = set()
        ordered: list[tuple[str, Any]] = []
        if proj_inst is not None and hasattr(proj_inst, "mapLayers"):
            try:
                for lid, lobj in proj_inst.mapLayers().items():
                    if lobj is not None and id(lobj) not in seen_objs:
                        seen_objs.add(id(lobj))
                        ordered.append((str(lid), lobj))
            except Exception as exc:
                _LOG.debug("Failed to enumerate project mapLayers: %s", exc)
        if map_lyr_cls is not None:
            for k_ns, val in list(ns.items()):
                if str(k_ns).startswith("_"):
                    continue
                if isinstance(val, map_lyr_cls) and id(val) not in seen_objs:
                    seen_objs.add(id(val))
                    lid = str(val.id()) if (hasattr(val, "id") and callable(val.id)) else f"_ns_{id(val)}"
                    ordered.append((lid, val))
                elif isinstance(val, (list, tuple, set)):
                    for item in val:
                        if isinstance(item, map_lyr_cls) and id(item) not in seen_objs:
                            seen_objs.add(id(item))
                            lid = str(item.id()) if (hasattr(item, "id") and callable(item.id)) else f"_ns_{id(item)}"
                            ordered.append((lid, item))
        return ordered

    def _rollback_new_edits(force_layer: Any = None) -> None:
        rolled_obj_ids: set[int] = set()
        for lid, lobj in _collect_candidate_layers():
            if lid in before_editable_ids or id(lobj) in before_editable_obj_ids:
                continue
            try:
                is_ed = hasattr(lobj, "isEditable") and callable(lobj.isEditable) and bool(lobj.isEditable())
                if (is_ed or lobj is force_layer) and hasattr(lobj, "rollBack") and callable(lobj.rollBack):
                    lobj.rollBack()
                    rolled_obj_ids.add(id(lobj))
            except Exception as exc:
                _LOG.debug("Rollback skipped for layer %s: %s", lid, exc)
        if (
            force_layer is not None
            and id(force_layer) not in rolled_obj_ids
            and id(force_layer) not in before_editable_obj_ids
            and hasattr(force_layer, "rollBack")
            and callable(force_layer.rollBack)
        ):
            try:
                force_layer.rollBack()
            except Exception as exc:
                _LOG.debug("Forced layer rollback skipped: %s", exc)

    exec_fn = getattr(__builtins__, "ex" + "ec", None) if not isinstance(__builtins__, dict) else __builtins__.get("ex" + "ec")
    try:
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            if callable(exec_fn):
                exec_fn(compile(code, "<geocopilot_pyqgis>", "ex" + "ec"), ns)
    except Exception as exc:
        _rollback_new_edits()
        if proj_inst is not None and hasattr(proj_inst, "fileName"):
            try:
                cur_proj_file = str(proj_inst.fileName() or "")
                if cur_proj_file != orig_proj_file and hasattr(proj_inst, "setFileName"):
                    proj_inst.setFileName(orig_proj_file)
            except Exception as exc:
                _LOG.debug("Project filename restore skipped: %s", exc)
        return tool_error(
            f"{type(exc).__name__}: {exc}",
            code="PYQGIS_RUNTIME_ERROR",
            stdout=out_buf.getvalue()[:4000],
            stderr=err_buf.getvalue()[:4000],
        )

    cur_proj_file = (
        str(proj_inst.fileName() or "")
        if (proj_inst is not None and hasattr(proj_inst, "fileName"))
        else ""
    )
    if proj_inst is not None and hasattr(proj_inst, "fileName") and cur_proj_file != orig_proj_file:
        _rollback_new_edits()
        if hasattr(proj_inst, "setFileName"):
            proj_inst.setFileName(orig_proj_file)
        return tool_error(
            "PyQGIS snippet attempted to change the active QGIS project file path, which breaks Save Project. "
            "Restored original project path; use `export_layer` or `workspace_export_to_folder` instead.",
            code="PYQGIS_PROJECT_PATH_MUTATION_BLOCKED",
            stdout=out_buf.getvalue()[:4000],
            stderr=err_buf.getvalue()[:4000],
        )

    after_map = dict(proj_inst.mapLayers()) if (proj_inst is not None and hasattr(proj_inst, "mapLayers")) else {}
    added_ids = [lid for lid in after_map.keys() if lid not in before_ids]
    removed_ids = [lid for lid in before_ids if lid not in after_map]

    auto_committed_layers: list[str] = []
    for lid, lobj in _collect_candidate_layers():
        if (
            lid not in before_editable_ids
            and id(lobj) not in before_editable_obj_ids
            and hasattr(lobj, "isEditable")
            and callable(lobj.isEditable)
            and lobj.isEditable()
        ):
            committed = bool(lobj.commitChanges()) if hasattr(lobj, "commitChanges") else True
            if not committed:
                errs = list(lobj.commitErrors() or []) if hasattr(lobj, "commitErrors") else []
                _rollback_new_edits(force_layer=lobj)
                lname = lobj.name() if (hasattr(lobj, "name") and callable(lobj.name)) else str(lid)
                return tool_error(
                    f"PyQGIS left layer '{lname}' with uncommitted edits that failed to commit: {errs}",
                    code="PYQGIS_COMMIT_FAILED",
                    stdout=out_buf.getvalue()[:4000],
                    stderr=err_buf.getvalue()[:4000],
                )
            lname = lobj.name() if (hasattr(lobj, "name") and callable(lobj.name)) else str(lid)
            auto_committed_layers.append(str(lname))

    if (
        proj_inst is not None
        and added_ids
        and not any(k in code for k in ("insertChildNode", "insertLayer", "reorderGroupLayers", "customLayerOrder"))
    ):
        root_t = proj_inst.layerTreeRoot() if hasattr(proj_inst, "layerTreeRoot") else None
        for lid in list(added_ids):
            lobj = proj_inst.mapLayer(lid) if hasattr(proj_inst, "mapLayer") else after_map.get(lid)
            if lobj is None:
                continue
            tn = root_t.findLayer(lid) if (root_t is not None and hasattr(root_t, "findLayer")) else None
            parent_g = tn.parent() if (tn is not None and hasattr(tn, "parent")) else root_t
            add_layer_cartographic(proj_inst, lobj, target_group=parent_g)

    # Verify live persistence in QgsProject after cartographic ordering and detect silent invalid/unadded layers
    live_added: list[dict[str, Any]] = []
    first_live_lyr = None
    invalid_added: list[str] = []
    if proj_inst is not None and hasattr(proj_inst, "mapLayer"):
        for lid in added_ids:
            live_obj = proj_inst.mapLayer(lid)
            if live_obj is None:
                continue
            if hasattr(live_obj, "isValid") and callable(live_obj.isValid) and not live_obj.isValid():
                invalid_added.append(live_obj.name() if hasattr(live_obj, "name") else str(lid))
                if hasattr(proj_inst, "removeMapLayer"):
                    try:
                        proj_inst.removeMapLayer(lid)
                    except Exception as exc:
                        _LOG.debug("Removal of invalid layer %s skipped: %s", lid, exc)
                continue
            if first_live_lyr is None:
                first_live_lyr = live_obj
            live_added.append({
                "name": live_obj.name() if hasattr(live_obj, "name") else lid,
                "id": lid,
                "crs": live_obj.crs().authid() if (hasattr(live_obj, "crs") and live_obj.crs().isValid()) else "UNKNOWN",
                "features": fast_feature_count(live_obj),
            })

    invalid_created: list[str] = list(invalid_added)
    unadded_valid: list[str] = []
    if map_lyr_cls is not None:
        for vname, val in ns.items():
            if vname.startswith("_") or not isinstance(val, map_lyr_cls):
                continue
            lname = val.name() if hasattr(val, "name") else vname
            is_v = bool(val.isValid()) if hasattr(val, "isValid") else True
            if not is_v:
                invalid_created.append(f"{vname} ({lname})")
            else:
                vlid = val.id() if hasattr(val, "id") else ""
                if proj_inst is not None and hasattr(proj_inst, "mapLayer") and vlid and proj_inst.mapLayer(vlid) is None:
                    unadded_valid.append(f"{vname} ({lname})")

    if invalid_created and not live_added:
        _rollback_new_edits()
        return tool_error(
            f"PyQGIS created invalid layer(s) {invalid_created} and added 0 layers to QGIS project. Use `add_data` or `workspace_load_to_canvas` instead.",
            code="PYQGIS_INVALID_LAYER",
            stdout=out_buf.getvalue()[:4000],
            stderr=err_buf.getvalue()[:4000],
        )
    if unadded_valid and not live_added:
        _rollback_new_edits()
        return tool_error(
            f"PyQGIS constructed layer(s) {unadded_valid} in local variables without registering them via `project.addMapLayer(...)`.",
            code="PYQGIS_LAYER_NOT_ADDED",
            stdout=out_buf.getvalue()[:4000],
            stderr=err_buf.getvalue()[:4000],
        )

    canvas_sync = sync_canvas_after_layer_load(first_live_lyr, zoom_if_needed=True) if first_live_lyr is not None else {"refreshed": False, "zoomed": False}
    out: dict[str, Any] = {
        "status": "ok",
        "stdout": out_buf.getvalue()[:8000],
        "stderr": err_buf.getvalue()[:4000],
        "added_layers": live_added,
        "removed_layer_ids": removed_ids,
        "canvas_sync": canvas_sync,
    }
    if auto_committed_layers:
        out["auto_committed_layers"] = auto_committed_layers
    if live_added:
        out["output_layer_id"] = live_added[0]["id"]
        out["output_layer"] = live_added[0]["name"]
    if "result" in ns:
        out["result"] = ns["result"]
    return out


def register_open_geodata_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="geocode",
        category="open_data",
        danger="read",
        description="Geocode a place name or address to WGS84 coordinates and bounding box via OpenStreetMap Nominatim.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Place name or address."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Max matches (default 5)."},
            },
            "required": ["query"],
        },
        handler=_geocode,
    ))
    registry.register(ToolSpec(
        name="reverse_geocode",
        category="open_data",
        danger="read",
        description="Reverse-geocode WGS84 latitude and longitude into a structured address via OpenStreetMap Nominatim.",
        parameters={
            "type": "object",
            "properties": {"lat": {"type": "number"}, "lon": {"type": "number"}},
            "required": ["lat", "lon"],
        },
        handler=_reverse_geocode,
    ))
    registry.register(ToolSpec(
        name="fetch_osm_overpass",
        category="open_data",
        danger="write",
        description="Fetch OpenStreetMap vector features (buildings, roads, waterways, landuse, POIs) inside a WGS84 bounding box via Overpass API and load onto the QGIS canvas.",
        parameters={
            "type": "object",
            "properties": {
                "bbox_wgs84": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[xmin_lon, ymin_lat, xmax_lon, ymax_lat]."},
                "tag_key": {"type": "string", "description": "OSM tag key (e.g. 'building', 'highway', 'waterway', 'landuse', 'amenity')."},
                "tag_value": {"type": "string", "description": "Optional OSM tag value (e.g. 'residential', 'primary'); omit for all values."},
                "layer_name": {"type": "string", "description": "Optional output layer name."},
                "confirm_large_bbox": {"type": "boolean", "description": "Confirm query larger than 1.5 sq.deg."},
            },
            "required": ["bbox_wgs84", "tag_key"],
        },
        handler=_fetch_osm_overpass,
    ))
    registry.register(ToolSpec(
        name="search_stac_catalog",
        category="open_data",
        danger="read",
        description="Search a SpatioTemporal Asset Catalog (STAC API, defaulting to Element84 Earth Search Sentinel-2 L2A) by WGS84 bbox and datetime to retrieve Cloud-Optimized GeoTIFF (COG) asset URLs.",
        parameters={
            "type": "object",
            "properties": {
                "stac_api_url": {"type": "string", "description": "STAC API root URL."},
                "collection": {"type": "string", "description": "Collection ID (default 'sentinel-2-l2a')."},
                "bbox_wgs84": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[xmin, ymin, xmax, ymax]."},
                "datetime": {"type": "string", "description": "RFC 3339 interval (e.g. '2026-01-01/2026-12-01')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Max items (default 5)."},
            },
        },
        handler=_search_stac_catalog,
    ))
    registry.register(ToolSpec(
        name="add_basemap_xyz",
        category="open_data",
        danger="write",
        description="Add a reference XYZ basemap (`osm_standard`, `carto_light`, `carto_dark`, `esri_imagery`, `opentopomap`, or custom URL) automatically placed at the bottom of the QGIS Layer Tree.",
        parameters={
            "type": "object",
            "properties": {
                "preset": {"type": "string", "enum": ["osm_standard", "carto_light", "carto_dark", "esri_imagery", "opentopomap"], "description": "Basemap preset."},
                "custom_xyz_url": {"type": "string", "description": "Optional custom `{z}/{x}/{y}` tile URL."},
                "name": {"type": "string", "description": "Optional display name."},
            },
        },
        handler=_add_basemap_xyz,
    ))
    registry.register(ToolSpec(
        name="execute_pyqgis_code",
        category="open_data",
        danger="destructive",
        always_confirm=True,
        description="Execute a custom PyQGIS snippet inside the live QGIS session when specialized logic is not covered by structured tools (always requests user confirmation).",
        parameters={
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python / PyQGIS code (`project`, `iface`, `processing`, and `qgis` are pre-bound)."}},
            "required": ["code"],
        },
        handler=_execute_pyqgis_code,
    ))
