#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if [[ ! -x .venv/bin/python ]]; then
    if command -v uv >/dev/null 2>&1; then
        uv venv .venv --python python3 --seed
    else
        python3 -m venv .venv
    fi
fi
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    if command -v uv >/dev/null 2>&1; then
        uv pip install --python .venv/bin/python pip
    else
        .venv/bin/python -m ensurepip --upgrade
    fi
fi
.venv/bin/python -m pip install -r requirements/vm-host.txt
exec .venv/bin/python tools/windows/host.py setup "$@"
