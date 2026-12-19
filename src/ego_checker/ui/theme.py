"""Shared workbench styling helpers for pages added in v0.1.9.

The existing analysis window owns the canonical stylesheet.  New pages are
created lazily *after* that module is loaded, so re-exporting the helpers here
keeps one source of truth without moving the existing layout code.
"""
from __future__ import annotations

from ego_checker.ui.window import (  # noqa: F401 - re-exported on purpose
    WORKBENCH_STYLE,
    WorkbenchComboBox,
    _divider,
    _heading,
    _panel,
)

heading = _heading
panel = _panel
divider = _divider

__all__ = ["WORKBENCH_STYLE", "WorkbenchComboBox", "heading", "panel",
           "divider", "_heading", "_panel", "_divider"]
