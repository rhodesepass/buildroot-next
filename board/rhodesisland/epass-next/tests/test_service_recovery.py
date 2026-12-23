"""Run in a disposable tree with BusyBox."""
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

OVERLAY = Path(__file__).resolve().parents[1] / 'overlay'


def eventually(predicate):
    for _ in range(250):
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError('timeout')


class Services(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for name in ('bin', 'run', 'root/.epass', 'dev', 'ds', 'live', 'sd'):
            (self.base / name).mkdir(parents=True)
        self.env = dict(os.environ, PATH=str(self.base / 'bin') + ':' + os.environ['PATH'],
                        BASE=str(self.base), MDEV='mmcblk0p1', ACTION='add')
        self.command('bin/pidof', 'exit 1')
        self.command('bin/sleep', 'exec /bin/sleep .02')
        self.command('bin/start-stop-daemon', 'echo "$@" >> "$BASE/ssd"')
        self.command('bin/usbaioctl', 'exit 0')
        self.command('bin/epass-operators', 'exit 0')
        self.command('bin/epass-packages', 'echo "$@" >> "$BASE/pkg"; exit 1')
        self.command('bin/epassctl', '''
echo "$@" >> "$BASE/ctl"
[ -f "$BASE/once" ] && { touch "$BASE/reloaded"; exit 0; }
touch "$BASE/once"; exit 1''')

    def command(self, name, body):
        path = self.base / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)
        return path

    def script(self, name):
        src = (OVERLAY / ('etc/init.d' if name.startswith('S') else 'usr/sbin') / name).read_text()
        paths = {'/run/epass-packages/live': 'live', '/run/epass-packages/initialized': 'initialized',
                 '/sys/class/drm/card*-DSI-1': 'ds', '/rom/usr/bin/': 'bin/',
                 '/rom/usr/lib/epass/': 'rom/', '/usr/bin/': 'bin/', '/usr/sbin/': 'bin/',
                 '/root': 'root', '/var/run/': 'run/', '/run/': 'run/', '/dev/kmsg': 'log',
                 '/dev/mmcblk0': 'dev/mmcblk0', '/proc/mounts': 'mounts', '/tmp/appstart': 'appstart'}
        src = src.replace('. /usr/sbin/sd-root || exit 1', 'sd_root() { return 1; }')
        import re
        src = re.sub('|'.join(map(re.escape, paths)), lambda m: str(self.base) + '/' + paths[m[0]], src)
        src = src.replace(' /sd', ' ' + str(self.base / 'sd')).replace('[ -b ', '[ -f ')
        src = src.replace('pidof ', 'bin/pidof ').replace('sleep ', 'bin/sleep ')
        src = src.replace('start-stop-daemon ', 'bin/start-stop-daemon ')
        src = src.replace('bin/start-stop-daemon ', str(self.base / 'bin/start-stop-daemon') + ' ')
        for cmd in ('sleep', 'pidof'):
            src = src.replace('bin/' + cmd + ' ', str(self.base / 'bin' / cmd) + ' ')
        return self.command('bin/' + name, src)

    def call(self, path, *args):
        return subprocess.run(['busybox', 'sh', path, *args], env=self.env, timeout=5).returncode

    def test_helpers_rechecked(self):
        (self.base / 'run/epass_app.pid').write_text(f'{os.getpid()}\n')
        svc = self.script('S01app')
        for _ in range(2):
            self.assertEqual(self.call(svc, 'start'), 0)
        args = (self.base / 'ssd').read_text()
        self.assertEqual(args.count('watch'), 2)
        self.assertEqual(args.count('time-sync'), 2)
        self.assertEqual(args.count('-S -o -b -m -p'), 4)

    def test_stuck_foreground(self):
        proc = subprocess.Popen(['sh', '-c', 'trap "" TERM; echo ok; exec sleep 10'],
                                stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline(), b'ok\n')
        (self.base / 'run/epass_app.pid').write_text(f'{proc.pid}\n')
        svc = self.script('S01app')
        self.assertEqual(self.call(svc, 'restart'), 1)
        self.assertEqual(self.call(svc, 'start'), 1)
        self.assertNotIn('-S ', (self.base / 'ssd').read_text())

    def test_fallback_conflict(self):
        conflict = self.base / 'live/files'
        conflict.mkdir()
        self.assertEqual(self.call(self.script('S01app'), 'supervise'), 1)
        self.assertFalse((self.base / 'initialized').exists())
        self.assertTrue(conflict.is_dir())

    def test_preserve_published_generation(self):
        svc = self.script('S01app')
        (self.base / 'live/catalog.json').write_text('{}')
        link = self.base / 'live/drm_app'
        link.symlink_to('published')
        self.assertEqual(self.call(svc, 'supervise'), 1)
        self.assertEqual(os.readlink(link), 'published')
        self.assertFalse((self.base / 'initialized').exists())

    def test_file_service_control_while_singleton_is_held(self):
        # Model the lock held by the live epnfiles process. The init script
        # must still be able to check a running instance and request a stop.
        svc = self.script('S98epnfiles')
        with (self.base / 'run/epnfiles.lock').open('w') as singleton:
            fcntl.flock(singleton, fcntl.LOCK_EX)
            self.assertEqual(self.call(svc, 'start'), 0)
            self.assertIn('S98epnfiles', (self.base / 'ssd').read_text())
            self.command('bin/start-stop-daemon', 'exit 1')
            self.assertEqual(self.call(svc, 'stop'), 0)

    def test_late_daemons(self):
        for script, command in [('S98epnfiles', 'epnfiles'), ('S99usbaio', 'usb_aio_handler')]:
            (self.base / 'run/epass-mtp-rescue').touch()
            proc = subprocess.Popen(['busybox', 'sh', self.script(script),
                                     'await' if script.startswith('S98') else 'supervise'], env=self.env)
            try:
                time.sleep(.1)
                self.assertIsNone(proc.poll())
                self.command('bin/' + command, 'touch "$BASE/' + command + '"')
                eventually((self.base / command).exists)
            finally:
                proc.terminate()
                proc.wait(timeout=2)


if __name__ == '__main__':
    unittest.main()
