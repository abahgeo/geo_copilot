# SPDX-License-Identifier: GPL-2.0-or-later
"""Clean-Room Geospatial Tool Suite for Geo Copilot."""

from __future__ import annotations

from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry
from .browser_connection_tools import register_browser_connection_tools
from .cartography_layout_tools import register_cartography_layout_tools
from .geoqc_tools import register_geoqc_tools
from .open_geodata_tools import register_open_geodata_tools
from .processing_tools import register_processing_tools
from .project_tools import register_project_tools
from .spatial_macro_tools import register_spatial_macro_tools
from .workspace_folder_tools import register_workspace_folder_tools


def build_default_registry(settings: SettingsStore | None = None) -> ToolRegistry:
    store = settings or SettingsStore()
    reg = ToolRegistry()
    register_project_tools(reg)
    register_processing_tools(reg)
    register_spatial_macro_tools(reg, store)
    register_geoqc_tools(reg, store)
    register_workspace_folder_tools(reg, store)
    register_browser_connection_tools(reg, store)
    register_cartography_layout_tools(reg)
    register_open_geodata_tools(reg)
    return reg
