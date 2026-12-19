#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

usage() {
    echo '用法：./build.sh [linux|windows|all] [Windows 构建参数]'
    echo '默认仅构建 Linux；all 依次构建 Linux 和 Windows，任一失败返回非零。'
    echo 'Windows 参数示例：./build.sh windows --timeout 7200'
}

target=${1:-linux}
if (( $# > 0 )); then shift; fi
case "$target" in
    -h|--help)
        usage
        ;;
    linux)
        if (( $# > 0 )); then usage >&2; exit 2; fi
        exec ./tools/build/linux.sh
        ;;
    windows)
        exec ./tools/windows/build.sh "$@"
        ;;
    all)
        TOOLBOX_BUILD_IDENTITY=$(python3 -B tools/build/identity.py)
        export TOOLBOX_BUILD_IDENTITY
        export FSYNC_BUILD_RUN_ID="$(date -u +%Y%m%dT%H%M%S)-$$"
        export EGO_CHECKER_BUILD_SEQUENCE="$FSYNC_BUILD_RUN_ID"
        # 统一入口只清理一次；后续两个子进程复用本次序列标识。
        python3 -B tools/build/metrics.py clean-delivery
        # 两端都执行；某端失败不掩盖另一端结果，不误报整组成功。
        linux_status=0
        ./tools/build/linux.sh || linux_status=$?
        windows_status=0
        ./tools/windows/build.sh "$@" || windows_status=$?
        printf '构建汇总：Linux 退出码=%s；Windows 退出码=%s\n' "$linux_status" "$windows_status"
        python3 -B tools/build/metrics.py summary build/linux/build-timings.json build/windows/build-timings.json
        if (( linux_status != 0 || windows_status != 0 )); then exit 1; fi
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
