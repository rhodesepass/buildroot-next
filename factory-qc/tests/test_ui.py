import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qc


SID = "12" * 16
BOOT = "40d0e7d9-f542-4829-86dc-b6b7c2637f12"
REQUIRED = set(qc.CHECKS) - {"display"} | set(qc.RAM_CHECKS) | set(qc.MANUAL) | {"screen", "video", "motion", "ble"}


class TtyStringIO(io.StringIO):
    def __init__(self, *, tty=True, encoding="utf-8"):
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    def isatty(self):
        return self._tty

    @property
    def encoding(self):
        return self._encoding


class UiColorAndProgressTests(unittest.TestCase):
    def test_use_color_respects_tty_and_env(self):
        tty_out = TtyStringIO(tty=True)
        pipe_out = TtyStringIO(tty=False)
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(qc.use_color(tty_out))
            self.assertFalse(qc.use_color(pipe_out))
            self.assertEqual(qc.red("FAIL", tty_out), "\033[1;31mFAIL\033[0m")
            self.assertEqual(qc.red("FAIL", pipe_out), "FAIL")
        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True):
            self.assertFalse(qc.use_color(tty_out))
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            self.assertFalse(qc.use_color(tty_out))

    def _run_exit_with_stream(self, lines, stream):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "reports"
            directory.mkdir()

            class Board:
                def __init__(self, *args):
                    self.fd = os.open("/dev/null", os.O_RDONLY)

                def command(self, name, **kwargs):
                    return 0, {
                        "hello": "EPASS-QC-1 " + SID,
                        "boot-id": BOOT,
                        "board": "srgncity riscv64",
                        "ui-status": "\n".join(lines),
                    }.get(name, "")

            port = Path("/sys/bus/usb/devices/1-2")

            def identity(path):
                return SID if path.name == "serial" else "ePass srgncity factory QC"

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {}, clear=True))
                stack.enter_context(patch.object(qc, "verify_kit", return_value=set()))
                stack.enter_context(patch.object(qc, "pick_usb", return_value=port))
                stack.enter_context(patch.object(qc, "attr", side_effect=identity))
                stack.enter_context(patch.object(qc, "Session", Board))
                stack.enter_context(patch.object(sys, "argv", ["qc.py", "--exit", "--report-dir", str(directory)]))
                stack.enter_context(contextlib.redirect_stdout(stream))
                rc = qc.main()
            return rc, stream.getvalue()

    def test_successful_stops_are_not_red_and_prefixes_are_not_success(self):
        for good in ("OK", "PASS", "OK note=available"):
            _, output = self._run_exit_with_stream(
                ["PAGE exit", "PARK C3 " + good, "PARK CH32 PASSING"], TtyStringIO())
            self.assertIn("C3 退出回执：" + good, output.splitlines())
            self.assertIn("\033[1;31mCH32 退出回执：PASSING", output)

    def test_qc_main_colors_only_failures_on_tty(self):
        lines = [
            "PAGE exit",
            "AUTO-DONE",
            "SUMMARY-DONE",
            "PARK C3 PASS nonce=ab",
            "PARK CH32 FAIL timeout",
            "ble\tFAIL\taddresses=0",
            "xtal_ppm\tMEASURED\trelative_ppm=+13.0",
        ]
        lines.extend(
            f"{name}\t{qc.result_status(name, 0)}\tfixture"
            for name in REQUIRED - {"ble", "xtal_ppm"}
        )

        tty_stream = TtyStringIO(tty=True)
        rc, tty_out = self._run_exit_with_stream(lines, tty_stream)
        self.assertEqual(rc, 1)
        out_lines = tty_out.splitlines()
        fail_line = next(line for line in out_lines if "[FAIL]" in line)
        pass_line = next(line for line in out_lines if "[PASS]" in line)
        measured_line = next(line for line in out_lines if "[MEASURED]" in line)
        c3_park = next(line for line in out_lines if line.startswith("C3 退出回执："))
        ch32_park = next(line for line in out_lines if "CH32 退出回执：" in line)
        verdict_line = out_lines[-1]

        self.assertTrue(fail_line.startswith("\033[1;31m") and fail_line.endswith("\033[0m"))
        self.assertTrue(ch32_park.startswith("\033[1;31m") and ch32_park.endswith("\033[0m"))
        self.assertTrue(verdict_line.startswith("\033[1;31m") and verdict_line.endswith("\033[0m"))
        for clean in (pass_line, measured_line, c3_park):
            self.assertNotIn("\033[", clean)

        pipe_stream = TtyStringIO(tty=False)
        rc_pipe, pipe_out = self._run_exit_with_stream(lines, pipe_stream)
        self.assertEqual(rc_pipe, 1)
        self.assertNotIn("\033[", pipe_out)

    def test_progress_bar_formats_clears_and_respects_tty(self):
        tty_err = TtyStringIO(tty=True, encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(qc.shutil, "get_terminal_size", return_value=os.terminal_size((100, 24))):
            with qc.ProgressBar(tty_err, width=10, min_interval=0.0) as bar:
                bar.update(512, 800, label="字节", unit="bytes")
                bar.update(2048, 4096, label="千字节", unit="bytes")
                bar.update(2 * 1024 * 1024, 4 * 1024 * 1024, label="兆字节", unit="bytes", note="Image")
                bar.update(3.5, 10.0, label="扫描", unit="s")
                bar.update(2, 4, label="测量", unit="轮")
                bar.pulse("等待", 1.2)
        out = tty_err.getvalue()
        self.assertIn("512/800 B", out)
        self.assertIn("2/4 KiB", out)
        self.assertIn("2.0/4.0 MiB (Image)", out)
        self.assertIn("3.5/10s", out)
        self.assertIn("2/4 轮", out)
        self.assertIn("等待 [", out)
        self.assertTrue(out.endswith("\r\033[2K"))

        err_on_exc = TtyStringIO(tty=True)
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(qc.shutil, "get_terminal_size", return_value=os.terminal_size((100, 24))):
            with self.assertRaises(RuntimeError):
                with qc.ProgressBar(err_on_exc, min_interval=0.0) as bar:
                    bar.update(1, 2, label="异常清理", unit="项")
                    raise RuntimeError("boom")
        self.assertTrue(err_on_exc.getvalue().endswith("\r\033[2K"))

        narrow = TtyStringIO(tty=True)
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(qc.shutil, "get_terminal_size", return_value=os.terminal_size((25, 24))):
            with qc.ProgressBar(narrow, width=10, min_interval=0.0) as bar:
                bar.update(1, 2, label="加载 D1s RAM 系统", unit="bytes", note="root.cpio.gz")
        rendered = [seg for seg in narrow.getvalue().split("\r\033[2K") if seg]
        self.assertTrue(rendered)
        for seg in rendered:
            self.assertLessEqual(qc.ProgressBar._display_width(seg), 24)

        pipe_err = TtyStringIO(tty=False)
        with patch.dict(os.environ, {}, clear=True):
            with qc.ProgressBar(pipe_err, min_interval=0.0) as bar:
                bar.update(1, 2, label="静默", unit="项")
                bar.pulse("静默", 1.0)
        self.assertEqual(pipe_err.getvalue(), "")

    def test_fel_parses_split_progress_and_errors(self):
        seen = []
        script = (
            "import sys, time\n"
            "sys.stderr.write('\\r  0% [....]\\r 4'); sys.stderr.flush(); time.sleep(0.02)\n"
            "sys.stderr.write('2% [====]\\r1'); sys.stderr.flush(); time.sleep(0.02)\n"
            "sys.stderr.write('00% [====]\\n'); sys.stderr.flush()\n"
        )
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            self.assertEqual(cmd, ["xfel", "write", "0x40000000", "Image"])
            return real_popen([sys.executable, "-c", script], **kwargs)

        with patch.object(qc.subprocess, "Popen", side_effect=fake_popen):
            res = qc.fel("write", "0x40000000", "Image", timeout=5, on_progress=seen.append)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(seen, [0, 42, 100])

        def fail_popen(cmd, **kwargs):
            return real_popen([sys.executable, "-c", "import sys; sys.stderr.write('err\\n'); sys.exit(2)"], **kwargs)

        with patch.object(qc.subprocess, "Popen", side_effect=fail_popen):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                qc.fel("write", "0x40000000", "Image", timeout=5, on_progress=lambda _: None)
        self.assertEqual(ctx.exception.returncode, 2)
        self.assertIn(b"err", ctx.exception.stderr)

        def slow_popen(cmd, **kwargs):
            return real_popen([sys.executable, "-c", "import time; time.sleep(2)"], **kwargs)

        with patch.object(qc.subprocess, "Popen", side_effect=slow_popen):
            with self.assertRaises(subprocess.TimeoutExpired):
                qc.fel("write", "0x40000000", "Image", timeout=0.1, on_progress=lambda _: None)


if __name__ == "__main__":
    unittest.main()
