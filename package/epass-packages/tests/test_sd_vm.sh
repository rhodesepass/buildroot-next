#!/bin/bash
# KERNEL_IMAGE must support virtio-blk, devtmpfs, vfat and ext4 without an initrd.
set -euo pipefail
: "${KERNEL_IMAGE:?specify a readable x86_64 Linux kernel}"
kernel=$(realpath "$KERNEL_IMAGE")
here=$(cd "$(dirname "$0")" && pwd)
br=$(realpath "$here/../../..")
host="$br/output/host"
srgnboot=$(python3 "$here/installer_sources.py")
wk=$(mktemp -d)
trap 'rm -r -- "$wk"' EXIT
cd "$wk"
mkdir -p bootfs/{proc,sys,dev,sd,overlay,tmp,run,bin,rom/usr/bin,lib64,var,app,usr/bin,etc}
ln -s /run bootfs/var/run
cp "${APK_HOST:-$host/bin/apk}" bootfs/rom/usr/bin/apk
cp "$(command -v busybox)" bootfs/bin/busybox
cc -Wall -Wextra -Werror -Os "$here"/../src/*.c \
    -I"$srgnboot" -I"$br/package/epass-operators/src" "$srgnboot/sha256.c" \
    "$br/package/epass-operators/src/thumbnail.c" -ljansson -lpng -ljpeg -o bootfs/rom/usr/bin/epass-packages
for bin in bootfs/rom/usr/bin/*; do
    ldd "$bin" | awk '/=> \// {print $3} $1 ~ /^\// {print $1}' |
        while read -r lib; do cp -L "$lib" bootfs/lib64/; done
done
if [ -n "${NLS_MODULE:-}" ]; then
    zstd -dq "$NLS_MODULE" -o bootfs/nls.ko
fi
mkfs.vfat -C -F 32 vfat.img 1153434
mkfs.vfat -C -F 32 other.img 65536
truncate -s 96M data.img
mkfs.ext4 -q data.img
cp -r "$here/sd_trial" .
install -m 755 /bin/true sd_trial/sd_trial
tar xf "$br/output/images/rootfs.tar" -C bootfs/rom ./usr/lib/epass/platform.eppk ./usr/lib/epass/rootfs-id ./usr/share/epass/packages.json
# A exceeds the simulated NAND as an archive. B only exceeds it when
# expanded. Deterministic payloads let us verify the installed bytes.
for n in 1 2 3 4; do
    if [ "$n" -ge 3 ]; then
        python3 - "$n" <<'PYTHON'
from pathlib import Path
import random
import sys

number = int(sys.argv[1])
packed, expanded = (20, 30) if number == 3 else (2, 20)
with Path("sd_trial/payload").open("wb") as f:
    f.write(random.Random(number).randbytes(packed << 20))
    f.truncate(expanded << 20)
PYTHON
        sha256sum sd_trial/payload | cut -d' ' -f1 > "bootfs/digest$n"
    fi
    PATH="$host/bin:$PATH" BINARIES_DIR="$br/output/images" fakeroot -- \
        "$br/board/rhodesisland/epass-next/scripts/package-root.py" sd_trial --revision "$n" --app-feed "bootfs/pkg$n"
done
install -m 755 "$here/sd-init" bootfs/init
install -m 755 "$here/sd-space" bootfs/sd-space
sha256sum bootfs/pkg?/*.eppk
wc -c bootfs/pkg?/*.eppk
(cd bootfs && find . -print0 | cpio -o -0 -H newc --owner 0:0 --quiet | gzip -1 > ../ramfs.gz)
timeout 300 qemu-system-x86_64 -machine q35,accel=kvm:tcg -m 640M -smp 2 -display none \
    -serial stdio -no-reboot -nodefaults -nic none -kernel "$kernel" -initrd ramfs.gz \
    -append "console=ttyS0 rdinit=/init loglevel=3 panic=2" \
    -drive file=vfat.img,format=raw,if=virtio,snapshot=on \
    -drive file=data.img,format=raw,if=virtio,snapshot=on \
    -drive file=other.img,format=raw,if=virtio,snapshot=on | tee guest.log
grep -q FAT32_MANAGER_PASSED guest.log
