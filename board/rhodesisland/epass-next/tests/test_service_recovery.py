"""Run in a disposable tree with BusyBox and cc."""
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

    def test_repair_mounted_sd_directories(self):
        self.env['SDMOUNT_LOCKED'] = '1'
        mount = self.script('sdmount')
        hook = self.script('sd-hotplug')
        (self.base / 'dev/mmcblk0p1').touch()
        mounts = self.base / 'mounts'
        line = f'{self.base}/dev/mmcblk0p1 {self.base}/sd vfat\n'
        mounts.write_text(line)
        (self.base / 'once').touch()
        for name, command in [('assets', [mount, 'mount']), ('app', [hook])]:
            target = self.base / 'sd' / name
            if target.is_dir():
                target.rmdir()
            target.write_text('keep')
            self.assertNotEqual(self.call(mount, 'mount'), 0)
            self.assertEqual(target.read_text(), 'keep')
            target.unlink()
            self.assertEqual(self.call(*command), 0)
            self.assertTrue(target.is_dir())
            self.assertEqual(mounts.read_text(), line)
        self.assertTrue((self.base / 'reloaded').exists())
        self.assertEqual(self.call(mount, 'mount'), 0)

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

    def file_service(self):
        self.command('bin/start-stop-daemon', 'exec busybox start-stop-daemon "$@"')
        self.pidfile = self.base / 'run/epnfiles.pid'
        self.singleton = self.base / 'run/epnfiles.lock'
        svc = self.script('S98epnfiles')
        self.addCleanup(self.call, svc, 'stop')
        return svc

    def test_file_service_rollback(self):
        svc = self.file_service()
        # Use different inodes with the same argv[0] and a real process-owned
        # flock. A shell script's /proc/PID/exe would point to the interpreter.
        nand = self.base / 'nand/epnfiles'
        rom = self.base / 'rom/epnfiles'
        nand.parent.mkdir()
        rom.parent.mkdir()
        self.env['SINGLETON'] = str(self.singleton)
        subprocess.run(['cc', '-Wall', '-Werror', '-x', 'c', '-', '-o', nand], check=True,
                       input=b'''
#include <fcntl.h>
#include <stdlib.h>
#include <signal.h>
#include <sys/file.h>
#include <unistd.h>
int main(void) {
    if (getenv("IGNORE_TERM")) signal(SIGTERM, SIG_IGN);
    int fd = open(getenv("SINGLETON"), O_CREAT | O_RDWR, 0600);
    if (fd < 0 || flock(fd, LOCK_EX | LOCK_NB)) return 1;
    for (;;) pause();
}
''')
        shutil.copy(nand, rom)
        link = self.base / 'live/files'
        (self.base / 'bin/epnfiles').symlink_to(link / 'epnfiles')
        link.symlink_to(nand.parent)

        def check_running(expected):
            self.assertEqual(self.call(svc, 'verify'), 0)
            pid = int(self.pidfile.read_text())
            exe = Path(f'/proc/{pid}/exe')
            self.assertTrue(exe.samefile(expected))
            with self.singleton.open('r') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.call(svc, 'start'), 0)
            self.assertEqual(int(self.pidfile.read_text()), pid)
            return exe

        self.assertEqual(self.call(svc, 'start'), 0)
        candidate = check_running(nand)
        lock_inode = self.singleton.stat().st_ino
        self.assertEqual(self.call(svc, 'stop'), 0)
        self.assertFalse(candidate.exists())
        link.unlink()
        link.symlink_to(rom.parent)
        self.assertEqual(self.call(svc, 'start'), 0)
        restored = check_running(rom)
        # A link swap alone must fail verification. Restart must still stop
        # the pidfile owner, even though its executable is no longer selected.
        link.unlink()
        link.symlink_to(nand.parent)
        self.assertNotEqual(self.call(svc, 'verify'), 0)
        self.assertEqual(self.call(svc, 'restart'), 0)
        self.assertFalse(restored.exists())
        check_running(nand)
        self.assertEqual(self.call(svc, 'stop'), 0)
        self.assertFalse(self.pidfile.exists())
        self.assertEqual(self.singleton.stat().st_ino, lock_inode)

        self.env['IGNORE_TERM'] = '1'
        self.assertEqual(self.call(svc, 'start'), 0)
        stuck = int(self.pidfile.read_text())
        try:
            check_running(nand)
            self.assertNotEqual(self.call(svc, 'restart'), 0)
            self.assertEqual(int(self.pidfile.read_text()), stuck)
            self.assertTrue(Path(f'/proc/{stuck}/exe').samefile(nand))
        finally:
            if Path(f'/proc/{stuck}/exe').exists():
                os.kill(stuck, signal.SIGKILL)
                eventually(lambda: not Path(f'/proc/{stuck}/exe').exists())

    def test_file_service_untracked_lock_and_foreign_pid(self):
        svc = self.file_service()
        with self.singleton.open('w') as singleton:
            fcntl.flock(singleton, fcntl.LOCK_EX)
            for action in ('stop', 'start', 'restart', 'verify'):
                self.assertNotEqual(self.call(svc, action), 0)
            self.assertFalse(self.pidfile.exists())
            self.assertTrue(os.path.samefile(self.singleton, singleton.fileno()))
        # Even the same executable name without the singleton is insufficient.
        other = self.base / 'bin/epnfiles'
        shutil.copy(shutil.which('busybox'), other)
        proc = subprocess.Popen(['sleep', '15'], executable=other)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.pidfile.write_text(f'{proc.pid}\n')
        for action in ('stop', 'start', 'restart', 'verify'):
            self.assertNotEqual(self.call(svc, action), 0)
            self.assertIsNone(proc.poll())
            self.assertEqual(int(self.pidfile.read_text()), proc.pid)

        impostor = self.command('other/S98epnfiles', 'read -r line')
        proc = subprocess.Popen([impostor, 'await'], stdin=subprocess.PIPE)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.pidfile.write_text(f'{proc.pid}\n')
        self.assertNotEqual(self.call(svc, 'stop'), 0)
        self.assertIsNone(proc.poll())

    def test_file_service_await_idempotent(self):
        svc = self.file_service()
        self.assertEqual(self.call(svc, 'start'), 0)
        pid = int(self.pidfile.read_text())
        self.assertEqual(self.call(svc, 'start'), 0)
        self.assertEqual(int(self.pidfile.read_text()), pid)
        self.assertNotEqual(self.call(svc, 'verify'), 0)
        self.assertEqual(self.call(svc, 'stop'), 0)
        self.assertFalse(Path(f'/proc/{pid}/exe').exists())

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
