# SPDX-License-Identifier: GPL-2.0-or-later
"""Geo Copilot — Clean-Room Multi-Provider Geospatial AI Copilot for QGIS (3.28 - 4.99, Qt5 & Qt6)."""

from __future__ import annotations


def classFactory(iface):
    from .plugin import GeoCopilotPlugin
    return GeoCopilotPlugin(iface)
