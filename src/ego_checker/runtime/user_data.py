"""Persistent user-data root for export settings, schedules and analysis history.

The analysis engine itself only writes reports and run logs; these three new
features need a small writable state directory.  Keep the location next to the
source checkout in source mode and next to the executable in a frozen build so
the folder travels with the tool instead of landing in a temporary extraction
directory.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from ego_checker.runtime.paths import application_directory

DATA_ROOT_ENV = "EGO_CHECKER_DATA_ROOT"


def data_directory() -> Path:
    """Return the persistent ``data`` directory used by v0.1.9 features.

    Priority:
      1. ``EGO_CHECKER_DATA_ROOT`` (explicit isolation for tests / portable use);
      2. frozen build: directory containing the executable;
      3. source checkout: repository root.
    """
    configured = os.environ.get(DATA_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data"
    return application_directory() / "data"


def ensure_data_directory() -> Path:
    path = data_directory()
    path.mkdir(parents=True, exist_ok=True)
    return path


__all__ = ["DATA_ROOT_ENV", "data_directory", "ensure_data_directory"]
