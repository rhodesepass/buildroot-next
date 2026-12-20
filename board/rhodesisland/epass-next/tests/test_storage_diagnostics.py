"""Run in a temporary directory or set TEST_DIR and CC to export isolated tests."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

board = Path(__file__).resolve().parents[1]
tests = board / 'tests'
overlay = board / 'overlay'


def build(out):
    # All block devices, sysfs, commands and outputs are local to the test.
    sd = (overlay / 'etc/init.d/S00sdsetup').read_text()
    sd = sd.replace('. /usr/sbin/sd-root || exit 1', (overlay / 'usr/sbin/sd-root').read_text())
    sd = sd.replace('/proc/cmdline', 'cmdline').replace('/proc/self/mountinfo', 'mountinfo')
    sd = sd.replace('/sys/class/block/mmcblk0p2/dev', 'devno')
    sd = sd.replace('/sys/block/mmcblk0/mmcblk0p4/', 'part-').replace('/sys/block/mmcblk0/', 'disk-')
    sd = sd.replace('/dev/kmsg', 'kmsg').replace('/dev/mmcblk0', 'device').replace('[ -b ', '[ -f ')
    sd = sd.replace('mkfs.vfat ', './forbidden ').replace('resize2fs ', './resize ')
    sd = sd.replace('dd of=', './forbidden of=').replace('&& sync', '&& :')
    sd = sd.replace('blkid ', './probe ').replace('hexdump ', './geometry ')
    assert '/dev/mmc' not in sd and '/sys/' not in sd
    (out / 'setup').write_text(sd)
    zram = (overlay / 'etc/init.d/S00zram').read_text()
    zram = zram.replace('/sys/block/zram0/', '').replace('/proc/sys/vm/', '').replace('/proc/swaps', 'swaps')
    zram = zram.replace('/dev/zram0', 'swapfile').replace('mkswap ', './prepare ').replace('swapon ', './enable ')
    assert '/sys/' not in zram and '/dev/zram' not in zram
    (out / 'zram').write_text(zram)
    (out / 'run-storage.sh').write_text((tests / 'storage_cases.sh').read_text())

    cc = [*shlex.split(os.environ.get('CC', 'cc')), '-O2', '-I', str(tests)]
    for tool in ('cedrus-probe', 'rot-probe', 'epass-screenshot'):
        code = (board / 'src' / (tool + '.c')).read_text()
        libs = []
        if tool == 'epass-screenshot':
            code = (code[:code.index('static drmModeCrtc *panel(')] + '#include "screenshot_faults.h"\n' +
                    code[code.index('static int clip('):]).replace(
                        '/sys/devices/platform/soc/5100000.mixer/palette', 'palette')
            libs = shlex.split(os.environ.get('JPEG_LIBS', '-ljpeg'))
        else:
            marker = '#include <linux/videodev2.h>'
            assert marker in code
            code = code.replace(marker, marker + '\n#include "video_faults.h"')
        subprocess.run([*cc, '-x', 'c', '-', *libs, '-o', out / tool], input=code, text=True, check=True)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='epass-storage-', dir='/tmp') as name:
        output = Path(os.environ.get('TEST_DIR', name)).resolve()
        build(output)
        if 'TEST_DIR' not in os.environ:
            subprocess.run(['busybox', 'sh', 'run-storage.sh'], cwd=output, check=True, timeout=20)
