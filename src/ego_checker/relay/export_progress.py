"""Export progress ranges shared by the export worker and its tests.

Ported from EGO Courier's ``device_tab.py``; this module has no Qt dependency.
"""

from __future__ import annotations

# Each stage owns a non-overlapping sub-range of the 0..100 progress bar.
PROGRESS_STAGES = {
    "firmware": (0, 55),     # Orbbec SDK firmware pull (usually slowest)
    "stage": (55, 80),       # local app/sdk collection and staging
    "mobile": (80, 92),      # adb phone logs
    "pack": (92, 96),        # local zip packaging
    "import": (96, 100),     # reserved for the final hand-off
}


def stage_map(name: str, pct, reserve=None) -> int:
    """Map a 0..100 sub-progress into the global range of ``name``.

    A full sub-progress stops at ``hi - 1`` so 100% is only reached by the
    real completion point.  ``reserve`` lowers the upper bound when later
    stages will not run in the current task.
    """
    lo, hi = PROGRESS_STAGES[name]
    if reserve:
        hi = min(hi, reserve - 1)
    span = max(hi - lo, 1)
    try:
        p = max(0.0, min(100.0, float(pct)))
    except (TypeError, ValueError):
        p = 0.0
    return lo + min(int(p * span / 100), span - 1)


def sub_progress(shares):
    """Return a ProgressMeter for a share table like ``[("stage", 60), ("pack", 40)]``."""
    return ProgressMeter(shares)


class ProgressMeter:
    """Split one shared 0..100 callback across stages by weight."""

    def __init__(self, shares):
        self.shares = [(name, float(weight)) for name, weight in shares if weight > 0]
        self.total = sum(weight for _name, weight in self.shares) or 100.0

    def __call__(self, pct) -> int:
        try:
            p = max(0.0, min(100.0, float(pct)))
        except (TypeError, ValueError):
            p = 0.0
        acc = 0.0
        for name, weight in self.shares:
            end = acc + weight * 100.0 / self.total
            if p <= end:
                return stage_map(name, (p - acc) * 100.0 / weight)
            acc = end
        return stage_map(self.shares[-1][0], 100)


# Compatibility names used by tests that were ported verbatim.
_stage_map = stage_map
_sub = sub_progress
_ProgressMeter = ProgressMeter

__all__ = ["PROGRESS_STAGES", "stage_map", "sub_progress", "ProgressMeter",
           "_stage_map", "_sub", "_ProgressMeter"]
