#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

requirements=requirements/runtime.txt
case "${1:-}" in
    '') ;;
    --build) requirements=requirements/build.txt ;;
    *) echo '用法：./scripts/setup.sh [--build]' >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo '用法：./scripts/setup.sh [--build]' >&2; exit 2; fi

if command -v uv >/dev/null 2>&1; then
    if [[ ! -x .venv/bin/python ]]; then
        uv venv .venv --python python3
    fi
    uv pip install --python .venv/bin/python -r "$requirements"
else
    if [[ ! -x .venv/bin/python ]]; then
        python3 -m venv .venv
    fi
    .venv/bin/python -m pip install -r "$requirements"
fi
echo '环境已就绪。启动 GUI: ./run.sh；构建 Linux 可执行文件: ./build.sh'
