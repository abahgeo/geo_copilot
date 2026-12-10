# License & Clean-Room Authorship Notice

**Geo Copilot (`geo_copilot`)**
Copyright (C) 2026 Geo Copilot Contributors.

This program is free software: you can redistribute it and/or modify it under the terms of the
**GNU General Public License as published by the Free Software Foundation, either version 2 of
the License, or (at your option) any later version (`GPL-2.0-or-later`)** (see `LICENSE`).

## Clean-Room Provenance & Architecture
- **100% Original Implementation**: All Python source files (`core/`, `tools/`, `ui/`, `plugin.py`),
  tool JSON schemas, and vector compass-globe icons in `geo_copilot` are authored from scratch against
  the public QGIS Python API (`qgis.core`, `qgis.gui`, `qgis.processing`), GDAL/OGR, PROJ, OGC
  specifications, ColorBrewer 2.0 palettes, and the Python standard library.
- **Zero Telemetry & Zero Third-Party Cloud Relay**: Requests connect exclusively to the endpoint URL
  configured by the user in **API Profiles**. Database and service credentials saved in QGIS remain
  managed natively by `QgsAuthManager` (`authcfg`) and are never exposed to external LLM providers.
