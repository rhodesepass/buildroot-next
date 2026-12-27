import contextlib
import io
import json
import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import threading
import tty
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qc


SID = "12" * 16
BOOT = "40d0e7d9-f542-4829-86dc-b6b7c2637f12"
REQUIRED = set(qc.CHECKS) - {"display"} | set(qc.RAM_CHECKS) | set(qc.MANUAL) | {"screen", "video", "motion", "ble"}


class ExitReportTest(unittest.TestCase):
    def report(self, lines, previous=None, *, args=("--exit",), separate_dir=False, inputs=()):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "reports"
            directory.mkdir()
            if previous:
                dest = Path(tmp) if separate_dir else directory
                old = {"sid": SID, "boot_id": BOOT, "results": {"ddr": {"status": "PASS", "detail": "test"}}}
                (dest / f"{SID}-000.json").write_text(json.dumps({**old, **previous}))
            status = iter(inputs)

            class Board:
                def __init__(self, *args):
                    self.fd = os.open("/dev/null", os.O_RDONLY)

                def command(self, name, **kwargs):
                    if name == "inputs-status":
                        return 0, next(status)
                    return 0, {"hello": "EPASS-QC-1 " + SID, "boot-id": BOOT, "board": "srgncity riscv64",
                               "ui-status": "\n".join(lines), "inputs-start": "INPUTS READY"}.get(name, "")

            port = Path("/sys/bus/usb/devices/1-2")
            def identity(path):
                return SID if path.name == "serial" else "ePass srgncity factory QC"
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(qc, "verify_kit", return_value=set()))
                stack.enter_context(patch.object(qc, "pick_usb", return_value=port))
                stack.enter_context(patch.object(qc, "attr", side_effect=identity))
                stack.enter_context(patch.object(qc, "Session", Board))
                stack.enter_context(patch.object(sys, "argv", ["qc.py", *args, "--report-dir", str(directory)]))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                rc = qc.main()
            result = json.loads(sorted(directory.glob("*.json"))[-1].read_text())
            self.assertTrue(result["exited"])
            return rc, result

    def test_summary_and_park_evidence(self):
        lines = ["PAGE exit", "AUTO-DONE", "SUMMARY-DONE", "PARK C3 PASS nonce=ab", "PARK CH32 FAIL timeout"]
        lines.extend(f"{name}\t{qc.result_status(name, 0)}\tfixture" for name in REQUIRED)
        rc, result = self.report(lines, {"completed": False})
        self.assertEqual((rc, result["verdict"]), (0, "PASS"))
        self.assertEqual(result["park"], {"C3": "PASS nonce=ab", "CH32": "FAIL timeout"})

    def test_exit_retains_new_and_legacy_timeouts_and_panel_diagnostics(self):
        for timeout in ("PARK timeout", "PARK PARK timeout"):
            rc, report = self.report(["PAGE exit", "PARK C3 OK", timeout, "PARK STATUS 143",
                                      "PARK PANEL timeout: stopped without final screen"])
            self.assertEqual(rc, 2)
            self.assertEqual(report["park"]["C3"], "OK")
            self.assertIn("timeout", report["park"]["CH32"])
            self.assertEqual(report["park_status"], 143)
            self.assertIn("timeout", report["park_details"])
            self.assertIn("PANEL timeout: stopped without final screen", report["park_details"])

    def test_exit_does_not_restore_success_from_unverified_installed_receipt(self):
        old = {"completed": True, "verdict": "PASS",
               "results": {"installed": {"status": "PASS", "detail": "old reference"}}}
        rc, report = self.report(["PAGE exit"], old)
        self.assertEqual(rc, 2)
        self.assertEqual(report["results"]["installed"]["status"], "SKIP")

    def test_ui_status_transports_real_park_format_and_exit_status(self):
        scripts = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            report = (scripts / "qc-park").read_text().split("park_c3 >/tmp/", 1)[0]
            receipt = subprocess.check_output(["sh", "-c", report + "report C3 0"], text=True)
            self.assertEqual(receipt, "C3 OK\n")
            (work / "qc-park.log").write_text(receipt + "timeout\nPANEL timeout: stopped without final screen\n")
            (work / "qc-exit-done").write_text("143\n")
            script = (scripts / "qc-session").read_text().replace("/tmp/", str(work) + "/")
            status = subprocess.run(["sh", "-s", "--", "--check", "ui-status"], text=True, input=script,
                                    capture_output=True, check=True).stdout.splitlines()
            self.assertIn("PARK STATUS 143", status)
            self.assertIn("PAGE exit", status)
            self.assertTrue((work / "qc-exit-acked").is_file())
            _, result = self.report(status)
            self.assertEqual(result["park"]["C3"], "OK")
            self.assertIn("timeout", result["park"]["CH32"])
            self.assertEqual(result["park_status"], 143)

    def test_early_exit_keeps_observed_failure(self):
        rc, result = self.report(["ble\tFAIL\tno advertisements", "PAGE exit"])
        self.assertEqual((rc, result["verdict"]), (2, "INCOMPLETE"))
        self.assertFalse(result["completed"])
        self.assertEqual(result["results"]["ble"]["status"], "FAIL")
        self.assertTrue(result["park"]["C3"].startswith("UNKNOWN"))

    def test_exit_keeps_raw_frequency_samples_and_independent_ble_failure(self):
        previous = {"interface": "ePass", "results": {
            "ddr": {"status": "PASS", "detail": "test"},
            "xtal_ppm": {"status": "MEASURED", "detail": "host result",
                         "measurement": {"relative_ppm": 180.625, "samples": [{"nonce": "abcd"}]}}
        }}
        lines = ["PAGE exit", "SUMMARY-DONE", "AUTO-DONE", "ble\tFAIL\taddresses=0",
                 "xtal_ppm\tMEASURED\trelative_ppm=+180.625"]
        lines.extend(f"{name}\tPASS\tfixture" for name in REQUIRED - {"xtal_ppm", "ble"})
        rc, state = self.report(lines, previous)
        self.assertEqual((rc, state["verdict"]), (1, "FAIL"))
        frequency = state["results"]["xtal_ppm"]
        self.assertEqual(frequency["measurement"], previous["results"]["xtal_ppm"]["measurement"])
        self.assertEqual(frequency["status"], "MEASURED")

    def test_frequency_requires_its_own_measurement(self):
        required = {"ble", "xtal_ppm"}
        for clock_status, expected in (("PASS", "INCOMPLETE"), ("FAIL", "FAIL"),
                                       ("SKIP", "INCOMPLETE"), ("MEASURED", "PASS")):
            with self.subTest(clock_status=clock_status):
                results = {"ble": {"status": "PASS"}, "xtal_ppm": {"status": clock_status}}
                self.assertEqual(qc.verdict(results, required), expected)

    def test_acm_udev_permissions_can_arrive_after_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = Path(tmp) / "1-2"
            node = port / "tty" / "ttyACM0"
            node.mkdir(parents=True)
            (node / "device").symlink_to(port / "interface")
            (port / "product").write_text("ePass srgncity factory QC")
            (port / "serial").write_text(SID)
            master, slave = pty.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            with patch.object(Path, "glob", return_value=[node]), patch.object(qc.time, "sleep"), \
                    patch.object(qc.os, "open", side_effect=[PermissionError(), slave]) as op:
                session = qc.Session(port, SID)
            self.assertEqual((session.fd, op.call_count), (slave, 2))

    def test_finished_result_is_scoped_to_boot_and_report_directory(self):
        old = {"completed": True, "verdict": "FAIL"}
        self.assertEqual(self.report(["PAGE exit"], old)[0], 1)
        self.assertEqual(self.report(["PAGE exit"], {**old, "boot_id": "another-boot"})[0], 2)
        self.assertEqual(self.report(["PAGE exit"], old, separate_dir=True)[0], 2)

    def test_exit_during_inputs_does_not_complete_aborted_test(self):
        rc, result = self.report(["PAGE exit"], args=("--resume", "--inputs"),
                                 inputs=["EXIT-REQUESTED\nINPUTS DONE", "PAGE exit\nINPUTS DONE"])
        self.assertEqual(rc, 2)
        self.assertFalse(result["completed"])

    def test_exit_during_panel_retest_cannot_reuse_previous_pass(self):
        old = {"interface": "ePass", "completed": True, "verdict": "PASS"}
        rc, result = self.report(["AUTO-DONE", "PAGE exit"], old)
        self.assertEqual(rc, 2)
        self.assertFalse(result["completed"])

    def test_commands_on_separate_sessions_have_exclusive_responses(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty.setraw(slave)
        reader = os.fdopen(master, "rb", buffering=0, closefd=False)
        self.addCleanup(reader.close)
        def serve():
            for _ in range(16):
                cmd = reader.readline().strip()
                os.write(master, b"reply/" + cmd + b"\nQC-END " + cmd + b" 0\n")
        responses = []
        def client(session, name):
            for _ in range(8):
                responses.append((name, session.command(name, timeout=2)))
        threads = [threading.Thread(target=serve, daemon=True)]
        for name in ("ui-status", "exit-qc"):
            session = qc.Session.__new__(qc.Session)
            session.fd = os.open(os.ttyname(slave), os.O_RDWR | os.O_NOCTTY)
            self.addCleanup(os.close, session.fd)
            threads.append(threading.Thread(target=client, args=(session, name), daemon=True))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(responses), 16)
        self.assertTrue(all(result == (0, "reply/" + name) for name, result in responses))


if __name__ == "__main__":
    unittest.main()
