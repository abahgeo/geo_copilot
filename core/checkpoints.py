# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only project checkpointing and in-place restoration for Geo Copilot (`core/checkpoints.py`)."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import importlib
import json
import logging
import math
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("geo_copilot")
_UNSET: Any = object()
QgsCoordinateReferenceSystem = QgsCoordinateTransform = QgsCoordinateTransformContext = _UNSET
QgsFeature = QgsField = QgsGeometry = QgsPrintLayout = QgsProject = QgsRasterLayer = _UNSET
QgsReadWriteContext = QgsRectangle = QgsVectorFileWriter = QgsVectorLayer = QgsWkbTypes = QDomDocument = _UNSET

try:
    from . import compat as _compat
except ImportError:
    import core.compat as _compat  # type: ignore[no-redef]

clean_attr_value, qgs_field = _compat.clean_attr_value, _compat.qgs_field
is_raster_layer, is_vector_layer = _compat.is_raster_layer, _compat.is_vector_layer
release_qgis_handle, stop_and_wait_canvas_rendering = _compat.release_qgis_handle, _compat.stop_and_wait_canvas_rendering
detach_locked_canvas_layers = getattr(_compat, "detach_locked_canvas_layers", None)
make_coord_transform = getattr(_compat, "make_coord_transform", None)


def _has(o: Any, n: str) -> bool:
    return callable(getattr(o, n, None))


def _call(o: Any, n: str, *a: Any, default: Any = None) -> Any:
    if callable(fn := getattr(o, n, None)):
        with suppress(Exception):
            return fn(*a)
    return default


def _s(o: Any, n: str) -> str:
    return str(_call(o, n) or "")


def _mod(name: str) -> Any:
    if (m := sys.modules.get(name)) is not None:
        return m
    with suppress(Exception):
        return importlib.import_module(name)
    return None


def _qsym(name: str) -> Any:
    return v if (v := globals().get(name, _UNSET)) is not _UNSET else getattr(_mod("qgis.core"), name, None)


def _qdom() -> Any:
    if QDomDocument is not _UNSET:
        return QDomDocument
    for m in ("qgis.PyQt.QtXml", "PyQt6.QtXml", "PyQt5.QtXml"):
        if (d := getattr(_mod(m), "QDomDocument", None)) is not None:
            return d
    return None


def _vcrs(c: Any) -> bool:
    return c is not None and (not _has(c, "isValid") or bool(_call(c, "isValid")))


def _cinfo(c: Any) -> tuple[str, str]:
    return (_s(c, "authid"), _s(c, "toWkt")) if _vcrs(c) else ("", "")


def _bcrs(auth: str, wkt: str) -> Any:
    if (cls := _qsym("QgsCoordinateReferenceSystem")) is None or not (auth or wkt):
        return None
    fns = [
        *([lambda: cls(auth)] if auth and not auth.upper().startswith("USER:") else []),
        *([lambda: cls.fromWkt(wkt)] if wkt and _has(cls, "fromWkt") else []),
        *([lambda a=a: cls(a) for a in (auth, wkt) if a]),
    ]
    for fn in fns:
        with suppress(Exception):
            if _vcrs(c := fn()):
                return c
    return None


def _wjson(p: Path, data: Any) -> None:
    t = p.with_suffix(p.suffix + ".tmp")
    t.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(t, p)


def _snode(n: Any) -> dict[str, Any] | None:
    if n is None:
        return None
    vis = bool(_call(n, "itemVisibilityChecked" if _has(n, "itemVisibilityChecked") else "isVisible", default=True))
    if _has(n, "layerId") or (_has(n, "layer") and not hasattr(n, "addGroup")):
        lid = _s(n, "layerId") or _s(_call(n, "layer"), "id")
        return {"kind": "layer", "layer_id": lid, "visible": vis, "expanded": bool(_call(n, "isExpanded", default=False))} if lid else None
    if _has(n, "children"):
        return {
            "kind": "group",
            "name": _s(n, "name"),
            "visible": vis,
            "expanded": bool(_call(n, "isExpanded", default=True)),
            "children": [it for c in (_call(n, "children") or ()) if (it := _snode(c)) is not None],
        }
    return None


def _fkind(tn: str, num: bool) -> str:
    l = (tn or "").strip().lower()
    if any(k in l for k in ("int", "long")):
        return "int"
    if "bool" in l:
        return "bool"
    return "double" if (num or any(k in l for k in ("double", "real", "float", "num", "dec"))) else "string"


def _mk_field(m: dict[str, Any]) -> Any:
    nm, tn, num = str(m.get("name") or "field"), str(m.get("type_name") or ""), bool(m.get("is_numeric"))
    ln, pr, kd, fl = int(m.get("length") or 0), int(m.get("precision") or 0), _fkind(tn, num), None
    for a in ((nm, kd, ln, pr), (nm, kd), (nm, tn), (nm, num)):
        with suppress(Exception):
            fl = qgs_field(*a)
            break
    if fl is None and (fc := _qsym("QgsField")) is not None:
        with suppress(Exception):
            fl = fc(nm)
    if ln > 0:
        _call(fl, "setLength", ln)
    if pr > 0:
        _call(fl, "setPrecision", pr)
    return fl


def _fill_mem(lyr: Any, qflds: list[Any], rows: list[Any]) -> bool:
    if (dp := _call(lyr, "dataProvider")) is None:
        return False
    if qflds:
        _call(dp, "addAttributes", qflds)
    _call(lyr, "updateFields")
    if (fc := _qsym("QgsFeature")) is None or not rows:
        return True
    mf, feats = _call(lyr, "fields"), []
    for gm, attrs in rows:
        try:
            ft = fc(mf) if mf is not None else fc()
        except TypeError:
            ft = fc()
        if gm is not None:
            _call(ft, "setGeometry", gm)
        _call(ft, "setAttributes", attrs)
        feats.append(ft)
    _call(dp, "addFeatures", feats)
    return True


def _mk_layer(d: dict[str, Any], sdir: Path) -> Any:
    nm, pv, sr = str(d.get("name") or d.get("id") or "Layer"), str(d.get("provider") or ""), str(d.get("source") or "")
    im, ir, lyr = bool(d.get("is_memory")), bool(d.get("is_raster")), None
    ca, cw = str(d.get("crs_authid") or ""), str(d.get("crs_wkt") or "")
    if im:
        if (vc := _qsym("QgsVectorLayer")) is None:
            return None
        wkb = str(d.get("wkb_type_str") or "Polygon")
        with suppress(Exception):
            lyr = vc(f"{wkb}?crs={ca}" if ca else wkb, nm, "memory")
        if lyr is None or (_has(lyr, "isValid") and not _call(lyr, "isValid")):
            return None
        if (co := _bcrs(ca, cw)) is not None:
            _call(lyr, "setCrs", co)
        done, tbl, gp = False, str(d.get("gpkg_table") or ""), sdir / "memory_layers.gpkg"
        if tbl and gp.is_file():
            src = None
            try:
                src = vc(f"{gp}|layername={tbl}", tbl, "ogr")
                if src is not None and (not _has(src, "isValid") or _call(src, "isValid")):
                    oset = set(on) if (on := d.get("original_field_names")) is not None else None
                    keep = [
                        (i, fl)
                        for i, fl in enumerate(_call(src, "fields") or ())
                        if not (_s(fl, "name") == "fid" and oset is not None and "fid" not in oset)
                    ]
                    rows = [
                        (_call(sf, "geometry") if _call(sf, "hasGeometry") else None, [sa[i] for i, _ in keep if i < len(sa)])
                        for sf in src.getFeatures()
                        if (sa := list(_call(sf, "attributes") or ())) is not None
                    ]
                    done = _fill_mem(lyr, [fl for _, fl in keep], rows)
            except Exception:
                done = False
            finally:
                if src is not None:
                    del src
                    release_qgis_handle()
        if not done and (jr := str(d.get("memory_json_relpath") or "")) and (ja := sdir / jr).is_file():
            with suppress(Exception):
                data, gc = json.loads(ja.read_text("utf-8")), _qsym("QgsGeometry")
                qf = [q for fm in (data.get("fields") or ()) if (q := _mk_field(fm)) is not None]
                rows = [
                    (_call(gc, "fromWkt", w) if ((w := str(it.get("wkt") or "")) and gc is not None) else None, list(it.get("attrs") or ()))
                    for it in (data.get("features") or ())
                ]
                _fill_mem(lyr, qf, rows)
        _call(lyr, "updateExtents")
    else:
        if (cls := _qsym("QgsRasterLayer" if ir else "QgsVectorLayer")) is None:
            return None
        try:
            lyr = cls(sr, nm, pv or ("gdal" if ir else "ogr"))
        except TypeError:
            lyr = cls(sr, nm)
        if lyr is None or (_has(lyr, "isValid") and not _call(lyr, "isValid")):
            return None
        if ca or cw:
            ci = _cinfo(_call(lyr, "crs"))
            if (ca and ca != ci[0]) or (not ca and cw != ci[1]):
                if (co := _bcrs(ca, cw)) is not None:
                    _call(lyr, "setCrs", co)
    if sub := str(d.get("subset_string") or ""):
        _call(lyr, "setSubsetString", sub)
    if (qr := str(d.get("qml_relpath") or "")) and (dc := _qdom()) is not None and _has(lyr, "importNamedStyle") and (qa := sdir / qr).is_file():
        with suppress(Exception):
            doc = dc("qgis")
            doc.setContent(qa.read_text("utf-8"))
            lyr.importNamedStyle(doc)
            _call(lyr, "triggerRepaint")
    return lyr


def _mk_tree(parent: Any, nodes: list[dict[str, Any]], rebuilt: dict[str, Any]) -> None:
    for sp in nodes:
        vis, exp, nd = bool(sp.get("visible", True)), bool(sp.get("expanded", True)), None
        if sp.get("kind") == "group" and _has(parent, "addGroup") and (nd := parent.addGroup(str(sp.get("name") or ""))) is not None:
            _mk_tree(nd, list(sp.get("children") or []), rebuilt)
        elif sp.get("kind") == "layer" and (l := rebuilt.get(str(sp.get("layer_id") or ""))) is not None:
            nd = parent.addLayer(l)
        if nd is not None:
            _call(nd, "setItemVisibilityChecked" if _has(nd, "setItemVisibilityChecked") else "setVisible", vis)
            _call(nd, "setExpanded", exp)


@dataclass
class CheckpointRecord:
    id: str
    label: str
    created_at: float
    qgz_snapshot_path: str
    original_project_path: str
    layer_ids_before: list[str]
    was_dirty: bool = False
    manifest_path: str = ""


class CheckpointManager:
    MAX_CHECKPOINTS = 12

    def __init__(self, root_dir: str | None = None) -> None:
        self._root: str = root_dir or os.path.join(tempfile.gettempdir(), f"geo_copilot_ckpts_{os.getpid()}")
        os.makedirs(self._root, exist_ok=True)
        self._items: list[CheckpointRecord] = []

    def list_checkpoints(self) -> list[CheckpointRecord]:
        return list(reversed(self._items))

    def cleanup(self) -> None:
        self._items.clear()
        if self._root:
            shutil.rmtree(self._root, ignore_errors=True)

    def capture(self, label: str = "Before AI action") -> CheckpointRecord | None:
        try:
            if (proj := _call(_qsym("QgsProject"), "instance")) is None:
                return None
            stop_and_wait_canvas_rendering()
            now = time.time()
            cid = f"ckpt-{int(now * 1000)}-{uuid.uuid4().hex[:8]}"
            sdir = Path(self._root) / cid
            sdir.mkdir(parents=True, exist_ok=True)

            orig_file, was_dirty = _s(proj, "fileName"), bool(_call(proj, "isDirty"))
            ca, cw = _cinfo(_call(proj, "crs"))
            cext, ccrs, ccrs_wkt = None, "", ""
            if (mc := _call(getattr(_mod("qgis.utils"), "iface", None), "mapCanvas")) is not None:
                if (ext := _call(mc, "extent")) is not None and not _call(ext, "isEmpty"):
                    with suppress(Exception):
                        cs = [float(ext.xMinimum()), float(ext.yMinimum()), float(ext.xMaximum()), float(ext.yMaximum())]
                        cext = cs if all(math.isfinite(c) for c in cs) else None
                ccrs, ccrs_wkt = _cinfo(_call(_call(mc, "mapSettings"), "destinationCrs"))

            raw = dict(_call(proj, "mapLayers") or {})
            root = _call(proj, "layerTreeRoot")
            had_tree = root is not None and _has(root, "children")
            tnodes = [nd for ch in (_call(root, "children") or ()) if (nd := _snode(ch)) is not None] if had_tree else [
                {"kind": "layer", "layer_id": str(k), "visible": True, "expanded": False} for k in raw
            ]

            dcls, lman = _qdom(), {}
            for idx, (lid, lyr) in enumerate(raw.items()):
                if lyr is None:
                    continue
                ls, prov = str(lid), _s(lyr, "providerType")
                rf, vf, im = bool(is_raster_layer(lyr)), bool(is_vector_layer(lyr)), (prov.lower() == "memory")
                la, lw = _cinfo(_call(lyr, "crs"))
                qrel = ""
                if dcls is not None and _has(lyr, "exportNamedStyle"):
                    with suppress(Exception):
                        doc = dcls("qgis")
                        lyr.exportNamedStyle(doc)
                        if "<qgis" in (xs := str(_call(doc, "toString", 2) or "")):
                            qp = sdir / (qrel := f"styles/style_{idx:04d}.qml")
                            qp.parent.mkdir(exist_ok=True)
                            qp.write_text(xs, "utf-8")
                desc: dict[str, Any] = {
                    "id": ls,
                    "name": _s(lyr, "name") or ls,
                    "provider": prov,
                    "source": _s(lyr, "source"),
                    "is_raster": rf,
                    "is_vector": vf,
                    "is_memory": im,
                    "crs_authid": la,
                    "crs_wkt": lw,
                    "subset_string": _s(lyr, "subsetString") if vf else "",
                    "qml_relpath": qrel,
                }
                if im and vf:
                    wkb = _s(lyr, "wkbTypeName").strip() or "Polygon"
                    if (wc := _qsym("QgsWkbTypes")) is not None:
                        if _has(lyr, "wkbType") and (d := str(_call(wc, "displayString", _call(lyr, "wkbType")) or "").strip()) and d.lower() != "unknown":
                            wkb = d
                        elif _has(lyr, "geometryType") and (gd := str(_call(wc, "geometryDisplayString", _call(lyr, "geometryType")) or "").strip()) and gd.lower() != "unknown geometry":
                            wkb = "LineString" if gd == "Line" else gd
                    desc["wkb_type_str"] = wkb
                    fmeta = [
                        {
                            "name": fn,
                            "type_name": (tn := _s(fl, "typeName")),
                            "is_numeric": bool(_call(fl, "isNumeric")) if _has(fl, "isNumeric") else (_fkind(tn, False) in {"int", "double"}),
                            "length": int(_call(fl, "length") or 0),
                            "precision": int(_call(fl, "precision") or 0),
                        }
                        for fl in (_call(lyr, "fields") or ())
                        if (fn := _s(fl, "name"))
                    ]
                    desc["original_field_names"] = [f["name"] for f in fmeta]
                    gpkg_ok, tbl = False, f"mem_{idx}"
                    if (wcls := _qsym("QgsVectorFileWriter")) is not None and hasattr(wcls, "writeAsVectorFormatV3"):
                        with suppress(Exception):
                            gp, opts = sdir / "memory_layers.gpkg", wcls.SaveVectorOptions()
                            opts.driverName, opts.layerName, opts.fileEncoding = "GPKG", tbl, "UTF-8"
                            sc = getattr(wcls, "ActionOnExistingFile", wcls)
                            if (act := getattr(sc, "CreateOrOverwriteLayer" if gp.exists() else "CreateOrOverwriteFile", None)) is not None:
                                opts.actionOnExistingFile = act
                            tc = _call(proj, "transformContext") or (_qsym("QgsCoordinateTransformContext") or (lambda: None))()
                            res = wcls.writeAsVectorFormatV3(lyr, str(gp), tc, opts)
                            cd = res[0] if isinstance(res, (tuple, list)) else res
                            gpkg_ok = bool((cd == getattr(getattr(wcls, "WriterError", wcls), "NoError", 0) or int(cd) == 0) and gp.is_file())
                    if gpkg_ok:
                        desc["gpkg_table"] = tbl
                    elif _has(lyr, "getFeatures"):
                        with suppress(Exception):
                            feats = []
                            for i, ft in enumerate(lyr.getFeatures()):
                                if i >= 25_000:
                                    break
                                gm = _call(ft, "geometry") if _call(ft, "hasGeometry", default=True) else None
                                wkt = _s(gm, "asWkt") if (gm is not None and not _call(gm, "isEmpty")) else ""
                                feats.append({"wkt": wkt, "attrs": [clean_attr_value(v) for v in (_call(ft, "attributes") or ())]})
                            _wjson(sdir / (jr := f"memory_{idx}.json"), {"fields": fmeta, "features": feats})
                            desc["memory_json_relpath"] = jr
                lman[ls] = desc

            layouts, lm = [], _call(proj, "layoutManager")
            has_lm = lm is not None and _has(lm, "printLayouts")
            if has_lm:
                rwc = _qsym("QgsReadWriteContext")
                for li, lay in enumerate(_call(lm, "printLayouts") or ()):
                    with suppress(Exception):
                        qp = sdir / (qr := f"layouts/layout_{li:04d}.qpt")
                        qp.parent.mkdir(exist_ok=True)
                        ctx = rwc() if rwc is not None else None
                        ok = lay.saveAsTemplate(str(qp), ctx) if ctx is not None else lay.saveAsTemplate(str(qp))
                        if ok is not False and qp.is_file():
                            layouts.append({"name": _s(lay, "name") or f"Layout {li + 1}", "qpt_relpath": qr})

            mp, lbl = sdir / "manifest.json", str(label or "Before AI action")[:80]
            _wjson(
                mp,
                {
                    "version": 2,
                    "id": cid,
                    "label": lbl,
                    "created_at": now,
                    "original_project_path": orig_file,
                    "was_dirty": was_dirty,
                    "crs_authid": ca,
                    "crs_wkt": cw,
                    "ellipsoid": _s(proj, "ellipsoid"),
                    "title": _s(proj, "title"),
                    "preset_home_path": _s(proj, "presetHomePath"),
                    "canvas_extent": cext,
                    "canvas_crs": ccrs,
                    "canvas_crs_wkt": ccrs_wkt,
                    "had_layer_tree": had_tree,
                    "tree_nodes": tnodes,
                    "layers": lman,
                    "has_layout_manager": has_lm,
                    "layouts": layouts,
                },
            )
            rec = CheckpointRecord(cid, lbl, now, str(mp), orig_file, [str(k) for k in raw], was_dirty, str(mp))
            self._items.append(rec)
            rabs = os.path.abspath(self._root)
            while len(self._items) > self.MAX_CHECKPOINTS:
                old = self._items.pop(0)
                if (od := os.path.dirname(os.path.abspath(old.manifest_path or old.qgz_snapshot_path))).startswith(rabs + os.sep):
                    shutil.rmtree(od, ignore_errors=True)
            return rec
        except Exception as exc:
            _LOG.debug("Checkpoint capture skipped: %s", exc)
            return None

    def restore(self, checkpoint_id: str = "") -> tuple[bool, str]:
        if not self._items:
            return False, "No checkpoints captured in this session yet."
        target = next((it for it in reversed(self._items) if it.id == checkpoint_id), None) if checkpoint_id else self._items[-1]
        if target is None:
            return False, f"Checkpoint not found: {checkpoint_id}"
        mpath = target.manifest_path or target.qgz_snapshot_path
        if not mpath or not os.path.isfile(mpath):
            return False, "Checkpoint snapshot file is no longer available."
        try:
            man = json.loads(Path(mpath).read_text("utf-8"))
        except Exception as exc:
            return False, f"Failed to read checkpoint manifest: {exc}"
        try:
            if (proj := _call(_qsym("QgsProject"), "instance")) is None:
                return False, "Active QgsProject instance is unavailable."

            sdir = Path(mpath).resolve().parent
            stop_and_wait_canvas_rendering()
            existing = dict(_call(proj, "mapLayers") or {})
            live_paths: list[str] = []
            for lyr in list(existing.values()):
                if _call(lyr, "isEditable"):
                    _call(lyr, "rollBack")
                if src_base := _s(lyr, "source").split("|", 1)[0].strip():
                    live_paths.append(src_base)
            if callable(detach_locked_canvas_layers) and live_paths:
                with suppress(Exception):
                    detach_locked_canvas_layers(live_paths)

            if _has(proj, "removeAllMapLayers"):
                proj.removeAllMapLayers()
            elif _has(proj, "removeMapLayer"):
                for lid in list(existing):
                    proj.removeMapLayer(lid)
            if (root := _call(proj, "layerTreeRoot")) is not None:
                if _has(root, "removeAllChildren"):
                    root.removeAllChildren()
                elif _has(root, "children") and _has(root, "removeChildNode"):
                    for ch in list(root.children() or ()):
                        root.removeChildNode(ch)
            release_qgis_handle()

            if (rcrs := _bcrs(str(man.get("crs_authid") or ""), str(man.get("crs_wkt") or ""))) is not None:
                _call(proj, "setCrs", rcrs)
            for k, fn in (("ellipsoid", "setEllipsoid"), ("title", "setTitle"), ("preset_home_path", "setPresetHomePath")):
                if k in man:
                    _call(proj, fn, str(man.get(k) or ""))
            if _s(proj, "fileName") != (exp_f := str(target.original_project_path or "")) and _has(proj, "setFileName"):
                proj.setFileName(exp_f)

            rebuilt = {str(k): lyr for k, d in (man.get("layers") or {}).items() if (lyr := _mk_layer(d, sdir)) is not None}
            tnodes = list(man.get("tree_nodes") or [])
            if root is not None and _has(root, "addLayer"):
                no_tree = True
                for lyr in rebuilt.values():
                    try:
                        proj.addMapLayer(lyr, False)
                    except TypeError:
                        no_tree = False
                        proj.addMapLayer(lyr)
                if no_tree:
                    _mk_tree(root, tnodes, rebuilt)
            else:
                order = [str(n.get("layer_id")) for n in tnodes if n.get("kind") == "layer" and str(n.get("layer_id")) in rebuilt]
                for k in rebuilt:
                    if k not in order:
                        order.append(k)
                for k in order:
                    _call(proj, "addMapLayer", rebuilt[k])

            lays = list(man.get("layouts") or [])
            if (lays or man.get("has_layout_manager")) and (lm := _call(proj, "layoutManager")) is not None:
                if _has(lm, "printLayouts") and _has(lm, "removeLayout"):
                    for ex in list(_call(lm, "printLayouts") or ()):
                        _call(lm, "removeLayout", ex)
                else:
                    _call(lm, "clear")
                lc, rwc, dc = _qsym("QgsPrintLayout"), _qsym("QgsReadWriteContext"), _qdom()
                if lays and lc is not None and dc is not None:
                    for it in lays:
                        if (qr := str(it.get("qpt_relpath") or "")) and (qa := sdir / qr).is_file():
                            with suppress(Exception):
                                doc, lay = dc(), lc(proj)
                                doc.setContent(qa.read_text("utf-8"))
                                _call(lay, "initializeDefaults")
                                ctx = rwc() if rwc is not None else None
                                lay.loadFromTemplate(doc, ctx) if ctx is not None else lay.loadFromTemplate(doc)
                                if it.get("name"):
                                    _call(lay, "setName", str(it["name"]))
                                lm.addLayout(lay)

            if (mc := _call(getattr(_mod("qgis.utils"), "iface", None), "mapCanvas")) is not None:
                cs, rcls = man.get("canvas_extent"), _qsym("QgsRectangle")
                if isinstance(cs, (list, tuple)) and len(cs) == 4 and rcls is not None:
                    with suppress(Exception):
                        rect = rcls(float(cs[0]), float(cs[1]), float(cs[2]), float(cs[3]))
                        sc = _bcrs(str(man.get("canvas_crs") or ""), str(man.get("canvas_crs_wkt") or ""))
                        dcrs = _call(_call(mc, "mapSettings"), "destinationCrs")
                        if sc is not None and _vcrs(dcrs) and sc != dcrs:
                            if callable(make_coord_transform):
                                try:
                                    xf = make_coord_transform(sc, dcrs, proj)
                                except TypeError:
                                    xf = make_coord_transform(sc, dcrs)
                            else:
                                xf = xc(sc, dcrs, proj) if (xc := _qsym("QgsCoordinateTransform")) is not None else None
                            if xf is not None and _has(xf, "transformBoundingBox"):
                                rect = xf.transformBoundingBox(rect)
                        _call(mc, "setExtent", rect)
                if _has(mc, "refreshAllLayers"):
                    _call(mc, "refreshAllLayers")
                else:
                    _call(mc, "refresh")

            if _has(proj, "setDirty"):
                proj.setDirty(True if target.original_project_path else bool(target.was_dirty))
            stop_and_wait_canvas_rendering()
            return True, f"Restored project checkpoint: {target.label}"
        except Exception as exc:
            return False, f"Restore failed: {exc}"
