import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))
import qc
import pack


def baseline(path, generation):
    for image in ("opensbi.itb", "boot.itb", "rootfs.ubi"):
        (path / image).write_bytes((image + generation).encode())
    return pack.installed_reference(path)


class InstalledReferenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.kit = Path(temporary.name)
        self.first = baseline(self.kit, "A")
        self.second = baseline(self.kit, "B")
        self.expected = hashlib.sha256(self.first.encode()).hexdigest()
        (self.kit / "installed.sha256").write_text(self.first)
        (self.kit / "SHA256SUMS").write_text(self.expected + "  installed.sha256\n")
        self.receipt = self.first.replace("\n", "  -\n")

    def test_session_hashes_its_own_reference(self):
        script = (SRC / "qc-session").read_text().replace("/installed", str(self.kit / "ram"))
        def reference():
            return subprocess.run(["sh", "-s", "--", "--check", "installed-reference"],
                                  input=script, text=True, capture_output=True)
        self.assertNotEqual(reference().returncode, 0)
        (self.kit / "ram").write_text(self.first)
        self.assertEqual(reference().stdout.strip(), self.expected)
        (self.kit / "ram").write_text(self.second)
        self.assertNotEqual(reference().stdout.strip(), self.expected)

    def test_only_complete_current_receipts_match_both_report_formats(self):
        for output in (self.receipt, self.receipt.replace("\n", " ")):
            self.assertTrue(qc.installed_matches(self.expected, output))
            self.assertFalse(qc.installed_matches(None, output))
        for output in ("", self.receipt.splitlines()[0], self.receipt + self.receipt,
                       self.receipt.replace("boot", "opensbi"), self.second.replace("\n", "  -\n")):
            self.assertFalse(qc.installed_matches(self.expected, output))

    def run_qc(self, ram, result, *, panel):
        calls = []
        sid = "ab" * 16

        class Session:
            def __init__(self, *_):
                self.fd = os.open(os.devnull, os.O_RDONLY)

            def command(self, name, **kwargs):
                calls.append(name)
                if name == "installed-reference":
                    return (0, ram) if ram else (1, "")
                if name == "ui-status":
                    return 0, "PAGE summary\nAUTO-DONE\ninstalled\tPASS\t" + result.replace("\n", " ")
                return 0, {"hello": "EPASS-QC-1 " + sid, "installed": result,
                           "boot-id": "00000000-0000-0000-0000-000000000001",
                           "board": "srgncity riscv64"}.get(name, "")

        def identity(path):
            return sid if path.name == "serial" else "ePass srgncity factory QC"
        with tempfile.TemporaryDirectory() as reports, contextlib.ExitStack() as stack:
            argv = ["qc.py", "--resume", "--verify-installed", "--report-dir", reports]
            if not panel:
                argv.append("--auto")
            stack.enter_context(patch.object(qc, "KIT", self.kit))
            stack.enter_context(patch.object(qc, "pick_usb", return_value=Path("port")))
            stack.enter_context(patch.object(qc, "attr", side_effect=identity))
            stack.enter_context(patch.object(qc, "Session", Session))
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            rc = qc.main()
            return rc, calls, json.loads(next(Path(reports).glob("*.json")).read_text())

    def test_resume_checks_before_reading_board_or_importing_panel_result(self):
        other = hashlib.sha256(self.second.encode()).hexdigest()
        for panel in (False, True):
            for digest in ("", other):
                for output in (self.receipt, self.second.replace("\n", "  -\n")):
                    rc, calls, report = self.run_qc(digest, output, panel=panel)
                    self.assertEqual(rc, 2)
                    self.assertIn("基准", report["error"])
                    self.assertNotIn("installed", report["results"])
                    self.assertNotIn("installed", calls)
                    self.assertNotIn("ui-status", calls)
            _, _, report = self.run_qc(self.expected, self.receipt, panel=panel)
            self.assertEqual(report["results"]["installed"]["status"], "PASS")
            self.assertEqual(report["installed_reference"], self.expected)
            _, _, report = self.run_qc(self.expected, self.receipt.splitlines()[0], panel=panel)
            self.assertEqual(report["results"]["installed"]["status"], "SKIP")
