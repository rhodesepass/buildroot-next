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
    def test_verify_streamed_logo_by_device_tree_crc(self):
        args = SimpleNamespace(only=[], dry_run=False)
        receipt = {"gzip_len": 65536, "egon_len": 0x12000, "egon_checksum": 0xf1234567, "spi_logo_crc32": 0x12345678}
        header = "0xF12345C8\n0x00012000\n0\n0x53384353"
        with tempfile.TemporaryDirectory() as directory, patch.object(device, "UsbSession") as constructor:
            session = constructor.return_value.__enter__.return_value
            session.command.side_effect = [header, "97 0", "0 1 0 0 18 52 86 120"]
            device.verify_system(args, Path(directory), logo_result=receipt)
            self.assertIn("srgn,boot-logo", session.command.call_args_list[-1].args[0])
            for bad in ("", "0 0 0 0 0 0 0 0", "0 1 0 0 18 52 86 121", "0 0 1 0 18 52 86 120"):
                session.command.side_effect = [header, "97 0", bad]
                with self.assertRaisesRegex(RuntimeError, "CRC32"):
                    device.verify_system(args, Path(directory), logo_result=receipt)

    def test_reject_multiple_usb_devices_before_open(self):
        module = Mock()
        module.usb.core.find.return_value = [Mock(), Mock()]
        with patch.object(device, "usb_client_module", return_value=module):
            with self.assertRaisesRegex(RuntimeError, "唯一"):
                device.UsbSession(SimpleNamespace(serial=None, timeout=10))
        module.UsbResponderClient.assert_not_called()

    def test_usb_port_opens_only_the_matching_device(self):
        module = Mock()
        d1s = Mock(bus=1, address=12)
        f1c = Mock(bus=7, address=24)
        module.usb.core.find.return_value = [f1c, d1s]
        with tempfile.TemporaryDirectory() as directory, patch.object(device, "usb_client_module", return_value=module):
            port = Path(directory)
            (port / "busnum").write_text("1\n")
            (port / "devnum").write_text("12\n")
            with device.UsbSession(SimpleNamespace(usb_port=port, timeout=10)):
                pass
        module.UsbResponderClient.assert_called_once_with(0x1d6b, 0x0203, device=d1s, timeout_ms=10000)

    def test_sync_time_obeys_policy_and_force_uses_explicit_time(self):
        session = Mock()
        session.client.devinfo.return_value = {"model": "Arbitrary Model", "platform": "srgncity", "arch": "riscv64"}
        parser = epntool.parser()
        with patch.object(device, "UsbSession") as constructor:
            constructor.return_value.__enter__.return_value = session
            session.command.side_effect = ["1 0 480 12 1796250000", "1 0 480 12 1796250001"]
            args = parser.parse_args(["sync-time", "--usb"])
            self.assertEqual(args.via, "usb")
            self.assertIsNone(epntool.sync_time_usb(args))
            self.assertRegex(session.control.call_args.args[0], r"^time [0-9]+ -?[0-9]+$")

            args = parser.parse_args(["sync-time", "--usb", "--force", "2026-12-03T09:30:00+08:00"])
            session.command.side_effect = ["1 0 480 12 1796250000", "1 0 480 13 1796261400"]
            self.assertEqual(epntool.sync_time_usb(args)[3], 13)
            self.assertEqual(session.control.call_args.args[0], "date 1796261400 480")

            session.reset_mock()
            session.client.devinfo.return_value = {"model": "ArkEPassNext R0.5", "platform": "other", "arch": "riscv64"}
            with self.assertRaisesRegex(RuntimeError, "需要 D1s"):
                epntool.sync_time_usb(args)
            session.control.assert_not_called()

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

    def test_verify_logo_receipt_against_bootrom_sram_and_ready(self):
        args = SimpleNamespace(only=[], dry_run=False)
        receipt = {"gzip_len": 512, "egon_len": 0x10000, "egon_checksum": 0xf1234567}
        header = "0xF12345C8\n0x00010000\n0x00000200\n"
        with tempfile.TemporaryDirectory() as directory, patch.object(device, "UsbSession") as constructor:
            session = constructor.return_value.__enter__.return_value
            session.command.side_effect = [header, "97 0", "1\nbr-test"]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                device.verify_system(args, Path(directory), boot_ready=True, logo_result=receipt)
            self.assertIn("VERIFIED boot_logo", output.getvalue())
            session.execute.assert_not_called()
            query = session.command.call_args_list[0].args[0]
            offsets = [int(word.rstrip(";"), 16) for word in query.split() if word.startswith("0x")]
            self.assertEqual(offsets, [0x2000c, 0x20010, 0x2003c])
            for incorrect in ("0xBADC0DE\n0x10000\n0x200", "0xF1234567\n0x8000\n0x200",
                              "0xF1234567\n0x10000\n0x0"):
                with self.subTest(header=incorrect):
                    session.command.side_effect = [incorrect, "97 0"]
                    with self.assertRaisesRegex(RuntimeError, "SRAM"):
                        device.verify_system(args, Path(directory), boot_ready=True, logo_result=receipt)


class ModelTest(unittest.IsolatedAsyncioTestCase):
    async def test_set_waits_for_same_port_then_checks_model(self):
        usb = epntool.backend("flash")
        args = epntool.parser().parse_args(["model", "set", "ArkEPassNext R0.6", "--usb-port", "1-2"])
        port = args.usb_port
        image = Path("bridge-srgncity.bin")
        identity = {"model": "ArkEPassNext R0.5", "platform": "srgncity", "arch": "riscv64"}
        for case in ("changed", "unchanged", "wrong-platform", "wrong-readback", "port-moved"):
            with self.subTest(case=case), contextlib.ExitStack() as stack:
                first = identity.copy()
                if case == "unchanged":
                    first["model"] = args.model
                if case == "wrong-platform":
                    first["platform"] = "unknown"
                final = dict(identity, model=args.model) if case != "wrong-readback" else identity
                sessions = stack.enter_context(patch.object(device, "UsbSession"))
                session = sessions.return_value.__enter__.return_value
                session.client.devinfo.side_effect = [first, final]
                stack.enter_context(patch.object(epntool, "wait_flash_usb", new_callable=AsyncMock))
                stack.enter_context(patch.object(epntool, "flash_target", side_effect=[None, (port, False)]))
                stack.enter_context(patch.object(epntool, "inject_bridge", new_callable=AsyncMock))
                stack.enter_context(patch.object(usb, "bridge_device", return_value=None if case == "port-moved" else port))
                stack.enter_context(patch.object(usb, "BRIDGE_FINISH_INTERVAL", 0))
                control = stack.enter_context(patch.object(usb, "bridge_control"))
                finish = stack.enter_context(patch.object(usb, "finish_fel"))
                if case in ("changed", "unchanged"):
                    await epntool.set_usb_model(args, usb, port, image)
                else:
                    with self.assertRaises(RuntimeError):
                        await epntool.set_usb_model(args, usb, port, image)
                for call in sessions.call_args_list:
                    self.assertEqual(call.args[0].usb_port, port)
                if case in ("unchanged", "wrong-platform"):
                    session.control.assert_not_called()
                    session.execute.assert_not_called()
                else:
                    session.control.assert_called_once_with("bootinfo-set model=ArkEPassNext R0.6")
                    session.execute.assert_called_once_with("fel")
                if case in ("changed", "wrong-readback"):
                    control.assert_called_once_with(port, 0x53, 0x4550, 2)
                    self.assertEqual(finish.call_args.args[0], port)
                    self.assertEqual(session.client.devinfo.call_count, 2)
                else:
                    control.assert_not_called()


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
