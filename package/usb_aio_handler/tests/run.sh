#!/bin/sh
# Run on a patched usb_aio_handler tree. CC may be a RISC-V cross compiler.
set -eu
src="${1:?pass a patched usb_aio_handler source directory}/src"
epass="$src/funcs/epass"
tests=$(dirname "$0")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
"${CC:-cc}" ${CFLAGS:-} -D_GNU_SOURCE -Wall -Wextra -Werror -O0 -I"$src" -I"$epass" \
    "$tests/test-upload.c" "$epass/file_ops.c" "$epass/io_utils.c" "$src/aio_util.c" \
    "$src/funcs/fido/third_party/sha256.c" -pthread -Wl,--wrap=fchmod -o "$tmp/upload"
${RUNNER:-} "$tmp/upload"
"${CC:-cc}" ${CFLAGS:-} -D_GNU_SOURCE -Wall -O1 -I"$src" -I"$src/funcs/mtp" \
    "$tests/test-mtp.c" -pthread -Wl,--wrap=write -o "$tmp/mtp"
${RUNNER:-} "$tmp/mtp"
