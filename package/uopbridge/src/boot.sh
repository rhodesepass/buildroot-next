#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
case "${BRIDGE_BOARD:-n0.5}" in
    n0.5) image=bridge-n0.5.bin ;;
    *) printf '不支持的 BRIDGE_BOARD：%s\n' "$BRIDGE_BOARD" >&2; exit 1 ;;
esac
make "$image" "$@"
command -v xfel >/dev/null
version=$(xfel version)
printf '%s\n' "$version"
if [[ "$version" != *"0000000018590000"* && "$version" != *"D1"* && "$version" != *"F133"* ]]; then
    printf '未识别为 D1/D1s/F133 FEL 设备，停止加载。\n' >&2
    exit 1
fi
xfel write 0x20000 "$image"
printf '启动桥接；FEL USB 将断开，随后枚举 CDC ACM。\n'
# The program takes over USB and never returns to the FEL command handler.
xfel exec 0x20000
