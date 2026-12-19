#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [[ ! -x .venv/bin/python ]]; then
    ./scripts/setup.sh
fi
export PATH="$PWD/.venv/bin:$PATH"
exec .venv/bin/python main.py "$@"
