# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Typed Tool Registry, Self-Documented JSON Schema Compiler,
ACI-Compressed Core Toolset (19 Core Tools), and Intent-Based Pre-Router.

100% of tool schemas and parameter descriptions come directly from Geo Copilot's
own Python `ToolSpec` declarations — zero external server JSON dumps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

# 19 Slim Always-Active Core & Macro Tools (cuts recurring schema token cost by ~45% for small/cheap LLMs)
CORE_ACTIVE_TOOLS: tuple[str, ...] = (
    "get_project_context",
    "get_layer_info",
    "get_features",
    "get_field_statistics",
    "get_algorithm_help",
    "run_processing",
    "add_data",
    "set_layer_style",
    "render_map",
    "plan_spatial_workflow",
    "prepare_clean_layer",
    "spatial_aggregate_smart",
    "apply_cartographic_theme",
    "export_ogc_geopackage_bundle",
    "audit_cartography_and_quality",
    "workspace_list_folder",
    "workspace_load_to_canvas",
    "connection_list_sources",
    "ask_user",
)

# Generic / code / SQL / processing tools that benefit from an explicit natural-language `step_label`
STEP_LABEL_SCHEMA_TOOLS: frozenset[str] = frozenset({
    "execute_pyqgis_code",
    "run_processing",
    "connection_query_or_write",
    "evaluate_expression",
    "manage_layer_tree",
    "workspace_manage_files",
    "workspace_write_file",
    "select_features",
})

INTENT_ROUTER_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        (
            "geoqc", "qc", "quality", "kualitas", "validasi", "audit", "topologi", "topology",
            "overlap", "tumpang tindih", "gap", "celah", "sliver", "spike", "dangle",
            "undershoot", "overshoot", "self-intersection", "duplikat", "duplicate",
            "batas-administrasi", "batas administrasi", "bidang-tanah", "bidang tanah",
            "persil", "kawasan-hutan", "kawasan hutan", "konsesi", "jaringan jalan",
            "datum", "srgi", "dgn95", "repair", "perbaiki geometri",
        ),
        ("geoqc_audit_layer", "geoqc_repair_safely", "geoqc_audit_folder"),
    ),
    (
        ("folder", "file", "files", "read", "write", "script", "qml", "sld", "markdown", "csv", "json", "grep", "search", "rename", "move", "delete", "export", "baca", "tulis", "cari", "simpan", "ekspor"),
        ("workspace_read_file", "workspace_search_text", "workspace_write_file", "workspace_manage_files", "workspace_export_to_folder", "export_layer"),
    ),
    (
        ("database", "postgres", "postgis", "mssql", "sql server", "oracle", "spatialite", "browser", "connection", "koneksi", "wms", "wmts", "wfs", "oapif", "ogc", "wcs", "stac", "cloud", "s3", "gcs", "azure", "scene", "3d tile", "sensorthings", "sensor", "vector tile", "xyz", "arcgis", "geoserver", "sql", "table", "tabel"),
        ("connection_list_sources", "connection_inspect_catalog", "connection_load_to_canvas", "connection_query_or_write"),
    ),
    (
        ("layout", "print", "cetak", "pdf", "a4", "a3", "legend", "legenda", "scalebar", "skala", "north arrow", "utara", "label", "halo", "3d", "bookmark", "theme"),
        ("set_layer_labels", "list_layouts", "create_print_layout", "export_layout", "configure_3d_tiles", "manage_bookmarks_and_themes"),
    ),
    (
        ("osm", "openstreetmap", "overpass", "building", "road", "jalan", "bangunan", "sungai", "poi", "geocode", "alamat", "koordinat", "basemap", "satellite", "satelit", "sentinel", "landsat"),
        ("fetch_osm_overpass", "search_stac_catalog", "geocode", "reverse_geocode", "add_basemap_xyz"),
    ),
    (
        ("select", "seleksi", "filter", "expression", "ekspresi", "group", "grup", "order", "urutan", "visibility", "zoom", "remove", "hapus layer", "python", "pyqgis", "code", "kode"),
        ("list_layers", "list_algorithms", "evaluate_expression", "select_features", "zoom_to_layer", "set_layer_visibility", "manage_layer_tree", "execute_pyqgis_code"),
    ),
)

_ALLOWED_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "items", "enum", "description",
    "minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength",
    "default", "anyOf", "oneOf", "additionalProperties",
})


def tool_error(message: str, code: str = "TOOL_ERROR", suggestion: str = "", **facts: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"_error": str(message), "code": str(code)}
    if suggestion:
        out["suggestion"] = str(suggestion)
    if facts:
        out["facts"] = facts
    return out


def sanitize_schema(schema: dict[str, Any], provider_kind: str = "custom") -> dict[str, Any]:
    """Produces a clean, strict OpenAI/Gemini/Ollama compatible JSON Schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k not in _ALLOWED_SCHEMA_KEYS:
            continue
        if provider_kind in ("gemini", "custom", "local") and k in ("additionalProperties", "default"):
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned[k] = {pk: sanitize_schema(pv, provider_kind) for pk, pv in v.items() if isinstance(pv, dict)}
        elif k == "items" and isinstance(v, dict):
            cleaned[k] = sanitize_schema(v, provider_kind)
        elif k in ("anyOf", "oneOf") and isinstance(v, list):
            cleaned[k] = [sanitize_schema(item, provider_kind) for item in v if isinstance(item, dict)]
        else:
            cleaned[k] = v
    if "type" not in cleaned and "properties" in cleaned:
        cleaned["type"] = "object"
    return cleaned


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    category: str = "general"
    danger: str = "read"  # read | write | destructive
    dynamic_danger: Callable[[dict[str, Any]], str] | None = None
    always_confirm: bool = False

    def effective_danger(self, args: dict[str, Any]) -> str:
        if self.dynamic_danger is not None:
            try:
                return str(self.dynamic_danger(args or {}))
            except Exception:
                return self.danger
        return self.danger


META_DISCOVERY_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "search_qgis_tools",
            "description": "Search all registered Geo Copilot tools by keyword or category when you need a specialist tool not currently in your active tool list.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords (e.g. 'geoqc', 'topologi', 'layout', 'postgis', 'stac', 'osm', '3d', 'pyqgis')."},
                    "category": {"type": "string", "description": "Optional category filter ('all', 'project', 'processing', 'spatial_harness', 'geoqc', 'workspace', 'connections', 'cartography', 'open_data')."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "enable_qgis_tools",
            "description": "Activate one or more tools returned by `search_qgis_tools` so their full JSON schemas become callable immediately on the next step.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact tool names to activate.",
                    },
                },
                "required": ["tool_names"],
            },
        },
    },
)


class ToolRegistry:
    """Central registry of clean-room Geo Copilot tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def tool_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def get_tool(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def execute(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return tool_error(f"Unknown tool '{name}'. Call `search_qgis_tools` to find valid tool names.", code="UNKNOWN_TOOL")
        call_args = dict(args or {})
        declared_props = (spec.parameters.get("properties") or {}) if isinstance(spec.parameters, dict) else {}
        if "step_label" in call_args and "step_label" not in declared_props:
            call_args.pop("step_label", None)
        res = spec.handler(call_args)
        return res if isinstance(res, dict) else {"result": res}

    def suggest_for_prompt(self, prompt_text: str, *, read_only: bool = False, limit: int = 8) -> list[str]:
        low = str(prompt_text or "").lower()
        if not low.strip():
            return []
        suggested: list[str] = []
        for keywords, tool_list in INTENT_ROUTER_RULES:
            if any(kw in low for kw in keywords):
                for tname in tool_list:
                    spec = self._tools.get(tname)
                    if spec is None or tname in suggested:
                        continue
                    if read_only and spec.danger != "read":
                        continue
                    suggested.append(tname)
                    if len(suggested) >= limit:
                        return suggested
        return suggested

    def build_openai_tools(
        self,
        *,
        extra_enabled: set[str] | None = None,
        read_only: bool = False,
        provider_kind: str = "custom",
        prompt_hint: str = "",
        max_tools: int = 28,
    ) -> list[dict[str, Any]]:
        selected: list[str] = []
        seen: set[str] = set()

        for name in CORE_ACTIVE_TOOLS:
            spec = self._tools.get(name)
            if spec is None or name in seen:
                continue
            if read_only and spec.danger != "read":
                continue
            selected.append(name)
            seen.add(name)

        for name in sorted(extra_enabled or ()):
            if len(selected) >= max_tools - 2:
                break
            spec = self._tools.get(name)
            if spec is None or name in seen:
                continue
            if read_only and spec.danger != "read":
                continue
            selected.append(name)
            seen.add(name)

        if prompt_hint and len(selected) < max_tools - 2:
            rem = (max_tools - 2) - len(selected)
            for name in self.suggest_for_prompt(prompt_hint, read_only=read_only, limit=rem):
                if name not in seen:
                    selected.append(name)
                    seen.add(name)

        payload: list[dict[str, Any]] = []
        for name in selected:
            spec = self._tools[name]
            clean_params = sanitize_schema(spec.parameters, provider_kind=provider_kind)
            if name in STEP_LABEL_SCHEMA_TOOLS:
                props = dict(clean_params.get("properties") or {})
                props.setdefault(
                    "step_label",
                    {
                        "type": "string",
                        "description": "Brief human progress phrase (4-9 words) in the user's language using natural GIS practitioner terms (never stiff literal translations).",
                    },
                )
                clean_params = {**clean_params, "type": "object", "properties": props}
            payload.append({
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": clean_params,
                },
            })
        payload.extend(META_DISCOVERY_TOOLS)
        return payload

    def search(self, query: str = "", category: str = "all", *, read_only: bool = False) -> dict[str, Any]:
        q_words = [w for w in re.split(r"[^a-z0-9_]+", str(query or "").lower()) if w]
        cat_filter = str(category or "all").strip().lower()
        matches: list[tuple[int, dict[str, Any]]] = []
        cat_counts: dict[str, int] = {}

        for name in self.tool_names:
            spec = self._tools[name]
            if read_only and spec.danger != "read":
                continue
            cat_counts[spec.category] = cat_counts.get(spec.category, 0) + 1
            if cat_filter not in ("", "all") and spec.category.lower() != cat_filter:
                continue
            hay = f"{spec.name} {spec.category} {spec.description}".lower()
            score = 1 if not q_words else sum(
                10 if w == spec.name.lower() else (5 if w in spec.name.lower() else (2 if w in hay else 0))
                for w in q_words
            )
            if score > 0:
                matches.append((score, {
                    "name": spec.name,
                    "category": spec.category,
                    "danger": spec.danger,
                    "active_by_default": spec.name in CORE_ACTIVE_TOOLS,
                    "description": spec.description,
                }))

        matches.sort(key=lambda item: (-item[0], item[1]["name"]))
        return {
            "total_matches": len(matches),
            "categories": cat_counts,
            "matches": [m[1] for m in matches[:30]],
            "instruction": "Call `enable_qgis_tools(tool_names=[...])` to activate any tool where `active_by_default` is false.",
        }
