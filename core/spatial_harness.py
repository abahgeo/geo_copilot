# SPDX-License-Identifier: GPL-2.0-or-later
"""
Gold-Standard Spatial Intelligence Harness for Geo Copilot (Clean-Room Core).

Elevates any LLM (including small, cheap, local, or text-only non-Vision models)
to senior GIS analyst & cartographer precision via five deterministic engines:
1. Geodesic & Projected CRS Calculator (auto local UTM EPSG vs multi-zone Equal-Area + SRGI2013 notes).
2. Pre-Flight Spatial Interceptor (0-token Smart Auto-Heal for OGC invariants + Strict Coach with
   pre-computed EPSG/bbox/MAUP hints for metric-on-degrees traps, GeoBenchX disjoint-bbox unsolvability,
   DE-9IM predicates, and Anti-MAUP intensive vs extensive aggregation).
3. Statistical & Aggregation Semantics Classifier (PySAL / Tobler area-weighted mean enforcement).
4. 6 Modular Geospatial Domain Skill Packs (token-frugal contextual SOP injection).
5. Post-Execution Spatial Sanity Digest, Symbolic Cartographic Inspector (~80 tokens for text-only & Vision models),
   and Compact Episodic Project Reflexion Memory.
"""

from __future__ import annotations

import logging

import json
import math
import os
import re
from typing import Any

from .compat import build_no_geom_request, clean_attr_value, fast_feature_count, is_raster_layer, is_vector_layer, make_coord_transform
from .settings import SettingsStore


def recommend_projected_crs(
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    *,
    purpose: str = "general",
) -> dict[str, Any]:
    """Computes optimal projected CRS from geographic WGS84 bounds (single-zone UTM vs multi-zone Equal-Area)."""
    lon_min, lon_max = min(float(xmin), float(xmax)), max(float(xmin), float(xmax))
    lat_min, lat_max = min(float(ymin), float(ymax)), max(float(ymin), float(ymax))
    lon_c = 0.5 * (lon_min + lon_max)
    lat_c = 0.5 * (lat_min + lat_max)

    lon_clamped = max(-179.999, min(179.999, lon_c))
    zone_c = max(1, min(60, int(math.floor((lon_clamped + 180.0) / 6.0)) + 1))
    zone_min = max(1, min(60, int(math.floor((max(-179.999, lon_min) + 180.0) / 6.0)) + 1))
    zone_max = max(1, min(60, int(math.floor((min(179.999, lon_max) + 180.0) / 6.0)) + 1))

    is_north = lat_c >= 0.0
    utm_epsg = f"EPSG:{32600 + zone_c if is_north else 32700 + zone_c}"
    hemi = "N" if is_north else "S"
    span_lon = abs(lon_max - lon_min)
    multi_zone = (zone_min != zone_max) and (span_lon > 6.5)

    in_indonesia = (94.0 <= lon_c <= 142.0) and (-12.5 <= lat_c <= 7.5)
    datum_note = ""
    if in_indonesia:
        if not is_north and 46 <= zone_c <= 54:
            srgi_epsg = f"EPSG:{9481 + (zone_c - 46)}"
        elif is_north and 46 <= zone_c <= 54:
            srgi_epsg = f"EPSG:{9471 + (zone_c - 46)}"
        else:
            srgi_epsg = "EPSG:9468"
        datum_note = (
            f"Indonesia datum note: Official BIG national datasets use SRGI2013 ({srgi_epsg} / geographic EPSG:9468); "
            f"WGS 84 UTM is {utm_epsg} (Zone {zone_c}{hemi})."
        )

    if abs(lat_c) > 80.0:
        polar_epsg = "EPSG:3413" if is_north else "EPSG:3031"
        return {
            "recommended_epsg": polar_epsg,
            "utm_epsg": utm_epsg,
            "multi_zone": multi_zone,
            "rationale": f"Polar extent (lat {lat_c:.2f}°); polar stereographic {polar_epsg} avoids UTM distortion.",
            "datum_note": datum_note,
        }

    if multi_zone and purpose in ("area", "density", "statistics"):
        return {
            "recommended_epsg": "EPSG:6933",
            "utm_epsg": utm_epsg,
            "multi_zone": True,
            "rationale": (
                f"Extent spans {span_lon:.2f}° longitude across UTM zones {zone_min}..{zone_max}. "
                f"Use Equal-Area EPSG:6933 (or ellipsoidal QgsDistanceArea) instead of single-zone {utm_epsg} for area accuracy."
            ),
            "datum_note": datum_note,
        }

    return {
        "recommended_epsg": utm_epsg,
        "utm_epsg": utm_epsg,
        "zone": f"{zone_c}{hemi}",
        "multi_zone": multi_zone,
        "rationale": f"Centroid ({lon_c:.3f}°E, {lat_c:.3f}°N) lies in UTM Zone {zone_c}{hemi} ({utm_epsg}).",
        "datum_note": datum_note,
    }


def detect_swapped_lat_lon(xmin: float, ymin: float, xmax: float, ymax: float) -> str:
    if (abs(ymin) > 90.0 or abs(ymax) > 90.0) and abs(xmin) <= 90.0 and abs(xmax) <= 90.0:
        return (
            f"CRITICAL AXIS INVERSION: Geographic Y/Latitude bounds [{ymin:.4f}, {ymax:.4f}] exceed ±90°, "
            f"while X/Longitude [{xmin:.4f}, {xmax:.4f}] fits ±90°. Latitude and Longitude were likely swapped!"
        )
    return ""


_INTENSIVE_RE = re.compile(
    r"(^|[_\s])(density|kepadatan|pct|percent|persen|percentage|ratio|rasio|rate|laju|"
    r"mean|avg|average|rata|rata2|rerata|median|ndvi|evi|savi|ndwi|nbr|slope|lereng|"
    r"kemiringan|temp|temperature|suhu|ph|salinity|yield|produktivitas|ton_per_ha|"
    r"per_ha|per_km|per_capita|index|indeks|score|skor|prob|probability|elev|elevation)($|[_\s0-9])",
    re.IGNORECASE,
)
_EXTENSIVE_RE = re.compile(
    r"(^|[_\s])(count|jumlah|jml|total|tot|sum|pop|population|penduduk|jiwa|kk|"
    r"trees|pokok|pohon|area|luas|ha|hectare|hektar|m2|km2|length|panjang|volume|"
    r"produksi|ton|kg|cases|kasus|buildings|bangunan|unit)($|[_\s0-9])",
    re.IGNORECASE,
)


def classify_field_aggregation(field_name: str) -> str:
    clean = str(field_name or "").strip()
    if not clean:
        return "unknown"
    if re.search(r"(per_ha|per_km|per_m2|per_capita|_rate|_pct|_ratio)", clean, re.IGNORECASE):
        return "intensive"
    if _INTENSIVE_RE.search(clean):
        return "intensive"
    if _EXTENSIVE_RE.search(clean):
        return "extensive"
    return "unknown"


def check_aggregation_trap(fields: list[str], summaries: list[Any]) -> str | None:
    requests_sum = any(
        (isinstance(s, int) and s == 5) or (isinstance(s, str) and s.strip().lower() == "sum")
        for s in (summaries or [])
    )
    if not requests_sum:
        return None
    violating = [f for f in (fields or []) if classify_field_aggregation(f) == "intensive"]
    if not violating:
        return None
    sample_f = violating[0]
    return (
        f"MAUP / Statistical Aggregation Error: Field(s) {violating} represent INTENSIVE variables "
        "(rates, densities, percentages, slopes, or averages). Summing (`SUM`) intensive variables across polygons "
        "produces invalid totals. Use `spatial_aggregate_smart` (computes area-weighted mean "
        f"`sum('{sample_f}' * overlap_area) / sum(overlap_area)`) or summary code 6 (MEAN)."
    )


_METRIC_SENSITIVE_ALGS = frozenset({
    "native:buffer",
    "native:multi_ring_constant_buffer",
    "native:wedgebuffers",
    "native:taperedbuffer",
    "native:creategrid",
    "native:transect",
    "native:pointsalonglines",
    "native:simplifygeometries",
    "native:densifygeometriesgivenaninterval",
    "qgis:randompointsinsidepolygons",
})

_OVERLAY_PAIR_ALGS: dict[str, tuple[str, str]] = {
    "native:clip": ("INPUT", "OVERLAY"),
    "native:intersection": ("INPUT", "OVERLAY"),
    "native:difference": ("INPUT", "OVERLAY"),
    "native:symmetricaldifference": ("INPUT", "OVERLAY"),
    "native:joinattributesbylocation": ("INPUT", "JOIN"),
    "native:joinbylocationsummary": ("INPUT", "JOIN"),
    "qgis:joinbylocationsummary": ("INPUT", "JOIN"),
    "native:extractbylocation": ("INPUT", "INTERSECT"),
    "native:selectbylocation": ("INPUT", "INTERSECT"),
}


def _normalize_crs_code(val: Any) -> tuple[Any, str | None]:
    if isinstance(val, int) and 1000 <= val <= 999999:
        fixed = f"EPSG:{val}"
        return fixed, f"Normalized numeric CRS {val} -> '{fixed}'"
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit() and 1000 <= int(s) <= 999999:
            fixed = f"EPSG:{s}"
            return fixed, f"Normalized bare CRS '{s}' -> '{fixed}'"
        if s.upper() == "CRS84":
            return "OGC:CRS84", "Normalized 'CRS84' -> 'OGC:CRS84' (Lon/Lat axis order)"
    return val, None


def resolve_qgis_layer(ref: Any):
    if not ref or not isinstance(ref, str):
        return None
    try:
        from qgis.core import QgsProject
        proj = QgsProject.instance()
        if proj is None:
            return None
        lyr = proj.mapLayer(ref.strip())
        if lyr is not None:
            return lyr
        by_name = proj.mapLayersByName(ref.strip())
        if by_name:
            return by_name[0]
        low = ref.strip().lower()
        for c in proj.mapLayers().values():
            if c.name().strip().lower() == low:
                return c
    except Exception:
        return None
    return None


def layer_wgs84_bounds(layer: Any) -> tuple[float, float, float, float] | None:
    try:
        from qgis.core import QgsCoordinateReferenceSystem, QgsProject
        ext = layer.extent()
        if ext is None or ext.isNull() or ext.isEmpty():
            return None
        crs = layer.crs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if crs.isValid() and crs != wgs84:
            xf = make_coord_transform(crs, wgs84, QgsProject.instance())
            ext = xf.transformBoundingBox(ext)
        return (float(ext.xMinimum()), float(ext.yMinimum()), float(ext.xMaximum()), float(ext.yMaximum()))
    except Exception:
        return None


def preflight_check_tool_call(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Applies 0-token Smart Auto-Heal on mechanical invariants and Strict Coach on geospatial traps."""
    if not isinstance(args, dict):
        return {"ok": True, "auto_healed": []}

    healed: list[str] = []
    tname = str(tool_name or "").strip()

    for crs_key in ("crs", "target_crs", "TARGET_CRS", "CRS", "override_crs"):
        if crs_key in args:
            nv, note = _normalize_crs_code(args[crs_key])
            if note:
                args[crs_key] = nv
                healed.append(f"{crs_key}: {note}")

    if "url" in args and isinstance(args["url"], str):
        cleaned_u = re.sub(r"[\r\n\t]+", "", args["url"]).strip()
        if cleaned_u != args["url"]:
            args["url"] = cleaned_u
            healed.append("Cleaned control chars in URL")

    params = args.get("parameters") if tname == "run_processing" and isinstance(args.get("parameters"), dict) else None
    if params is not None:
        for pk in ("TARGET_CRS", "CRS", "DESTINATION_CRS"):
            if pk in params:
                nv, note = _normalize_crs_code(params[pk])
                if note:
                    params[pk] = nv
                    healed.append(f"parameters.{pk}: {note}")

    if tname == "run_processing":
        alg_id = str(args.get("algorithm") or args.get("algorithm_id") or "").strip().lower()
        p = params if isinstance(params, dict) else {}

        if alg_id in _METRIC_SENSITIVE_ALGS and not bool(args.get("_allow_degrees")):
            lyr = resolve_qgis_layer(p.get("INPUT"))
            if lyr is not None:
                try:
                    crs = lyr.crs()
                    is_geo = bool(crs.isValid() and crs.isGeographic())
                except Exception:
                    is_geo = False
                if is_geo:
                    dist_val = next(
                        (
                            float(p[k])
                            for k in ("DISTANCE", "INTERVAL", "HSPACING", "VSPACING", "TOLERANCE", "OUTER_RADIUS")
                            if isinstance(p.get(k), (int, float)) and not isinstance(p.get(k), bool)
                        ),
                        None,
                    )
                    if dist_val is not None and abs(dist_val) >= 0.5:
                        bounds = layer_wgs84_bounds(lyr)
                        rec = (
                            recommend_projected_crs(*bounds, purpose="distance")
                            if bounds is not None
                            else {"recommended_epsg": "EPSG:3857", "rationale": "Layer is in degrees."}
                        )
                        approx_km = abs(dist_val) * 111.32
                        return {
                            "ok": False,
                            "code": "CRS_GUARD",
                            "error": (
                                f"Geodesic CRS Error: Layer '{lyr.name()}' uses geographic CRS '{crs.authid()}' (DEGREES). "
                                f"Passing {dist_val} to `{alg_id}` equals {dist_val}° (~{approx_km:,.1f} km!), not {dist_val} meters."
                            ),
                            "suggestion": (
                                f"Reproject first to `{rec['recommended_epsg']}` ({rec['rationale']}) via "
                                f"`prepare_clean_layer(layer='{lyr.name()}', target_crs='{rec['recommended_epsg']}')`, then run `{alg_id}`."
                            ),
                            "facts": {"recommended_epsg": rec["recommended_epsg"], "layer_crs": crs.authid()},
                        }

        if alg_id in _OVERLAY_PAIR_ALGS:
            ka, kb = _OVERLAY_PAIR_ALGS[alg_id]
            la = resolve_qgis_layer(p.get(ka))
            lb = resolve_qgis_layer(p.get(kb))
            if la is not None and lb is not None:
                ba = layer_wgs84_bounds(la)
                bb = layer_wgs84_bounds(lb)
                if ba is not None and bb is not None:
                    disjoint = (ba[2] < bb[0]) or (bb[2] < ba[0]) or (ba[3] < bb[1]) or (bb[3] < ba[1])
                    if disjoint:
                        sw = detect_swapped_lat_lon(*ba) or detect_swapped_lat_lon(*bb)
                        return {
                            "ok": False,
                            "code": "SPATIAL_DISJOINT_UNSOLVABLE",
                            "error": (
                                f"Spatial Feasibility Gate: `{alg_id}` aborted because '{la.name()}' "
                                f"(WGS84 {[round(x, 4) for x in ba]}) and '{lb.name()}' "
                                f"(WGS84 {[round(x, 4) for x in bb]}) have zero spatial overlap."
                                + (f" {sw}" if sw else "")
                            ),
                            "suggestion": "Verify CRS assignment on both layers or inform the user that the two datasets cover disjoint regions.",
                            "facts": {"bbox_a_wgs84": ba, "bbox_b_wgs84": bb},
                        }

        if alg_id in ("native:joinbylocationsummary", "qgis:joinbylocationsummary"):
            j_fields = p.get("JOIN_FIELDS") or []
            sums = p.get("SUMMARIES") or []
            if not j_fields:
                jl = resolve_qgis_layer(p.get("JOIN"))
                if jl is not None and hasattr(jl, "fields"):
                    j_fields = [f.name() for f in jl.fields()]
            m_err = check_aggregation_trap(list(j_fields), list(sums))
            if m_err:
                return {
                    "ok": False,
                    "code": "MAUP_AGGREGATION_GUARD",
                    "error": m_err,
                    "suggestion": "Use `spatial_aggregate_smart` or summary code 6 (MEAN) for intensive rate/density fields.",
                    "facts": {"join_fields": list(j_fields)[:15]},
                }

    return {"ok": True, "auto_healed": healed}


DOMAIN_SKILL_PACKS: dict[str, tuple[tuple[str, ...], str]] = {
    "topology_and_overlay": (
        ("clip", "intersect", "overlay", "dissolve", "buffer", "within", "contain", "topology", "topologi", "irisan", "potong", "persil", "sliver", "overlap"),
        (
            "[Skill Pack — Vector Topology & DE-9IM Overlay QA]\n"
            "- Run `prepare_clean_layer` before overlays to repair invalid GEOS rings on a derived copy without altering raw source files.\n"
            "- Select exact OGC DE-9IM predicates: `Intersects` includes zero-area boundary touches; use `Within` or `spatial_aggregate_smart` (excludes boundary touches) for containment."
        ),
    ),
    "crs_and_geodesy": (
        ("crs", "epsg", "utm", "reproject", "proyeksi", "luas", "hektar", "hectare", "area", "distance", "jarak", "srgi", "dgn95", "datum", "wgs84", "koordinat"),
        (
            "[Skill Pack — Geodesy, CRS & Area/Distance Accuracy (ISO 19111 / PROJ)]\n"
            "- Never run metric distance/grid operations in degrees (`EPSG:4326`). Use `prepare_clean_layer` (auto-computes local UTM `EPSG:326xx/327xx` or multi-zone Equal-Area `EPSG:6933`).\n"
            "- Compute authoritative polygon areas via ellipsoidal `QgsDistanceArea`; note Indonesia SRGI2013 (`EPSG:9468` / `EPSG:9481..9489`) when aligning BIG datasets."
        ),
    ),
    "cartography_and_layout": (
        ("style", "symbology", "simbologi", "color", "warna", "choropleth", "tematik", "thematic", "legend", "legenda", "label", "layout", "print", "cetak", "peta", "jenks", "quantile", "colorbrewer"),
        (
            "[Skill Pack — Perceptual Cartography & Print Layout QA (ColorBrewer 2.0)]\n"
            "- Use `apply_cartographic_theme` for skewness-driven classification (`Jenks` vs `Quantile` vs `Categorized`) with ColorBrewer 2.0 colorblind-safe palettes and halo-buffered labels.\n"
            "- Enforce draw hierarchy `Points -> Lines -> Polygons -> Rasters` and audit with `audit_cartography_and_quality`."
        ),
    ),
    "raster_terrain_hydrology": (
        ("raster", "dem", "dtm", "dsm", "slope", "lereng", "aspect", "hillshade", "contour", "kontur", "ndvi", "watershed", "das", "hydrology", "hidrologi", "catchment", "cog", "band", "resampl"),
        (
            "[Skill Pack — Raster, Terrain & Hydrology Discipline]\n"
            "- Use `Nearest Neighbour` resampling strictly for categorical/land-cover rasters and `Bilinear`/`Cubic` for continuous DEM/imagery.\n"
            "- Verify pixel resolution in meters and NoData values before band math; fill DEM sinks before flow routing."
        ),
    ),
    "ogc_and_enterprise_sdi": (
        ("ogc", "wfs", "wms", "wmts", "wcs", "oapif", "cql2", "stac", "cog", "geopackage", "gpkg", "sld", "json-fg", "geoserver", "postgis", "mssql", "oracle", "sensorthings", "arcgis"),
        (
            "[Skill Pack — OGC Standards & Browser Enterprise Connections]\n"
            "- Push down spatial `bbox` and attribute/CQL2/SQL filters when loading from PostGIS, MS SQL, Oracle, WFS/OAPIF, STAC, SensorThings, or ArcGIS REST.\n"
            "- Respect axis order (`OGC:CRS84` Lon/Lat vs WFS 1.1+/WMS 1.3.0 `EPSG:4326` Lat/Lon) and bundle deliverables via `export_ogc_geopackage_bundle` (R-tree + QML & OGC SLD + ISO 19157-1 lineage)."
        ),
    ),
    "spatial_statistics_maup": (
        ("dissolve", "aggregate", "agregasi", "summary", "ringkasan", "join", "density", "kepadatan", "hotspot", "moran", "cluster", "autokorelasi", "statistik", "maup"),
        (
            "[Skill Pack — Spatial Statistics & Anti-MAUP Aggregation (PySAL / Tobler)]\n"
            "- Separate EXTENSIVE counts (`population`, `tree_count`, `area_ha` -> `SUM`) from INTENSIVE rates (`density`, `slope_pct`, `ton_per_ha`, `ndvi_mean` -> area-weighted mean via `spatial_aggregate_smart`)."
        ),
    ),
}


def select_domain_skills_prompt(user_text: str, max_packs: int = 2) -> str:
    low = str(user_text or "").lower()
    if not low.strip():
        return ""
    scored = [
        (sum(1 for kw in kws if kw in low), pid, body)
        for pid, (kws, body) in DOMAIN_SKILL_PACKS.items()
    ]
    scored = [x for x in scored if x[0] > 0]
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [item[2] for item in scored[:max_packs]]
    return "\n\n<active_geospatial_skills>\n" + "\n\n".join(chosen) + "\n</active_geospatial_skills>"


def inspect_cartographic_state() -> dict[str, Any]:
    """Mathematical ~80-token cartographic inspector (works for both text-only non-Vision and Vision LLMs)."""
    issues: list[str] = []
    passed: list[str] = []
    order_rows: list[dict[str, Any]] = []

    try:
        from qgis.core import QgsProject, QgsWkbTypes
        proj = QgsProject.instance()
        if proj is None:
            return {"status": "no_project", "issues": [], "passed": []}

        root = proj.layerTreeRoot()
        vis_nodes = [n for n in root.findLayers() if n.isVisible() and n.layer() is not None]
        seen_opaque_cover: str | None = None
        has_raster = any(is_raster_layer(n.layer()) for n in vis_nodes)

        for idx, node in enumerate(vis_nodes):
            lyr = node.layer()
            lname = lyr.name()
            opacity = float(lyr.opacity()) if hasattr(lyr, "opacity") else 1.0

            if is_raster_layer(lyr):
                if seen_opaque_cover is None and opacity >= 0.85:
                    seen_opaque_cover = f"Raster '{lname}'"
                order_rows.append({"order": idx + 1, "name": lname, "type": "Raster"})
                continue

            if is_vector_layer(lyr):
                gt = QgsWkbTypes.geometryDisplayString(lyr.geometryType())
                fc = fast_feature_count(lyr)
                order_rows.append({"order": idx + 1, "name": lname, "type": gt, "features": fc if fc is not None else "remote_stream", "crs": lyr.crs().authid()})

                if gt in ("Point", "Line") and seen_opaque_cover:
                    issues.append(f"OCCLUSION: {gt} layer '{lname}' (#{idx+1}) sits beneath {seen_opaque_cover}.")
                if gt == "Polygon" and seen_opaque_cover and seen_opaque_cover.startswith("Raster"):
                    issues.append(f"OCCLUSION: Polygon '{lname}' (#{idx+1}) sits beneath {seen_opaque_cover}.")
                if gt == "Polygon" and opacity >= 0.85 and seen_opaque_cover is None:
                    seen_opaque_cover = f"Polygon '{lname}'"
                if fc == 0:
                    issues.append(f"EMPTY_LAYER: Visible layer '{lname}' has 0 features.")

                rend = lyr.renderer()
                if rend is not None and rend.type() == "graduatedSymbol" and fc is not None and 0 < fc <= 25000:
                    ranges = list(rend.ranges() or [])
                    attr = rend.classAttribute()
                    attr_idx = lyr.fields().indexFromName(attr) if (attr and hasattr(lyr, "fields")) else -1
                    if len(ranges) >= 3 and attr_idx >= 0:
                        counts = [0] * len(ranges)
                        sampled = 0
                        req_qa = build_no_geom_request([attr_idx], limit=1500)
                        for feat in lyr.getFeatures(req_qa):
                            v = clean_attr_value(feat[attr_idx])
                            if v is None:
                                continue
                            try:
                                fv = float(v)
                            except (TypeError, ValueError):
                                logging.getLogger("geo_copilot").debug("Skipped item on fallback in %s:%d", __name__, 475)
                                continue
                            sampled += 1
                            for ri, rng in enumerate(ranges):
                                if rng.lowerValue() <= fv <= rng.upperValue():
                                    counts[ri] += 1
                                    break
                            if sampled >= 1500:
                                break
                        if sampled >= 10 and (max(counts) / float(sampled)) >= 0.82:
                            issues.append(
                                f"CLASS_IMBALANCE: >82% of '{lname}' features fall in 1 color class on '{attr}'; switch to Jenks/Quantile."
                            )

                lbl = lyr.labeling()
                if has_raster and lyr.labelsEnabled() and lbl is not None:
                    try:
                        from qgis.core import QgsTextBufferSettings, QgsTextFormat
                        sub_ids = list(lbl.subProviders() or [""]) if hasattr(lbl, "subProviders") else [""]
                        missing_halo = False
                        for sid in (sub_ids or [""])[:8]:
                            pal_s = lbl.settings(sid) if sid else lbl.settings()
                            raw_fmt = pal_s.format()
                            txt_f = QgsTextFormat(raw_fmt)
                            raw_buf = txt_f.buffer()
                            txt_b = QgsTextBufferSettings(raw_buf)
                            if not txt_b.enabled():
                                missing_halo = True
                                break
                        if missing_halo:
                            issues.append(f"LABEL_CONTRAST: Labels on '{lname}' over raster lack halo buffer.")
                    except Exception:
                        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 506)

        if not issues and vis_nodes:
            passed.append(f"Z-order ({len(vis_nodes)} visible layers), class balance, and label halo pass cartographic QA.")
    except Exception as exc:
        return {"status": "unavailable", "note": str(exc), "issues": [], "passed": []}

    return {
        "status": "issues_found" if issues else "clean",
        "visible_layer_order_top_first": order_rows[:15],
        "issues": issues[:8],
        "passed": passed,
    }


_DIGEST_TOOLS = frozenset({
    "run_processing", "add_data", "workspace_load_to_canvas", "workspace_export_to_folder",
    "connection_load_to_canvas", "connection_query_or_write", "set_layer_style", "set_layer_labels",
    "prepare_clean_layer", "spatial_aggregate_smart", "apply_cartographic_theme", "export_ogc_geopackage_bundle",
    "execute_pyqgis_code",
})


def build_post_execution_digest(tool_name: str, args: dict[str, Any], result: Any) -> dict[str, Any] | None:
    if tool_name not in _DIGEST_TOOLS or not isinstance(result, dict) or result.get("_error"):
        return None
    digest: dict[str, Any] = {}
    try:
        cands = [
            str(result.get(k) or args.get(k) or "").strip()
            for k in ("output_layer_id", "layer_id", "output_layer", "layer_name", "OUTPUT", "layer")
        ]
        lyr = next((resolve_qgis_layer(c) for c in cands if c and resolve_qgis_layer(c) is not None), None)
        if lyr is not None:
            digest["layer"] = lyr.name()
            digest["crs"] = lyr.crs().authid() if lyr.crs().isValid() else "INVALID_CRS"
            if hasattr(lyr, "featureCount"):
                fc = fast_feature_count(lyr)
                if fc is not None:
                    digest["features"] = fc
                    if fc == 0:
                        digest["warning"] = "OUTPUT_IS_EMPTY (0 features) — verify filter, CRS, or spatial overlap."
            wb = layer_wgs84_bounds(lyr)
            if wb is not None:
                digest["bbox_wgs84"] = [round(x, 4) for x in wb]
                sw = detect_swapped_lat_lon(*wb)
                if sw:
                    digest["axis_warning"] = sw
                elif max(abs(x) for x in wb) < 0.01:
                    digest["axis_warning"] = "NULL_ISLAND_WARNING: Layer extent sits near (0°, 0°) — check CRS assignment."
        if tool_name in ("set_layer_style", "set_layer_labels", "apply_cartographic_theme"):
            qa = inspect_cartographic_state()
            digest["cartographic_qa"] = qa["issues"][:3] if qa.get("issues") else "clean"
    except Exception:
        return None
    return digest or None


class EpisodicSpatialMemory:
    STORAGE_KEY = "spatial_reflexion_memory_json"
    MAX_RULES = 10

    def __init__(self, settings: SettingsStore | None = None) -> None:
        self._settings = settings or SettingsStore()

    def _proj_key(self) -> str:
        try:
            from qgis.core import QgsProject
            fn = str(QgsProject.instance().fileName() or "").strip()
            if fn:
                return os.path.normcase(os.path.normpath(fn))
        except Exception:
            logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 576)
        return "__active_workspace__"

    def _load(self) -> dict[str, list[str]]:
        raw = str(self._settings.get(self.STORAGE_KEY, "") or "").strip()
        try:
            d = json.loads(raw) if raw else {}
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}

    def list_rules(self, project_key: str = "") -> list[str]:
        pk = project_key or self._proj_key()
        return [str(x) for x in (self._load().get(pk) or []) if str(x).strip()][: self.MAX_RULES]

    def record_lesson(self, lesson: str, project_key: str = "") -> None:
        clean = " ".join(str(lesson or "").strip().split())[:140]
        if not clean:
            return
        pk = project_key or self._proj_key()
        all_d = self._load()
        bucket = [str(x) for x in (all_d.get(pk) or []) if str(x).strip()]
        if clean not in bucket:
            bucket.append(clean)
            all_d[pk] = bucket[-self.MAX_RULES :]
            if len(all_d) > 25:
                all_d = {k: all_d[k] for k in list(all_d.keys())[-25:]}
            self._settings.set(self.STORAGE_KEY, json.dumps(all_d, ensure_ascii=False))

    def format_prompt_block(self) -> str:
        rules = self.list_rules()
        if not rules:
            return ""
        body = "\n".join(f"- {r}" for r in rules)
        return f"\n\n<project_spatial_memory>\nVerified project conventions:\n{body}\n</project_spatial_memory>"
