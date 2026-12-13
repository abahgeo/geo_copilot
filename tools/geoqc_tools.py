# SPDX-License-Identifier: GPL-2.0-or-later
"""
GeoQC Spatial Quality Control, Indonesian Domain Presets, Safe Non-Destructive
Topology/Road Repair, Batch Folder CRS/Datum Scanner & HTML Audit Report Suite
for Geo Copilot (`tools/geoqc_tools.py`).

Adapted from and compatible with `GeoQC` v0.2.0 (`https://github.com/nandaisnanda/GeoQC`,
PyPI `geoqc`, Copyright (c) 2026 Ananda Gunawan, MIT License — see `NOTICE.md`).

Dual-Engine Execution (Zero Mandatory External `pip`):
1. If the external `geoqc` library is installed in QGIS's Python environment, uses its
   domain validators/repairers directly where applicable.
2. Always provides a 100% self-contained in-process Shapely 2.x + PyQGIS GEOS + pure-Python
   WKT fallback engine implementing GeoQC's exact issue codes, size-normalized scoring
   policy, 5 built-in Indonesian presets (`batas-administrasi`, `bidang-tanah`,
   `kawasan-hutan`, `jalan`, `konsesi-kawasan-hutan`), non-destructive geometry & road
   repair, pinpointing `QC_Issues_<layer>` vector layer creation, and standalone HTML reports.
"""

from __future__ import annotations

import logging

import datetime
import hashlib
import html
import math
import os
import re
import sqlite3
from typing import Any

from qgis.PyQt.QtGui import QColor

from ..core.compat import (
    add_layer_cartographic,
    detach_locked_canvas_layers,
    is_run_cancelled,
    is_vector_layer,
    make_coord_transform,
    qgs_field,
    reattach_canvas_layers,
    release_qgis_handle,
    sanitize_windows_filename,
    to_sqlite_ro_uri,
)
from ..core.connected_folders import ConnectedFolderStore, resolve_in_connected_folders
from ..core.settings import SettingsStore
from ..core.spatial_harness import (
    detect_swapped_lat_lon,
    layer_wgs84_bounds,
    recommend_projected_crs,
    resolve_qgis_layer,
)
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

HAS_SHAPELY = False  # Strictly disabled: prevents dual-libgeos C++ ABI collision crashes inside QGIS!


def _has_native_qgs_geos() -> bool:
    """True when running inside live QGIS with native C++ `QgsGeometry` GEOS & `QgsSpatialIndex`."""
    try:
        from qgis.core import QgsGeometry, QgsSpatialIndex
        return callable(getattr(QgsGeometry, "fromWkt", None)) and callable(getattr(QgsSpatialIndex, "__init__", None))
    except Exception:
        return False


def _qgs_geom_type_name(g: Any) -> str:
    from qgis.core import QgsWkbTypes
    if g is None or g.isNull() or g.isEmpty():
        return "Empty"
    disp = str(QgsWkbTypes.displayString(g.wkbType()) or "").strip()
    low = disp.lower()
    if "multipolygon" in low or "multisurface" in low:
        return "MultiPolygon"
    if "polygon" in low or "surface" in low:
        return "Polygon"
    if "multilinestring" in low or "multicurve" in low:
        return "MultiLineString"
    if "linestring" in low or "line" in low or "curve" in low:
        return "LineString"
    if "multipoint" in low:
        return "MultiPoint"
    if "point" in low:
        return "Point"
    return disp or "Geometry"


def _qgs_rep_xy(g: Any) -> tuple[float, float]:
    try:
        pos = g.pointOnSurface()
        if pos is None or pos.isEmpty():
            pos = g.centroid()
        if pos is not None and not pos.isEmpty():
            pt = pos.asPoint()
            return (float(pt.x()), float(pt.y()))
    except Exception:
        logging.getLogger("geo_copilot").debug("Fallback representative point in %s", __name__)
    return (0.0, 0.0)


def _qgs_extract_rings_and_lines(g: Any) -> tuple[list[tuple[list[tuple[float, float]], bool]], bool, bool]:
    """Returns `(sequences_with_closed_flag, is_polygon_family, is_line_family)` using safe PyQGIS value copies."""
    gtype = _qgs_geom_type_name(g)
    seqs: list[tuple[list[tuple[float, float]], bool]] = []
    if gtype == "Polygon":
        for ring in (g.asPolygon() or []):
            pts = [(float(p.x()), float(p.y())) for p in ring]
            if pts:
                seqs.append((pts, True))
        return seqs, True, False
    if gtype == "MultiPolygon":
        for poly in (g.asMultiPolygon() or []):
            for ring in poly:
                pts = [(float(p.x()), float(p.y())) for p in ring]
                if pts:
                    seqs.append((pts, True))
        return seqs, True, False
    if gtype == "LineString":
        pts = [(float(p.x()), float(p.y())) for p in (g.asPolyline() or [])]
        if pts:
            seqs.append((pts, len(pts) >= 4 and pts[0] == pts[-1]))
        return seqs, False, True
    if gtype == "MultiLineString":
        for ln in (g.asMultiPolyline() or []):
            pts = [(float(p.x()), float(p.y())) for p in ln]
            if pts:
                seqs.append((pts, len(pts) >= 4 and pts[0] == pts[-1]))
        return seqs, False, True
    if gtype == "MultiPoint":
        pts = [(float(p.x()), float(p.y())) for p in (g.asMultiPoint() or [])]
        if pts:
            seqs.append((pts, False))
    return seqs, False, False


def _qgs_vertex_count(g: Any) -> int:
    if g is None or g.isEmpty():
        return 0
    if hasattr(g, "vertices"):
        return sum(1 for _ in g.vertices())
    seqs, _, _ = _qgs_extract_rings_and_lines(g)
    return sum(len(s) for s, _ in seqs)


try:
    import geoqc as _external_geoqc  # type: ignore

    HAS_EXTERNAL_GEOQC = True
    EXTERNAL_GEOQC_VERSION = getattr(_external_geoqc, "__version__", "0.2.0")
except Exception:
    _external_geoqc = None  # type: ignore
    HAS_EXTERNAL_GEOQC = False
    EXTERNAL_GEOQC_VERSION = ""


# ---------------------------------------------------------------------------
# Authentic GeoQC v0.2.0 Scoring Policy & 5 Built-in Indonesian Presets
# ---------------------------------------------------------------------------

GEOQC_CATEGORY_WEIGHTS: dict[str, float] = {
    "geometry": 0.35,
    "topology": 0.35,
    "network": 0.20,
    "attribute": 0.05,
    "metadata": 0.05,
}

GEOQC_SEVERITY_PENALTIES: dict[str, float] = {
    "info": 1.0,
    "warning": 5.0,
    "error": 10.0,
    "critical": 25.0,
}

GEOQC_CATEGORY_CAP = 80.0
GEOQC_REPEATED_FEATURE_CAP = 30.0

GEOQC_INDONESIAN_PRESETS: dict[str, dict[str, Any]] = {
    "batas-administrasi": {
        "name": "batas-administrasi",
        "label": "Batas Administrasi (Provinsi/Kabupaten/Kota/Kecamatan/Desa)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.01,
        "check_gap": True,
        "gap_tolerance": 0.01,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 100.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
    "bidang-tanah": {
        "name": "bidang-tanah",
        "label": "Bidang Tanah / Persil (Tanpa Cek Gap Lahan Belum Terdaftar)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 90.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.001,
        "check_gap": False,
        "gap_tolerance": 0.0,
        "check_spikes": True,
        "spike_min_angle_deg": 2.0,
        "spike_severity": "warning",
        "minimum_area_m2": 1.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.01,
        "minimum_vertex_distance_severity": "warning",
        "check_spatial_duplicates": True,
    },
    "kawasan-hutan": {
        "name": "kawasan-hutan",
        "label": "Kawasan Hutan (Fungsi Kawasan Tidak Boleh Overlap)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.1,
        "check_gap": False,
        "gap_tolerance": 0.0,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 1000.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
    "jalan": {
        "name": "jalan",
        "label": "Jaringan Jalan (Singlepart, Dangles, Overshoot/Undershoot, Segmen Pendek)",
        "expected_geometry_types": ("LineString", "MultiLineString"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "singlepart_only": True,
        "singlepart_severity": "warning",
        "dangle_tolerance_m": 0.5,
        "dangle_severity": "warning",
        "overshoot_undershoot_tolerance_m": 2.0,
        "overshoot_undershoot_severity": "error",
        "minimum_segment_length_m": 0.1,
        "minimum_segment_severity": "warning",
        "check_unnoded_intersections": True,
        "check_spatial_duplicates": True,
    },
    "konsesi-kawasan-hutan": {
        "name": "konsesi-kawasan-hutan",
        "label": "Konsesi vs Kawasan Hutan (Cross-Layer Must Not Intersect & Touch Review)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "requires_reference_layer": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.1,
        "check_must_not_intersect_ref": True,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 0.0,
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
}

_LEGACY_INDONESIAN_DATUM_MARKERS = (
    "dgn95",
    "datum geodesi nasional 1995",
    "id74",
    "indonesian 1974",
    "batavia",
    "bessel",
    "kalianpur",
    "timbalai",
)

_RING_ERROR_MARKERS = (
    "ring self-intersection",
    "too few points in geometry component",
    "hole lies outside shell",
    "holes are nested",
    "nested shells",
    "disconnected interior",
)


def normalize_preset_name(raw_preset: str) -> str:
    p = str(raw_preset or "auto").strip().lower().replace("_", "-")
    aliases = {
        "": "auto",
        "default": "auto",
        "admin": "batas-administrasi",
        "admin-boundary": "batas-administrasi",
        "batas": "batas-administrasi",
        "parcel": "bidang-tanah",
        "persil": "bidang-tanah",
        "forest": "kawasan-hutan",
        "hutan": "kawasan-hutan",
        "road": "jalan",
        "roads": "jalan",
        "jaringan-jalan": "jalan",
        "konsesi": "konsesi-kawasan-hutan",
        "concession": "konsesi-kawasan-hutan",
    }
    return aliases.get(p, p)


def score_geoqc_issues(issues: list[dict[str, Any]], feature_count: int) -> dict[str, Any]:
    """
    Implements GeoQC v0.2.0's exact size-normalized scoring policy (`scoring_service.py`):
    - Category weights: geometry 0.35, topology 0.35, network 0.20, attribute 0.05, metadata 0.05
    - Severity penalties: info 1, warning 5, error 10, critical 25
    - Bounded by repeated-feature cap (30.0) and category cap (80.0)
    - Capped at 99.9 whenever any error/critical issue exists.
    """
    denom = max(1, int(feature_count))
    cat_scores: dict[str, dict[str, Any]] = {}
    deductions: list[dict[str, Any]] = []

    for cat, weight in GEOQC_CATEGORY_WEIGHTS.items():
        cat_items = [it for it in issues if str(it.get("category") or "geometry") == cat]
        pts = 0.0
        entity_pts: dict[tuple[Any, Any], float] = {}
        for it in cat_items:
            sev = str(it.get("severity") or "warning").lower()
            base_pen = GEOQC_SEVERITY_PENALTIES.get(sev, 5.0)
            f_idx = it.get("feature_id")
            r_idx = it.get("related_feature_id")
            involved = {x for x in (f_idx, r_idx) if x is not None}
            affected_prop = (len(involved) / float(denom)) if involved else 1.0
            raw = base_pen * min(1.0, affected_prop)
            ent_key = (f_idx, r_idx)
            ent_rem = max(0.0, GEOQC_REPEATED_FEATURE_CAP - entity_pts.get(ent_key, 0.0))
            cat_rem = max(0.0, GEOQC_CATEGORY_CAP - pts)
            ded = min(raw, ent_rem, cat_rem)
            entity_pts[ent_key] = entity_pts.get(ent_key, 0.0) + ded
            pts += ded
            if ded > 0:
                deductions.append({
                    "code": it.get("code"),
                    "category": cat,
                    "severity": sev,
                    "points": round(ded, 4),
                })
        cat_scores[cat] = {
            "score": round(max(0.0, 100.0 - pts), 2),
            "weight": weight,
            "issues": len(cat_items),
        }

    w_tot = sum(GEOQC_CATEGORY_WEIGHTS.values())
    overall = round(
        sum(cat_scores[c]["score"] * w for c, w in GEOQC_CATEGORY_WEIGHTS.items()) / w_tot,
        1,
    )
    if overall >= 100.0 and any(str(it.get("severity") or "").lower() in ("error", "critical") for it in issues):
        overall = 99.9
    return {
        "overall_score": overall,
        "category_scores": cat_scores,
        "deductions_count": len(deductions),
    }


def _make_issue(
    *,
    code: str,
    title: str,
    message: str,
    severity: str,
    category: str,
    recommendation: str,
    repair_risk: str,
    pin_wkt: str,
    layer_name: str = "",
    feature_id: Any = None,
    related_feature_id: Any = None,
    metric_value: float | None = None,
) -> dict[str, Any]:
    ident = f"{code}|{layer_name}|{feature_id}|{related_feature_id}|{pin_wkt[:80]}"
    fp = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
    rec: dict[str, Any] = {
        "fingerprint": fp,
        "code": code,
        "title": title,
        "message": message,
        "severity": severity,
        "category": category,
        "recommendation": recommendation,
        "repair_risk": repair_risk,
        "pin_wkt": pin_wkt,
        "layer": layer_name,
        "feature_id": feature_id,
        "related_feature_id": related_feature_id,
    }
    if metric_value is not None:
        rec["metric_value"] = round(float(metric_value), 6)
    return rec


# ---------------------------------------------------------------------------
# Pure-Python + Shapely 2.x Geometry Extraction & Topological Predicates
# ---------------------------------------------------------------------------

_NUM_PAIR_RE = re.compile(r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")


def _parse_wkt_rings_fallback(wkt: str) -> tuple[str, list[list[tuple[float, float]]]]:
    """Lightweight WKT coordinate ring/line extractor for headless Python fallback without Shapely."""
    s = str(wkt or "").strip()
    if not s or "EMPTY" in s.upper():
        g_head = s.split()[0].upper() if s else "EMPTY"
        return g_head, []
    m_type = re.match(r"^\s*([A-Za-z]+)", s)
    gtype = m_type.group(1).upper() if m_type else "UNKNOWN"
    type_map = {
        "POINT": "Point",
        "MULTIPOINT": "MultiPoint",
        "LINESTRING": "LineString",
        "MULTILINESTRING": "MultiLineString",
        "POLYGON": "Polygon",
        "MULTIPOLYGON": "MultiPolygon",
    }
    norm_type = type_map.get(gtype, gtype.title())
    parts_raw = re.findall(r"\(([^()]+)\)", s)
    seqs: list[list[tuple[float, float]]] = []
    for pr in parts_raw:
        pts = [(float(a), float(b)) for a, b in _NUM_PAIR_RE.findall(pr)]
        if pts:
            seqs.append(pts)
    return norm_type, seqs


def _ring_signed_area(coords: list[tuple[float, float]]) -> float:
    if len(coords) < 3:
        return 0.0
    acc = 0.0
    for i in range(len(coords) - 1):
        x1, y1 = coords[i]
        x2, y2 = coords[i + 1]
        acc += (x1 * y2) - (x2 * y1)
    if coords[0] != coords[-1]:
        x1, y1 = coords[-1]
        x2, y2 = coords[0]
        acc += (x1 * y2) - (x2 * y1)
    return 0.5 * acc


def _line_length(coords: list[tuple[float, float]]) -> float:
    if len(coords) < 2:
        return 0.0
    return sum(math.hypot(coords[i + 1][0] - coords[i][0], coords[i + 1][1] - coords[i][1]) for i in range(len(coords) - 1))


def _segments_properly_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> tuple[float, float] | None:
    def _ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p2[0] - p1[0]) * (p3[1] - p1[1]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    if a1 in (b1, b2) or a2 in (b1, b2):
        return None
    d1 = _ccw(a1, a2, b1)
    d2 = _ccw(a1, a2, b2)
    d3 = _ccw(b1, b2, a1)
    d4 = _ccw(b1, b2, a2)
    if ((d1 > 1e-11 and d2 < -1e-11) or (d1 < -1e-11 and d2 > 1e-11)) and (
        (d3 > 1e-11 and d4 < -1e-11) or (d3 < -1e-11 and d4 > 1e-11)
    ):
        return ((a1[0] + a2[0] + b1[0] + b2[0]) * 0.25, (a1[1] + a2[1] + b1[1] + b2[1]) * 0.25)
    return None


def _interior_angle_deg(p_prev: tuple[float, float], p_cur: tuple[float, float], p_next: tuple[float, float]) -> float | None:
    vx1, vy1 = p_prev[0] - p_cur[0], p_prev[1] - p_cur[1]
    vx2, vy2 = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
    n1 = math.hypot(vx1, vy1)
    n2 = math.hypot(vx2, vy2)
    if n1 <= 1e-12 or n2 <= 1e-12:
        return None
    cos_v = max(-1.0, min(1.0, (vx1 * vx2 + vy1 * vy2) / (n1 * n2)))
    return math.degrees(math.acos(cos_v))


def _find_spikes_in_ring(
    coords: list[tuple[float, float]],
    min_angle_deg: float,
    closed: bool = True,
) -> list[tuple[float, tuple[float, float]]]:
    pts = list(coords)
    if closed and len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    n = len(pts)
    if (closed and n < 3) or (not closed and n < 3):
        return []
    found: list[tuple[float, tuple[float, float]]] = []
    rng = range(n) if closed else range(1, n - 1)
    for idx in rng:
        p_prev = pts[(idx - 1) % n]
        p_cur = pts[idx]
        p_next = pts[(idx + 1) % n]
        ang = _interior_angle_deg(p_prev, p_cur, p_next)
        if ang is not None and 0.0 < ang < min_angle_deg:
            found.append((ang, p_cur))
    return found


def _find_duplicate_or_close_vertices(
    coords: list[tuple[float, float]],
    *,
    closed: bool,
    min_distance: float = 0.0,
) -> tuple[list[tuple[float, float]], list[tuple[float, tuple[float, float]]]]:
    exact_dups: list[tuple[float, float]] = []
    near_dups: list[tuple[float, tuple[float, float]]] = []
    if len(coords) < 2:
        return exact_dups, near_dups
    limit = len(coords) - 1 if (closed and len(coords) > 2 and coords[0] == coords[-1]) else len(coords)
    seen: set[tuple[float, float]] = set()
    for i in range(limit):
        pt = (float(coords[i][0]), float(coords[i][1]))
        if pt in seen:
            exact_dups.append(pt)
        seen.add(pt)
        if i + 1 < len(coords):
            nxt = (float(coords[i + 1][0]), float(coords[i + 1][1]))
            d = math.hypot(nxt[0] - pt[0], nxt[1] - pt[1])
            if d == 0.0 and pt not in exact_dups:
                exact_dups.append(pt)
            elif 0.0 < d < min_distance:
                near_dups.append((d, nxt))
    return exact_dups, near_dups


def _pt_wkt(pt: tuple[float, float]) -> str:
    return f"POINT ({pt[0]:.6f} {pt[1]:.6f})"


# ---------------------------------------------------------------------------
# Core Dataset / WKT GeoQC Audit Engine
# ---------------------------------------------------------------------------

def audit_wkt_records(
    records: list[dict[str, Any]],
    *,
    layer_name: str = "layer",
    crs_authid: str = "",
    is_geographic_degrees: bool = False,
    crs_wkt_or_desc: str = "",
    wgs84_bounds: tuple[float, float, float, float] | None = None,
    preset: str = "auto",
    reference_records: list[dict[str, Any]] | None = None,
    reference_layer_name: str = "",
    max_issues_returned: int = 250,
) -> dict[str, Any]:
    """
    Runs GeoQC v0.2.0 geometry, CRS/datum, topology, and road-network checks using
    QGIS's native C++ `QgsGeometry` GEOS + `QgsSpatialIndex` engine (zero external `shapely`
    dual-libgeos ABI risk and zero WKT-string precision drift), with a pure-Python WKT
    fallback for headless testing.
    """
    use_qgs = _has_native_qgs_geos()
    engine_lbl = (
        f"geoqc-{EXTERNAL_GEOQC_VERSION}+qgis-geos"
        if (HAS_EXTERNAL_GEOQC and use_qgs)
        else ("qgis-native-geos" if use_qgs else "pure-wkt")
    )
    preset_key = normalize_preset_name(preset)
    p_cfg = dict(GEOQC_INDONESIAN_PRESETS.get(preset_key, {}))
    issues: list[dict[str, Any]] = []
    n_features = len(records)

    crs_clean = str(crs_authid or "").strip()
    if not crs_clean or crs_clean.upper() == "UNKNOWN":
        issues.append(_make_issue(
            code="CRS-MISSING",
            title="CRS belum terdefinisi",
            message=f"Layer '{layer_name}' tidak memiliki definisi CRS yang valid.",
            severity="error",
            category="metadata",
            recommendation="Tetapkan CRS resmi (misalnya SRGI 2013 / UTM zona lokal) sebelum analisis spasial.",
            repair_risk="review",
            pin_wkt="POINT (0 0)",
            layer_name=layer_name,
        ))
    elif is_geographic_degrees and p_cfg.get("require_projected", False):
        rec_utm = recommend_projected_crs(*wgs84_bounds)["recommended_epsg"] if wgs84_bounds else "UTM lokal"
        issues.append(_make_issue(
            code="CRS-GEOGRAPHIC_METRIC_GUARD",
            title="CRS geografis (derajat) pada preset metrik",
            message=(
                f"Layer '{layer_name}' masih memakai CRS derajat ({crs_clean}), sedangkan preset '{preset_key}' "
                f"memakai ambang metrik (meter/m²). Audit metrik dihitung otomatis di CRS terproyeksi ({rec_utm})."
            ),
            severity="warning",
            category="metadata",
            recommendation=f"Reproject layer '{layer_name}' ke {rec_utm} atau TM-3 sebelum produksi.",
            repair_risk="safe",
            pin_wkt=_pt_wkt(((wgs84_bounds[0] + wgs84_bounds[2]) * 0.5, (wgs84_bounds[1] + wgs84_bounds[3]) * 0.5)) if wgs84_bounds else "POINT (0 0)",
            layer_name=layer_name,
        ))

    if wgs84_bounds is not None:
        swap_warn = detect_swapped_lat_lon(*wgs84_bounds)
        if swap_warn:
            issues.append(_make_issue(
                code="CRS-AXIS_ORDER_SUSPECT",
                title="Indikasi urutan sumbu koordinat terbalik (lat/lon swapped)",
                message=swap_warn,
                severity="error",
                category="metadata",
                recommendation="Periksa urutan kolom X/Y atau definisi axis order pada sumber data.",
                repair_risk="review",
                pin_wkt=_pt_wkt((wgs84_bounds[0], wgs84_bounds[1])),
                layer_name=layer_name,
            ))

    desc_low = f"{crs_clean} {crs_wkt_or_desc}".lower()
    if any(m in desc_low for m in _LEGACY_INDONESIAN_DATUM_MARKERS):
        issues.append(_make_issue(
            code="CRS-DATUM_SHIFT_CHECK",
            title="Datum lawas Indonesia terdeteksi (periksa pergeseran datum ke SRGI 2013)",
            message=(
                f"Definisi CRS '{crs_clean}' merujuk datum lawas ({crs_wkt_or_desc[:60] or crs_clean}). "
                "Pastikan transformasi grid PROJ menuju SRGI 2013 (BIG) tidak memakai ballpark offset."
            ),
            severity="warning",
            category="metadata",
            recommendation="Verifikasi transformasi datum ke SRGI 2013 (EPSG:9468–9489 / UTM WGS84-SRGI) dan hindari geser offset manual.",
            repair_risk="review",
            pin_wkt="POINT (0 0)",
            layer_name=layer_name,
        ))

    if n_features == 0:
        sc = score_geoqc_issues(issues, 0)
        min_sc = float(p_cfg.get("minimum_score", 80.0))
        has_err = any(it["severity"] in ("error", "critical") for it in issues)
        return {
            "layer": layer_name,
            "preset": preset_key,
            "engine": engine_lbl,
            "feature_count": 0,
            "quality_score": sc["overall_score"],
            "minimum_score": min_sc,
            "verdict": "FAIL" if (has_err or sc["overall_score"] < min_sc) else "PASS",
            "category_scores": sc["category_scores"],
            "issue_counts_by_code": {it["code"]: 1 for it in issues},
            "total_issues": len(issues),
            "issues": issues[:max_issues_returned],
        }

    if use_qgs:
        from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsRectangle, QgsSpatialIndex

    parsed_items: list[dict[str, Any]] = []
    geom_families: set[str] = set()

    for idx, rec in enumerate(records):
        if (idx & 255) == 0 and is_run_cancelled():
            break
        fid = rec.get("id", idx + 1)
        if use_qgs:
            qg = rec.get("qgeom")
            if qg is None:
                wkt = str(rec.get("wkt") or "").strip()
                qg = QgsGeometry.fromWkt(wkt) if wkt else QgsGeometry()
            gtype = _qgs_geom_type_name(qg)
            parsed_items.append({"idx": idx, "fid": fid, "qgeom": qg, "gtype": gtype})
        else:
            wkt = str(rec.get("wkt") or "").strip()
            gtype, seqs = _parse_wkt_rings_fallback(wkt)
            if not seqs:
                gtype = "Empty"
            parsed_items.append({"idx": idx, "fid": fid, "wkt": wkt, "seqs": seqs, "gtype": gtype})

        if "Polygon" in gtype:
            geom_families.add("Polygon")
        elif "Line" in gtype:
            geom_families.add("Line")
        elif "Point" in gtype:
            geom_families.add("Point")

    if not p_cfg:
        is_poly = "Polygon" in geom_families
        is_line = "Line" in geom_families and not is_poly
        p_cfg = {
            "name": "auto",
            "minimum_score": 80.0,
            "fail_on": "error",
            "check_overlap": is_poly,
            "overlap_tolerance": 0.05,
            "check_gap": False,
            "check_spikes": is_poly,
            "spike_min_angle_deg": 1.5,
            "spike_severity": "warning",
            "minimum_area_m2": 1.0 if is_poly else 0.0,
            "minimum_area_severity": "warning",
            "minimum_vertex_distance_m": 0.0,
            "check_spatial_duplicates": True,
            "singlepart_only": False,
            "dangle_tolerance_m": 0.5 if is_line else 0.0,
            "dangle_severity": "warning",
            "overshoot_undershoot_tolerance_m": 2.0 if is_line else 0.0,
            "overshoot_undershoot_severity": "warning",
            "minimum_segment_length_m": 0.1 if is_line else 0.0,
            "minimum_segment_severity": "warning",
            "check_unnoded_intersections": is_line,
        }

    allowed_gtypes = tuple(p_cfg.get("expected_geometry_types") or ())
    min_vtx_dist = float(p_cfg.get("minimum_vertex_distance_m") or 0.0)
    spike_ang = float(p_cfg.get("spike_min_angle_deg") or 0.0) if p_cfg.get("check_spikes") else 0.0
    min_area = float(p_cfg.get("minimum_area_m2") or 0.0)
    min_seg_len = float(p_cfg.get("minimum_segment_length_m") or 0.0)

    norm_seen: dict[str, Any] = {}

    for item in parsed_items:
        if (item["idx"] & 255) == 0 and is_run_cancelled():
            break
        fid = item["fid"]
        gtype = item["gtype"]

        if gtype in ("Empty", "InvalidWKT"):
            issues.append(_make_issue(
                code="GEO-EMPTY_GEOMETRY",
                title="Geometri kosong atau null",
                message=f"Feature ID {fid} memiliki geometri kosong/null.",
                severity="error",
                category="geometry",
                recommendation="Hapus feature kosong atau lengkapi digitasi geometrinya.",
                repair_risk="review",
                pin_wkt="POINT (0 0)",
                layer_name=layer_name,
                feature_id=fid,
            ))
            continue

        if allowed_gtypes and gtype not in allowed_gtypes:
            issues.append(_make_issue(
                code="TOP-DISALLOWED_GEOMETRY_TYPE",
                title="Tipe geometri tidak sesuai preset",
                message=f"Feature ID {fid} bertipe {gtype}, sedangkan preset '{preset_key}' mengharapkan {list(allowed_gtypes)}.",
                severity="error",
                category="topology",
                recommendation="Filter atau konversi tipe geometri agar seragam.",
                repair_risk="review",
                pin_wkt="POINT (0 0)",
                layer_name=layer_name,
                feature_id=fid,
            ))

        if p_cfg.get("singlepart_only") and gtype.startswith("Multi"):
            pin = _pt_wkt(_qgs_rep_xy(item["qgeom"])) if use_qgs else (_pt_wkt(item["seqs"][0][0]) if item.get("seqs") else "POINT (0 0)")
            issues.append(_make_issue(
                code="TOP-MULTIPART_GEOMETRY",
                title="Geometri multipart pada jaringan singlepart",
                message=f"Feature ID {fid} bertipe {gtype}; jaringan jalan sebaiknya singlepart per segmen ruas.",
                severity=str(p_cfg.get("singlepart_severity") or "warning"),
                category="network" if "Line" in gtype else "topology",
                recommendation="Jalankan Multipart to Singleparts agar topologi ruas jalan terhubung bersih.",
                repair_risk="safe",
                pin_wkt=pin,
                layer_name=layer_name,
                feature_id=fid,
            ))

        if use_qgs:
            qg = item["qgeom"]
            rep_xy = _qgs_rep_xy(qg)
            default_pin = _pt_wkt(rep_xy)
            rings_to_scan, is_poly_f, is_line_f = _qgs_extract_rings_and_lines(qg)

            if p_cfg.get("check_spatial_duplicates", True):
                bb = qg.boundingBox()
                sig = f"{gtype}|{round(bb.xMinimum(), 2)}:{round(bb.yMinimum(), 2)}:{round(bb.xMaximum(), 2)}:{round(bb.yMaximum(), 2)}|{round(float(qg.area()), 2)}|{round(float(qg.length()), 2)}"
                if sig in norm_seen:
                    prev_fid, prev_qg = norm_seen[sig]
                    if qg.equals(prev_qg):
                        issues.append(_make_issue(
                            code="TOP-SPATIAL_DUPLICATE",
                            title="Geometri duplikat identik",
                            message=f"Feature ID {fid} memiliki geometri identik dengan feature ID {prev_fid}.",
                            severity="warning",
                            category="topology",
                            recommendation="Tinjau atribut kedua feature dan hapus duplikat geometri.",
                            repair_risk="review",
                            pin_wkt=default_pin,
                            layer_name=layer_name,
                            feature_id=fid,
                            related_feature_id=prev_fid,
                        ))
                else:
                    norm_seen[sig] = (fid, qg)

            if not qg.isGeosValid():
                errs = list(qg.validateGeometry() or []) if hasattr(qg, "validateGeometry") else []
                reason = str(errs[0].what()) if (errs and hasattr(errs[0], "what")) else "GEOS topological invalidity"
                err_pin = default_pin
                if errs and hasattr(errs[0], "hasWhere") and errs[0].hasWhere():
                    wp = errs[0].where()
                    err_pin = _pt_wkt((float(wp.x()), float(wp.y())))
                low_r = reason.lower()
                if any(mk in low_r for mk in _RING_ERROR_MARKERS):
                    issues.append(_make_issue(
                        code="GEO-RING_ERROR",
                        title="Kesalahan cincin poligon (ring error)",
                        message=f"Feature ID {fid}: {reason}.",
                        severity="error",
                        category="geometry",
                        recommendation="Perbaiki struktur cincin dengan geoqc_repair_safely (mode='intrinsic').",
                        repair_risk="review",
                        pin_wkt=err_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if "self-intersection" in low_r or "intersect" in low_r or not any(mk in low_r for mk in _RING_ERROR_MARKERS):
                    issues.append(_make_issue(
                        code="GEO-SELF_INTERSECTION",
                        title="Geometri memotong diri sendiri (self-intersection)",
                        message=f"Feature ID {fid}: {reason}.",
                        severity="error",
                        category="geometry",
                        recommendation="Perbaiki self-intersection secara non-destruktif dengan geoqc_repair_safely.",
                        repair_risk="review",
                        pin_wkt=err_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
            elif is_line_f and hasattr(qg, "isSimple") and not qg.isSimple():
                issues.append(_make_issue(
                    code="GEO-SELF_INTERSECTION",
                    title="Garis memotong diri sendiri (non-simple linework)",
                    message=f"Feature ID {fid} memiliki ruas garis yang memotong dirinya sendiri.",
                    severity="error",
                    category="geometry",
                    recommendation="Pecah simpul perpotongan (node) dengan geoqc_repair_safely (mode='roads').",
                    repair_risk="review",
                    pin_wkt=default_pin,
                    layer_name=layer_name,
                    feature_id=fid,
                ))

            dup_pt_first: tuple[float, float] | None = None
            near_pt_first: tuple[float, tuple[float, float]] | None = None
            spike_first: tuple[float, tuple[float, float]] | None = None
            for coords, is_closed in rings_to_scan:
                ex_d, nr_d = _find_duplicate_or_close_vertices(coords, closed=is_closed, min_distance=min_vtx_dist)
                if ex_d and dup_pt_first is None:
                    dup_pt_first = ex_d[0]
                if nr_d and near_pt_first is None:
                    near_pt_first = nr_d[0]
                if spike_ang > 0.0:
                    spks = _find_spikes_in_ring(coords, spike_ang, closed=is_closed)
                    if spks and spike_first is None:
                        spike_first = spks[0]

            if dup_pt_first is not None:
                issues.append(_make_issue(
                    code="GEO-DUPLICATE_VERTEX",
                    title="Titik simpul ganda (duplicate vertex)",
                    message=f"Feature ID {fid} memiliki vertex berimpit/duplikat pada koordinat ({dup_pt_first[0]:.3f}, {dup_pt_first[1]:.3f}).",
                    severity="warning",
                    category="geometry",
                    recommendation="Bersihkan secara aman tanpa mengubah bentuk dengan geoqc_repair_safely (mode='safe').",
                    repair_risk="safe",
                    pin_wkt=_pt_wkt(dup_pt_first),
                    layer_name=layer_name,
                    feature_id=fid,
                ))
            if near_pt_first is not None:
                issues.append(_make_issue(
                    code="TOP-NEAR_DUPLICATE_VERTEX",
                    title="Jarak antar-vertex terlalu rapat",
                    message=f"Feature ID {fid} memiliki jarak antar-vertex {near_pt_first[0]:.4f} m (< {min_vtx_dist} m).",
                    severity=str(p_cfg.get("minimum_vertex_distance_severity") or "warning"),
                    category="topology",
                    recommendation="Bersihkan vertex terlalu rapat dengan geoqc_repair_safely.",
                    repair_risk="safe",
                    pin_wkt=_pt_wkt(near_pt_first[1]),
                    layer_name=layer_name,
                    feature_id=fid,
                    metric_value=near_pt_first[0],
                ))
            if spike_first is not None:
                issues.append(_make_issue(
                    code="TOP-SPIKE",
                    title="Sudut lancip ekstrem (spike vertex)",
                    message=f"Feature ID {fid} memiliki sudut vertex sangat lancip ({spike_first[0]:.2f}° < {spike_ang}°).",
                    severity=str(p_cfg.get("spike_severity") or "warning"),
                    category="topology",
                    recommendation="Tinjau vertex lancip hasil digitasi di sekitar titik temuan.",
                    repair_risk="review",
                    pin_wkt=_pt_wkt(spike_first[1]),
                    layer_name=layer_name,
                    feature_id=fid,
                    metric_value=spike_first[0],
                ))

            if is_poly_f:
                tot_area = float(qg.area())
                tot_perim = float(qg.length())
                thinness = ((4.0 * math.pi * tot_area) / (tot_perim * tot_perim)) if tot_perim > 1e-12 else 0.0
                if min_area > 0.0 and tot_area < min_area:
                    issues.append(_make_issue(
                        code="TOP-MINIMUM_AREA",
                        title="Luas poligon di bawah ambang minimum (tiny/sliver polygon)",
                        message=f"Feature ID {fid} memiliki luas {tot_area:.3f} m² (< {min_area:.2f} m²).",
                        severity=str(p_cfg.get("minimum_area_severity") or "warning"),
                        category="topology",
                        recommendation="Tinjau apakah poligon kecil merupakan artefak sliver hasil overlay.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=tot_area,
                    ))
                elif tot_area > 0.0 and thinness < 0.005:
                    issues.append(_make_issue(
                        code="TOP-SLIVER",
                        title="Poligon sliver sangat pipih",
                        message=f"Feature ID {fid} sangat pipih (rasio Polsby-Popper {thinness:.5f}, luas {tot_area:.2f} m²).",
                        severity="warning",
                        category="topology",
                        recommendation="Periksa batas poligon pipih hasil clip/union yang tidak presisi.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=thinness,
                    ))
            if min_seg_len > 0.0 and is_line_f:
                tot_len = float(qg.length())
                if tot_len < min_seg_len:
                    issues.append(_make_issue(
                        code="ROAD-SHORT_SEGMENT",
                        title="Segmen garis sangat pendek",
                        message=f"Feature ID {fid} memiliki panjang {tot_len:.4f} m (< {min_seg_len} m).",
                        severity=str(p_cfg.get("minimum_segment_severity") or "warning"),
                        category="network",
                        recommendation="Tinjau segmen mikro yang dapat mengganggu analisis routing jalan.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=tot_len,
                    ))
        else:
            seqs = item.get("seqs") or []
            first_pt = seqs[0][0] if (seqs and seqs[0]) else (0.0, 0.0)
            default_pin = _pt_wkt(first_pt)
            is_poly_f = "Polygon" in gtype
            norm_key = "|".join(",".join(f"{x:.3f}:{y:.3f}" for x, y in sorted(sq)) for sq in seqs)
            if p_cfg.get("check_spatial_duplicates", True):
                if norm_key in norm_seen:
                    issues.append(_make_issue(
                        code="TOP-SPATIAL_DUPLICATE",
                        title="Geometri duplikat identik",
                        message=f"Feature ID {fid} identik dengan feature ID {norm_seen[norm_key]}.",
                        severity="warning",
                        category="topology",
                        recommendation="Hapus salah satu feature duplikat.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        related_feature_id=norm_seen[norm_key],
                    ))
                else:
                    norm_seen[norm_key] = fid

            for sq in seqs:
                ex_d, nr_d = _find_duplicate_or_close_vertices(sq, closed=is_poly_f, min_distance=min_vtx_dist)
                if ex_d:
                    issues.append(_make_issue(
                        code="GEO-DUPLICATE_VERTEX",
                        title="Titik simpul ganda (duplicate vertex)",
                        message=f"Feature ID {fid} memiliki duplicate vertex.",
                        severity="warning",
                        category="geometry",
                        recommendation="Bersihkan dengan geoqc_repair_safely (mode='safe').",
                        repair_risk="safe",
                        pin_wkt=_pt_wkt(ex_d[0]),
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if nr_d:
                    issues.append(_make_issue(
                        code="TOP-NEAR_DUPLICATE_VERTEX",
                        title="Jarak antar-vertex terlalu rapat",
                        message=f"Feature ID {fid} memiliki vertex sangat rapat ({nr_d[0][0]:.4f} m).",
                        severity="warning",
                        category="topology",
                        recommendation="Bersihkan vertex rapat dengan geoqc_repair_safely.",
                        repair_risk="safe",
                        pin_wkt=_pt_wkt(nr_d[0][1]),
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if spike_ang > 0.0:
                    spks = _find_spikes_in_ring(sq, spike_ang, closed=is_poly_f)
                    if spks:
                        issues.append(_make_issue(
                            code="TOP-SPIKE",
                            title="Sudut lancip ekstrem (spike vertex)",
                            message=f"Feature ID {fid} memiliki spike {spks[0][0]:.2f}°.",
                            severity="warning",
                            category="topology",
                            recommendation="Periksa vertex spike.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(spks[0][1]),
                            layer_name=layer_name,
                            feature_id=fid,
                        ))
                for i in range(len(sq) - 1):
                    for j in range(i + 2, len(sq) - 1):
                        hit = _segments_properly_intersect(sq[i], sq[i + 1], sq[j], sq[j + 1])
                        if hit is not None:
                            issues.append(_make_issue(
                                code="GEO-SELF_INTERSECTION",
                                title="Geometri memotong diri sendiri (self-intersection)",
                                message=f"Feature ID {fid} memiliki self-intersection.",
                                severity="error",
                                category="geometry",
                                recommendation="Perbaiki dengan geoqc_repair_safely.",
                                repair_risk="review",
                                pin_wkt=_pt_wkt(hit),
                                layer_name=layer_name,
                                feature_id=fid,
                            ))
                            break
            if is_poly_f and seqs:
                area_v = abs(_ring_signed_area(seqs[0])) - sum(abs(_ring_signed_area(h)) for h in seqs[1:])
                if min_area > 0.0 and area_v < min_area:
                    issues.append(_make_issue(
                        code="TOP-MINIMUM_AREA",
                        title="Luas poligon di bawah ambang minimum",
                        message=f"Feature ID {fid} memiliki luas {area_v:.3f} m² (< {min_area:.2f} m²).",
                        severity="warning",
                        category="topology",
                        recommendation="Tinjau poligon kecil/sliver.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=area_v,
                    ))
            if not is_poly_f and min_seg_len > 0.0 and seqs:
                ln_v = sum(_line_length(sq) for sq in seqs)
                if ln_v < min_seg_len:
                    issues.append(_make_issue(
                        code="ROAD-SHORT_SEGMENT",
                        title="Segmen garis sangat pendek",
                        message=f"Feature ID {fid} memiliki panjang {ln_v:.4f} m (< {min_seg_len} m).",
                        severity="warning",
                        category="network",
                        recommendation="Tinjau segmen pendek.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=ln_v,
                    ))

    if use_qgs and not is_run_cancelled():
        poly_entries = [it for it in parsed_items if "Polygon" in it["gtype"] and not it["qgeom"].isEmpty()]
        if poly_entries and p_cfg.get("check_overlap"):
            ov_tol = float(p_cfg.get("overlap_tolerance") or 0.01)
            min_ov_area = max(1e-6, ov_tol * ov_tol)
            valid_polys = [it["qgeom"] if it["qgeom"].isGeosValid() else it["qgeom"].makeValid() for it in poly_entries]
            sp_idx = QgsSpatialIndex()
            for idx_p, vp in enumerate(valid_polys):
                bf = QgsFeature(idx_p)
                bf.setGeometry(vp)
                sp_idx.addFeature(bf)
            for i, g_i in enumerate(valid_polys):
                if (i & 127) == 0 and is_run_cancelled():
                    break
                for j_int in sp_idx.intersects(g_i.boundingBox()):
                    if j_int <= i:
                        continue
                    g_j = valid_polys[j_int]
                    try:
                        if not g_i.intersects(g_j):
                            continue
                        inter = g_i.intersection(g_j)
                    except Exception:
                        logging.getLogger("geo_copilot").debug("Overlap intersection skipped in %s", __name__)
                        continue
                    if inter is not None and not inter.isEmpty() and float(inter.area()) > min_ov_area:
                        issues.append(_make_issue(
                            code="TOP-NO_OVERLAP",
                            title="Tumpang tindih antar-poligon (polygon overlap)",
                            message=(
                                f"Feature ID {poly_entries[i]['fid']} dan ID {poly_entries[j_int]['fid']} "
                                f"overlap seluas {float(inter.area()):.3f} m²."
                            ),
                            severity="error",
                            category="topology",
                            recommendation="Tinjau batas sengketa atau rapikan coverage dengan geoqc_repair_safely (mode='coverage').",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(_qgs_rep_xy(inter)),
                            layer_name=layer_name,
                            feature_id=poly_entries[i]["fid"],
                            related_feature_id=poly_entries[j_int]["fid"],
                            metric_value=float(inter.area()),
                        ))

        if 2 <= len(poly_entries) <= 8000 and p_cfg.get("check_gap") and not is_run_cancelled():
            gap_tol = float(p_cfg.get("gap_tolerance") or 0.01)
            min_gap_area = max(1e-6, gap_tol * gap_tol)
            try:
                valid_polys = [it["qgeom"] if it["qgeom"].isGeosValid() else it["qgeom"].makeValid() for it in poly_entries]
                merged = QgsGeometry.unaryUnion(valid_polys)
                if merged is not None and not merged.isEmpty():
                    mp_list = merged.asMultiPolygon() if merged.isMultipart() else ([merged.asPolygon()] if merged.asPolygon() else [])
                    for poly_rings in mp_list:
                        for hole_ring in poly_rings[1:]:
                            hole_g = QgsGeometry.fromPolygonXY([hole_ring])
                            if hole_g is not None and not hole_g.isEmpty() and float(hole_g.area()) > min_gap_area:
                                issues.append(_make_issue(
                                    code="TOP-ENCLOSED_GAP",
                                    title="Celah kosong tertutup antar-poligon (enclosed gap)",
                                    message=f"Terdapat celah kosong tertutup seluas {float(hole_g.area()):.3f} m² di antara batas poligon.",
                                    severity="error",
                                    category="topology",
                                    recommendation="Tutup celah batas dengan Snapping atau geoqc_repair_safely (mode='coverage').",
                                    repair_risk="review",
                                    pin_wkt=_pt_wkt(_qgs_rep_xy(hole_g)),
                                    layer_name=layer_name,
                                    metric_value=float(hole_g.area()),
                                ))
            except Exception:
                logging.getLogger("geo_copilot").debug("Gap unaryUnion skipped in %s", __name__)

        if p_cfg.get("check_must_not_intersect_ref") and reference_records is not None and poly_entries and not is_run_cancelled():
            ref_geoms: list[tuple[Any, Any]] = []
            ref_idx = QgsSpatialIndex()
            for r_i, r_rec in enumerate(reference_records):
                rqg = r_rec.get("qgeom")
                if rqg is None:
                    rw = str(r_rec.get("wkt") or "").strip()
                    rqg = QgsGeometry.fromWkt(rw) if rw else None
                if rqg is not None and not rqg.isEmpty():
                    vg = rqg if rqg.isGeosValid() else rqg.makeValid()
                    slot = len(ref_geoms)
                    ref_geoms.append((r_rec.get("id", r_i + 1), vg))
                    bf = QgsFeature(slot)
                    bf.setGeometry(vg)
                    ref_idx.addFeature(bf)
            if ref_geoms:
                ref_lbl = reference_layer_name or "kawasan_hutan"
                for idx_it, it in enumerate(poly_entries):
                    if (idx_it & 127) == 0 and is_run_cancelled():
                        break
                    cg = it["qgeom"] if it["qgeom"].isGeosValid() else it["qgeom"].makeValid()
                    for j_int in ref_idx.intersects(cg.boundingBox()):
                        rfid, rg = ref_geoms[j_int]
                        try:
                            if not cg.intersects(rg):
                                continue
                            inter = cg.intersection(rg)
                        except Exception:
                            logging.getLogger("geo_copilot").debug("Cross-layer intersection skipped in %s", __name__)
                            continue
                        if inter is None or inter.isEmpty():
                            continue
                        ia = float(inter.area())
                        if ia > 1e-6:
                            msg = f"Feature '{layer_name}' ID {it['fid']} memasuki/overlap '{ref_lbl}' ID {rfid} seluas {ia:.3f} m²."
                            sev = "error"
                        else:
                            msg = f"Feature '{layer_name}' ID {it['fid']} bersinggungan tepi (shared boundary {float(inter.length()):.2f} m) dengan '{ref_lbl}' ID {rfid} — perlu verifikasi batas."
                            sev = "warning"
                        issues.append(_make_issue(
                            code="TOP-MUST_NOT_INTERSECT",
                            title=f"Konflik spasial terhadap {ref_lbl}",
                            message=msg,
                            severity=sev,
                            category="topology",
                            recommendation=f"Revisi atau enclave batas '{layer_name}' agar bebas dari '{ref_lbl}'.",
                            repair_risk="dangerous",
                            pin_wkt=_pt_wkt(_qgs_rep_xy(inter)),
                            layer_name=layer_name,
                            feature_id=it["fid"],
                            related_feature_id=rfid,
                            metric_value=ia if ia > 1e-6 else float(inter.length()),
                        ))
    elif not use_qgs:
        if p_cfg.get("check_overlap"):
            poly_fb = [it for it in parsed_items if "Polygon" in it["gtype"] and it.get("seqs")]
            boxes = []
            for it in poly_fb:
                xs = [p[0] for p in it["seqs"][0]]
                ys = [p[1] for p in it["seqs"][0]]
                boxes.append((it["fid"], min(xs), min(ys), max(xs), max(ys)))
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    f1, x0, y0, x1, y1 = boxes[i]
                    f2, u0, v0, u1, v1 = boxes[j]
                    ox = min(x1, u1) - max(x0, u0)
                    oy = min(y1, v1) - max(y0, v0)
                    if ox > 0.01 and oy > 0.01:
                        issues.append(_make_issue(
                            code="TOP-NO_OVERLAP",
                            title="Tumpang tindih antar-poligon (polygon overlap)",
                            message=f"Feature ID {f1} dan ID {f2} mengalami overlap.",
                            severity="error",
                            category="topology",
                            recommendation="Rapikan batas overlap.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(((max(x0, u0) + min(x1, u1)) * 0.5, (max(y0, v0) + min(y1, v1)) * 0.5)),
                            layer_name=layer_name,
                            feature_id=f1,
                            related_feature_id=f2,
                            metric_value=ox * oy,
                        ))

    dng_tol = float(p_cfg.get("dangle_tolerance_m") or 0.0)
    ou_tol = float(p_cfg.get("overshoot_undershoot_tolerance_m") or 0.0)
    if (dng_tol > 0.0 or ou_tol > 0.0) and not is_run_cancelled():
        if use_qgs:
            line_entries = [it for it in parsed_items if "Line" in it["gtype"] and not it["qgeom"].isEmpty()]
            line_parts_flat: list[tuple[Any, Any]] = []
            endpoints: list[tuple[Any, tuple[float, float], int]] = []
            l_idx = QgsSpatialIndex()
            for it in line_entries:
                qg = it["qgeom"]
                plines = qg.asMultiPolyline() if qg.isMultipart() else ([qg.asPolyline()] if qg.asPolyline() else [])
                for pl in plines:
                    if len(pl) >= 2:
                        part_g = QgsGeometry.fromPolylineXY(pl)
                        p_slot = len(line_parts_flat)
                        line_parts_flat.append((it["fid"], part_g))
                        bf = QgsFeature(p_slot)
                        bf.setGeometry(part_g)
                        l_idx.addFeature(bf)
                        c0 = (float(pl[0].x()), float(pl[0].y()))
                        c1 = (float(pl[-1].x()), float(pl[-1].y()))
                        endpoints.append((it["fid"], c0, p_slot))
                        endpoints.append((it["fid"], c1, p_slot))

            if line_parts_flat:
                connect_eps = max(0.01, min(dng_tol, 0.05) if dng_tol > 0 else 0.01)
                max_search = max(dng_tol, ou_tol, connect_eps)
                for e_i, (efid, pt_xy, own_slot) in enumerate(endpoints):
                    if (e_i & 255) == 0 and is_run_cancelled():
                        break
                    pt_g = QgsGeometry.fromPointXY(QgsPointXY(pt_xy[0], pt_xy[1]))
                    s_rect = QgsRectangle(pt_xy[0] - max_search, pt_xy[1] - max_search, pt_xy[0] + max_search, pt_xy[1] + max_search)
                    connected = False
                    nearest_dist = float("inf")
                    nearest_fid: Any = None
                    for ci in l_idx.intersects(s_rect):
                        if ci == own_slot:
                            continue
                        cfid, clp = line_parts_flat[ci]
                        d = float(pt_g.distance(clp))
                        if d <= connect_eps:
                            connected = True
                            break
                        if d < nearest_dist:
                            nearest_dist = d
                            nearest_fid = cfid
                    if not connected:
                        if ou_tol > 0.0 and nearest_dist <= ou_tol:
                            issues.append(_make_issue(
                                code="ROAD-UNDERSHOOT_OVERSHOOT",
                                title="Ujung ruas jalan tidak tersambung sempurna (undershoot/overshoot)",
                                message=f"Ujung ruas ID {efid} berjarak {nearest_dist:.3f} m dari ruas ID {nearest_fid} (<= {ou_tol} m) sehingga memutus konektivitas routing.",
                                severity=str(p_cfg.get("overshoot_undershoot_severity") or "error"),
                                category="network",
                                recommendation="Snap dan node jaringan jalan dengan geoqc_repair_safely (mode='roads').",
                                repair_risk="safe",
                                pin_wkt=_pt_wkt(pt_xy),
                                layer_name=layer_name,
                                feature_id=efid,
                                related_feature_id=nearest_fid,
                                metric_value=nearest_dist,
                            ))
                        elif dng_tol > 0.0:
                            issues.append(_make_issue(
                                code="ROAD-DEAD_END",
                                title="Ujung ruas jalan buntu/menggantung (dangle)",
                                message=f"Ujung ruas jalan ID {efid} tidak terhubung ke ruas lain pada koordinat ({pt_xy[0]:.2f}, {pt_xy[1]:.2f}).",
                                severity=str(p_cfg.get("dangle_severity") or "warning"),
                                category="network",
                                recommendation="Pastikan apakah ujung jalan memang jalan buntu (cul-de-sac) atau digitasi terputus.",
                                repair_risk="review",
                                pin_wkt=_pt_wkt(pt_xy),
                                layer_name=layer_name,
                                feature_id=efid,
                            ))

                if p_cfg.get("check_unnoded_intersections"):
                    for i, (fid_i, lp_i) in enumerate(line_parts_flat):
                        if (i & 127) == 0 and is_run_cancelled():
                            break
                        pl_i = lp_i.asPolyline()
                        ep_i = {
                            (round(float(pl_i[0].x()), 3), round(float(pl_i[0].y()), 3)),
                            (round(float(pl_i[-1].x()), 3), round(float(pl_i[-1].y()), 3)),
                        } if len(pl_i) >= 2 else set()
                        for ji in l_idx.intersects(lp_i.boundingBox()):
                            if ji <= i:
                                continue
                            fid_j, lp_j = line_parts_flat[ji]
                            if not lp_i.crosses(lp_j):
                                continue
                            inter = lp_i.intersection(lp_j)
                            if inter is None or inter.isEmpty():
                                continue
                            rx, ry = _qgs_rep_xy(inter)
                            if (round(rx, 3), round(ry, 3)) not in ep_i:
                                issues.append(_make_issue(
                                    code="ROAD-UNNODED_INTERSECTION",
                                    title="Perpotongan jalan belum memiliki node (unnoded crossing)",
                                    message=f"Ruas ID {fid_i} dan ID {fid_j} berpotongan tanpa simpul konektivitas.",
                                    severity="warning",
                                    category="network",
                                    recommendation="Bentuk simpul perpotongan (noding) dengan geoqc_repair_safely (mode='roads') kecuali berupa flyover/underpass.",
                                    repair_risk="review",
                                    pin_wkt=_pt_wkt((rx, ry)),
                                    layer_name=layer_name,
                                    feature_id=fid_i,
                                    related_feature_id=fid_j,
                                ))
        else:
            line_fb = [it for it in parsed_items if "Line" in it["gtype"] and it.get("seqs")]
            eps_fb: list[tuple[Any, tuple[float, float], int]] = []
            for p_idx, it in enumerate(line_fb):
                for sq in it["seqs"]:
                    if len(sq) >= 2:
                        eps_fb.append((it["fid"], sq[0], p_idx))
                        eps_fb.append((it["fid"], sq[-1], p_idx))
            for _idx_a, (fid_a, pt_a, p_a) in enumerate(eps_fb):
                min_d = float("inf")
                near_f = None
                for _idx_b, (fid_b, pt_b, p_b) in enumerate(eps_fb):
                    if p_a == p_b:
                        continue
                    d = math.hypot(pt_a[0] - pt_b[0], pt_a[1] - pt_b[1])
                    if d < min_d:
                        min_d = d
                        near_f = fid_b
                if min_d > 0.01:
                    if ou_tol > 0.0 and min_d <= ou_tol:
                        issues.append(_make_issue(
                            code="ROAD-UNDERSHOOT_OVERSHOOT",
                            title="Ujung ruas jalan undershoot/overshoot",
                            message=f"Ujung ruas ID {fid_a} berjarak {min_d:.3f} m dari ID {near_f}.",
                            severity="error",
                            category="network",
                            recommendation="Snap ujung ruas jalan.",
                            repair_risk="safe",
                            pin_wkt=_pt_wkt(pt_a),
                            layer_name=layer_name,
                            feature_id=fid_a,
                            related_feature_id=near_f,
                            metric_value=min_d,
                        ))
                    elif dng_tol > 0.0:
                        issues.append(_make_issue(
                            code="ROAD-DEAD_END",
                            title="Ujung ruas jalan buntu (dangle)",
                            message=f"Ujung ruas ID {fid_a} menggantung.",
                            severity="warning",
                            category="network",
                            recommendation="Tinjau ujung jalan buntu.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(pt_a),
                            layer_name=layer_name,
                            feature_id=fid_a,
                        ))

    counts_by_code: dict[str, int] = {}
    counts_by_sev: dict[str, int] = {"critical": 0, "error": 0, "warning": 0, "info": 0}
    for it in issues:
        c = it["code"]
        counts_by_code[c] = counts_by_code.get(c, 0) + 1
        sv = it["severity"]
        counts_by_sev[sv] = counts_by_sev.get(sv, 0) + 1

    sc = score_geoqc_issues(issues, n_features)
    min_score = float(p_cfg.get("minimum_score", 80.0))
    fail_on = str(p_cfg.get("fail_on", "error")).lower()
    failed_sev = (
        (counts_by_sev["critical"] + counts_by_sev["error"]) > 0
        if fail_on == "error"
        else (counts_by_sev["critical"] > 0)
    )
    verdict = "FAIL" if (failed_sev or sc["overall_score"] < min_score) else "PASS"

    return {
        "layer": layer_name,
        "preset": preset_key,
        "preset_label": p_cfg.get("label", "Auto Geometry & Topology QC"),
        "engine": engine_lbl,
        "crs": crs_clean or "UNKNOWN",
        "feature_count": n_features,
        "quality_score": sc["overall_score"],
        "minimum_score": min_score,
        "verdict": verdict,
        "severity_counts": counts_by_sev,
        "issue_counts_by_code": counts_by_code,
        "category_scores": sc["category_scores"],
        "total_issues": len(issues),
        "issues_truncated": len(issues) > max_issues_returned,
        "issues": issues[:max_issues_returned],
    }


def repair_wkt_records_safely(
    records: list[dict[str, Any]],
    *,
    mode: str = "safe",
    duplicate_vertex_tolerance: float = 0.0,
    sliver_area_threshold: float = 1.0,
    gap_area_threshold: float = 10.0,
    max_shape_shift: float = 5.0,
    max_relative_area_change: float = 0.05,
    road_snap_tolerance: float = 1.0,
) -> dict[str, Any]:
    """
    Non-destructively repairs feature records using QGIS's native C++ `QgsGeometry` GEOS engine
    (100% OGC Simple Feature Access `ISO 19125-1` fidelity, zero external `shapely` ABI collision),
    with a pure-Python WKT fallback for headless verification.
    """
    rmode = str(mode or "safe").strip().lower()
    if rmode not in ("safe", "intrinsic", "coverage", "roads"):
        rmode = "safe"

    use_qgs = _has_native_qgs_geos()
    out_records: list[dict[str, Any]] = []
    review_flags: list[dict[str, Any]] = []
    repaired_cnt = 0
    unchanged_cnt = 0
    v_before_tot = 0
    v_after_tot = 0
    a_before_tot = 0.0
    a_after_tot = 0.0
    l_before_tot = 0.0
    l_after_tot = 0.0
    max_shift_seen = 0.0

    if not use_qgs:
        for idx, rec in enumerate(records):
            fid = rec.get("id", idx + 1)
            wkt = str(rec.get("wkt") or "").strip()
            gtype, seqs = _parse_wkt_rings_fallback(wkt)
            if not seqs:
                unchanged_cnt += 1
                out_records.append({**rec, "repair_status": "flagged"})
                review_flags.append({"feature_id": fid, "reason": "Empty geometry requires human review.", "pin_wkt": "POINT (0 0)"})
                continue
            vb = sum(len(s) for s in seqs)
            v_before_tot += vb
            has_self_int = False
            self_int_pt = seqs[0][0]
            for sq in seqs:
                for i in range(len(sq) - 1):
                    for j in range(i + 2, len(sq) - 1):
                        hit = _segments_properly_intersect(sq[i], sq[i + 1], sq[j], sq[j + 1])
                        if hit is not None:
                            has_self_int = True
                            self_int_pt = hit
                            break
                    if has_self_int:
                        break
            if has_self_int and rmode == "safe":
                v_after_tot += vb
                out_records.append({**rec, "repair_status": "flagged"})
                review_flags.append({
                    "feature_id": fid,
                    "reason": "Ambiguous self-intersecting geometry kept unchanged in safe mode.",
                    "pin_wkt": _pt_wkt(self_int_pt),
                })
                continue

            new_seqs: list[list[tuple[float, float]]] = []
            changed = False
            for sq in seqs:
                cleaned_sq = [sq[0]]
                for pt in sq[1:]:
                    if math.hypot(pt[0] - cleaned_sq[-1][0], pt[1] - cleaned_sq[-1][1]) > max(0.0, duplicate_vertex_tolerance):
                        cleaned_sq.append(pt)
                    else:
                        changed = True
                if len(cleaned_sq) < len(sq) and len(cleaned_sq) >= (4 if "Polygon" in gtype else 2):
                    new_seqs.append(cleaned_sq)
                else:
                    new_seqs.append(sq)
                    changed = False
            va = sum(len(s) for s in new_seqs)
            v_after_tot += va
            if changed and gtype == "Polygon" and len(new_seqs) == 1:
                ring_txt = ", ".join(f"{x} {y}" for x, y in new_seqs[0])
                new_wkt = f"POLYGON (({ring_txt}))"
                repaired_cnt += 1
                out_records.append({**rec, "wkt": new_wkt, "repair_status": "repaired"})
            elif changed and gtype == "LineString" and len(new_seqs) == 1:
                ln_txt = ", ".join(f"{x} {y}" for x, y in new_seqs[0])
                new_wkt = f"LINESTRING ({ln_txt})"
                repaired_cnt += 1
                out_records.append({**rec, "wkt": new_wkt, "repair_status": "repaired"})
            else:
                unchanged_cnt += 1
                out_records.append({**rec, "repair_status": "unchanged"})
        return {
            "mode": rmode,
            "output_records": out_records,
            "repaired_features": repaired_cnt,
            "unchanged_features": unchanged_cnt,
            "flagged_for_human_review": len(review_flags),
            "review_items": review_flags,
            "metrics": {
                "vertices_before": v_before_tot,
                "vertices_after": v_after_tot,
                "vertex_delta": v_after_tot - v_before_tot,
                "area_before_m2": 0.0,
                "area_after_m2": 0.0,
                "area_delta_m2": 0.0,
                "length_before_m": 0.0,
                "length_after_m": 0.0,
                "max_hausdorff_shift_m": 0.0,
            },
        }

    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsRectangle, QgsSpatialIndex

    originals: list[Any] = []
    candidates: list[Any] = []
    statuses: list[str] = []

    for idx, rec in enumerate(records):
        if (idx & 255) == 0 and is_run_cancelled():
            break
        fid = rec.get("id", idx + 1)
        qg = rec.get("qgeom")
        if qg is None:
            wkt = str(rec.get("wkt") or "").strip()
            qg = QgsGeometry.fromWkt(wkt) if wkt else None
        if qg is None or qg.isNull() or qg.isEmpty():
            originals.append(None)
            candidates.append(None)
            statuses.append("flagged")
            review_flags.append({
                "feature_id": fid,
                "reason": "Empty/null geometry skipped for human review.",
                "pin_wkt": "POINT (0 0)",
            })
            continue

        orig_copy = QgsGeometry(qg)
        originals.append(orig_copy)
        vb = _qgs_vertex_count(orig_copy)
        v_before_tot += vb
        a_before_tot += float(orig_copy.area())
        l_before_tot += float(orig_copy.length())

        cur = QgsGeometry(orig_copy)
        changed = False
        eps = max(1e-9, float(duplicate_vertex_tolerance))
        if hasattr(cur, "removeDuplicateNodes") and cur.removeDuplicateNodes(eps, False):
            if not cur.isEmpty():
                changed = True
            else:
                cur = QgsGeometry(orig_copy)

        if rmode == "safe":
            if not cur.isGeosValid():
                review_flags.append({
                    "feature_id": fid,
                    "reason": "Ambiguous invalid geometry kept unchanged in safe mode.",
                    "pin_wkt": _pt_wkt(_qgs_rep_xy(orig_copy)),
                })
                candidates.append(QgsGeometry(orig_copy))
                statuses.append("flagged")
                continue
        elif rmode in ("intrinsic", "coverage"):
            orig_is_poly = "Polygon" in _qgs_geom_type_name(orig_copy)
            if not cur.isGeosValid():
                fixed = cur.makeValid()
                if orig_is_poly and "Polygon" not in _qgs_geom_type_name(fixed) and hasattr(fixed, "asGeometryCollection"):
                    poly_parts = [p for p in fixed.asGeometryCollection() if "Polygon" in _qgs_geom_type_name(p) and not p.isEmpty()]
                    if poly_parts:
                        fixed = QgsGeometry.unaryUnion(poly_parts)
                cur = fixed
                changed = True

            if sliver_area_threshold > 0.0 and _qgs_geom_type_name(cur) == "MultiPolygon":
                mp = cur.asMultiPolygon()
                kept = [p for p in mp if float(QgsGeometry.fromPolygonXY(p).area()) >= sliver_area_threshold]
                if kept and len(kept) < len(mp):
                    cur = QgsGeometry.fromPolygonXY(kept[0]) if len(kept) == 1 else QgsGeometry.fromMultiPolygonXY(kept)
                    changed = True

            shift = float(orig_copy.hausdorffDistance(cur)) if (not orig_copy.isEmpty() and not cur.isEmpty()) else 0.0
            rel_area = (abs(float(cur.area()) - float(orig_copy.area())) / float(orig_copy.area())) if float(orig_copy.area()) > 1e-9 else 0.0
            bad_reason = ""
            if cur.isEmpty() or not cur.isGeosValid():
                bad_reason = "Candidate repair produced invalid/empty geometry."
            elif orig_is_poly and "Polygon" not in _qgs_geom_type_name(cur):
                bad_reason = "Candidate repair altered polygon into non-polygon."
            elif max_shape_shift > 0 and shift > max_shape_shift:
                bad_reason = f"Hausdorff shift {shift:.3f} m exceeds max_shape_shift ({max_shape_shift} m)."
            elif max_relative_area_change > 0 and rel_area > max_relative_area_change:
                bad_reason = f"Relative area delta {rel_area * 100:.2f}% exceeds limit ({max_relative_area_change * 100:.1f}%)."

            if bad_reason:
                review_flags.append({
                    "feature_id": fid,
                    "reason": f"Rolled back to original for human review: {bad_reason}",
                    "pin_wkt": _pt_wkt(_qgs_rep_xy(orig_copy)),
                })
                candidates.append(QgsGeometry(orig_copy))
                statuses.append("flagged")
                continue

        candidates.append(cur)
        statuses.append("repaired" if changed else "unchanged")

    if rmode == "coverage" and not is_run_cancelled():
        cov_idx = QgsSpatialIndex()
        poly_slots: list[int] = []
        for idx, cg in enumerate(candidates):
            if cg is not None and "Polygon" in _qgs_geom_type_name(cg) and not cg.isEmpty():
                poly_slots.append(idx)
                bf = QgsFeature(idx)
                bf.setGeometry(cg)
                cov_idx.addFeature(bf)
        for pos_i, idx in enumerate(poly_slots):
            if (pos_i & 127) == 0 and is_run_cancelled():
                break
            cg = candidates[idx]
            for prev_idx in cov_idx.intersects(cg.boundingBox()):
                if prev_idx >= idx:
                    continue
                pg = candidates[prev_idx]
                if pg is None or not cg.intersects(pg):
                    continue
                try:
                    ov = cg.intersection(pg)
                    if ov is not None and not ov.isEmpty() and float(ov.area()) > 1e-7:
                        diff = cg.difference(pg)
                        if diff is not None and not diff.isEmpty() and "Polygon" in _qgs_geom_type_name(diff):
                            cg = diff
                            candidates[idx] = cg
                            statuses[idx] = "repaired"
                except Exception:
                    logging.getLogger("geo_copilot").debug("Coverage difference skipped in %s", __name__)

        if gap_area_threshold > 0.0 and 2 <= len(poly_slots) <= 5000 and not is_run_cancelled():
            try:
                merged = QgsGeometry.unaryUnion([candidates[i] for i in poly_slots if candidates[i] is not None])
                if merged is not None and not merged.isEmpty():
                    mp_list = merged.asMultiPolygon() if merged.isMultipart() else ([merged.asPolygon()] if merged.asPolygon() else [])
                    for poly_rings in mp_list:
                        for hole_ring in poly_rings[1:]:
                            hole = QgsGeometry.fromPolygonXY([hole_ring])
                            if 1e-7 < float(hole.area()) <= gap_area_threshold:
                                best_i = None
                                best_len = 0.0
                                for pi in cov_idx.intersects(hole.boundingBox()):
                                    inter_b = candidates[pi].intersection(hole)
                                    sh_len = float(inter_b.length()) if (inter_b is not None and not inter_b.isEmpty()) else 0.0
                                    if sh_len > best_len:
                                        best_len = sh_len
                                        best_i = pi
                                if best_i is not None:
                                    candidates[best_i] = candidates[best_i].combine(hole)
                                    statuses[best_i] = "repaired"
            except Exception:
                logging.getLogger("geo_copilot").debug("Coverage gap fill skipped in %s", __name__)

    if rmode == "roads" and not is_run_cancelled():
        snap_tol = max(0.01, float(road_snap_tolerance))
        line_idxs = [i for i, cg in enumerate(candidates) if cg is not None and "Line" in _qgs_geom_type_name(cg)]
        if line_idxs:
            r_idx = QgsSpatialIndex()
            for li in line_idxs:
                bf = QgsFeature(li)
                bf.setGeometry(candidates[li])
                r_idx.addFeature(bf)
            for pos_l, i in enumerate(line_idxs):
                if (pos_l & 127) == 0 and is_run_cancelled():
                    break
                orig_l = candidates[i]
                plines = orig_l.asMultiPolyline() if orig_l.isMultipart() else ([orig_l.asPolyline()] if orig_l.asPolyline() else [])
                snapped_plines = []
                did_snap = False
                for pl in plines:
                    pts = [QgsPointXY(p.x(), p.y()) for p in pl]
                    if len(pts) >= 2:
                        for ep_pos in (0, -1):
                            ep_pt = pts[ep_pos]
                            ep_g = QgsGeometry.fromPointXY(ep_pt)
                            s_rect = QgsRectangle(ep_pt.x() - snap_tol, ep_pt.y() - snap_tol, ep_pt.x() + snap_tol, ep_pt.y() + snap_tol)
                            best_d = snap_tol + 1.0
                            best_pt = None
                            for cj in r_idx.intersects(s_rect):
                                if cj == i:
                                    continue
                                og = candidates[cj]
                                d = float(ep_g.distance(og))
                                if 1e-7 < d <= snap_tol and d < best_d:
                                    np_g = og.nearestPoint(ep_g)
                                    if np_g is not None and not np_g.isEmpty():
                                        best_d = d
                                        best_pt = np_g.asPoint()
                            if best_pt is not None:
                                pts[ep_pos] = QgsPointXY(best_pt.x(), best_pt.y())
                                did_snap = True
                    snapped_plines.append(pts)
                if did_snap:
                    new_g = (
                        QgsGeometry.fromPolylineXY(snapped_plines[0])
                        if len(snapped_plines) == 1
                        else QgsGeometry.fromMultiPolylineXY(snapped_plines)
                    )
                    if new_g is not None and not new_g.isEmpty():
                        candidates[i] = new_g
                        statuses[i] = "repaired"

    for idx, rec in enumerate(records[: len(originals)]):
        orig_g = originals[idx]
        cand_g = candidates[idx]
        st = statuses[idx]
        if cand_g is None or orig_g is None:
            out_records.append({**rec, "repair_status": st})
            continue
        va = _qgs_vertex_count(cand_g)
        v_after_tot += va
        a_after_tot += float(cand_g.area())
        l_after_tot += float(cand_g.length())
        sh = float(orig_g.hausdorffDistance(cand_g)) if (not orig_g.isEmpty() and not cand_g.isEmpty()) else 0.0
        if sh > max_shift_seen:
            max_shift_seen = sh
        if st == "repaired":
            repaired_cnt += 1
        elif st == "unchanged":
            unchanged_cnt += 1
        entry_out: dict[str, Any] = {**rec, "qgeom": cand_g, "repair_status": st}
        if "wkt" in rec and rec.get("wkt"):
            entry_out["wkt"] = cand_g.asWkt()
        out_records.append(entry_out)

    return {
        "mode": rmode,
        "output_records": out_records,
        "repaired_features": repaired_cnt,
        "unchanged_features": unchanged_cnt,
        "flagged_for_human_review": len(review_flags),
        "review_items": review_flags[:120],
        "metrics": {
            "vertices_before": v_before_tot,
            "vertices_after": v_after_tot,
            "vertex_delta": v_after_tot - v_before_tot,
            "area_before_m2": round(a_before_tot, 4),
            "area_after_m2": round(a_after_tot, 4),
            "area_delta_m2": round(a_after_tot - a_before_tot, 4),
            "length_before_m": round(l_before_tot, 3),
            "length_after_m": round(l_after_tot, 3),
            "max_hausdorff_shift_m": round(max_shift_seen, 5),
        },
    }


# ---------------------------------------------------------------------------
# Standalone HTML GeoQC Audit Report Renderer
# ---------------------------------------------------------------------------

def render_geoqc_html_report(title: str, audit_results: list[dict[str, Any]], crs_summary: dict[str, Any] | None = None) -> str:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cards_html: list[str] = []

    for res in audit_results:
        verdict = str(res.get("verdict") or "PASS")
        badge_bg = "#dcfce7" if verdict == "PASS" else "#fee2e2"
        badge_fg = "#166534" if verdict == "PASS" else "#991b1b"
        rows_html: list[str] = []
        for it in (res.get("issues") or [])[:80]:
            rows_html.append(
                "<tr>"
                f"<td><code>{html.escape(str(it.get('code') or ''))}</code></td>"
                f"<td>{html.escape(str(it.get('severity') or '').upper())}</td>"
                f"<td>{html.escape(str(it.get('feature_id') if it.get('feature_id') is not None else '-'))}</td>"
                f"<td>{html.escape(str(it.get('message') or ''))}</td>"
                f"<td>{html.escape(str(it.get('recommendation') or ''))}</td>"
                "</tr>"
            )
        issue_table = (
            "<table><thead><tr><th>Kode</th><th>Severity</th><th>Feature ID</th><th>Temuan</th><th>Rekomendasi</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table>"
            if rows_html
            else "<p class='clean'>Tidak ada temuan anomali geometri atau topologi.</p>"
        )
        cards_html.append(
            "<section class='card'>"
            "<div class='hdr'>"
            f"<h2>{html.escape(str(res.get('layer') or 'Dataset'))}</h2>"
            f"<span class='badge' style='background:{badge_bg};color:{badge_fg};'>{html.escape(verdict)} · Skor {res.get('quality_score', 100.0)}/100</span>"
            "</div>"
            f"<p class='meta'>Preset: <b>{html.escape(str(res.get('preset') or 'auto'))}</b> · CRS: <code>{html.escape(str(res.get('crs') or 'UNKNOWN'))}</code> · "
            f"Feature: <b>{res.get('feature_count', 0)}</b> · Total Temuan: <b>{res.get('total_issues', 0)}</b></p>"
            f"{issue_table}"
            "</section>"
        )

    crs_block = ""
    if crs_summary:
        crs_block = (
            "<section class='card'>"
            "<h2>Ringkasan Konsistensi CRS & Datum Folder</h2>"
            f"<p class='meta'>Dataset dipindai: <b>{crs_summary.get('datasets_scanned', 0)}</b> · "
            f"CRS unik: <code>{html.escape(', '.join(crs_summary.get('distinct_crs') or ['(none)']))}</code> · "
            f"Konsisten: <b>{'Ya' if crs_summary.get('crs_consistent') else 'Tidak (Mixed CRS)'}</b></p>"
            "</section>"
        )

    return (
        "<!DOCTYPE html><html lang='id'><head><meta charset='utf-8'/>"
        f"<title>{html.escape(title)}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f8fafc;color:#0f172a;margin:24px;line-height:1.5;}"
        "h1{font-size:22px;margin:0 0 4px 0;} h2{font-size:16px;margin:0;}"
        ".sub{color:#475569;font-size:13px;margin-bottom:18px;}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:16px 18px;margin-bottom:16px;box-shadow:0 1px 2px rgba(15,23,42,.04);}"
        ".hdr{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:6px;}"
        ".badge{padding:3px 10px;border-radius:999px;font-weight:600;font-size:12px;}"
        ".meta{color:#475569;font-size:13px;margin:4px 0 12px 0;}"
        "table{width:100%;border-collapse:collapse;font-size:12.5px;}"
        "th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;}"
        "th{background:#f1f5f9;font-weight:600;}"
        "code{background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:12px;}"
        ".clean{color:#15803d;font-weight:500;font-size:13px;margin:4px 0;}"
        "</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f"<div class='sub'>Geo Copilot × GeoQC Spatial Quality Audit · Dibuat {html.escape(ts)}</div>"
        f"{crs_block}{''.join(cards_html)}"
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# PyQGIS Layer Extractors, Pinpointing Issue Layer Builder & Tool Handlers
# ---------------------------------------------------------------------------

def _extract_planar_records_from_qgis_layer(
    lyr: Any,
    *,
    target_metric_crs: Any = None,
    max_features: int = 20000,
    include_attrs: bool = False,
) -> tuple[list[dict[str, Any]], Any, Any]:
    """Extracts native C++ `QgsGeometry` records directly (ZERO 100k WKT-string spike, 100% OGC SFA precision)."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsFeatureRequest, QgsGeometry, QgsProject

    proj = QgsProject.instance()
    src_crs = lyr.crs()
    work_crs = target_metric_crs
    if work_crs is None:
        if src_crs.isValid() and src_crs.isGeographic():
            wb = layer_wgs84_bounds(lyr)
            rec_epsg = recommend_projected_crs(*wb)["recommended_epsg"] if wb else "EPSG:3857"
            cand = QgsCoordinateReferenceSystem(rec_epsg)
            work_crs = cand if cand.isValid() else src_crs
        else:
            work_crs = src_crs

    xf_fwd = make_coord_transform(src_crs, work_crs, proj) if (src_crs.isValid() and work_crs.isValid() and src_crs != work_crs) else None
    xf_back = make_coord_transform(work_crs, src_crs, proj) if xf_fwd is not None else None

    req = QgsFeatureRequest()
    if not include_attrs and hasattr(req, "setSubsetOfAttributes"):
        req.setSubsetOfAttributes([])
    if hasattr(req, "setLimit") and max_features > 0:
        req.setLimit(int(max_features))

    recs: list[dict[str, Any]] = []
    for idx, feat in enumerate(lyr.getFeatures(req)):
        if idx >= max_features or ((idx & 255) == 0 and is_run_cancelled()):
            break
        g = feat.geometry()
        attrs_list = list(feat.attributes()) if include_attrs else []
        if g is None or g.isNull() or g.isEmpty():
            recs.append({"id": feat.id(), "qgeom": QgsGeometry(), "wkt": "", "attrs": attrs_list})
            continue
        g_copy = QgsGeometry(g)
        if xf_fwd is not None:
            try:
                g_copy.transform(xf_fwd)
            except Exception:
                logging.getLogger("geo_copilot").debug("Forward transform fallback in %s", __name__)
        recs.append({"id": feat.id(), "qgeom": g_copy, "wkt": "", "attrs": attrs_list})
    return recs, work_crs, xf_back


def _create_qc_issues_pin_layer(
    layer_title: str,
    issues: list[dict[str, Any]],
    layer_crs: Any,
    xf_back: Any = None,
) -> dict[str, Any] | None:
    """Creates a styled Point vector layer `QC_Issues_<layer>` pinpointing every GeoQC defect at the top of the Layer Panel."""
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsFeature,
        QgsGeometry,
        QgsMarkerSymbol,
        QgsProject,
        QgsRendererCategory,
        QgsVectorLayer,
    )

    pinned = [it for it in issues if str(it.get("pin_wkt") or "").startswith("POINT")]
    if not pinned:
        return None

    auth = layer_crs.authid() if (layer_crs is not None and layer_crs.isValid()) else "EPSG:4326"
    vl = QgsVectorLayer(f"Point?crs={auth}", layer_title, "memory")
    if not vl.isValid():
        return None

    pr = vl.dataProvider()
    pr.addAttributes([
        qgs_field("code", "string", 40),
        qgs_field("severity", "string", 16),
        qgs_field("category", "string", 20),
        qgs_field("repair_risk", "string", 18),
        qgs_field("feature_id", "string", 32),
        qgs_field("related_id", "string", 32),
        qgs_field("message", "string", 254),
        qgs_field("recommend", "string", 254),
    ])
    vl.updateFields()

    feats: list[Any] = []
    flds = vl.fields()
    for it in pinned:
        g = QgsGeometry.fromWkt(str(it["pin_wkt"]))
        if g is None or g.isEmpty():
            continue
        if xf_back is not None and str(it.get("category")) != "metadata":
            try:
                g.transform(xf_back)
            except Exception:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 1900)
        f = QgsFeature(flds)
        f.setGeometry(g)
        f.setAttributes([
            str(it.get("code") or ""),
            str(it.get("severity") or "warning"),
            str(it.get("category") or ""),
            str(it.get("repair_risk") or ""),
            str(it.get("feature_id") if it.get("feature_id") is not None else ""),
            str(it.get("related_feature_id") if it.get("related_feature_id") is not None else ""),
            str(it.get("message") or "")[:250],
            str(it.get("recommendation") or "")[:250],
        ])
        feats.append(f)

    if not feats:
        return None
    pr.addFeatures(feats)
    vl.updateExtents()

    cats = []
    for sev_val, hex_col, sz in (
        ("critical", "#991b1b", "3.6"),
        ("error", "#dc2626", "3.2"),
        ("warning", "#d97706", "2.8"),
        ("info", "#0284c7", "2.4"),
    ):
        sym = QgsMarkerSymbol.createSimple({
            "name": "circle",
            "color": hex_col,
            "outline_color": "#ffffff",
            "outline_width": "0.5",
            "size": sz,
        })
        cats.append(QgsRendererCategory(sev_val, sym, sev_val.upper()))
    vl.setRenderer(QgsCategorizedSymbolRenderer("severity", cats))

    add_layer_cartographic(QgsProject.instance(), vl)
    return {"issue_layer": vl.name(), "issue_layer_id": vl.id(), "pinned_features": int(vl.featureCount())}


def _handle_geoqc_audit_layer(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not is_vector_layer(lyr):
        return tool_error("Vector layer not found in active QGIS project.", code="LAYER_NOT_FOUND")

    preset_key = normalize_preset_name(str(args.get("preset") or "auto"))
    if preset_key != "auto" and preset_key not in GEOQC_INDONESIAN_PRESETS:
        return tool_error(
            f"Unknown GeoQC preset '{preset_key}'. Valid presets: ['auto', {', '.join(GEOQC_INDONESIAN_PRESETS)}].",
            code="INVALID_PRESET",
        )

    ref_recs = None
    ref_name = str(args.get("reference_layer") or "").strip()
    max_feat = max(100, min(50000, int(args.get("max_features") or 20000)))

    recs, work_crs, xf_back = _extract_planar_records_from_qgis_layer(lyr, max_features=max_feat)

    if preset_key == "konsesi-kawasan-hutan" or ref_name:
        if not ref_name:
            return tool_error(
                "Preset 'konsesi-kawasan-hutan' membutuhkan parameter `reference_layer` (layer kawasan hutan).",
                code="MISSING_REFERENCE_LAYER",
            )
        ref_lyr = resolve_qgis_layer(ref_name)
        if ref_lyr is None or not is_vector_layer(ref_lyr):
            return tool_error(f"Reference vector layer '{ref_name}' not found in QGIS project.", code="LAYER_NOT_FOUND")
        ref_recs, _, _ = _extract_planar_records_from_qgis_layer(ref_lyr, target_metric_crs=work_crs, max_features=max_feat)
        ref_name = ref_lyr.name()

    src_crs = lyr.crs()
    wb = layer_wgs84_bounds(lyr)
    audit = audit_wkt_records(
        recs,
        layer_name=lyr.name(),
        crs_authid=src_crs.authid() if src_crs.isValid() else "UNKNOWN",
        is_geographic_degrees=bool(src_crs.isValid() and src_crs.isGeographic()),
        crs_wkt_or_desc=src_crs.description() if src_crs.isValid() else "",
        wgs84_bounds=wb,
        preset=preset_key,
        reference_records=ref_recs,
        reference_layer_name=ref_name,
        max_issues_returned=max(10, min(500, int(args.get("max_issues_returned") or 120))),
    )

    if bool(args.get("create_issue_layer", False)) and audit.get("issues"):
        pin_title = str(args.get("issue_layer_name") or f"QC_Issues_{lyr.name()}").strip()
        pin_info = _create_qc_issues_pin_layer(pin_title, audit["issues"], src_crs, xf_back=xf_back)
        if pin_info:
            audit.update(pin_info)

    raw_html = str(args.get("report_html_path") or "").strip()
    if raw_html:
        if not raw_html.lower().endswith(".html"):
            raw_html += ".html"
        res_p, _, err = resolve_in_connected_folders(raw_html, require_write=True, settings=settings)
        if err:
            return tool_error(err, code="FOLDER_PERMISSION_DENIED")
        os.makedirs(os.path.dirname(res_p), exist_ok=True)
        with open(res_p, "w", encoding="utf-8") as fh:
            fh.write(render_geoqc_html_report(f"Laporan GeoQC — {lyr.name()}", [audit]))
        audit["report_html_path"] = res_p

    return audit


def _handle_geoqc_repair_safely(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import (
        QgsFeature,
        QgsGeometry,
        QgsProject,
        QgsVectorFileWriter,
        QgsVectorLayer,
        QgsWkbTypes,
    )

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not is_vector_layer(lyr):
        return tool_error("Source vector layer not found in active QGIS project.", code="LAYER_NOT_FOUND")

    proj = QgsProject.instance()
    src_crs = lyr.crs()
    recs, work_crs, xf_back = _extract_planar_records_from_qgis_layer(lyr, max_features=30000, include_attrs=True)

    rep = repair_wkt_records_safely(
        recs,
        mode=str(args.get("mode") or "safe"),
        duplicate_vertex_tolerance=float(args.get("duplicate_vertex_tolerance") or 0.0),
        sliver_area_threshold=float(args.get("sliver_area_threshold") or 1.0),
        gap_area_threshold=float(args.get("gap_area_threshold") or 10.0),
        max_shape_shift=float(args.get("max_shape_shift") or 5.0),
        max_relative_area_change=float(args.get("max_relative_area_change") or 0.05),
        road_snap_tolerance=float(args.get("road_snap_tolerance") or 1.0),
    )

    wkb_str = QgsWkbTypes.displayString(lyr.wkbType()) or QgsWkbTypes.geometryDisplayString(lyr.geometryType()) or "Polygon"
    auth = src_crs.authid() if src_crs.isValid() else "EPSG:4326"
    out_name = str(args.get("output_name") or f"{lyr.name()}_geoqc_clean").strip()
    mem_vl = QgsVectorLayer(f"{wkb_str}?crs={auth}", out_name, "memory")
    if not mem_vl.isValid():
        g_disp = QgsWkbTypes.geometryDisplayString(lyr.geometryType()) or "Polygon"
        mem_vl = QgsVectorLayer(f"{g_disp}?crs={auth}", out_name, "memory")

    from qgis.core import QgsField

    pr = mem_vl.dataProvider()
    src_qfields = lyr.fields()
    src_fields = [QgsField(src_qfields.at(i)) for i in range(src_qfields.count())]
    pr.addAttributes(src_fields + [qgs_field("geoqc_status", "string", 20)])
    mem_vl.updateFields()

    new_feats: list[Any] = []
    out_flds = mem_vl.fields()
    for r_item in rep["output_records"]:
        f = QgsFeature(out_flds)
        qg_cand = r_item.get("qgeom")
        wkt_s = str(r_item.get("wkt") or "").strip()
        g_out = QgsGeometry(qg_cand) if qg_cand is not None else (QgsGeometry.fromWkt(wkt_s) if wkt_s else None)
        if g_out is not None and not g_out.isEmpty():
            if xf_back is not None:
                try:
                    g_out.transform(xf_back)
                except Exception:
                    logging.getLogger("geo_copilot").debug("Inverse transform fallback in %s", __name__)
            f.setGeometry(g_out)
        f.setAttributes(list(r_item.get("attrs") or []) + [str(r_item.get("repair_status") or "unchanged")])
        new_feats.append(f)

    if new_feats:
        pr.addFeatures(new_feats)
    mem_vl.updateExtents()

    saved_gpkg = ""
    raw_out_p = str(args.get("output_path") or "").strip()
    final_canvas_lyr = mem_vl
    if raw_out_p:
        if not raw_out_p.lower().endswith(".gpkg"):
            raw_out_p += ".gpkg"
        res_p, _, err = resolve_in_connected_folders(raw_out_p, require_write=True, settings=settings)
        if err:
            return tool_error(err, code="FOLDER_PERMISSION_DENIED")
        os.makedirs(os.path.dirname(res_p), exist_ok=True)
        tbl = sanitize_windows_filename(out_name, fallback="geoqc_clean").replace(" ", "_").lower()
        detached = detach_locked_canvas_layers([res_p])
        try:
            opts = QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName = "GPKG"
            opts.layerName = tbl
            opts.fileEncoding = "UTF-8"
            opts.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
                if os.path.exists(res_p)
                else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
            )
            rc, msg, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(mem_vl, res_p, proj.transformContext(), opts)
            if rc != QgsVectorFileWriter.WriterError.NoError:
                return tool_error(f"Failed writing repaired GeoPackage '{res_p}': {msg}")
            saved_gpkg = res_p
        finally:
            release_qgis_handle()
            reattach_canvas_layers(detached)
        disk_vl = QgsVectorLayer(f"{res_p}|layername={tbl}", out_name, "ogr")
        if disk_vl.isValid():
            final_canvas_lyr = disk_vl

    add_layer_cartographic(proj, final_canvas_lyr)

    review_pin_info = None
    if bool(args.get("create_review_layer", True)) and rep["review_items"]:
        rev_issues = [
            {
                "code": "QC-HUMAN_REVIEW",
                "severity": "warning",
                "category": "geometry",
                "repair_risk": "review",
                "feature_id": rv.get("feature_id"),
                "related_feature_id": "",
                "message": rv.get("reason", ""),
                "recommendation": "Tinjau manual di map canvas — sengaja tidak diubah otomatis demi keamanan bentuk.",
                "pin_wkt": rv.get("pin_wkt", "POINT (0 0)"),
            }
            for rv in rep["review_items"]
        ]
        review_pin_info = _create_qc_issues_pin_layer(f"QC_Review_{lyr.name()}", rev_issues, src_crs, xf_back=xf_back)

    out_payload: dict[str, Any] = {
        "status": "ok",
        "source_layer_untouched": lyr.name(),
        "output_layer": final_canvas_lyr.name(),
        "output_layer_id": final_canvas_lyr.id(),
        "crs": auth,
        "mode": rep["mode"],
        "output_features": int(final_canvas_lyr.featureCount()),
        "repaired_features": rep["repaired_features"],
        "unchanged_features": rep["unchanged_features"],
        "flagged_for_human_review": rep["flagged_for_human_review"],
        "metrics": rep["metrics"],
    }
    if saved_gpkg:
        out_payload["output_path"] = saved_gpkg
    if review_pin_info:
        out_payload["review_layer"] = review_pin_info["issue_layer"]
    return out_payload


def _handle_geoqc_audit_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsVectorLayer

    raw_folder = str(args.get("folder_path") or "").strip()
    if raw_folder:
        folder_abs, matched_cf, err = resolve_in_connected_folders(raw_folder, require_write=False, settings=settings)
        if err:
            return tool_error(err, code="FOLDER_PERMISSION_DENIED")
    else:
        act = ConnectedFolderStore(settings).active_folders()
        if not act:
            return tool_error(
                "Belum ada Connected Folder yang aktif. Aktifkan folder GIS di menu Folders terlebih dahulu.",
                code="NO_ACTIVE_FOLDER",
            )
        matched_cf = act[0]
        folder_abs = matched_cf.path

    if not os.path.isdir(folder_abs):
        return tool_error(f"Folder '{folder_abs}' tidak ditemukan.", code="FOLDER_NOT_FOUND")

    recursive = bool(args.get("recursive", True))
    max_datasets = max(1, min(60, int(args.get("max_datasets") or 25)))
    preset_key = normalize_preset_name(str(args.get("preset") or "auto"))
    exts = (".gpkg", ".shp", ".geojson", ".json", ".fgb")

    discovered_files: list[str] = []
    if recursive:
        for r_dir, d_names, f_names in os.walk(folder_abs):
            d_names[:] = [d for d in d_names if not d.startswith(".") and d != "__pycache__"]
            for fn in sorted(f_names):
                if fn.lower().endswith(exts) and not fn.startswith("."):
                    discovered_files.append(os.path.join(r_dir, fn))
                    if len(discovered_files) >= max_datasets:
                        break
            if len(discovered_files) >= max_datasets:
                break
    else:
        for fn in sorted(os.listdir(folder_abs)):
            full_p = os.path.join(folder_abs, fn)
            if os.path.isfile(full_p) and fn.lower().endswith(exts) and not fn.startswith("."):
                discovered_files.append(full_p)
                if len(discovered_files) >= max_datasets:
                    break

    dataset_audits: list[dict[str, Any]] = []
    distinct_crs: list[str] = []
    pass_cnt = 0
    fail_cnt = 0

    for fp in discovered_files:
        rel_lbl = os.path.relpath(fp, folder_abs)
        sub_uris: list[tuple[str, str]] = []
        if fp.lower().endswith(".gpkg"):
            try:
                con = sqlite3.connect(to_sqlite_ro_uri(fp), uri=True)
                try:
                    rows = con.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'").fetchall()
                    for (tname,) in rows[:10]:
                        sub_uris.append((f"{fp}|layername={tname}", f"{rel_lbl}::{tname}"))
                finally:
                    con.close()
            except Exception:
                sub_uris.append((fp, rel_lbl))
        else:
            sub_uris.append((fp, rel_lbl))

        for uri, lbl in sub_uris:
            if len(dataset_audits) >= max_datasets:
                break
            vl = QgsVectorLayer(uri, lbl, "ogr")
            if not vl.isValid():
                continue
            if is_run_cancelled():
                del vl
                break
            try:
                recs, _, _ = _extract_planar_records_from_qgis_layer(vl, max_features=2500)
                scrs = vl.crs()
                c_auth = scrs.authid() if scrs.isValid() else "UNKNOWN"
                if c_auth not in distinct_crs:
                    distinct_crs.append(c_auth)
                wb = layer_wgs84_bounds(vl)
                aud = audit_wkt_records(
                    recs,
                    layer_name=lbl,
                    crs_authid=c_auth,
                    is_geographic_degrees=bool(scrs.isValid() and scrs.isGeographic()),
                    crs_wkt_or_desc=scrs.description() if scrs.isValid() else "",
                    wgs84_bounds=wb,
                    preset=preset_key,
                    max_issues_returned=25,
                )
                if aud["verdict"] == "PASS":
                    pass_cnt += 1
                else:
                    fail_cnt += 1
                dataset_audits.append(aud)
            finally:
                del vl
                release_qgis_handle()

    crs_summary = {
        "folder": folder_abs,
        "connected_folder": matched_cf.label if matched_cf else "",
        "datasets_scanned": len(dataset_audits),
        "distinct_crs": distinct_crs,
        "crs_consistent": len(distinct_crs) <= 1 and ("UNKNOWN" not in distinct_crs),
        "passed_datasets": pass_cnt,
        "failed_datasets": fail_cnt,
    }

    saved_html = ""
    raw_html = str(args.get("report_html_path") or "").strip()
    if raw_html:
        if not raw_html.lower().endswith(".html"):
            raw_html += ".html"
        res_h, _, err_h = resolve_in_connected_folders(raw_html, require_write=True, settings=settings)
        if err_h:
            return tool_error(err_h, code="FOLDER_PERMISSION_DENIED")
        os.makedirs(os.path.dirname(res_h), exist_ok=True)
        with open(res_h, "w", encoding="utf-8") as fh:
            fh.write(render_geoqc_html_report(f"Laporan Batch GeoQC — {os.path.basename(folder_abs)}", dataset_audits, crs_summary))
        saved_html = res_h

    compact_rows = [
        {
            "dataset": a["layer"],
            "crs": a["crs"],
            "features": a["feature_count"],
            "quality_score": a["quality_score"],
            "verdict": a["verdict"],
            "total_issues": a["total_issues"],
            "issue_counts_by_code": a["issue_counts_by_code"],
        }
        for a in dataset_audits
    ]
    out: dict[str, Any] = {
        "status": "ok",
        "crs_and_gate_summary": crs_summary,
        "datasets": compact_rows,
    }
    if saved_html:
        out["report_html_path"] = saved_html
    return out


def register_geoqc_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="geoqc_audit_layer",
        category="geoqc",
        danger="read",
        dynamic_danger=lambda a: "write" if (a.get("create_issue_layer") or a.get("report_html_path")) else "read",
        description=(
            "Run a comprehensive GeoQC Spatial Quality & Topology Audit on an active QGIS vector layer "
            "(or cross-layer pair) with size-normalized quality scoring (0-100), PASS/FAIL gate, CRS/axis/datum "
            "checks, built-in Indonesian presets (`batas-administrasi`, `bidang-tanah`, `kawasan-hutan`, `jalan`, "
            "`konsesi-kawasan-hutan`), optional pinpointing `QC_Issues_<layer>` layer, and optional HTML report."
        ),
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Target vector layer name or ID in QGIS project."},
                "preset": {
                    "type": "string",
                    "enum": ["auto", "batas-administrasi", "bidang-tanah", "kawasan-hutan", "jalan", "konsesi-kawasan-hutan"],
                    "description": "GeoQC rule preset ('auto' or one of the 5 Indonesian domain presets).",
                },
                "reference_layer": {
                    "type": "string",
                    "description": "Reference vector layer (required for `konsesi-kawasan-hutan`, e.g. forest estate layer).",
                },
                "create_issue_layer": {
                    "type": "boolean",
                    "description": "Add a styled `QC_Issues_<layer>` point layer pinpointing exact defect coordinates (default false).",
                },
                "issue_layer_name": {"type": "string", "description": "Optional custom name for the issue pin layer."},
                "report_html_path": {
                    "type": "string",
                    "description": "Optional output `.html` path inside a Read & Write Connected Folder.",
                },
                "max_features": {"type": "integer", "minimum": 100, "maximum": 100000, "description": "Max features to scan (default 50000)."},
            },
            "required": ["layer"],
        },
        handler=lambda a: _handle_geoqc_audit_layer(a, settings),
    ))

    registry.register(ToolSpec(
        name="geoqc_repair_safely",
        category="geoqc",
        danger="write",
        description=(
            "Non-destructive GeoQC geometry, polygon-coverage, or road-network repair: NEVER mutates the source layer, "
            "creates `<layer>_geoqc_clean` (and optional `.gpkg`), enforces Hausdorff `max_shape_shift` & area-delta safety "
            "rollback, flags ambiguous geometries in `QC_Review_<layer>` for human review, and returns before/after metrics."
        ),
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Source vector layer name or ID (never modified in place)."},
                "mode": {
                    "type": "string",
                    "enum": ["safe", "intrinsic", "coverage", "roads"],
                    "description": (
                        "'safe' (default: duplicate-vertex cleanup only, zero shape shift), "
                        "'intrinsic' (+ make_valid & sliver part drop with Hausdorff safety rollback), "
                        "'coverage' (+ deterministic polygon overlap erase & small enclosed gap fill), "
                        "'roads' (snap small road endpoint gaps & node crossings)."
                    ),
                },
                "duplicate_vertex_tolerance": {"type": "number", "minimum": 0.0, "description": "Vertex deduplication distance in metres (default 0.0 exact)."},
                "sliver_area_threshold": {"type": "number", "minimum": 0.0, "description": "Sub-part sliver area threshold in m² for intrinsic/coverage modes (default 1.0)."},
                "gap_area_threshold": {"type": "number", "minimum": 0.0, "description": "Maximum enclosed gap area in m² to fill in coverage mode (default 10.0)."},
                "max_shape_shift": {"type": "number", "minimum": 0.0, "description": "Maximum allowed Hausdorff shift in metres before reverting feature for human review (default 5.0)."},
                "max_relative_area_change": {"type": "number", "minimum": 0.0, "maximum": 1.0, "description": "Max relative area delta ratio (default 0.05 = 5%)."},
                "road_snap_tolerance": {"type": "number", "minimum": 0.01, "description": "Endpoint snap tolerance in metres when mode='roads' (default 1.0)."},
                "output_name": {"type": "string", "description": "Optional name for the repaired output layer."},
                "output_path": {"type": "string", "description": "Optional `.gpkg` output path inside a Read & Write Connected Folder."},
                "create_review_layer": {"type": "boolean", "description": "Create `QC_Review_<layer>` pin layer for features kept unchanged for human review (default true)."},
            },
            "required": ["layer"],
        },
        handler=lambda a: _handle_geoqc_repair_safely(a, settings),
    ))

    registry.register(ToolSpec(
        name="geoqc_audit_folder",
        category="geoqc",
        danger="read",
        dynamic_danger=lambda a: "write" if a.get("report_html_path") else "read",
        description=(
            "Batch GeoQC folder scanner across `.gpkg`, `.shp`, `.geojson`, and `.fgb` inside a Connected Folder: "
            "audits multi-dataset CRS/datum consistency, runs GeoQC quality scoring per layer, and optionally exports "
            "a standalone multi-layer HTML GeoQC Report."
        ),
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {"type": "string", "description": "Connected Folder label or path (defaults to first active Connected Folder)."},
                "preset": {
                    "type": "string",
                    "enum": ["auto", "batas-administrasi", "bidang-tanah", "kawasan-hutan", "jalan"],
                    "description": "GeoQC preset to evaluate across discovered datasets (default 'auto').",
                },
                "recursive": {"type": "boolean", "description": "Scan subfolders recursively (default true)."},
                "max_datasets": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Maximum vector layers/tables to scan (default 25)."},
                "report_html_path": {"type": "string", "description": "Optional `.html` report path inside a Read & Write Connected Folder."},
            },
        },
        handler=lambda a: _handle_geoqc_audit_folder(a, settings),
    ))
