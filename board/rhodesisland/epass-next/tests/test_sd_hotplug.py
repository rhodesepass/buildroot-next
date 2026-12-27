"""Run the mdev hook under BusyBox ash with private mounts and service endpoints."""
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


HOOK = Path(__file__).resolve().parents[1] / 'overlay/usr/sbin/sd-hotplug'


class Hotplug(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for name in ('run', 'bin', 'sd/app', 'sd/assets'):
            (self.base / name).mkdir(parents=True)
        self.env = dict(os.environ, BASE=tmp.name, MDEV='mmcblk0p1',
                        PATH=str(self.base / 'bin') + ':' + os.environ['PATH'])
        self.write('cmdline', 'root=ubi0:rootfs')
        self.write('mounts', '/dev/mmcblk0p1 /sd vfat rw 0 0')
        self.write('mountinfo', '30 27 1:2 / /sd rw - vfat /dev/mmcblk0p1 rw')
        self.write('diskseq', '91')
        self.write('catalog', 'empty')
        self.command('sdmount', '''
echo "$1" >> "$BASE/mounts.log"
test ! -e "$BASE/mount-failure" || exit 1
if [ "$1" = umount ]; then : > "$BASE/mountinfo"; fi''')
        self.command('epassctl', '''
test "$*" = 'app reload_list' || exit 2
if [ -e /proc/self/fd/"$PROBE_FD" ]; then touch "$BASE/inherited"; fi
echo reload >> "$BASE/events"
test -e "$BASE/ready" || exit 1
cat "$BASE/catalog" > "$BASE/visible"''')
        self.command('epass-packages', '''
test "$*" = refresh || exit 2
if [ -e /proc/self/fd/"$PROBE_FD" ]; then touch "$BASE/inherited"; fi
echo refresh >> "$BASE/events"
test ! -e "$BASE/refresh-failure" || exit 1
echo sample > "$BASE/catalog"''')
        self.command('delay', '''
echo "delay $1" >> "$BASE/events"
while [ -e "$BASE/hold" ]; do /bin/sleep .01; done
/bin/sleep .015''')
        src = HOOK.read_text().replace('> /dev/kmsg', '>> /dev/kmsg')
        src = src.replace('. /usr/sbin/sd-root || exit 1', HOOK.with_name('sd-root').read_text())
        for old, new in (('/proc/cmdline', 'cmdline'), ('/proc/self/mountinfo', 'mountinfo'),
                         ('/sys/block/mmcblk0/diskseq', 'diskseq'), ('/proc/mounts', 'mounts'),
                         ('/var/run/', 'run/'), ('/usr/sbin/', 'bin/'),
                         ('/rom/usr/bin/', 'bin/'), ('/dev/kmsg', 'log'),
                         ('/sd/app', 'sd/app'), ('/sd/assets', 'sd/assets')):
            src = src.replace(old, tmp.name + '/' + new)
        self.write('hook', src.replace('sleep "$delay"', '"$BASE/bin/delay" "$delay"'))
        self.addCleanup(self.release)

    def command(self, name, body):
        self.write('bin/' + name, '#!/bin/sh\n' + body)
        (self.base / 'bin' / name).chmod(0o755)

    def write(self, name, value=''):
        (self.base / name).write_text(value + '\n')

    def lines(self, name='events'):
        path = self.base / name
        return path.read_text().splitlines() if path.exists() else []

    def until(self, condition):
        for _ in range(300):
            if condition():
                return
            time.sleep(.01)
        self.fail(f'timeout: {self.lines()}')

    def release(self):
        (self.base / 'hold').unlink(missing_ok=True)

    def event(self, action='add'):
        with (self.base / 'probe').open('w') as stream:
            fd = fcntl.fcntl(stream, fcntl.F_DUPFD, 64)
            try:
                subprocess.run(['busybox', 'sh', self.base / 'hook'], check=True,
                               env=dict(self.env, ACTION=action, PROBE_FD=str(fd)),
                               timeout=2, pass_fds=(fd,), capture_output=True)
            finally:
                os.close(fd)

    def idle(self):
        # Wait for queued workers as well as the one holding the refresh lock.
        def unlocked():
            for name in ('sd-reload-queue.lock', 'sd-reload.lock'):
                with (self.base / 'run' / name).open('a') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
            return True
        self.until(unlocked)
        self.assertFalse((self.base / 'inherited').exists())

    def test_existing_empty_snapshot_before_ui(self):
        self.write('hold')
        self.event()
        self.until(lambda: 'delay 1' in self.lines())
        self.assertEqual(self.lines('catalog'), ['sample'])
        self.assertFalse((self.base / 'visible').exists())
        for _ in range(4):
            self.event()
        self.write('ready')
        self.release()
        self.until(lambda: self.lines('visible') == ['sample'])
        self.idle()
        self.assertEqual(self.lines(), ['reload', 'refresh', 'delay 1', 'reload'])

    def test_repeat_add_and_recycled_mount_id(self):
        self.write('ready')
        self.event()
        self.until(lambda: self.lines('run/sd-reload.done') == ['91:30'])
        self.event()
        self.write('diskseq', '92')
        self.event()
        self.until(lambda: self.lines('run/sd-reload.done') == ['92:30'])
        self.idle()
        self.assertEqual(self.lines(), ['reload', 'reload'])
        self.assertEqual(self.lines('mounts.log'), ['mount'] * 3)

    def test_remove_cancels_stale_retry(self):
        self.write('hold')
        self.event()
        self.until(lambda: 'delay 1' in self.lines())
        self.write('ready')
        self.event('remove')
        self.release()
        self.until(lambda: (self.base / 'visible').exists())
        self.idle()
        self.assertEqual(self.lines(), ['reload', 'refresh', 'delay 1', 'reload'])
        self.assertFalse((self.base / 'run/sd-reload.done').exists())

    def test_exhaustion_does_not_suppress_next_add(self):
        self.write('refresh-failure')
        self.event()
        self.until(lambda: any('deferred' in line for line in self.lines('log')))
        self.idle()
        self.assertEqual(self.lines().count('reload'), 6)
        self.assertEqual(self.lines().count('refresh'), 1)
        self.assertIn('sd-hotplug: catalog refresh failed', self.lines('log'))
        self.write('ready')
        self.event()
        self.until(lambda: self.lines('run/sd-reload.done') == ['91:30'])
        self.idle()
        self.assertEqual(self.lines().count('reload'), 7)

    def test_no_notification_for_mount_failure_or_unrelated_event(self):
        self.event('change')
        self.write('mount-failure')
        self.event()
        self.assertEqual(self.lines('mounts.log'), ['mount'])
        self.assertEqual(self.lines(), [])
        self.assertIn('sd-hotplug: mount p1 failed', self.lines('log'))


if __name__ == '__main__':
    unittest.main()
