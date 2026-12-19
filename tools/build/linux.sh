#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."

# PyInstaller has no -j switch; run isolated test modules with 16 workers.
exec python3 -B tools/build/metrics.py linux --jobs 16
