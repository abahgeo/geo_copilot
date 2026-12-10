# Geo Copilot for QGIS

**Geo Copilot** (`geo_copilot`) is a standalone, cross-platform multi-provider geospatial AI copilot for **QGIS 3.28 – 4.99** (Qt5 & Qt6) on **Windows, macOS, and Linux**, distributed under `GPL-2.0-or-later`.

## Key Capabilities
- **Multi-Provider AI & Image Vision**: Direct OpenAI-compatible SSE streaming to OpenRouter, Google Gemini, OpenAI, and local Ollama / vLLM servers.
- **Gold-Standard Spatial Intelligence Harness**: Automatic local UTM & multi-zone Equal-Area CRS calculation (with SRGI2013 awareness), Anti-MAUP intensive vs. extensive spatial aggregation, DE-9IM predicate enforcement, ColorBrewer 2.0 perceptual styling, Symbolic Cartographic QA (works even on text-only models), 6 contextual Domain Skill Packs, Episodic Project Memory, and OGC GeoPackage + SLD + ISO 19157-1 lineage export.
- **Connected Folders**: Explicit `Active` + `Read-Only` / `Read & Write` workspace boundaries with Shapefile/raster sidecar folding and Windows NTFS mandatory file-lock protection.
- **QGIS Browser Connections Bridge**: Auto-discovers saved QGIS Browser connections (PostgreSQL/PostGIS, MS SQL Server, Oracle, Spatialite, WMS/WMTS, WFS/OGC API-Features, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, and OGC SensorThings) with per-connection `Active` & `Read-Only` / `Read & Write` controls and zero credential exposure via `QgsAuthManager`.
