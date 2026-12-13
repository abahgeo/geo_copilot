# Geo Copilot for QGIS

**Geo Copilot** (`geo_copilot`) is a standalone, cross-platform multi-provider geospatial AI copilot for **QGIS 3.28 – 4.99** (Qt5 & Qt6) on **Windows, macOS, and Linux**, distributed under `GPL-2.0-or-later` with **zero mandatory external `pip` dependencies**.

## Key Capabilities
- **Multi-Provider AI & Image Vision**: Direct OpenAI-compatible SSE streaming to OpenRouter, Google Gemini, OpenAI, and local/LAN Ollama, LM Studio, or vLLM gateways with zero third-party cloud relay or telemetry.
- **Native GeoQC Spatial Quality & Topology Suite**: Built-in geometry, polygon-coverage, CRS/axis/datum, and road-network quality auditing with size-normalized `0–100` scoring, 5 Indonesian domain presets (`batas-administrasi`, `bidang-tanah`, `kawasan-hutan`, `jalan`, `konsesi-kawasan-hutan`), pinpointing `QC_Issues_<layer>` markers, non-destructive safe/intrinsic/coverage/road repair, and standalone HTML reports (adapted from MIT-licensed [GeoQC](https://github.com/nandaisnanda/GeoQC)).
- **Gold-Standard Spatial Intelligence Harness**: Automatic local UTM & multi-zone Equal-Area CRS advisor (with SRGI2013 awareness), Anti-MAUP intensive vs. extensive spatial aggregation, DE-9IM predicate enforcement, ColorBrewer 2.0 perceptual styling, automatic cartographic layer ordering (`Point -> Line -> Polygon -> Raster -> Basemap`), Symbolic Cartographic QA (even on text-only models), and OGC GeoPackage + SLD + ISO 19157-1 lineage export.
- **Direct QGIS `Layers` Panel Drag-and-Drop & Contextual Multi-Quote**: Drag single layers, multi-selections, or Layer Groups from the QGIS `Layers` panel straight into your prompt at the cursor (`@LayerName` / `@[Layer With Spaces]`), and quote any assistant finding in 1 click.
- **Connected Folders & QGIS Browser Connections Bridge**: Explicit `Active` + `Read-Only` / `Read & Write` governance for local GIS folders (with Windows NTFS lock protection) and all 13 saved QGIS Browser connection families (PostGIS, MS SQL, Oracle, SpatiaLite, WMS/WMTS, WFS/OGC API-Features, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, and SensorThings) with zero credential exposure via `QgsAuthManager`.

## Installation
1. In QGIS, open **Plugins -> Manage and Install Plugins... -> Install from ZIP**.
2. Select `geo_copilot.zip` and click **Install Plugin**.
3. Open **Geo Copilot** from the toolbar or **Plugins -> Geo Copilot**, click **API Profiles**, and configure your preferred LLM endpoint and model.
