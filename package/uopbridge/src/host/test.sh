#!/usr/bin/env bash
set -euo pipefail
host_dir=$(cd -- "$(dirname -- "$0")" && pwd)
if [[ ! -f "$host_dir/build/ch32fun/minichlink/minichlink.h" ]]; then
    echo 'Run host/build.sh first.' >&2
    exit 1
fi
cc -std=gnu11 -Wall -Wextra -Werror \
    -I"$host_dir/build/ch32fun/minichlink" \
    "$host_dir/tests/test_transport.c" -o "$host_dir/build/test_transport"
"$host_dir/build/test_transport"
