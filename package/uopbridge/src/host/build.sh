#!/usr/bin/env bash
set -euo pipefail
host_dir=$(cd -- "$(dirname -- "$0")" && pwd)
revision=618bba58c615ed29dc99e6ea92d869c914b6a8c0
source_dir="$host_dir/build/ch32fun"
mkdir -p "$host_dir/build"
if [[ ! -d "$source_dir/.git" ]]; then
    git clone --no-checkout "${CH32FUN_SOURCE:-https://github.com/cnlohr/ch32fun.git}" "$source_dir"
fi
git -C "$source_dir" cat-file -e "$revision^{commit}" 2>/dev/null || git -C "$source_dir" fetch origin "$revision"
# Only the disposable build checkout is reset; an optional local source is read-only.
git -C "$source_dir" checkout --force --detach "$revision"
git -C "$source_dir" apply "$host_dir/minichlink.patch"
cp "$host_dir/pgm-uopbridge.c" "$source_dir/minichlink/pgm-uopbridge.c"
make -C "$source_dir/minichlink" -B minichlink "$@"
