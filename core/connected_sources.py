# SPDX-License-Identifier: GPL-2.0-or-later
"""
Auto-Discovery & Zero-Credential-Exposure Governance for All 13 QGIS Browser Connection Families.

Thread-Safety & C++ SIP Crash Prevention:
- `QgsProviderMetadata::connections(False)` in QGIS C++ runs `qDeleteAll(mProviderConnections)` and is NOT
  thread-safe across threads (and crashes in `sip`/`__dynamic_cast` if called concurrently or on non-DB providers
  like `vectortile`).
- Geo Copilot strictly:
  1. Never invokes `QgsProviderRegistry` / `QgsSettings` from background Python threads (`is_main_qt_thread()`).
  2. Queries `QgsProviderMetadata.connections(cached=True)` ONLY on the 5 relational database providers
     (`postgres`, `mssql`, `oracle`, `spatialite`, `ogr`), while discovering all OWS/Tiles/STAC/Cloud/3D/SensorThings
     via `QgsSettings` trees.
  3. Caches discovered snapshots in pure Python memory protected by `threading.RLock()`, refreshing C++ state only
     on the Main Qt Thread when initialized or when the user clicks `Refresh from QGIS Browser`.
"""

from __future__ import annotations

import logging

import copy
import json
import re
import threading
from dataclasses import dataclass
from typing import Any

from .compat import is_main_qt_thread
from .profiles import scrub_secrets
from .settings import SettingsStore

BROWSER_PROVIDER_LABELS: dict[str, str] = {
    "postgres": "PostgreSQL / PostGIS",
    "mssql": "MS SQL Server",
    "oracle": "Oracle Spatial",
    "spatialite": "SpatiaLite",
    "ogr": "GeoPackage",
    "stac": "STAC Catalog",
    "wms": "WMS / WMTS",
    "wcs": "WCS",
    "wfs": "WFS / OGC API - Features",
    "oapif": "OGC API - Features",
    "xyz": "XYZ Tiles",
    "vectortile": "Vector Tiles",
    "arcgisfeatureserver": "ArcGIS REST FeatureServer",
    "arcgismapserver": "ArcGIS REST MapServer",
    "cloud": "Cloud Storage (GDAL VSI)",
    "tiledscene": "3D Scenes (3D Tiles / I3S)",
    "sensorthings": "OGC SensorThings API",
}

DATABASE_PROVIDERS = frozenset({"postgres", "mssql", "oracle", "spatialite", "ogr"})
WRITABLE_CAPABLE_PROVIDERS = frozenset({"postgres", "mssql", "oracle", "spatialite", "ogr", "wfs", "cloud"})

_SETTINGS_TREES: tuple[tuple[str, str, str], ...] = (
    ("wms", "connections/ows/items/wms/connections/items", "qgis/connections-wms"),
    ("wcs", "connections/ows/items/wcs/connections/items", "qgis/connections-wcs"),
    ("wfs", "connections/ows/items/wfs/connections/items", "qgis/connections-wfs"),
    ("xyz", "connections/xyz/items", "qgis/connections-xyz"),
    ("vectortile", "connections/vector-tile/items", "qgis/connections-vector-tile"),
    ("arcgisfeatureserver", "connections/arcgisfeatureserver/items", "qgis/connections-arcgisfeatureserver"),
    ("arcgismapserver", "connections/arcgismapserver/items", "qgis/connections-arcgismapserver"),
    ("stac", "connections/stac/items", "connections/stac/items"),
    ("tiledscene", "connections/tiled-scene/items", "qgis/connections-tiled-scene"),
    ("sensorthings", "connections/sensorthings/items", "connections/sensorthings/items"),
    ("cloud", "connections/cloud/items", "connections/cloud/items"),
)

_URI_PASS_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|sslpassword|token|apikey|api_key|secret|access_key|secret_key)\s*=\s*('[^']*'|\"[^\"]*\"|[^\s&;|]+)"
)
_BASIC_AUTH_RE = re.compile("(" + "https?" + r"://[^/:\s]+):([^@\s]+)@")

_CACHE_LOCK = threading.RLock()
_CACHED_DISCOVERED: list["BrowserConnectionEntry"] | None = None


def invalidate_browser_connections_cache() -> None:
    """Clears the Python-level discovered connections cache so the next Main-Thread call re-reads QGIS."""
    global _CACHED_DISCOVERED
    with _CACHE_LOCK:
        _CACHED_DISCOVERED = None


def redact_connection_uri(uri: str) -> str:
    """Strips inline passwords/tokens from QGIS connection URIs while preserving host, db, url, and authcfg."""
    if not uri:
        return ""
    cleaned = _URI_PASS_RE.sub(r"\1=***", str(uri))
    cleaned = _BASIC_AUTH_RE.sub(r"\1:***@", cleaned)
    return scrub_secrets(cleaned)


@dataclass
class BrowserConnectionEntry:
    key: str
    provider: str
    name: str
    endpoint_summary: str = ""
    authcfg: str = ""
    enabled: bool = False
    writable: bool = False
    supports_write: bool = False
    raw_params: dict[str, Any] | None = None

    @property
    def provider_label(self) -> str:
        return BROWSER_PROVIDER_LABELS.get(self.provider, self.provider.upper())

    @property
    def mode_label(self) -> str:
        return "Read & Write" if (self.writable and self.supports_write) else "Read-Only"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "provider": self.provider,
            "provider_label": self.provider_label,
            "name": self.name,
            "endpoint": redact_connection_uri(self.endpoint_summary),
            "auth_managed_by_qgis": bool(self.authcfg) or ("trusted" in self.endpoint_summary.lower()),
            "access": "read-write" if (self.writable and self.supports_write) else "read-only",
        }


def _discover_from_qgs_settings(qs: Any) -> dict[str, BrowserConnectionEntry]:
    found: dict[str, BrowserConnectionEntry] = {}
    if qs is None:
        return found

    for provider, modern_root, legacy_root in _SETTINGS_TREES:
        for root in dict.fromkeys((modern_root, legacy_root)):
            qs.beginGroup(root)
            try:
                names = list(qs.childGroups())
            finally:
                qs.endGroup()

            for name in names:
                base = f"{root}/{name}"
                url = str(qs.value(f"{base}/url", "") or qs.value(f"{base}/uri", "") or "").strip()
                host = str(qs.value(f"{base}/host", "") or qs.value(f"{base}/bucket", "") or "").strip()
                authcfg = str(qs.value(f"{base}/authcfg", "") or "").strip()
                version = str(qs.value(f"{base}/version", "") or "").strip()
                style_url = str(qs.value(f"{base}/styleUrl", "") or "").strip()
                cloud_driver = str(qs.value(f"{base}/driver", "") or qs.value(f"{base}/type", "") or "").strip()

                eff_provider = "oapif" if (provider == "wfs" and version.upper() == "OGC_API_FEATURES") else provider
                ckey = f"{eff_provider}::{name}"
                if ckey in found:
                    continue

                summary = url or host or name
                if cloud_driver and eff_provider == "cloud":
                    summary = f"{cloud_driver}://{host or url}".rstrip("/")

                found[ckey] = BrowserConnectionEntry(
                    key=ckey,
                    provider=eff_provider,
                    name=name,
                    endpoint_summary=redact_connection_uri(summary),
                    authcfg=authcfg,
                    supports_write=(eff_provider in WRITABLE_CAPABLE_PROVIDERS),
                    raw_params={
                        "url": url,
                        "host": host,
                        "authcfg": authcfg,
                        "version": version,
                        "style_url": style_url,
                        "driver": cloud_driver,
                        "settings_group": base,
                        "tileMatrixSet": str(qs.value(f"{base}/tileMatrixSet", "") or "").strip(),
                        "crs": str(qs.value(f"{base}/crs", "") or "").strip(),
                        "format": str(qs.value(f"{base}/format", "") or "").strip(),
                        "styles": str(qs.value(f"{base}/styles", "") or "").strip(),
                        "dpiMode": str(qs.value(f"{base}/dpiMode", "") or "").strip(),
                        "contextualWMSLegend": str(qs.value(f"{base}/contextualWMSLegend", "") or "").strip(),
                        "IgnoreGetMapUrl": str(qs.value(f"{base}/IgnoreGetMapUrl", "") or "").strip(),
                        "IgnoreGetFeatureInfoUrl": str(qs.value(f"{base}/IgnoreGetFeatureInfoUrl", "") or "").strip(),
                        "SmoothPixmapTransform": str(qs.value(f"{base}/SmoothPixmapTransform", "") or "").strip(),
                        "InvertAxisOrientation": str(qs.value(f"{base}/InvertAxisOrientation", "") or "").strip(),
                        "IgnoreAxisOrientation": str(qs.value(f"{base}/IgnoreAxisOrientation", "") or "").strip(),
                        "pagingEnabled": str(qs.value(f"{base}/pagingEnabled", "") or "").strip(),
                        "pageSize": str(qs.value(f"{base}/pageSize", "") or "").strip(),
                        "preferCoordinatesForWfsT11": str(qs.value(f"{base}/preferCoordinatesForWfsT11", "") or "").strip(),
                    },
                )
    return found


def discover_qgis_browser_connections(custom_qsettings: Any = None, *, force_refresh: bool = False) -> list[BrowserConnectionEntry]:
    """
    Thread-safe discovery of saved QGIS Browser connections.
    - Never touches C++ `QgsProviderRegistry` or `QgsSettings` from a worker thread (`not is_main_qt_thread()`).
    - Only queries `QgsProviderMetadata.connections(cached=True)` on the 5 `DATABASE_PROVIDERS` (never on
      `vectortile` or non-DB providers whose `connections(False)` invalidates C++ pointers via `qDeleteAll`).
    """
    global _CACHED_DISCOVERED

    with _CACHE_LOCK:
        if custom_qsettings is None:
            if not force_refresh and _CACHED_DISCOVERED is not None:
                return copy.deepcopy(_CACHED_DISCOVERED)
            if not is_main_qt_thread():
                return copy.deepcopy(_CACHED_DISCOVERED or [])

        discovered: dict[str, BrowserConnectionEntry] = {}

        # 1. Database ProviderMetadata ONLY (`postgres`, `mssql`, `oracle`, `spatialite`, `ogr`) with `cached=True`
        if custom_qsettings is None and is_main_qt_thread():
            try:
                from qgis.core import QgsProviderRegistry
                reg = QgsProviderRegistry.instance()
                if reg is not None:
                    avail = set(reg.providerList() or [])
                    for prov in sorted(DATABASE_PROVIDERS):
                        if prov not in avail:
                            continue
                        md = reg.providerMetadata(prov)
                        if md is None:
                            continue
                        try:
                            # CRITICAL: cached=True prevents qDeleteAll() UAF on QgsAbstractProviderConnection*
                            conns = md.connections(True) or {}
                        except Exception:
                            logging.getLogger("geo_copilot").debug("Skipped item on fallback in %s:%d", __name__, 211)
                            continue
                        for name, conn_obj in conns.items():
                            raw_uri = ""
                            try:
                                raw_uri = str(conn_obj.uri() or "")
                            except Exception:
                                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 217)
                            auth_m = re.search(r"\bauthcfg=([A-Za-z0-9]{7})\b", raw_uri)
                            authcfg = auth_m.group(1) if auth_m else ""
                            ckey = f"{prov}::{name}"
                            discovered[ckey] = BrowserConnectionEntry(
                                key=ckey,
                                provider=prov,
                                name=str(name),
                                endpoint_summary=redact_connection_uri(raw_uri),
                                authcfg=authcfg,
                                supports_write=(prov in WRITABLE_CAPABLE_PROVIDERS),
                                raw_params={"provider_connection": True},
                            )
            except Exception:
                logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 231)

        # 2. QgsSettings Trees (WMS/WMTS, WCS, WFS/OAPIF, XYZ, Vector Tiles, ArcGIS REST, Cloud, STAC, Scenes, SensorThings)
        qs = custom_qsettings
        if qs is None and is_main_qt_thread():
            try:
                from qgis.core import QgsSettings
                qs = QgsSettings()
            except Exception:
                qs = None
        for ckey, entry in _discover_from_qgs_settings(qs).items():
            if ckey not in discovered:
                discovered[ckey] = entry

        ordered = sorted(discovered.values(), key=lambda e: (e.provider_label.lower(), e.name.lower()))
        if custom_qsettings is None and is_main_qt_thread():
            _CACHED_DISCOVERED = copy.deepcopy(ordered)
        return ordered


class ConnectedSourceStore:
    """Persists user governance (`enabled` Active/Inactive + `writable` RO/RW) over discovered QGIS Browser connections."""

    STORAGE_KEY = "connected_browser_sources_json"

    def __init__(self, settings: SettingsStore | None = None, custom_qsettings: Any = None) -> None:
        self._settings = settings or SettingsStore()
        self._custom_qs = custom_qsettings

    def _load_policies(self) -> dict[str, dict[str, Any]]:
        raw = str(self._settings.get(self.STORAGE_KEY, "") or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def save_policies(self, policies: dict[str, dict[str, Any]]) -> None:
        self._settings.set(self.STORAGE_KEY, json.dumps(policies, ensure_ascii=False))

    def set_policy(self, connection_key: str, *, enabled: bool, writable: bool = False) -> None:
        pols = self._load_policies()
        pols[str(connection_key)] = {"enabled": bool(enabled), "writable": bool(writable)}
        self.save_policies(pols)

    def list_merged_connections(self, *, force_refresh: bool = False) -> list[BrowserConnectionEntry]:
        discovered = discover_qgis_browser_connections(self._custom_qs, force_refresh=force_refresh)
        pols = self._load_policies()
        for entry in discovered:
            p = pols.get(entry.key)
            if isinstance(p, dict):
                entry.enabled = bool(p.get("enabled", False))
                entry.writable = bool(p.get("writable", False)) and entry.supports_write
        return discovered

    def active_connections(self) -> list[BrowserConnectionEntry]:
        return [e for e in self.list_merged_connections() if e.enabled]

    def resolve_active(
        self,
        connection_or_key: str,
        provider: str = "",
        *,
        require_write: bool = False,
    ) -> tuple[BrowserConnectionEntry | None, str | None]:
        active = self.active_connections()
        if not active:
            return (
                None,
                "No QGIS Browser connections are currently Active for AI access. Ask the user to click 'Data' on the Geo Copilot start screen (or inside the '+' menu) and enable the desired QGIS Browser connection.",
            )
        needle = str(connection_or_key or "").strip()
        prov_low = str(provider or "").strip().lower()

        matches = [
            e for e in active
            if e.key.lower() == needle.lower()
            or (e.name.lower() == needle.lower() and (not prov_low or e.provider == prov_low))
        ]
        if not matches and needle:
            matches = [e for e in active if needle.lower() in e.name.lower() and (not prov_low or e.provider == prov_low)]

        if not matches:
            avail = ", ".join(f"{e.name} ({e.provider})" for e in active)
            return (None, f"Connection '{needle}' is not active or not found. Active Browser connections: {avail}")
        if len(matches) > 1:
            amb = ", ".join(e.key for e in matches)
            return (None, f"Connection name '{needle}' matches multiple active providers ({amb}); pass exact `provider` or `key`.")

        chosen = matches[0]
        if require_write and not (chosen.writable and chosen.supports_write):
            return (
                chosen,
                f"Browser connection '{chosen.name}' ({chosen.provider_label}) is set to Read-Only. Switch its access to 'Read & Write' in the Data dialog to write or modify tables.",
            )
        return (chosen, None)


def format_connected_sources_prompt(settings: SettingsStore | None = None, custom_qsettings: Any = None) -> str:
    store = ConnectedSourceStore(settings, custom_qsettings)
    all_c = store.list_merged_connections()
    active = [c for c in all_c if c.enabled]
    if not active:
        note = f" ({len(all_c)} saved QGIS Browser connection(s) detected — enable in 'Data' dialog to grant AI access)" if all_c else ""
        return (
            f"\n\n<connected_data_sources status=\"none\">\n"
            f"No QGIS Browser connections are currently enabled for AI access{note}.\n"
            "</connected_data_sources>"
        )

    lines = ["\n\n<connected_data_sources status=\"active\">"]
    lines.append("Active QGIS Browser Connections (credentials managed natively via QGIS AuthManager; never ask user for passwords):")
    for c in active:
        acc = "read-write" if (c.writable and c.supports_write) else "read-only"
        lines.append(f"- [{acc}] {c.key} ({c.provider_label}): {c.endpoint_summary}")
    lines.append(
        "Use `connection_list_sources`, `connection_inspect_catalog`, `connection_load_to_canvas`, and `connection_query_or_write` "
        "to inspect schemas/layers, push down spatial bbox/CQL2/SQL filters, and load layers to the QGIS canvas."
    )
    lines.append("</connected_data_sources>")
    return "\n".join(lines)
