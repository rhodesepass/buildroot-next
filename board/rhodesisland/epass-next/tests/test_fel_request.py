"""Run both FEL entry points in a private directory with a stand-in reboot."""
from pathlib import Path
import fcntl
import subprocess
import tempfile
import time
import unittest


BOARD = Path(__file__).resolve().parents[1]


class FelRequestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.root = Path(work.name)
        source = (BOARD / "src/epnbmc.c").read_text()
        for old, new in [
            ('"/run/epass-fel.lock"', '"lock"'),
            ('"/sbin/reboot"', '"./reboot"'),
            ('"/dev/null"', '"sink"'),
            ('sleep(1);', 'usleep(80000);'),
            ('sleep(30);', 'usleep(250000);'),
            ('    sync();', '    (void)0;'),
        ]:
            if old not in source:
                raise AssertionError(old)
            source = source.replace(old, new)
        subprocess.run(["cc", "-I", str(BOARD / "src"), '-DBMC_SYSFS="./"',
                        "-x", "c", "-", "-o", "epnbmc", "-lz"],
                       input=source, cwd=cls.root, text=True, check=True)
        script = (BOARD / "overlay/usr/sbin/mstm-fel").read_text()
        if [s for s in script.splitlines() if s and not s.startswith("#")] != [
                "exec /usr/bin/epnbmc fel"]:
            raise AssertionError("legacy command must use the common request")
        (cls.root / "legacy").write_text(script.replace("/usr/bin/epnbmc", "./epnbmc"))

    def setUp(self):
        self.flag = self.root / "reboot_fel"
        self.flag.write_text("0")
        self.sink = self.root / "sink"
        self.sink.touch()
        self.program = self.root / "reboot"
        self.program.unlink(missing_ok=True)
        (self.root / "observed").unlink(missing_ok=True)

    def request(self, legacy=False):
        args = ["sh", "legacy"] if legacy else ["./epnbmc", "fel"]
        return subprocess.run(args, cwd=self.root, timeout=3,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode

    def wait_idle(self):
        with (self.root / "lock").open("a") as handle:
            limit = time.monotonic() + 3
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.assertLess(time.monotonic(), limit)
                    time.sleep(.02)
            self.assertEqual(self.flag.read_text(), "0")

    def test_redirection_failure(self):
        self.sink.unlink()
        self.assertEqual(self.request(), 0)
        self.wait_idle()

    def test_missing_reboot(self):
        self.assertEqual(self.request(legacy=True), 0)
        self.wait_idle()

    def test_command_failure_and_no_shutdown(self):
        for status in (1, 0):
            with self.subTest(status=status):
                self.program.write_text(f"#!/bin/sh\ncat reboot_fel >observed\nexit {status}\n")
                self.program.chmod(0o700)
                started = time.monotonic()
                self.assertEqual(self.request(legacy=True), 0)
                self.assertEqual(self.flag.read_text(), "1")
                self.assertNotEqual(self.request(), 0)
                self.wait_idle()
                self.assertEqual((self.root / "observed").read_text(), "1")
                if status == 0:
                    self.assertGreaterEqual(time.monotonic() - started, .25)

    def test_already_locked(self):
        with (self.root / "lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            for legacy in (False, True):
                self.assertNotEqual(self.request(legacy), 0)
                self.assertEqual(self.flag.read_text(), "0")


if __name__ == "__main__":
    unittest.main()
