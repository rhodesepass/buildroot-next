import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("cc") and shutil.which("sha256sum"), "需要 C 编译器和 sha256sum")
class TargetHelperTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        cls.binary = cls.root / "epnbmc"
        cls.table = cls.root / "partitions"
        cls.partition = cls.root / "mtd7"
        cls.table.write_text('dev: size erasesize name\nmtd7: 00100000 00020000 "boot"\n')
        source = Path(__file__).resolve().parents[2] / "board/rhodesisland/epass-next/src/epnbmc.c"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        f'-DBMC_SYSFS="{cls.root}/"', f'-DBMC_MTD_TABLE="{cls.table}"',
                        f'-DBMC_MTD_PREFIX="{cls.root}/mtd"', str(source), "-o", str(cls.binary)], check=True)
        cls.nanddump = cls.root / "nanddump"
        cls.environment = dict(os.environ, PATH=f"{cls.root}:{os.environ['PATH']}")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def run_helper(self, *arguments):
        return subprocess.run([str(self.binary), *map(str, arguments)], env=self.environment,
                              capture_output=True, text=True, timeout=5)

    def fake_nanddump(self, result=0):
        self.nanddump.write_text(f'#!/bin/sh\nfor argument do\ncase "$argument" in --file|-f|-o|--oob) exit 8;; esac\nlast="$argument"\ndone\ncat "$last"\nexit {result}\n')
        self.nanddump.chmod(0o755)

    def test_sysfs_command_and_status(self):
        control = self.root / "bmc_control"
        status = self.root / "wifi_status"
        control.write_text("")
        status.write_text('{"state":"ready"}\n')
        self.assertEqual(self.run_helper("control", "wifi-ap").returncode, 0)
        self.assertEqual(control.read_text(), "wifi-ap")
        result = self.run_helper("wifi-status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '{"state":"ready"}\n')

    def test_hash_checks_bytes_count_and_child_status(self):
        data = b"NAND readback data"
        self.partition.write_bytes(data)
        self.fake_nanddump()
        result = self.run_helper("hash", "boot", len(data))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split()[0], hashlib.sha256(data).hexdigest())
        self.assertNotEqual(self.run_helper("hash", "boot", len(data) + 1).returncode, 0)
        self.assertNotEqual(self.run_helper("hash", "boot", len(data) - 1).returncode, 0)
        self.fake_nanddump(result=9)
        self.assertNotEqual(self.run_helper("hash", "boot", len(data)).returncode, 0)
        self.assertNotEqual(self.run_helper("hash", "data", len(data)).returncode, 0)
        self.assertNotEqual(self.run_helper("hash", "boot", "-1").returncode, 0)


if __name__ == "__main__":
    unittest.main()
