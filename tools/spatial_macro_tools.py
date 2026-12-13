# SPDX-License-Identifier: GPL-2.0-or-later
"""
Gold-Standard Composite Macro-Tools & DAG Pre-Flight Planner (Clean-Room, Windows & Qt5/Qt6 Hardened).

Fixes all Windows & Qt6 edge cases:
- Uses `qgs_field(...)` (`QMetaType.Type` on Qt6 / `QVariant` on Qt5).
- Uses `to_sqlite_ro_uri(...)` (`file:///C:/.../out.gpkg?mode=ro` RFC 8089 URI on Windows & UNCs).
- Uses `detach_locked_canvas_layers(...)` + `release_qgis_handle(...)` (`del` + `gc.collect()`) to prevent
  Windows NTFS `[WinError 32]` mandatory file-lock errors during GeoPackage creation and inspection.
- Uses `sanitize_windows_filename(...)` on generated table/file names.
"""

from __future__ import annotations

import logging

import datetime
import json
import math
import os
import sqlite3
from typing import Any

from qgis.PyQt.QtGui import QColor

from ..core.compat import (
    add_layer_cartographic,
    build_no_geom_request,
    clean_attr_value,
    detach_locked_canvas_layers,
    fast_feature_count,
    is_raster_layer,
    is_run_cancelled,
    is_vector_layer,
    make_coord_transform,
    qgs_field,
    reattach_canvas_layers,
    release_qgis_handle,
    run_processing_safe,
    sanitize_windows_filename,
    sort_layer_tree_cartographic,
    to_sqlite_ro_uri,
)
from ..core.connected_folders import resolve_in_connected_folders
from ..core.output_guard import get_step_budget, get_task_batch_limit
from ..core.settings import SettingsStore
from ..core.spatial_harness import (
    EpisodicSpatialMemory,
    classify_field_aggregation,
    detect_swapped_lat_lon,
    inspect_cartographic_state,
    layer_wgs84_bounds,
    recommend_projected_crs,
    resolve_qgis_layer,
)
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

COLORBREWER_PALETTES: dict[str, list[str]] = {
    "YlGnBu": ["#ffffd9", "#c7e9b4", "#7fcdbb", "#41b6c4", "#1d91c0", "#225ea8", "#0c2c84"],
    "YlOrRd": ["#ffffb2", "#fed976", "#feb24c", "#fd8d3c", "#fc4e2a", "#e31a1c", "#b10026"],
    "Blues": ["#eff3ff", "#c6dbef", "#9ecae1", "#6baed6", "#4292c6", "#2171b5", "#084594"],
    "Greens": ["#edf8e9", "#c7e9c0", "#a1d99b", "#74c476", "#41ab5d", "#238b45", "#005a32"],
    "Viridis": ["#fde725", "#90d743", "#35b779", "#21918c", "#31688e", "#443983", "#440154"],
    "RdBu": ["#b2182b", "#ef8a62", "#fddbc7", "#f7f7f7", "#d1e5f0", "#67a9cf", "#2166ac"],
    "BrBG": ["#8c510a", "#d8b365", "#f6e8c3", "#f5f5f5", "#c7eae5", "#5ab4ac", "#01665e"],
    "RdYlGn": ["#d73027", "#fc8d59", "#fee08b", "#ffffbf", "#d9ef8b", "#91cf60", "#1a9850"],
    "Set2": ["#66c2a5", "#fc8d62", "#8da0cb", "#e78ac3", "#a6d854", "#ffd92f", "#e5c494", "#b3b3b3"],
    "Paired": ["#a6cee3", "#1f78b4", "#b2df8a", "#33a02c", "#fb9a99", "#e31a1c", "#fdbf6f", "#ff7f00"],
    "Dark2": ["#1b9e77", "#d95f02", "#7570b3", "#e7298a", "#66a61e", "#e6ab02", "#a6761d", "#666666"],
}


def _interp_colors(hex_colors: list[str], n: int) -> list[str]:
    if n <= 1:
        return [hex_colors[-1]]
    if n == len(hex_colors):
        return list(hex_colors)
    out: list[str] = []
    m = len(hex_colors) - 1
    for i in range(n):
        pos = (i / float(n - 1)) * m
        lo = int(math.floor(pos))
        hi = min(m, lo + 1)
        frac = pos - lo
        c1, c2 = QColor(hex_colors[lo]), QColor(hex_colors[hi])
        r = int(round(c1.red() + frac * (c2.red() - c1.red())))
        g = int(round(c1.green() + frac * (c2.green() - c1.green())))
        b = int(round(c1.blue() + frac * (c2.blue() - c1.blue())))
        out.append(f"#{r:02x}{g:02x}{b:02x}")
    return out


def enforce_cartographic_z_order() -> list[str]:
    """C++-safe stable cartographic ordering: Point -> Line -> Polygon -> Raster -> Basemap."""
    try:
        return sort_layer_tree_cartographic(recursive=True)
    except Exception:
        return []


def _plan_spatial_workflow(args: dict[str, Any], settings: SettingsStore | None = None) -> dict[str, Any]:
    goal = str(args.get("goal") or "").strip()
    in_refs = [str(x).strip() for x in (args.get("input_layers") or []) if str(x).strip()]
    req_fields = args.get("required_fields") or {}
    purpose = str(args.get("analysis_type") or "general").strip().lower()
    steps = [str(s).strip() for s in (args.get("steps") or []) if str(s).strip()]

    audits: list[dict[str, Any]] = []
    blockers: list[str] = []
    bboxes: list[tuple[str, tuple[float, float, float, float]]] = []
    semantics: dict[str, dict[str, str]] = {}

    for ref in in_refs:
        lyr = resolve_qgis_layer(ref)
        if lyr is None:
            blockers.append(f"Input layer '{ref}' not found in QGIS project.")
            continue
        b = layer_wgs84_bounds(lyr)
        row: dict[str, Any] = {
            "name": lyr.name(),
            "id": lyr.id(),
            "crs": lyr.crs().authid() if lyr.crs().isValid() else "UNKNOWN",
            "is_geographic_degrees": bool(lyr.crs().isValid() and lyr.crs().isGeographic()),
        }
        if hasattr(lyr, "featureCount"):
            fc = fast_feature_count(lyr)
            row["features"] = fc if fc is not None else "remote_stream"
            if fc == 0:
                blockers.append(f"Layer '{lyr.name()}' has 0 features.")
            fnames = [f.name() for f in lyr.fields()]
            row["fields"] = fnames[:40]
            semantics[lyr.name()] = {fn: classify_field_aggregation(fn) for fn in fnames[:40]}
            exp_cols = req_fields.get(ref) or req_fields.get(lyr.name()) or []
            miss_c = [c for c in exp_cols if c not in fnames]
            if miss_c:
                blockers.append(f"Layer '{lyr.name()}' lacks required field(s) {miss_c}.")
        if b is not None:
            row["bbox_wgs84"] = [round(v, 5) for v in b]
            bboxes.append((lyr.name(), b))
            sw = detect_swapped_lat_lon(*b)
            if sw:
                blockers.append(f"{lyr.name()}: {sw}")
        audits.append(row)

    overlaps: list[str] = []
    if len(bboxes) >= 2:
        ux0 = min(b[0] for _, b in bboxes)
        uy0 = min(b[1] for _, b in bboxes)
        ux1 = max(b[2] for _, b in bboxes)
        uy1 = max(b[3] for _, b in bboxes)
        for i in range(len(bboxes)):
            for j in range(i + 1, len(bboxes)):
                n1, b1 = bboxes[i]
                n2, b2 = bboxes[j]
                if (b1[2] < b2[0]) or (b2[2] < b1[0]) or (b1[3] < b2[1]) or (b2[3] < b1[1]):
                    blockers.append(f"DISJOINT_EXTENTS: '{n1}' and '{n2}' have zero spatial overlap in WGS 84.")
                else:
                    overlaps.append(f"'{n1}' <-> '{n2}': extents overlap.")
        crs_rec = recommend_projected_crs(ux0, uy0, ux1, uy1, purpose=purpose)
    elif len(bboxes) == 1:
        crs_rec = recommend_projected_crs(*bboxes[0][1], purpose=purpose)
    else:
        crs_rec = {"recommended_epsg": "EPSG:3857", "rationale": "No valid layer extent available yet."}

    eff = str(args.get("effort") or (settings.effort_level if settings is not None else "medium") or "medium").strip().lower()
    max_tasks = get_task_batch_limit(eff)
    max_steps = get_step_budget(eff)
    over_budget = len(steps) > max_tasks

    out_plan: dict[str, Any] = {
        "feasible": len(blockers) == 0,
        "goal": goal,
        "blockers": blockers,
        "recommended_crs": crs_rec,
        "layers_audited": audits,
        "overlap_checks": overlaps,
        "field_aggregation_semantics": semantics,
        "validated_steps": steps,
        "effort_budget": {
            "effort": eff,
            "max_tasks_per_run": max_tasks,
            "max_steps_per_run": max_steps,
        },
        "task_limit_exceeded": over_budget,
        "batch_1_execute_now": steps[:max_tasks] if over_budget else steps,
        "deferred_next_batch": steps[max_tasks:] if over_budget else [],
    }
    if over_budget:
        out_plan["task_limit_notice"] = (
            f"Workflow ini berisi {len(steps)} task (batas optimal Effort {eff.capitalize()}: "
            f"{max_tasks} task / {max_steps} step sekali jalan). Jalankan Batch 1 ({max_tasks} task pertama) dulu, "
            f"lalu taruh sisa {len(steps) - max_tasks} task ke tombol Action Chip."
        )
    if len(steps) >= 6:
        out_plan["processing_model_tip"] = (
            "Workflow >= 6 task berantai lebih hemat waktu dan token jika disimpan sebagai Processing Model (.model3) di QGIS untuk pemakaian rutin."
        )
    return out_plan


def _prepare_clean_layer(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsCoordinateReferenceSystem, QgsDistanceArea, QgsProject, QgsWkbTypes

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not is_vector_layer(lyr):
        return tool_error("Source vector layer not found.", code="LAYER_NOT_FOUND")

    proj = QgsProject.instance()
    fc_fast = fast_feature_count(lyr)
    in_count = fc_fast if fc_fast is not None else -1
    inv_cnt, null_cnt = 0, 0
    # Cap Python GEOS pre-scan to <= 12,000 features; larger datasets go straight to compiled C++ fixgeometries!
    run_cpp_direct = in_count < 0 or in_count > 12000
    if not run_cpp_direct:
        for idx_f, feat in enumerate(lyr.getFeatures()):
            if (idx_f & 255) == 0 and is_run_cancelled():
                return tool_error("Layer preparation cancelled by user.", code="CANCELLED")
            g = feat.geometry()
            if g is None or g.isNull() or g.isEmpty():
                null_cnt += 1
            elif not g.isGeosValid():
                inv_cnt += 1

    work = lyr
    steps_done: list[str] = []
    if bool(args.get("fix_geometries", True)) and (run_cpp_direct or inv_cnt > 0):
        work = run_processing_safe("native:fixgeometries", {"INPUT": work, "METHOD": 1, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        steps_done.append("Repaired invalid GEOS geometries via C++ engine." if run_cpp_direct else f"Repaired {inv_cnt} invalid GEOS geometries.")
    if bool(args.get("drop_null_geometries", True)) and (run_cpp_direct or null_cnt > 0):
        work = run_processing_safe("native:removenullgeometries", {"INPUT": work, "REMOVE_EMPTY": True, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        steps_done.append("Removed null/empty geometries." if run_cpp_direct else f"Removed {null_cnt} null/empty geometries.")

    raw_crs = str(args.get("target_crs") or "auto").strip()
    crs_rec: dict[str, Any] = {}
    if raw_crs.lower() == "auto":
        b = layer_wgs84_bounds(lyr)
        if b is not None:
            crs_rec = recommend_projected_crs(*b, purpose=str(args.get("purpose") or "general"))
            target_auth = crs_rec["recommended_epsg"]
        else:
            target_auth = lyr.crs().authid()
    elif raw_crs.lower() in ("keep", "none", ""):
        target_auth = lyr.crs().authid()
    else:
        target_auth = f"EPSG:{raw_crs}" if raw_crs.isdigit() else raw_crs

    tcrs = QgsCoordinateReferenceSystem(target_auth)
    if not tcrs.isValid():
        return tool_error(f"Invalid target CRS '{target_auth}'.")

    if work.crs() != tcrs or work is lyr:
        work = run_processing_safe("native:reprojectlayer", {"INPUT": work, "TARGET_CRS": tcrs, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        if lyr.crs() != tcrs:
            steps_done.append(f"Reprojected from {lyr.crs().authid()} to {tcrs.authid()}.")

    gtype = QgsWkbTypes.geometryDisplayString(work.geometryType())
    added_flds: list[str] = []
    if bool(args.get("add_geodesic_metrics", True)) and gtype in ("Polygon", "Line"):
        da = QgsDistanceArea()
        da.setSourceCrs(work.crs(), proj.transformContext())
        da.setEllipsoid(proj.ellipsoid() or "WGS84")
        pr = work.dataProvider()
        ex_names = {f.name().lower() for f in work.fields()}
        to_add = []
        if gtype == "Polygon" and "area_ha" not in ex_names:
            to_add.append(qgs_field("area_ha", "double", 18, 4))
            added_flds.append("area_ha")
        l_col = "perim_m" if gtype == "Polygon" else "length_m"
        if l_col not in ex_names:
            to_add.append(qgs_field(l_col, "double", 18, 2))
            added_flds.append(l_col)
        if to_add:
            pr.addAttributes(to_add)
            work.updateFields()
            ia = work.fields().indexFromName("area_ha")
            il = work.fields().indexFromName(l_col)
            upd: dict[int, dict[int, float]] = {}
            for feat in work.getFeatures():
                g = feat.geometry()
                if g is None or g.isEmpty():
                    continue
                m: dict[int, float] = {}
                if ia >= 0:
                    m[ia] = round(float(da.measureArea(g)) / 10000.0, 4)
                if il >= 0:
                    m[il] = round(float(da.measurePerimeter(g) if gtype == "Polygon" else da.measureLength(g)), 2)
                if m:
                    upd[feat.id()] = m
            if upd:
                pr.changeAttributeValues(upd)
            steps_done.append(f"Added ellipsoidal {added_flds} via QgsDistanceArea.")

    try:
        run_processing_safe("native:createspatialindex", {"INPUT": work}, project=proj)
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 285)

    work.setName(str(args.get("output_name") or f"{lyr.name()}_clean").strip())
    add_layer_cartographic(proj, work)
    out_fc = int(work.featureCount())
    return {
        "status": "ok",
        "output_layer": work.name(),
        "output_layer_id": work.id(),
        "crs": work.crs().authid(),
        "crs_recommendation": crs_rec,
        "input_features": in_count if in_count >= 0 else out_fc,
        "output_features": out_fc,
        "invalid_geometries_repaired": inv_cnt,
        "added_geodesic_fields": added_flds,
        "steps_executed": steps_done,
    }


def _spatial_aggregate_smart(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsSpatialIndex, QgsWkbTypes

    mode = str(args.get("mode") or "spatial_join").strip().lower()
    target_lyr = resolve_qgis_layer(str(args.get("target_layer") or ""))
    if target_lyr is None:
        return tool_error("Target layer not found.", code="LAYER_NOT_FOUND")

    proj = QgsProject.instance()
    predicate = str(args.get("predicate") or "intersects").strip().lower()

    if mode == "dissolve":
        g_fields = [f for f in (args.get("group_fields") or []) if target_lyr.fields().indexFromName(str(f)) >= 0]
        zone_lyr = run_processing_safe("native:dissolve", {"INPUT": target_lyr, "FIELD": g_fields, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        join_lyr = target_lyr
    else:
        join_lyr = resolve_qgis_layer(str(args.get("join_layer") or ""))
        if join_lyr is None:
            return tool_error("Join layer not found for spatial_join mode.", code="LAYER_NOT_FOUND")
        zone_lyr = run_processing_safe("native:reprojectlayer", {"INPUT": target_lyr, "TARGET_CRS": target_lyr.crs(), "OUTPUT": "memory:"}, project=proj)["OUTPUT"]

    req_f = [str(x).strip() for x in (args.get("fields") or []) if str(x).strip()]
    num_f = [
        f.name() for f in join_lyr.fields()
        if f.isNumeric() and (not req_f or f.name() in req_f) and not (mode == "dissolve" and f.name() in (args.get("group_fields") or []))
    ]
    exp_sum = {str(x).strip() for x in (args.get("sum_fields") or [])}
    exp_wm = {str(x).strip() for x in (args.get("weighted_mean_fields") or [])}

    if exp_sum and not bool(args.get("force_raw_sum", False)):
        bad = [f for f in exp_sum if classify_field_aggregation(f) == "intensive"]
        if bad:
            return tool_error(
                f"Anti-MAUP Guard: Refusing to `SUM` intensive rate/density field(s) {bad}. Use `weighted_mean_fields` or automatic classification.",
                code="MAUP_AGGREGATION_GUARD",
            )

    ext_cols, int_cols = [], []
    for fn in num_f[:20]:
        if fn in exp_wm or (fn not in exp_sum and classify_field_aggregation(fn) == "intensive"):
            int_cols.append(fn)
        else:
            ext_cols.append(fn)

    xf = make_coord_transform(join_lyr.crs(), zone_lyr.crs(), proj) if join_lyr.crs() != zone_lyr.crs() else None
    j_recs: list[tuple[int, Any, dict[str, float]]] = []
    sp_idx = QgsSpatialIndex()
    for jf in join_lyr.getFeatures():
        jg = QgsGeometry(jf.geometry())
        if jg is None or jg.isEmpty():
            continue
        if xf is not None:
            jg.transform(xf)
        vals: dict[str, float] = {}
        for col in ext_cols + int_cols:
            rv = clean_attr_value(jf[col])
            if rv is not None:
                try:
                    vals[col] = float(rv)
                except (TypeError, ValueError):
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 364)
        rid = len(j_recs)
        j_recs.append((rid, jg, vals))
        bf = QgsFeature(rid)
        bf.setGeometry(jg)
        sp_idx.addFeature(bf)

    pr = zone_lyr.dataProvider()
    ex_z = {f.name() for f in zone_lyr.fields()}
    specs: list[tuple[str, str, str]] = [("join_count", "count", "join_count")]
    for c in ext_cols:
        oc = f"{c}_sum" if f"{c}_sum" not in ex_z else f"{c}_tot"
        specs.append((c, "sum", oc))
    for c in int_cols:
        oc = f"{c}_wmean" if f"{c}_wmean" not in ex_z else f"{c}_avg"
        specs.append((c, "wmean", oc))

    new_qgs = [
        qgs_field(oc, "int" if k == "count" else "double", 18, 0 if k == "count" else 4)
        for (_, k, oc) in specs
        if oc not in ex_z
    ]
    if new_qgs:
        pr.addAttributes(new_qgs)
        zone_lyr.updateFields()

    poly_both = (
        QgsWkbTypes.geometryDisplayString(join_lyr.geometryType()) == "Polygon"
        and QgsWkbTypes.geometryDisplayString(zone_lyr.geometryType()) == "Polygon"
    )
    upd: dict[int, dict[int, Any]] = {}
    matched = 0

    for zf in zone_lyr.getFeatures():
        zg = zf.geometry()
        if zg is None or zg.isEmpty():
            continue
        hits: list[tuple[float, float, dict[str, float]]] = []
        for cid in sp_idx.intersects(zg.boundingBox()):
            _, jg, vals = j_recs[cid]
            if predicate == "within":
                if not jg.within(zg):
                    continue
                hits.append((max(1e-9, jg.area()) if poly_both else 1.0, 1.0, vals))
            elif predicate == "contains":
                if not zg.within(jg):
                    continue
                r = (zg.area() / jg.area()) if (poly_both and jg.area() > 0) else 1.0
                hits.append((max(1e-9, zg.area()) if poly_both else 1.0, r, vals))
            else:
                if not zg.intersects(jg):
                    continue
                if poly_both:
                    inter = zg.intersection(jg)
                    ia = inter.area() if (inter is not None and not inter.isEmpty()) else 0.0
                    if ia <= 1e-11:
                        continue
                    sa = jg.area()
                    if predicate == "largest_overlap" and sa > 0 and (ia / sa) < 0.5:
                        continue
                    r = min(1.0, ia / sa) if (sa > 0 and bool(args.get("apportion_extensive_by_area", False))) else 1.0
                    hits.append((ia, r, vals))
                else:
                    hits.append((1.0, 1.0, vals))

        if hits:
            matched += 1
        row_u: dict[int, Any] = {}
        for (sc, k, oc) in specs:
            fi = zone_lyr.fields().indexFromName(oc)
            if fi < 0:
                continue
            if k == "count":
                row_u[fi] = len(hits)
            elif k == "sum":
                row_u[fi] = round(sum(v[sc] * r for (_, r, v) in hits if sc in v), 4) if hits else 0.0
            elif k == "wmean":
                num = sum(v[sc] * w for (w, _, v) in hits if sc in v)
                den = sum(w for (w, _, v) in hits if sc in v)
                row_u[fi] = round(num / den, 4) if den > 0 else None
        upd[zf.id()] = row_u

    if upd:
        pr.changeAttributeValues(upd)

    zone_lyr.setName(str(args.get("output_name") or f"{target_lyr.name()}_{mode}_smart").strip())
    add_layer_cartographic(proj, zone_lyr)
    return {
        "status": "ok",
        "output_layer": zone_lyr.name(),
        "output_layer_id": zone_lyr.id(),
        "zones_total": int(zone_lyr.featureCount()),
        "zones_matched": matched,
        "boundary_touches_excluded": poly_both,
        "extensive_sum_fields": [oc for (_, k, oc) in specs if k == "sum"],
        "intensive_area_weighted_mean_fields": [oc for (_, k, oc) in specs if k == "wmean"],
    }


def _apply_cartographic_theme(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsClassificationEqualInterval,
        QgsClassificationJenks,
        QgsClassificationQuantile,
        QgsGraduatedSymbolRenderer,
        QgsPalLayerSettings,
        QgsRendererCategory,
        QgsSymbol,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayerSimpleLabeling,
    )

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    field = str(args.get("field") or "").strip()
    if lyr is None or not hasattr(lyr, "fields"):
        return tool_error("Vector layer not found.", code="LAYER_NOT_FOUND")
    from qgis.core import QgsField
    flds = lyr.fields()
    idx_f = flds.indexFromName(field)
    if idx_f < 0:
        return tool_error(f"Field '{field}' not found on '{lyr.name()}'.")

    base_sym = QgsSymbol.defaultSymbol(lyr.geometryType())
    if base_sym is None:
        return tool_error(f"Layer '{lyr.name()}' is an attribute-only table without renderable geometry.")

    fld = QgsField(flds.field(idx_f))
    req_attr = build_no_geom_request([idx_f])
    scheme = str(args.get("scheme") or "auto").strip().lower()
    n_cls = max(3, min(9, int(args.get("classes") or 5)))
    pal_req = str(args.get("palette") or "auto").strip()

    if fld.isNumeric() and scheme != "categorized":
        vals = []
        for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
            if (r_i & 1023) == 0 and is_run_cancelled():
                return tool_error("Symbology classification cancelled by user.", code="CANCELLED")
            v = clean_attr_value(feat[idx_f])
            if v is not None:
                try:
                    fv = float(v)
                    if math.isfinite(fv):
                        vals.append(fv)
                except (TypeError, ValueError):
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 503)
        if not vals:
            return tool_error(f"Numeric field '{field}' has no finite values.")
        vals.sort()
        mean = sum(vals) / len(vals)
        std = math.sqrt(sum((x - mean) ** 2 for x in vals) / max(1, len(vals)))
        skew = (sum(((x - mean) / std) ** 3 for x in vals) / len(vals)) if std > 1e-12 else 0.0
        pal = ("RdBu" if (vals[0] < 0.0 < vals[-1]) else "YlGnBu") if (pal_req == "auto" or pal_req not in COLORBREWER_PALETTES) else pal_req
        base_hex = list(reversed(COLORBREWER_PALETTES[pal])) if bool(args.get("invert_palette", False)) else COLORBREWER_PALETTES[pal]
        method = ("jenks" if abs(skew) >= 0.75 else "quantile") if scheme in ("auto", "") else scheme
        eff_n = min(n_cls, max(2, len(set(vals))))
        colors = _interp_colors(base_hex, eff_n)

        rend = QgsGraduatedSymbolRenderer(field)
        rend.setClassificationMethod(
            QgsClassificationQuantile() if method == "quantile"
            else (QgsClassificationEqualInterval() if method == "equal_interval" else QgsClassificationJenks())
        )
        rend.setSourceSymbol(base_sym.clone())
        rend.updateClasses(lyr, eff_n)
        for i, rng in enumerate(rend.ranges()):
            if i < len(colors):
                s = rng.symbol().clone()
                s.setColor(QColor(colors[i]))
                rend.updateRangeSymbol(i, s)
            rend.updateRangeLabel(i, f"{rng.lowerValue():,.2f} – {rng.upperValue():,.2f}")
        lyr.setRenderer(rend)
    else:
        method = "categorized"
        pal = pal_req if pal_req in COLORBREWER_PALETTES else "Set2"
        base_hex = COLORBREWER_PALETTES[pal]
        uniq, seen = [], set()
        for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
            if (r_i & 1023) == 0 and is_run_cancelled():
                return tool_error("Symbology classification cancelled by user.", code="CANCELLED")
            v = clean_attr_value(feat[idx_f])
            if v is not None and str(v) not in seen:
                seen.add(str(v))
                uniq.append(v)
                if len(uniq) >= 24:
                    break
        cats = []
        for i, v in enumerate(uniq):
            s = base_sym.clone()
            s.setColor(QColor(base_hex[i % len(base_hex)]))
            cats.append(QgsRendererCategory(v, s, str(v)))
        lyr.setRenderer(QgsCategorizedSymbolRenderer(field, cats))

    lbl_f = str(args.get("label_field") or "").strip()
    if lbl_f and lyr.fields().indexFromName(lbl_f) >= 0:
        ps = QgsPalLayerSettings()
        ps.fieldName = lbl_f
        ps.enabled = True
        tf = QgsTextFormat()
        tf.setSize(9.0)
        tf.setColor(QColor("#1f2937"))
        tb = QgsTextBufferSettings()
        tb.setEnabled(True)
        tb.setSize(1.0)
        tb.setColor(QColor("#ffffff"))
        tf.setBuffer(tb)
        ps.setFormat(tf)
        lyr.setLabeling(QgsVectorLayerSimpleLabeling(ps))
        lyr.setLabelsEnabled(True)

    lyr.triggerRepaint()
    z_notes = enforce_cartographic_z_order()
    return {
        "status": "ok",
        "layer": lyr.name(),
        "field": field,
        "classification_method": method,
        "colorbrewer_palette": pal,
        "z_order_adjustments": z_notes,
        "symbolic_cartographic_audit": inspect_cartographic_state(),
    }


def _export_ogc_geopackage_bundle(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsLayerMetadata,
        QgsProject,
        QgsVectorFileWriter,
        QgsVectorLayer,
    )

    raw_out = str(args.get("output_path") or "").strip()
    if not raw_out.lower().endswith(".gpkg"):
        raw_out += ".gpkg"
    resolved_path, matched_cf, err = resolve_in_connected_folders(raw_out, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    refs = [str(x).strip() for x in (args.get("layers") or []) if str(x).strip()]
    if not refs:
        return tool_error("Provide at least one vector layer name/ID in `layers`.")

    proj = QgsProject.instance()
    os.makedirs(os.path.dirname(resolved_path), exist_ok=True)
    tcrs_raw = str(args.get("target_crs") or "").strip()
    tcrs = QgsCoordinateReferenceSystem(f"EPSG:{tcrs_raw}" if tcrs_raw.isdigit() else tcrs_raw) if tcrs_raw else None
    lineage = str(args.get("lineage_notes") or "Validated and bundled by Geo Copilot Spatial Harness.").strip()

    # Windows NTFS File-Lock Guard (`[WinError 32]` protection)
    detached = detach_locked_canvas_layers([resolved_path])
    exported: list[dict[str, Any]] = []
    try:
        if os.path.exists(resolved_path) and bool(args.get("overwrite", True)):
            release_qgis_handle()
            try:
                os.remove(resolved_path)
            except OSError:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 615)

        for idx, ref in enumerate(refs):
            lyr = resolve_qgis_layer(ref)
            if lyr is None or not is_vector_layer(lyr):
                return tool_error(f"Vector layer '{ref}' not found.")

            safe_stem = sanitize_windows_filename(lyr.name(), fallback=f"layer_{idx+1}")
            tbl = "".join(c if (c.isalnum() or c == "_") else "_" for c in safe_stem).strip("_").lower() or f"layer_{idx+1}"

            fc_fast = fast_feature_count(lyr)
            tot = fc_fast if fc_fast is not None else 0
            inv, emp, sampled_n = 0, 0, 0
            for feat in lyr.getFeatures():
                if (sampled_n & 255) == 0 and is_run_cancelled():
                    return tool_error("GeoPackage export cancelled by user.", code="CANCELLED")
                g = feat.geometry()
                if g is None or g.isEmpty():
                    emp += 1
                elif not g.isGeosValid():
                    inv += 1
                sampled_n += 1
                if sampled_n >= 10000:
                    break
            if tot <= 0:
                tot = sampled_n

            opts = QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName = "GPKG"
            opts.layerName = tbl
            opts.fileEncoding = "UTF-8"
            opts.layerOptions = ["SPATIAL_INDEX=YES"]
            opts.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
                if (idx > 0 and os.path.exists(resolved_path))
                else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
            )
            out_crs = tcrs if (tcrs is not None and tcrs.isValid()) else lyr.crs()
            if out_crs != lyr.crs():
                opts.ct = QgsCoordinateTransform(lyr.crs(), out_crs, proj.transformContext())

            rc, msg, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, resolved_path, proj.transformContext(), opts)
            if rc != QgsVectorFileWriter.WriterError.NoError:
                return tool_error(f"GeoPackage write failed for '{lyr.name()}': {msg}")

            gpkg_lyr = QgsVectorLayer(f"{resolved_path}|layername={tbl}", lyr.name(), "ogr")
            st_ok, md_ok = False, False
            if gpkg_lyr.isValid():
                if lyr.renderer() is not None:
                    gpkg_lyr.setRenderer(lyr.renderer().clone())
                try:
                    gpkg_lyr.saveStyleToDatabase(tbl, "Default Geo Copilot Style (QML + OGC SLD)", True, "")
                    st_ok = True
                except Exception:
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 660)
                try:
                    md = QgsLayerMetadata()
                    md.setTitle(lyr.name())
                    md.setAbstract(
                        f"ISO 19157-1 Quality (sampled {sampled_n}/{tot}) — Completeness: {sampled_n - emp}/{sampled_n}; "
                        f"Topological Validity (OGC SFA): {sampled_n - emp - inv}/{max(1, sampled_n - emp)}; CRS: {out_crs.authid()}."
                    )
                    md.setHistory([f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] {lineage}"])
                    gpkg_lyr.setMetadata(md)
                    gpkg_lyr.saveDefaultMetadata()
                    md_ok = True
                except Exception:
                    logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 673)
            del gpkg_lyr
            release_qgis_handle()

            exported.append({
                "table": tbl,
                "source_layer": lyr.name(),
                "crs": out_crs.authid(),
                "features": tot,
                "iso19157_sampled": sampled_n,
                "iso19157_valid_in_sample": sampled_n - emp - inv,
                "embedded_qml_and_ogc_sld": st_ok,
                "embedded_iso19157_metadata": md_ok,
            })

        # OGC GeoPackage 1.4 Core + R-Tree + SLD Style Table Compliance Verification (`?mode=ro`)
        ogc_audit = {
            "gpkg_spatial_ref_sys": False,
            "gpkg_contents": False,
            "gpkg_geometry_columns": False,
            "layer_styles_table": False,
            "rtree_indexes": [],
        }
        try:
            ro_uri = to_sqlite_ro_uri(resolved_path)
            conn = sqlite3.connect(ro_uri, uri=True)
            try:
                tbls = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                ogc_audit["gpkg_spatial_ref_sys"] = "gpkg_spatial_ref_sys" in tbls
                ogc_audit["gpkg_contents"] = "gpkg_contents" in tbls
                ogc_audit["gpkg_geometry_columns"] = "gpkg_geometry_columns" in tbls
                ogc_audit["layer_styles_table"] = "layer_styles" in tbls
                ogc_audit["rtree_indexes"] = [t for t in tbls if t.startswith("rtree_")]
            finally:
                conn.close()
        except Exception:
            logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 702)
    finally:
        reattach_canvas_layers(detached)

    sidecar = ""
    if bool(args.get("write_lineage_sidecar", False)):
        sidecar = resolved_path + ".lineage.json"
        with open(sidecar, "w", encoding="utf-8") as fh:
            json.dump({"standard": "ISO 19157-1:2023 & OGC GeoPackage 1.4", "tables": exported, "ogc_compliance": ogc_audit}, fh, indent=2)

    return {
        "status": "ok",
        "output_path": resolved_path,
        "connected_folder": matched_cf.label if matched_cf else "",
        "tables_exported": exported,
        "ogc_geopackage_compliance": ogc_audit,
        "lineage_sidecar": sidecar or "embedded_in_gpkg_only",
    }


def _audit_cartography_and_quality(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    carto = inspect_cartographic_state()
    checks: list[dict[str, Any]] = []
    try:
        from qgis.core import QgsProject
        refs = [str(x).strip() for x in (args.get("layers") or []) if str(x).strip()]
        lyrs = [resolve_qgis_layer(r) for r in refs if resolve_qgis_layer(r)] if refs else list(QgsProject.instance().mapLayers().values())
        for lyr in lyrs[:12]:
            if not is_vector_layer(lyr):
                continue
            sampled, inv, emp = 0, 0, 0
            for feat in lyr.getFeatures():
                g = feat.geometry()
                if g is None or g.isEmpty():
                    emp += 1
                elif not g.isGeosValid():
                    inv += 1
                sampled += 1
                if sampled >= 1000:
                    break
            wb = layer_wgs84_bounds(lyr)
            checks.append({
                "layer": lyr.name(),
                "crs": lyr.crs().authid(),
                "features": int(lyr.featureCount()),
                "invalid_in_sample": inv,
                "empty_in_sample": emp,
                "axis_warning": detect_swapped_lat_lon(*wb) if wb else None,
            })
    except Exception:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 752)

    lesson = str(args.get("record_project_lesson") or "").strip()
    if lesson:
        EpisodicSpatialMemory(settings).record_lesson(lesson)
    return {"cartographic_audit": carto, "iso19157_layer_quality": checks, "lesson_recorded": bool(lesson)}


def register_spatial_macro_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="plan_spatial_workflow",
        category="spatial_harness",
        danger="read",
        description="Validate a multi-step geospatial workflow DAG before executing tools: checks layer existence, pairwise WGS84 bbox overlap (GeoBenchX unsolvability gate), Anti-MAUP field semantics, and calculates exact local UTM or Equal-Area EPSG.",
        parameters={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Analytical goal."},
                "input_layers": {"type": "array", "items": {"type": "string"}, "description": "Input layer names or IDs."},
                "analysis_type": {"type": "string", "enum": ["general", "distance", "area", "density", "statistics"], "description": "Measurement focus."},
                "required_fields": {"type": "object", "description": "Optional {layer_name: [fields]} requirement map."},
                "steps": {"type": "array", "items": {"type": "string"}, "description": "Planned geoprocessing steps."},
            },
            "required": ["goal", "input_layers"],
        },
        handler=lambda a: _plan_spatial_workflow(a, settings),
    ))
    registry.register(ToolSpec(
        name="prepare_clean_layer",
        category="spatial_harness",
        danger="write",
        description="Non-destructive 4-in-1 vector preparation macro-tool: repairs invalid GEOS geometries, drops null geometries, reprojects to `target_crs` ('auto' computes local UTM or multi-zone Equal-Area EPSG), builds spatial index, and computes ellipsoidal `area_ha` / `length_m`.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Source vector layer name or ID."},
                "target_crs": {"type": "string", "description": "Target EPSG or 'auto' (default)."},
                "purpose": {"type": "string", "enum": ["general", "distance", "area"], "description": "CRS optimization goal."},
                "fix_geometries": {"type": "boolean", "description": "Repair invalid GEOS rings (default true)."},
                "drop_null_geometries": {"type": "boolean", "description": "Drop null/empty geometries (default true)."},
                "add_geodesic_metrics": {"type": "boolean", "description": "Add ellipsoidal `area_ha` and `length_m`/`perim_m` (default true)."},
                "output_name": {"type": "string", "description": "Optional output layer name."},
            },
            "required": ["layer"],
        },
        handler=_prepare_clean_layer,
    ))
    registry.register(ToolSpec(
        name="spatial_aggregate_smart",
        category="spatial_harness",
        danger="write",
        description="Anti-MAUP Spatial Join or Dissolve macro-tool: enforces OGC DE-9IM predicates (excluding zero-area boundary touches) and computes SUM for extensive counts plus true area-weighted means for intensive rates/densities.",
        parameters={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["spatial_join", "dissolve"], "description": "Aggregation mode."},
                "target_layer": {"type": "string", "description": "Target zone layer (or layer to dissolve)."},
                "join_layer": {"type": "string", "description": "Join source layer when mode='spatial_join'."},
                "group_fields": {"type": "array", "items": {"type": "string"}, "description": "Group columns when mode='dissolve'."},
                "predicate": {"type": "string", "enum": ["intersects", "within", "contains", "largest_overlap"], "description": "Spatial predicate."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of numeric fields."},
                "sum_fields": {"type": "array", "items": {"type": "string"}, "description": "Explicit extensive fields to SUM."},
                "weighted_mean_fields": {"type": "array", "items": {"type": "string"}, "description": "Explicit intensive fields for area-weighted mean."},
                "apportion_extensive_by_area": {"type": "boolean", "description": "Apportion extensive counts by intersection area ratio."},
                "output_name": {"type": "string", "description": "Optional output layer name."},
            },
            "required": ["target_layer"],
        },
        handler=_spatial_aggregate_smart,
    ))
    registry.register(ToolSpec(
        name="apply_cartographic_theme",
        category="spatial_harness",
        danger="write",
        description="Perceptual Cartography Compiler: applies skewness-aware Jenks, Quantile, or Categorized classification with ColorBrewer 2.0 colorblind-safe palettes, optional halo labels, Point->Line->Polygon->Raster z-order, and Symbolic Cartographic Audit.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "field": {"type": "string", "description": "Attribute column to map."},
                "scheme": {"type": "string", "enum": ["auto", "jenks", "quantile", "equal_interval", "categorized"], "description": "Classification scheme."},
                "palette": {"type": "string", "enum": ["auto", "YlGnBu", "YlOrRd", "Blues", "Greens", "Viridis", "RdBu", "BrBG", "RdYlGn", "Set2", "Paired", "Dark2"], "description": "ColorBrewer 2.0 palette."},
                "classes": {"type": "integer", "minimum": 3, "maximum": 9, "description": "Number of classes (default 5)."},
                "invert_palette": {"type": "boolean", "description": "Invert ramp direction."},
                "label_field": {"type": "string", "description": "Optional label attribute with halo buffer."},
            },
            "required": ["layer", "field"],
        },
        handler=_apply_cartographic_theme,
    ))
    registry.register(ToolSpec(
        name="export_ogc_geopackage_bundle",
        category="spatial_harness",
        danger="write",
        description="Export vector layers to an OGC-compliant GeoPackage (.gpkg) inside a Read & Write Connected Folder with Windows NTFS lock protection, verified R-tree indexes, embedded QML + OGC SLD styles, and embedded ISO 19157-1 lineage metadata.",
        parameters={
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Destination .gpkg path inside a Read & Write Connected Folder."},
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Vector layer names or IDs to bundle."},
                "target_crs": {"type": "string", "description": "Optional target EPSG code."},
                "lineage_notes": {"type": "string", "description": "ISO 19157-1 processing lineage note embedded into GeoPackage metadata."},
                "overwrite": {"type": "boolean", "description": "Overwrite existing .gpkg safely (default true)."},
                "write_lineage_sidecar": {"type": "boolean", "description": "Also write `.lineage.json` sidecar (default false)."},
            },
            "required": ["output_path", "layers"],
        },
        handler=lambda a: _export_ogc_geopackage_bundle(a, settings),
    ))
    registry.register(ToolSpec(
        name="audit_cartography_and_quality",
        category="spatial_harness",
        danger="read",
        description="Run a ~80-token Symbolic Cartographic & ISO 19157-1 Spatial Quality Audit across visible layers and layouts (works even on text-only non-Vision models): detects occlusion, class imbalance, missing label halos, invalid geometries, and records optional project lessons.",
        parameters={
            "type": "object",
            "properties": {
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Optional layer names/IDs to audit."},
                "record_project_lesson": {"type": "string", "description": "Optional concise project convention (<140 chars) to save in Episodic Spatial Memory."},
            },
        },
        handler=lambda a: _audit_cartography_and_quality(a, settings),
    ))
