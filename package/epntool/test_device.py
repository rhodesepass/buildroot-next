import asyncio
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import epntool
import epntool_device as device


class LockTest(unittest.TestCase):
    def test_same_device_and_cross_transport_conflicts_and_release(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(device.tempfile, "gettempdir", return_value=directory):
            with device.operation_lock("aa:bb"):
                with self.assertRaisesRegex(RuntimeError, "占用"), device.operation_lock("AA:BB"):
                    pass
                with device.operation_lock("cc:dd"):
                    pass
                with self.assertRaisesRegex(RuntimeError, "占用"), device.operation_lock():
                    pass
            with device.operation_lock():
                with self.assertRaisesRegex(RuntimeError, "占用"), device.operation_lock("aa:bb"):
                    pass
            with self.assertRaises(ValueError), device.operation_lock("aa:bb"):
                raise ValueError("operation failed")
            with device.operation_lock("aa:bb"):
                pass


class UsbTest(unittest.TestCase):
    def test_reject_multiple_usb_devices_before_open(self):
        module = Mock()
        module.usb.core.find.return_value = [Mock(), Mock()]
        with patch.object(device, "usb_client_module", return_value=module):
            with self.assertRaisesRegex(RuntimeError, "唯一"):
                device.UsbSession(SimpleNamespace(serial=None, timeout=10))
        module.UsbResponderClient.assert_not_called()

    def test_command_error_and_timeout_never_accepted(self):
        session = object.__new__(device.UsbSession)
        session.timeout_ms = 1000
        session.client = Mock()
        for code, timed_out in ((1, False), (0, True)):
            session.client.command_exec.return_value = SimpleNamespace(exit_code=code, timed_out=timed_out, stderr=b"refused", stdout=b"fake success")
            with self.assertRaisesRegex(RuntimeError, "refused"):
                session.execute("wifi-status")

    def test_usb_provision_waits_for_valid_ready_session(self):
        session = Mock()
        session.wifi_status.side_effect = [{"state": "connecting"}, {"state": "ready", "url": "http://192.0.2.1", "token": "secret"}]
        with patch.object(device, "UsbSession") as constructor, patch.object(device.time, "sleep"):
            constructor.return_value.__enter__.return_value = session
            info = device.provision_usb(SimpleNamespace(timeout=10), "wifi-ap")
        self.assertEqual(info["token"], "secret")
        session.control.assert_called_once_with("wifi-ap")
        self.assertEqual(session.wifi_status.call_count, 2)

    def test_verify_compares_remote_readback_and_fails_on_mismatch(self):
        data = b"test boot image"
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory)
            (images / "boot.itb").write_bytes(data)
            args = SimpleNamespace(only=["boot"], dry_run=False)
            session = Mock()
            with patch.object(device, "UsbSession") as constructor:
                constructor.return_value.__enter__.return_value = session
                session.execute.return_value = digest + "  -"
                with contextlib.redirect_stdout(io.StringIO()):
                    device.verify_system(args, images)
                session.execute.assert_called_once_with("hash", "boot", len(data))
                session.execute.return_value = "0" * 64 + "  -"
                with self.assertRaisesRegex(RuntimeError, "校验失败"):
                    device.verify_system(args, images)
                session.execute.return_value = "not a digest"
                with self.assertRaisesRegex(RuntimeError, "无效 SHA256"):
                    device.verify_system(args, images)

    def test_verify_dry_run_and_missing_image_never_connect(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(device, "UsbSession") as constructor:
            images = Path(directory)
            args = SimpleNamespace(only=["boot"], dry_run=True)
            with self.assertRaises(OSError):
                device.verify_system(args, images)
            (images / "boot.itb").write_bytes(b"image")
            with contextlib.redirect_stdout(io.StringIO()):
                device.verify_system(args, images)
            constructor.assert_not_called()


class FelUsbTest(unittest.IsolatedAsyncioTestCase):
    async def test_app_fel_route_never_uses_ble_and_waits_for_fel(self):
        args = epntool.parser().parse_args(["flash", "--via", "usb"])
        with patch.object(epntool, "fel_present", side_effect=[False, True]), patch.object(device, "UsbSession") as constructor, patch.object(epntool, "select_device", new_callable=AsyncMock) as select_device:
            with contextlib.redirect_stdout(io.StringIO()):
                await epntool.ensure_fel(args)
        constructor.return_value.__enter__.return_value.execute.assert_called_once_with("fel")
        select_device.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
