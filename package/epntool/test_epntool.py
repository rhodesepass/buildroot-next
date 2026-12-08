import asyncio
import contextlib
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for name in ("Makefile", "Config.in", ".config"):
            (self.root / name).touch()
        (self.root / "package").mkdir()
        self.images = self.root / "output/images"
        self.images.mkdir(parents=True)
        files = {"u-boot.itb": b"FIT", "boot.itb": b"boot", "rootfs.ubi": bytes(128 << 10),
                 "sunxi-spl.bin": b"0000eGON.BT0", "fw_dynamic.bin": b"SBI",
                 "u-boot.dtb": b"\xd0\x0d\xfe\xed", "u-boot-fel.bin": b"boot\xd0\x0d\xfe\xed",
                 "ch32-touch.bin": b"WCH!"}
        for name, data in files.items():
            (self.images / name).write_bytes(data)
        (self.images / "esp").mkdir()
        header = bytearray(24)
        header[0:2] = b"\xe9\x01"
        struct.pack_into("<H", header, 12, 5)
        firmware = header + struct.pack("<II", 0x3C000000, 256) + bytes(271) + b"\xef"
        (self.images / "esp/epass_bmc.bin").write_bytes(firmware)
        (self.images / "esp/bootloader.bin").write_bytes(firmware)
        (self.images / "uopbridge").mkdir()
        (self.images / "uopbridge/bridge-n0.5.bin").write_bytes(b"bridge")
        self.cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)

    def args(self, *options):
        return epntool.parser().parse_args(options)

    def test_requires_root_even_if_parent_has_buildroot(self):
        self.assertEqual(epntool.buildroot(), self.images)
        os.chdir(self.images)
        with self.assertRaisesRegex(ValueError, "根目录"):
            epntool.buildroot()

    def test_usb_all_and_no_implicit_erase(self):
        usb = epntool.backend("flash")
        options, stages = epntool.flash_options(self.args("flash"), self.images, usb)
        self.assertEqual(stages, usb.DFU_STAGES)
        self.assertTrue(options.esp and options.wch)
        self.assertFalse(options.wipe or options.scrub)
        self.assertEqual(options.bridge_bin.name, "bridge-n0.5.bin")
        self.assertEqual(options.openocd, usb.default_openocd(self.images))

    def test_usb_accepts_wch_openocd_override(self):
        usb = epntool.backend("flash")
        options, _ = epntool.flash_options(self.args("flash", "--openocd", "/custom/openocd"), self.images, usb)
        self.assertEqual(options.openocd, "/custom/openocd")

    def test_fel_injection_rejects_already_present_bridge(self):
        usb = epntool.backend("flash")
        args = self.args("uop")
        with patch.object(epntool, "backend", return_value=usb), \
                patch.object(epntool, "ensure_fel", new_callable=AsyncMock), \
                patch.object(usb, "bridge_present", return_value=True), \
                patch.object(epntool.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "已发现 uopbridge"):
                asyncio.run(epntool.load_bridge(args, self.images / "uopbridge/bridge-n0.5.bin"))
        run.assert_not_called()

    def test_uop_uses_the_buildroot_bridge(self):
        self.assertEqual(epntool.bridge_image(self.args("uop")), self.images / "uopbridge/bridge-n0.5.bin")

    def test_scrub_only_when_requested(self):
        options, _ = epntool.flash_options(self.args("flash", "--scrub"), self.images, epntool.backend("flash"))
        self.assertTrue(options.scrub)

    def test_flash_bootloader_default_and_opt_out(self):
        usb = epntool.backend("flash")
        bootloader = self.images / "esp/bootloader.bin"
        options, _ = epntool.flash_options(self.args("flash"), self.images, usb)
        self.assertEqual(options.esp_bootloader, bootloader)
        self.assertIn("--bootloader", usb.esp_command(options))
        bootloader.unlink()
        options, _ = epntool.flash_options(self.args("flash", "--no-bmc-bl"), self.images, usb)
        self.assertTrue(options.esp)
        self.assertIsNone(options.esp_bootloader)
        self.assertNotIn("--bootloader", usb.esp_command(options))

    def test_missing_bmc_aborts_before_fel(self):
        (self.images / "esp/epass_bmc.bin").unlink()
        with patch.object(epntool, "ensure_fel", new_callable=AsyncMock) as ensure:
            with self.assertRaises(ValueError):
                asyncio.run(epntool.flash(self.args("flash")))
        ensure.assert_not_awaited()

    def test_full_ota_targets(self):
        options = epntool.ota_options(self.args("ota-ble"), self.images, epntool.backend("ota"))
        self.assertEqual([item.split("=", 1)[0] for item in options.extra_images],
                         ["bmc", "uboot", "boot", "rootfs", "touch"])

    def test_only_bmc_needs_no_system_images(self):
        for name in ("u-boot.itb", "boot.itb", "rootfs.ubi", "ch32-touch.bin"):
            (self.images / name).unlink()
        args = self.args("ota-ble", "--no-uboot", "--no-boot", "--no-rootfs", "--no-touch")
        options = epntool.ota_options(args, self.images, epntool.backend("ota"))
        self.assertEqual(len(options.extra_images), 1)
        self.assertTrue(options.extra_images[0].startswith("bmc="))
        self.assertTrue(options.boot)

    def test_no_reboot_is_separate_from_boot_partition(self):
        options = epntool.ota_options(self.args("ota-ble", "--no-reboot"), self.images, epntool.backend("ota"))
        self.assertFalse(options.boot)
        self.assertTrue(any(item.startswith("boot=") for item in options.extra_images))

    def test_flash_routes_keep_the_same_usb_port(self):
        from epntool_device import verify_system

        usb = epntool.backend("flash")
        port = self.root / "7-1.4"
        port.mkdir()
        for initial, waits, expected in (
            ((port, True), [None] * 5, ["request", "nand", "bridge", "peripherals", "verify"]),
            ((port, False), [None] * 3, ["nand", "bridge", "peripherals"]),
            (None, [None] * 3, ["fel", "nand", "bridge", "peripherals"]),
            (None, [None, TimeoutError(), None, None], ["fel", "nand", "fel", "bridge", "peripherals"]),
        ):
            with self.subTest(initial=initial, expected=expected), contextlib.ExitStack() as stack:
                order = Mock()
                targets = [initial, (port, False), (port, False)]
                if initial is None:
                    targets.append((port, False))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(patch.object(epntool, "backend", return_value=usb))
                stack.enter_context(patch.object(epntool, "need_tools"))
                stack.enter_context(patch.object(epntool.importlib.util, "find_spec", return_value=True))
                stack.enter_context(patch.object(epntool, "flash_target", side_effect=targets))
                stack.enter_context(patch.object(epntool, "wait_flash_usb", side_effect=waits))
                stack.enter_context(patch.object(epntool, "ensure_fel", side_effect=order.fel))
                stack.enter_context(patch.object(epntool, "inject_bridge", side_effect=order.bridge))
                stack.enter_context(patch.object(epntool, "wait_flash_cdc", return_value="/dev/ttyACM9"))
                stack.enter_context(patch.object(usb, "bridge_device", return_value=port))
                stack.enter_context(patch.object(usb, "request_rescue_fel", side_effect=order.request))
                stack.enter_context(patch.object(usb, "flash_usb", side_effect=order.nand))
                stack.enter_context(patch.object(usb, "flash_peripherals", side_effect=order.peripherals))
                verify = stack.enter_context(patch("epntool_device.verify_system", spec=verify_system,
                                                   side_effect=order.verify))
                asyncio.run(epntool.flash(self.args("flash")))
                self.assertEqual([call[0] for call in order.mock_calls], expected)
                self.assertEqual(order.nand.call_args.args[0].usb_location, port.name)
                self.assertEqual(order.peripherals.call_args.args[0].esp_port, "/dev/ttyACM9")
                if initial == (port, True):
                    self.assertEqual(verify.call_args.args[0].usb_port, port)
                    self.assertTrue(verify.call_args.kwargs["boot_ready"])

    def test_rescue_is_a_flash_alias(self):
        self.assertEqual(self.args("rescue", "--no-bmc-bl"), self.args("flash", "--no-bmc-bl"))

    def test_flash_waits_for_usb_permissions_after_enumeration(self):
        usb = epntool.backend("flash")
        port = self.root / "7-1.4"
        with patch.object(usb, "usb_id", return_value=usb.BRIDGE_USB_ID), \
                patch.object(usb, "usb_accessible", side_effect=[False, True]) as accessible, \
                patch.object(epntool.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(epntool.wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "bridge", 2))
        self.assertEqual(accessible.call_count, 2)
        sleep.assert_awaited_once()

    def test_no_targets_rejected(self):
        args = self.args("ota-ble", "--no-uboot", "--no-boot", "--no-rootfs", "--no-touch", "--no-bmc")
        with self.assertRaises(ValueError):
            epntool.ota_options(args, self.images, epntool.backend("ota"))

    def test_dry_runs_never_scan_or_connect(self):
        self._write_sync_targets()
        for command in (("flash",), ("ota-ble",), ("ota-wifi", "--ap"), ("sync-apps",)):
            with self.subTest(command=command), patch.object(epntool, "ble_api") as api:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(epntool.main([*command, "--dry-run"]), 0)
                api.assert_not_called()

    def test_wifi_route_and_psk_validation(self):
        module = epntool.backend("ota")
        args = self.args("ota-wifi", "--ssid", "example", "--psk", "12345678")
        options = epntool.ota_options(args, self.images, module)
        self.assertEqual(options.wifi_sta, "example")
        args.psk = "short"
        with self.assertRaises(ValueError):
            epntool.ota_options(args, self.images, module)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            epntool.main(["ota-wifi", "--ap", "--psk", "12345678"])

    def test_usb_forwards_every_argument_and_status(self):
        with patch.object(epntool, "need_tools"), patch.object(epntool.subprocess, "call", return_value=7) as call:
            self.assertEqual(epntool.main(["usb", "--serial", "ABC", "exec", "--", "echo", "a b"]), 7)
        call.assert_called_once_with(["usbaiohost", "--serial", "ABC", "exec", "--", "echo", "a b"])

    def test_usb_wifi_ota_provisions_then_uses_http_without_ble(self):
        module = epntool.backend("ota")
        info = {"state": "ready", "url": "http://192.0.2.1", "token": "secret", "mode": "sta"}
        with patch.object(epntool, "backend", return_value=module), patch("epntool_device.provision_usb", return_value=info), patch.object(module.client, "run", new_callable=AsyncMock) as run, patch.object(epntool, "select_device", new_callable=AsyncMock) as select_device:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                asyncio.run(epntool.ota(self.args("ota-wifi", "--via", "usb", "--ssid", "network", "--psk", "12345678")))
        select_device.assert_not_awaited()
        options = run.await_args.args[0]
        self.assertEqual((options.url, options.token), (info["url"], "secret"))
        self.assertIsNone(options.wifi_sta)
        self.assertFalse(options.wifi_ap)
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("12345678", output.getvalue())

    def _write_sync_targets(self):
        target = self.root / "output/target"
        files = {
            "usr/bin/srgnvdec_play": b"play",
            "root/app_360": b"app360",
            "root/app_720": b"app720",
            "usr/sbin/usb_aio_handler": b"handler",
            "usr/sbin/usbaioctl": b"ctl",
            "app/quick_start/quick_start": b"qs",
            "app/snake/snake": b"snake",
        }
        for relative, data in files.items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755)
        (target / "root/res/ui.bin").parent.mkdir(parents=True, exist_ok=True)
        (target / "root/res/ui.bin").write_bytes(b"res")
        (target / "app/quick_start/appconfig.json").write_text("{}")

    def test_sync_apps_dry_run_lists_hardcoded_packages(self):
        self._write_sync_targets()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(epntool.main(["sync-apps", "--dry-run"]), 0)
        text = output.getvalue()
        self.assertIn("srgnvdec", text)
        self.assertIn("epass_drm_app", text)
        self.assertIn("epass_applications", text)
        self.assertIn("usb_aio_handler", text)
        self.assertIn("make epass_applications-rebuild", text)
        self.assertIn("cp ", text)
        self.assertIn("/app/", text)

    def test_sync_apps_only_app_filters_uploads(self):
        self._write_sync_targets()
        packages, filters = epntool.resolve_sync_packages(["quick_start"])
        self.assertEqual([package["name"] for package in packages], ["epass_applications"])
        self.assertEqual(filters["epass_applications"], {"quick_start"})
        uploads = epntool.collect_sync_uploads(self.root, packages[0], filters["epass_applications"])
        self.assertEqual([(action, local.name, remote) for action, local, remote in uploads],
                         [("cp", "quick_start", "/app/")])

    def test_sync_apps_rebuilds_then_uploads(self):
        self._write_sync_targets()
        calls = []

        def run(command, **keywords):
            calls.append((list(command), keywords.get("env")))
            return Mock(returncode=0)

        with patch.dict(os.environ, {"CXX": "no"}, clear=False), patch.object(epntool, "need_tools"), patch.object(epntool.subprocess, "run", side_effect=run):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(epntool.main(["sync-apps", "--only", "epass_drm_app", "--serial", "ABC"]), 0)
        self.assertEqual(calls[0][0], ["make", "epass_drm_app-rebuild"])
        self.assertNotIn("CXX", calls[0][1])
        uploaded = [command for command, _ in calls[1:]]
        self.assertEqual(uploaded[0][:4], ["usbaiohost", "--serial", "ABC", "put"])
        self.assertIn("/root/app_360", uploaded[0])
        self.assertEqual(uploaded[2], ["usbaiohost", "--serial", "ABC", "cp", "-r",
                                       str(self.root / "output/target/root/res"), "/root/"])


class BleTest(unittest.IsolatedAsyncioTestCase):
    async def test_fel_already_present_avoids_ble(self):
        args = epntool.parser().parse_args(["flash"])
        with patch.object(epntool, "fel_present", return_value=True), patch.object(epntool, "select_device", new_callable=AsyncMock) as select_device:
            with contextlib.redirect_stdout(io.StringIO()):
                await epntool.ensure_fel(args)
        select_device.assert_not_awaited()

    async def test_selection_even_for_single_device(self):
        args = epntool.parser().parse_args(["info"])
        device = Mock(address="AA:BB", name="EPASS-BMC")
        advert = Mock(local_name="EPASS-BMC", rssi=-40)
        with patch.object(epntool.sys.stdin, "isatty", return_value=True), patch.object(epntool, "discover", new_callable=AsyncMock, return_value=[(device, advert)]), patch("builtins.input", return_value="1") as choose:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(await epntool.select_device(args), "AA:BB")
        choose.assert_called_once()

    async def test_explicit_mac_does_not_scan(self):
        args = epntool.parser().parse_args(["info", "--mac", "AA:BB"])
        with patch.object(epntool, "discover", new_callable=AsyncMock) as scan:
            self.assertEqual(await epntool.select_device(args), "AA:BB")
        scan.assert_not_awaited()

    async def test_noninteractive_requires_mac(self):
        with patch.object(epntool.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(ValueError, "--mac"):
                await epntool.select_device(epntool.parser().parse_args(["info"]))

    async def test_control_rejects_device_error(self):
        client = Mock(write_gatt_char=AsyncMock(), read_gatt_char=AsyncMock(return_value=b"ERROR refused"))
        with self.assertRaisesRegex(RuntimeError, "refused"):
            await epntool.control(client, "fel")


if __name__ == "__main__":
    unittest.main()
