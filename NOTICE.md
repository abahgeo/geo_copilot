# License & Clean-Room Authorship Notice

**Geo Copilot (`geo_copilot`)**
Copyright (C) 2026 Geo Copilot Contributors.

This program is free software: you can redistribute it and/or modify it under the terms of the
**GNU General Public License as published by the Free Software Foundation, either version 2 of
the License, or (at your option) any later version (`GPL-2.0-or-later`)** (see `LICENSE`).

## Clean-Room Provenance & Architecture
- **100% Original Implementation**: All Python source files (`core/`, `tools/`, `ui/`, `plugin.py`),
  tool JSON schemas, and vector compass-globe icons in `geo_copilot` are authored from scratch against
  the public QGIS Python API (`qgis.core`, `qgis.gui`, `qgis.processing`), GDAL/OGR, PROJ, Shapely/GEOS,
  OGC specifications, ColorBrewer 2.0 palettes, and the Python standard library.
- **Zero Telemetry & Zero Third-Party Cloud Relay**: Requests connect exclusively to the endpoint URL
  configured by the user in **API Profiles**. Database and service credentials saved in QGIS remain
  managed natively by `QgsAuthManager` (`authcfg`) and are never exposed to external LLM providers.

## Open-Source Attribution (`GeoQC` Spatial Quality Rules & Indonesian Presets)
- `tools/geoqc_tools.py` adapts spatial quality-control rules, size-normalized scoring policies,
  Indonesian geospatial presets (`batas-administrasi`, `bidang-tanah`, `kawasan-hutan`, `jalan`,
  `konsesi-kawasan-hutan`), and non-destructive geometry/road repair semantics from **GeoQC**
  (`https://github.com/nandaisnanda/GeoQC`, PyPI `geoqc` v0.2.0):
  - **Copyright (c) 2026 Ananda Gunawan** — distributed under the **MIT License**:
    Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
    associated documentation files (the "Software"), to deal in the Software without restriction,
    including without limitation the rights to use, copy, modify, merge, publish, distribute,
    sublicense, and/or sell copies of the Software, subject to the above copyright notice and this
    permission notice being included in all copies or substantial portions of the Software.
