# SPDX-License-Identifier: GPL-2.0-or-later
"""
Cartographic Styling, Halo Labeling, Visual Map Rendering (`Image Vision`),
Automated Print Layout Composer, and 3D Tiles Tools for Geo Copilot.
"""

from __future__ import annotations

import base64
from typing import Any

from qgis.PyQt.QtCore import QBuffer, QIODevice, QSize
from qgis.PyQt.QtGui import QColor, QImage

from ..core.compat import add_layer_cartographic, qgis_layout_mm_unit, qt_enum, stop_and_wait_canvas_rendering
from ..core.connected_folders import resolve_in_connected_folders
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error


def _set_layer_style(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsSingleSymbolRenderer, QgsSymbol

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None:
        return tool_error("Layer not found.")
    if "opacity" in args and hasattr(lyr, "setOpacity"):
        lyr.setOpacity(max(0.0, min(1.0, float(args["opacity"]))))

    if hasattr(lyr, "geometryType"):
        sym = QgsSymbol.defaultSymbol(lyr.geometryType())
        if args.get("color"):
            sym.setColor(QColor(str(args["color"])))
        if args.get("size") is not None and hasattr(sym, "setSize"):
            sym.setSize(float(args["size"]))
        if args.get("line_width") is not None and hasattr(sym, "setWidth"):
            sym.setWidth(float(args["line_width"]))
        if args.get("outline_color") and sym.symbolLayerCount() > 0:
            sl = sym.symbolLayer(0)
            if hasattr(sl, "setStrokeColor"):
                sl.setStrokeColor(QColor(str(args["outline_color"])))
        lyr.setRenderer(QgsSingleSymbolRenderer(sym))
    lyr.triggerRepaint()
    return {"status": "ok", "layer": lyr.name()}


def _set_layer_labels(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsPalLayerSettings, QgsTextBufferSettings, QgsTextFormat, QgsVectorLayerSimpleLabeling

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not hasattr(lyr, "setLabeling"):
        return tool_error("Vector layer not found.")
    if not bool(args.get("enabled", True)):
        lyr.setLabelsEnabled(False)
        lyr.triggerRepaint()
        return {"status": "ok", "layer": lyr.name(), "labels_enabled": False}

    expr = str(args.get("field_or_expression") or "").strip()
    ps = QgsPalLayerSettings()
    ps.fieldName = expr
    ps.isExpression = any(ch in expr for ch in ("(", "+", "||", "$", " "))
    ps.enabled = True

    tf = QgsTextFormat()
    tf.setSize(float(args.get("font_size") or 9.0))
    tf.setColor(QColor(str(args.get("color") or "#111827")))
    buf = QgsTextBufferSettings()
    buf.setEnabled(bool(args.get("halo", True)))
    buf.setSize(float(args.get("halo_size") or 1.0))
    buf.setColor(QColor(str(args.get("halo_color") or "#ffffff")))
    tf.setBuffer(buf)
    ps.setFormat(tf)

    lyr.setLabeling(QgsVectorLayerSimpleLabeling(ps))
    lyr.setLabelsEnabled(True)
    lyr.triggerRepaint()
    return {"status": "ok", "layer": lyr.name(), "labels_enabled": True}


def _qimage_to_base64_png(image: QImage) -> str:
    buf = QBuffer()
    open_wo = qt_enum(QIODevice, "OpenModeFlag.WriteOnly", "WriteOnly")
    buf.open(open_wo)
    image.save(buf, "PNG")
    raw = bytes(buf.data())
    buf.close()
    return base64.b64encode(raw).decode("ascii")


def _render_map(args: dict[str, Any]) -> dict[str, Any]:
    import qgis.core as _qcore
    import qgis.utils
    from qgis.core import QgsLayoutExporter, QgsMapSettings, QgsProject

    stop_and_wait_canvas_rendering()
    proj = QgsProject.instance()
    layout_name = str(args.get("layout_name") or "").strip()
    width = max(320, min(2048, int(args.get("width") or 1024)))
    height = max(240, min(2048, int(args.get("height") or 720)))

    if layout_name:
        layout = proj.layoutManager().layoutByName(layout_name)
        if layout is None:
            return tool_error(f"Print layout '{layout_name}' not found.")
        exporter = QgsLayoutExporter(layout)
        img_settings = QgsLayoutExporter.ImageExportSettings()
        img_settings.dpi = 144
        img = exporter.renderPageToImage(0, QSize(width, height))
        if img is None or img.isNull():
            return tool_error(f"Failed rendering layout '{layout_name}'.")
        return {
            "status": "ok",
            "target": f"layout:{layout_name}",
            "width": img.width(),
            "height": img.height(),
            "image_data_uri": f"data:image/png;base64,{_qimage_to_base64_png(img)}",
        }

    iface = getattr(qgis.utils, "iface", None)
    ms = QgsMapSettings()
    if iface is not None and iface.mapCanvas() is not None:
        ms = QgsMapSettings(iface.mapCanvas().mapSettings())
    else:
        vis_layers = [n.layer() for n in proj.layerTreeRoot().findLayers() if n.isVisible() and n.layer() is not None]
        ms.setLayers(vis_layers)
        ms.setDestinationCrs(proj.crs())
        if vis_layers:
            ms.setExtent(vis_layers[0].extent())
    ms.setOutputSize(QSize(width, height))

    seq_cls = getattr(_qcore, "QgsMapRendererSequentialJob", None) or getattr(_qcore, "QgsMapRendererParallelJob")
    job = seq_cls(ms)
    job.start()
    job.waitForFinished()
    img = job.renderedImage()
    return {
        "status": "ok",
        "target": "canvas",
        "width": img.width(),
        "height": img.height(),
        "image_data_uri": f"data:image/png;base64,{_qimage_to_base64_png(img)}",
    }


def _list_layouts(_args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    mgr = QgsProject.instance().layoutManager()
    names = [l.name() for l in mgr.printLayouts()] if mgr else []
    return {"count": len(names), "layouts": names}


def _create_print_layout(args: dict[str, Any]) -> dict[str, Any]:
    import qgis.utils
    from qgis.core import (
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemScaleBar,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
    )

    proj = QgsProject.instance()
    mgr = proj.layoutManager()
    name = str(args.get("name") or "Geo Copilot Map").strip()
    iface_chk = getattr(qgis.utils, "iface", None)
    existing = mgr.layoutByName(name)
    if existing is not None:
        is_open_in_designer = False
        if iface_chk is not None and hasattr(iface_chk, "openLayoutDesigners"):
            is_open_in_designer = any(
                getattr(d, "layout", lambda: None)() == existing
                for d in (iface_chk.openLayoutDesigners() or [])
            )
        if is_open_in_designer:
            suffix = 2
            while mgr.layoutByName(f"{name} ({suffix})") is not None:
                suffix += 1
            name = f"{name} ({suffix})"
        else:
            mgr.removeLayout(existing)

    layout = QgsPrintLayout(proj)
    layout.initializeDefaults()
    layout.setName(name)

    orientation = str(args.get("orientation") or "landscape").strip().lower()
    paper = str(args.get("paper_size") or "A4").strip().upper()
    page = layout.pageCollection().page(0)
    orient_enum = (
        qt_enum(page, "Orientation.Portrait", "Portrait")
        if orientation == "portrait"
        else qt_enum(page, "Orientation.Landscape", "Landscape")
    )
    page.setPageSize(paper, orient_enum)

    mm_unit = qgis_layout_mm_unit()
    pw = page.pageSize().width()
    ph = page.pageSize().height()

    # 1. Title Label
    title_item = QgsLayoutItemLabel(layout)
    title_item.setText(str(args.get("title") or name))
    title_item.adjustSizeToText()
    title_item.attemptMove(QgsLayoutPoint(12, 8, mm_unit))
    layout.addLayoutItem(title_item)

    # 2. Main Map Frame
    map_item = QgsLayoutItemMap(layout)
    map_w = pw - 74 if orientation == "landscape" else pw - 24
    map_h = ph - 32 if orientation == "landscape" else ph - 70
    map_item.attemptMove(QgsLayoutPoint(12, 20, mm_unit))
    map_item.attemptResize(QgsLayoutSize(map_w, map_h, mm_unit))
    map_item.setFrameEnabled(True)

    iface = getattr(qgis.utils, "iface", None)
    if iface is not None and iface.mapCanvas() is not None:
        map_item.zoomToExtent(iface.mapCanvas().extent())
    else:
        lyrs = list(proj.mapLayers().values())
        if lyrs:
            map_item.zoomToExtent(lyrs[0].extent())
    layout.addLayoutItem(map_item)

    # 3. Clean Legend
    if bool(args.get("include_legend", True)):
        legend = QgsLayoutItemLegend(layout)
        legend.setTitle(str(args.get("legend_title") or "Legend"))
        legend.setLinkedMap(map_item)
        legend.setAutoUpdateModel(True)
        leg_x = 16 + map_w if orientation == "landscape" else 12
        leg_y = 20 if orientation == "landscape" else 24 + map_h
        legend.attemptMove(QgsLayoutPoint(leg_x, leg_y, mm_unit))
        layout.addLayoutItem(legend)

    # 4. Scale Bar
    if bool(args.get("include_scalebar", True)):
        sb = QgsLayoutItemScaleBar(layout)
        sb.setStyle("Single Box")
        sb.setLinkedMap(map_item)
        sb.applyDefaultSize()
        sb.attemptMove(QgsLayoutPoint(14, 18 + map_h - 12, mm_unit))
        layout.addLayoutItem(sb)

    mgr.addLayout(layout)
    return {"status": "ok", "layout_name": name, "paper_size": paper, "orientation": orientation}


def _export_layout(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsLayoutExporter, QgsProject

    lname = str(args.get("layout_name") or "").strip()
    layout = QgsProject.instance().layoutManager().layoutByName(lname)
    if layout is None:
        return tool_error(f"Layout '{lname}' not found.")

    raw_out = str(args.get("output_path") or "").strip()
    out_p, _, err = resolve_in_connected_folders(raw_out, require_write=True)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    exporter = QgsLayoutExporter(layout)
    ext = os.path.splitext(out_p)[1].lower()
    if ext == ".pdf":
        pdf_s = QgsLayoutExporter.PdfExportSettings()
        pdf_s.dpi = int(args.get("dpi") or 300)
        rc = exporter.exportToPdf(out_p, pdf_s)
    elif ext == ".svg":
        svg_s = QgsLayoutExporter.SvgExportSettings()
        rc = exporter.exportToSvg(out_p, svg_s)
    else:
        img_s = QgsLayoutExporter.ImageExportSettings()
        img_s.dpi = int(args.get("dpi") or 200)
        rc = exporter.exportToImage(out_p, img_s)

    if rc != QgsLayoutExporter.ExportResult.Success:
        return tool_error(f"Layout export returned error code {rc}.")
    return {"status": "ok", "layout_name": lname, "output_path": out_p}


def _configure_3d_tiles(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    try:
        from qgis.core import QgsTiledSceneLayer
    except ImportError:
        return tool_error("QgsTiledSceneLayer requires QGIS 3.34+.")
    url = str(args.get("url") or "").strip()
    name = str(args.get("name") or "3D Tiles Scene").strip()
    lyr = QgsTiledSceneLayer(f"url='{url}'", name, "cesiumtiles")
    if not lyr.isValid():
        lyr = QgsTiledSceneLayer(url, name, "tiledscene")
    if not lyr.isValid():
        return tool_error(f"Failed loading 3D Tiles scene from {url}.")
    add_layer_cartographic(QgsProject.instance(), lyr)
    return {"status": "ok", "layer_name": lyr.name(), "layer_id": lyr.id()}


import os


def register_cartography_layout_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="set_layer_style",
        category="cartography",
        danger="write",
        description="Apply single-symbol styling (fill/stroke color, point size, line width, opacity) to a layer. For data-driven thematic choropleths, prefer `apply_cartographic_theme`.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID."},
                "color": {"type": "string", "description": "Hex color (e.g. '#2563eb')."},
                "outline_color": {"type": "string", "description": "Outline hex color."},
                "size": {"type": "number", "description": "Point marker size in mm."},
                "line_width": {"type": "number", "description": "Line width in mm."},
                "opacity": {"type": "number", "minimum": 0.0, "maximum": 1.0, "description": "Layer opacity (0..1)."},
            },
            "required": ["layer"],
        },
        handler=_set_layer_style,
    ))
    registry.register(ToolSpec(
        name="set_layer_labels",
        category="cartography",
        danger="write",
        description="Configure legible halo-buffered map labels on a vector layer from a field name or QGIS expression.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "field_or_expression": {"type": "string", "description": "Field name or QGIS label expression."},
                "enabled": {"type": "boolean", "description": "Enable or disable labels (default true)."},
                "font_size": {"type": "number", "description": "Font size in points (default 9)."},
                "color": {"type": "string", "description": "Text hex color (default '#111827')."},
                "halo": {"type": "boolean", "description": "Draw contrast halo buffer (default true)."},
                "halo_size": {"type": "number", "description": "Halo width in mm (default 1.0)."},
                "halo_color": {"type": "string", "description": "Halo hex color (default '#ffffff')."},
            },
            "required": ["layer"],
        },
        handler=_set_layer_labels,
    ))
    registry.register(ToolSpec(
        name="render_map",
        category="cartography",
        danger="read",
        description="Render the live QGIS map canvas or a named Print Layout to PNG for multimodal Image Vision inspection (automatically falls back to Symbolic Cartographic QA on text-only models).",
        parameters={
            "type": "object",
            "properties": {
                "layout_name": {"type": "string", "description": "Optional Print Layout name (omit to render map canvas)."},
                "width": {"type": "integer", "minimum": 320, "maximum": 2048, "description": "Image width px (default 1024)."},
                "height": {"type": "integer", "minimum": 240, "maximum": 2048, "description": "Image height px (default 720)."},
            },
        },
        handler=_render_map,
    ))
    registry.register(ToolSpec(
        name="list_layouts",
        category="cartography",
        danger="read",
        description="List all Print Layouts in the active QGIS project.",
        parameters={"type": "object", "properties": {}},
        handler=_list_layouts,
    ))
    registry.register(ToolSpec(
        name="create_print_layout",
        category="cartography",
        danger="write",
        description="Create a publication-ready QGIS Print Layout (A4/A3 portrait or landscape) with title, framed map canvas, auto-linked legend, and scale bar.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Layout name."},
                "title": {"type": "string", "description": "Map title displayed on the page."},
                "paper_size": {"type": "string", "enum": ["A4", "A3", "LETTER"], "description": "Paper size (default 'A4')."},
                "orientation": {"type": "string", "enum": ["landscape", "portrait"], "description": "Page orientation (default 'landscape')."},
                "include_legend": {"type": "boolean", "description": "Include linked map legend (default true)."},
                "include_scalebar": {"type": "boolean", "description": "Include linked scale bar (default true)."},
            },
            "required": ["name"],
        },
        handler=_create_print_layout,
    ))
    registry.register(ToolSpec(
        name="export_layout",
        category="cartography",
        danger="write",
        description="Export a QGIS Print Layout to PDF, PNG, or SVG inside a Read & Write Connected Folder.",
        parameters={
            "type": "object",
            "properties": {
                "layout_name": {"type": "string", "description": "Print Layout name."},
                "output_path": {"type": "string", "description": "Output .pdf/.png/.svg path inside a Read & Write Connected Folder."},
                "dpi": {"type": "integer", "minimum": 72, "maximum": 600, "description": "Export DPI (default 300 for PDF, 200 for PNG)."},
            },
            "required": ["layout_name", "output_path"],
        },
        handler=_export_layout,
    ))
    registry.register(ToolSpec(
        name="configure_3d_tiles",
        category="cartography",
        danger="write",
        description="Load an OGC 3D Tiles / Cesium / I3S tiled scene URL into the QGIS project (`QgsTiledSceneLayer`).",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "tileset.json or I3S scene server URL."},
                "name": {"type": "string", "description": "Display layer name."},
            },
            "required": ["url"],
        },
        handler=_configure_3d_tiles,
    ))
