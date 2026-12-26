import asyncio
import contextlib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "flasher/tests"))
from firmware_fixtures import boot_fit, esp_firmware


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
        srgnboot = bytearray(2048)
        struct.pack_into("<I8sII", srgnboot, 0, 0x0600006f, b"eGON.BT0", 0x5f0a6c39, len(srgnboot))
        struct.pack_into("<4sIII", srgnboot, 0x30, b"SC8L", len(srgnboot), 0x1e000, 0)
        struct.pack_into("<I", srgnboot, 12, sum(struct.unpack("<512I", srgnboot)) & 0xffffffff)
        logo = gzip.compress(struct.pack("<I", 0xff000000) * 256 + bytes(480 * 480), mtime=0)
        files = {"boot.itb": boot_fit(), "rootfs.ubi": bytes(128 << 10),
                 "srgnboot.bin": srgnboot, "boot-logo.c8.gz": logo,
                 "opensbi.itb": struct.pack(">II", 0xd00dfeed, 40) + b"ePass Next OpenSBI\0".ljust(32, b"\0"),
                 "ch32-touch.bin": b"WCH!"}
        for name, data in files.items():
            (self.images / name).write_bytes(data)
        (self.images / "esp").mkdir()
        (self.images / "esp/epass_bmc.bin").write_bytes(esp_firmware())
        (self.images / "esp/bootloader.bin").write_bytes(esp_firmware(True))

        (self.images / "uopbridge").mkdir()
        (self.images / "uopbridge/bridge-srgncity.bin").write_bytes(b"bridge")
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
        self.assertFalse(options.esp)
        self.assertEqual(options.boot_logo, self.images / "boot-logo.c8.gz")
        self.assertIsNone(options.esp_image)
        self.assertIsNone(options.esp_bootloader)
        self.assertFalse(options.wipe or options.scrub)
        self.assertEqual(options.dfu_speed, "hs")
        self.assertEqual(options.bridge_bin.name, "bridge-srgncity.bin")
        self.assertFalse(hasattr(options, "openocd"))

    def test_model_checked_before_flash_and_not_part_of_plain_updates(self):
        usb = epntool.backend("flash")
        options, _ = epntool.flash_options(self.args("flash", "--bmc"), self.images, usb)
        self.assertIsNone(options.initial_model)
        with self.assertRaisesRegex(ValueError, "型号"):
            epntool.flash_options(self.args("flash", "--model", "bad\nplatform=other"), self.images, usb)
        args = self.args("flash", "--via", "usb", "--bmc", "--no-bmc-bl", "--model", "ArkEPassNext R0.6")
        options, _ = epntool.flash_options(args, self.images, usb)
        self.assertIsNone(options.initial_model)
        self.assertFalse(options.factory or options.scrub or options.wipe)
        self.assertNotIn("--initial-model", " ".join(usb.esp_command(options)))

    def test_dfu_speed_mailbox(self):
        usb = epntool.backend("flash")
        for args, flags in [((), 0), (("--dfu-speed", "hs"), 0),
                            (("--dfu-speed", "fs"), 4), (("--dfu-speed", "fs", "--wipe"), 5),
                            (("--dfu-speed", "fs", "--scrub"), 7)]:
            with self.subTest(args=args):
                options, stages = epntool.flash_options(self.args("flash", *args), self.images, usb)
                self.assertEqual(stages, usb.DFU_STAGES)
                mailbox = self.images / "mailbox.bin"
                usb.make_mailbox(usb.BOOT_TYPE_NAND, usb.mailbox_flags(options), mailbox,
                                 self.images, stages)
                self.assertEqual(mailbox.read_bytes(), b"Mostima_\x01" + bytes([flags]) +
                                 b"UI" + struct.pack("<3I", 40, len(boot_fit()), 128 << 10))

    def test_no_standalone_touch(self):
        for cmd in ("flash","ota-ble"):
            with self.assertRaises(SystemExit):
                self.args(cmd, "--touch")

    def test_partial_and_opt_out_preserve_logo_without_release_asset(self):
        usb = epntool.backend("flash")
        (self.images / "boot-logo.c8.gz").unlink()
        for flags, targets in ((["--only", "boot"], [("boot", "boot.itb")]),
                               (["--no-logo"], usb.DFU_STAGES)):
            with self.subTest(flags=flags):
                options, stages = epntool.flash_options(self.args("flash", *flags), self.images, usb)
                self.assertEqual(stages, targets)
                self.assertIsNone(options.boot_logo)
                self.assertIsNone(options.esp_port)
        with self.assertRaisesRegex(ValueError, "--only logo"):
            epntool.flash_options(self.args("flash", "--only", "logo", "--no-logo"), self.images, usb)

    def test_unusable_release_logo_aborts_before_device_access(self):
        logo = self.images / "boot-logo.c8.gz"
        for data in (None, gzip.compress(b"invalid palette and pixels")):
            with self.subTest(missing=data is None):
                if data is None:
                    logo.unlink()
                else:
                    logo.write_bytes(data)
                with patch.object(epntool, "flash_target") as probe, \
                        patch.object(epntool, "ensure_fel", new_callable=AsyncMock) as start, \
                        self.assertRaises(ValueError):
                    asyncio.run(epntool.flash(self.args("flash")))
                probe.assert_not_called()
                start.assert_not_awaited()

    def test_usb_bmc_only_without_bootloader_preserves_other_targets(self):
        usb = epntool.backend("flash")
        for name in ("opensbi.itb", "boot.itb", "rootfs.ubi", "srgnboot.bin",
                     "boot-logo.c8.gz", "esp/bootloader.bin", "ch32-touch.bin"):
            (self.images / name).unlink()
        args = self.args("flash", "--via", "usb", "--only", "bmc", "--no-bmc-bl")
        options, stages = epntool.flash_options(args, self.images, usb)
        self.assertEqual(stages, [])
        self.assertTrue(options.esp)
        self.assertEqual(options.esp_image, self.images / "esp/epass_bmc.bin")
        self.assertFalse(options.system or options.boot_logo or options.esp_bootloader)
        self.assertFalse(options.factory or options.scrub or options.wipe)
        self.assertNotIn("--clear-ota-pending", usb.esp_command(options))
        with contextlib.redirect_stdout(io.StringIO()), patch.object(epntool, "flash_target") as probe:
            asyncio.run(epntool.flash(self.args("flash", "--via", "usb", "--only", "bmc",
                                               "--no-bmc-bl", "--dry-run")))
            probe.assert_not_called()

    def test_large_slot_is_confirmed_before_requesting_fel(self):
        for text, ok in [("",False),("bmc_layout=1\nbmc_slot_size=1572864",False),
                         ("bmc_layout=2\nbmc_slot_size=1966080",True),
                         ("bmc_layout=2\nbmc_slot_size=1966080\nbmc_layout=2",False)]:
            with self.subTest(text=text), patch("epntool_device.UsbSession") as connection:
                session=connection.return_value.__enter__.return_value
                session.client.devinfo.return_value={"platform":"srgncity", "arch":"riscv64"}
                session.command.return_value=text
                args=self.args("flash","--bmc")
                args.large_bmc=True
                if ok:
                    epntool.request_usb_fel(args)
                    session.execute.assert_called_once_with("fel")
                else:
                    with self.assertRaises(RuntimeError):
                        epntool.request_usb_fel(args)
                    session.execute.assert_not_called()

    def test_large_combo_from_fel_stops_before_nand(self):
        usb = epntool.backend("flash")
        app = esp_firmware(marker=b"EPN-LAY2").ljust(0x180001, b"\xff")
        (self.images / "esp/epass_bmc.bin").write_bytes(app)
        with patch.object(epntool, "backend", return_value=usb), patch.object(epntool, "need_tools"), \
                patch.object(epntool, "flash_target", return_value=(self.root/"1-2", False)), \
                patch.object(epntool.importlib.util, "find_spec", return_value=object()), \
                patch.object(usb, "flash_usb") as nand, self.assertRaisesRegex(RuntimeError, "容量"):
            asyncio.run(epntool.flash(self.args("flash", "--bmc")))
        nand.assert_not_called()

    def test_only_bmc_target_combinations(self):
        usb = epntool.backend("flash")
        for targets in (("bmc",), ("boot", "bmc"), ("bmc", "logo")):
            with self.subTest(targets=targets):
                options, stages = epntool.flash_options(self.args("flash", "--only", *targets), self.images, usb)
                self.assertEqual(stages, [("boot", "boot.itb")] if "boot" in targets else [])
                options.usb_location = "1-2"
                command = usb.esp_command(options)
                self.assertNotIn("--clear-ota-pending", command)
                self.assertIn("--usb-location", command)
                self.assertEqual(bool(options.boot_logo), "logo" in targets)
                self.assertEqual(options.esp_bootloader, self.images / "esp/bootloader.bin")
                self.assertTrue(options.esp)
        for flag in ("--no-bmc", "--wipe", "--scrub", "--factory"):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                epntool.flash_options(self.args("flash", "--only", "bmc", flag), self.images, usb)

    def test_rebuild_during_fel_or_wifi_keeps_verified_bytes(self):
        image = self.images / "boot.itb"
        original = image.read_bytes()
        changed = bytearray(original)
        changed[(1 << 20) - 1] ^= 1  # Same length, still a valid boot FIT.
        records = {name: {"sha256": hashlib.sha256((self.images / name).read_bytes()).hexdigest()}
                   for name in ("boot.itb", "srgnboot.bin")}
        manifest = {"board": "epass-next", "platform": "srgncity", "artifacts": records}
        (self.images / "release-manifest.json").write_text(json.dumps(manifest))
        usb = epntool.backend("flash")
        port = self.root / "1-1"

        def dfu(options, stages):
            self.assertEqual(image.read_bytes(), changed)
            self.assertNotEqual(options.images, self.images)
            self.assertEqual((options.images / stages[0][1]).read_bytes(), original)

        with patch.object(epntool, "backend", return_value=usb), patch.object(epntool, "need_tools"), \
                patch.object(epntool, "flash_target", return_value=(port, False)), \
                patch.object(epntool, "wait_flash_usb", side_effect=lambda *args: image.write_bytes(changed)), \
                patch.object(usb, "flash_usb", side_effect=dfu) as write, patch.object(usb, "finish_fel"):
            asyncio.run(epntool.flash(self.args("flash", "--only", "boot")))
            write.assert_called_once()
            self.assertFalse(write.call_args.args[0].images.exists())
            with self.assertRaisesRegex(ValueError, "发布清单"):
                asyncio.run(epntool.flash(self.args("flash", "--only", "boot")))
            write.assert_called_once()

        image.write_bytes(original)
        ota = epntool.backend("ota")
        info = dict(mode="ap", url="http://192.0.2.1", token="fixture")
        with patch.object(epntool, "backend", return_value=ota), \
                patch("epntool_device.provision_usb", return_value=info), \
                patch("builtins.input", side_effect=lambda _: image.write_bytes(changed)), \
                patch.object(ota.client, "update_transaction") as transfer:
            args = self.args("ota-wifi", "--via", "usb", "--ap", "--no-rootfs")
            asyncio.run(epntool.ota(args))
            self.assertEqual(image.read_bytes(), changed)
            self.assertEqual(transfer.await_args.args[2], [(original, 1)])
            with self.assertRaisesRegex(ValueError, "发布清单"):
                asyncio.run(epntool.ota(args))
            transfer.assert_awaited_once()

    def test_only_logo_from_gear_skips_dfu_and_waits_for_enumeration(self):
        usb = epntool.backend("flash")
        for name in ("boot.itb", "opensbi.itb", "rootfs.ubi",
                     "esp/epass_bmc.bin", "esp/bootloader.bin", "ch32-touch.bin"):
            (self.images / name).unlink()
        port = self.root / "7-1.4"
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(epntool, "backend", return_value=usb))
            stack.enter_context(patch.object(epntool.importlib.util, "find_spec", return_value=True))
            stack.enter_context(patch.object(epntool, "flash_target", return_value=(port, True)))
            stack.enter_context(patch.object(epntool, "wait_flash_usb", new_callable=AsyncMock))
            stack.enter_context(patch.object(epntool, "wait_flash_cdc", return_value="/dev/ttyACM9"))
            stack.enter_context(patch.object(usb, "bridge_device", return_value=port))
            inject = stack.enter_context(patch.object(epntool, "inject_bridge", new_callable=AsyncMock))
            gear_to_fel = stack.enter_context(patch.object(usb, "request_rescue_fel"))
            dfu = stack.enter_context(patch.object(usb, "flash_usb"))
            tools = stack.enter_context(patch.object(epntool, "need_tools"))
            write = stack.enter_context(patch.object(usb, "flash_peripherals"))
            finish = stack.enter_context(patch.object(usb, "finish_fel"))
            verify = stack.enter_context(patch("epntool_device.verify_system"))
            asyncio.run(epntool.flash(self.args("flash", "--only", "logo")))
        dfu.assert_not_called()
        gear_to_fel.assert_not_called()
        inject.assert_not_awaited()
        self.assertNotIn("dfu-util", tools.call_args.args)
        write.assert_called_once()
        options = write.call_args.args[0]
        self.assertEqual(options.boot_logo, options.images / "boot-logo.c8.gz")
        self.assertFalse(options.system or options.esp)
        self.assertEqual(options.esp_port, "/dev/ttyACM9")
        self.assertNotIn("--clear-ota-pending", usb.esp_command(options))
        finish.assert_called_once_with(port, options.images, 120, options.images / "uopbridge/bridge-srgncity.bin",
                                       nand_recovery=False)
        verify.assert_not_called()

    def test_system_only_returns_to_app_without_touching_peripherals(self):
        usb = epntool.backend("flash")
        port = self.root / "7-1.4"
        port.mkdir()
        (self.images / "esp/epass_bmc.bin").unlink()
        (self.images / "esp/bootloader.bin").unlink()
        (self.images / "ch32-touch.bin").unlink()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(epntool, "backend", return_value=usb))
            stack.enter_context(patch.object(epntool, "need_tools"))
            stack.enter_context(patch.object(epntool, "flash_target", return_value=(port, False)))
            stack.enter_context(patch.object(epntool, "wait_flash_usb", new_callable=AsyncMock))
            nand = stack.enter_context(patch.object(usb, "flash_usb"))
            finish = stack.enter_context(patch.object(usb, "finish_fel", create=True))
            peripherals = stack.enter_context(patch.object(usb, "flash_peripherals"))
            verify = stack.enter_context(patch("epntool_device.verify_system"))
            asyncio.run(epntool.flash(self.args("flash", "--only", "boot")))
            options = nand.call_args.args[0]
            self.assertEqual(nand.call_args.args[1], [("boot", "boot.itb")])
            finish.assert_called_once_with(port, options.images, 120, options.images / "uopbridge/bridge-srgncity.bin",
                                           nand_recovery=False)
            verify.assert_not_called()
            peripherals.assert_not_called()

    def test_nand_only_recovery_requires_successful_dfu_and_bridge(self):
        usb = epntool.backend("flash")
        port = self.root / "7-1.4"
        (self.images / "uopbridge/bridge-srgncity.bin").write_bytes(bytes(12) + usb.BRIDGE_TAG + bytes(24))
        with patch.object(epntool, "backend", return_value=usb), patch.object(epntool, "need_tools"), \
                patch.object(epntool, "flash_target", return_value=(port, False)), \
                patch.object(epntool, "wait_flash_usb", new_callable=AsyncMock), \
                patch.object(usb, "flash_usb", side_effect=[RuntimeError("DFU failed"), port, port]), \
                patch.object(usb, "wait_ram_bridge", return_value=True) as wait, \
                patch.object(usb, "finish_fel") as finish, patch.object(usb, "flash_peripherals") as write:
            with self.assertRaisesRegex(RuntimeError, "DFU failed"):
                asyncio.run(epntool.flash(self.args("flash", "--only", "boot")))
            wait.assert_not_called()
            finish.assert_not_called()
            asyncio.run(epntool.flash(self.args("flash", "--only", "boot")))
            self.assertFalse(finish.call_args.kwargs["nand_recovery"])
            asyncio.run(epntool.flash(self.args("flash", "--no-logo")))
            self.assertTrue(finish.call_args.kwargs["nand_recovery"])
            write.assert_not_called()

    def test_fel_injection_rejects_already_present_bridge(self):
        usb = epntool.backend("flash")
        args = self.args("uop")
        with patch.object(epntool, "backend", return_value=usb), \
                patch.object(epntool, "ensure_fel", new_callable=AsyncMock), \
                patch.object(usb, "bridge_present", return_value=True), \
                patch.object(epntool.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "已发现 uopbridge"):
                asyncio.run(epntool.load_bridge(args, self.images / "uopbridge/bridge-srgncity.bin"))
        run.assert_not_called()

    def test_fel_injection_pins_chip_generation_and_return_port(self):
        port = self.root / "1-1"
        for failure in ("chip", "generation", "bridge", None):
            with self.subTest(failure=failure):
                usb = Mock(SPL_ADDR=0x20000)
                usb.bridge_present.return_value = False
                usb.wait_for_fel.return_value = (port, "12")
                if failure == "chip":
                    usb.wait_for_fel.side_effect = RuntimeError("chip")
                if failure == "generation":
                    usb.check_fel.side_effect = RuntimeError("generation")
                usb.bridge_device.return_value = self.root / "1-2" if failure == "bridge" else port
                with patch.object(epntool.subprocess, "run") as run:
                    operation = epntool.inject_bridge(usb, self.images / "bridge", 3, port)
                    if failure:
                        with self.assertRaises(RuntimeError):
                            asyncio.run(operation)
                    else:
                        asyncio.run(operation)
                    usb.wait_for_fel.assert_called_once_with(3, port)
                    if failure != "chip":
                        usb.check_fel.assert_called_once_with(port, "12")
                    self.assertEqual([c.args[0][1] for c in run.call_args_list],
                                     [] if failure == "chip" else ["write"] if failure == "generation"
                                     else ["write", "exec"])

    def test_uop_uses_the_buildroot_bridge(self):
        self.assertEqual(epntool.bridge_image(self.args("uop")), self.images / "uopbridge/bridge-srgncity.bin")

    def test_scrub_only_when_requested(self):
        options, _ = epntool.flash_options(self.args("flash", "--scrub"), self.images, epntool.backend("flash"))
        self.assertTrue(options.scrub)

    def test_factory_rejects_partial_updates_before_usb(self):
        usb = epntool.backend("flash")
        for flags in (("--only", "boot"), ("--no-logo",), ("--no-bmc",), ("--no-bmc-bl",)):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "--factory"):
                epntool.flash_options(self.args("flash", "--factory", *flags), self.images, usb)

    def test_factory_preflights_touch_and_initial_esp_layout(self):
        with patch.object(epntool, "flash_target") as target:
            with self.assertRaisesRegex(FileNotFoundError, "partition-table.bin"):
                asyncio.run(epntool.flash(self.args("flash", "--factory")))
            (self.images / "ch32-touch.bin").unlink()
            with self.assertRaisesRegex(ValueError, "ch32-touch.bin"):
                asyncio.run(epntool.flash(self.args("flash", "--factory")))
            target.assert_not_called()

    def test_flash_bootloader_default_and_opt_out(self):
        usb = epntool.backend("flash")
        bootloader = self.images / "esp/bootloader.bin"
        options, _ = epntool.flash_options(self.args("flash", "--bmc"), self.images, usb)
        self.assertEqual(options.esp_bootloader, bootloader)
        self.assertIn("--bootloader", usb.esp_command(options))
        bootloader.unlink()
        options, _ = epntool.flash_options(self.args("flash", "--bmc", "--no-bmc-bl"), self.images, usb)
        self.assertTrue(options.esp)
        self.assertIsNone(options.esp_bootloader)
        self.assertNotIn("--bootloader", usb.esp_command(options))

    def test_missing_bmc_aborts_before_fel(self):
        (self.images / "esp/epass_bmc.bin").unlink()
        with patch.object(epntool, "ensure_fel", new_callable=AsyncMock) as ensure:
            with self.assertRaises(ValueError):
                asyncio.run(epntool.flash(self.args("flash", "--bmc")))
        ensure.assert_not_awaited()

    def test_full_ota_targets(self):
        options = epntool.ota_options(self.args("ota-ble"), self.images, epntool.backend("ota"))
        self.assertEqual([item.split("=", 1)[0] for item in options.extra_images],
                         ["boot", "rootfs"])
        args = self.args("ota-ble", "--bmc", "--opensbi")
        options = epntool.ota_options(args, self.images, epntool.backend("ota"))
        self.assertEqual([item.split("=", 1)[0] for item in options.extra_images],
                         ["bmc", "opensbi", "boot", "rootfs"])

    def test_only_bmc_needs_no_system_images(self):
        for name in ("boot.itb", "rootfs.ubi", "ch32-touch.bin"):
            (self.images / name).unlink()
        args = self.args("ota-ble", "--bmc", "--no-boot", "--no-rootfs")
        options = epntool.ota_options(args, self.images, epntool.backend("ota"))
        self.assertEqual(len(options.extra_images), 1)
        self.assertTrue(options.extra_images[0].startswith("bmc="))
        self.assertTrue(options.boot)

    def test_no_reboot_is_separate_from_boot_partition(self):
        options = epntool.ota_options(self.args("ota-ble", "--no-reboot"), self.images, epntool.backend("ota"))
        self.assertFalse(options.boot)
        self.assertTrue(any(item.startswith("boot=") for item in options.extra_images))

    def test_flash_pins_app_port_before_requesting_fel(self):
        usb = epntool.backend("flash")
        ports = self.root / "devices"
        ports.mkdir()
        a, b = ports / "1-1", ports / "1-2"
        for port, serial in ((a, "A"), (b, "B")):
            port.mkdir()
            (port / "serial").write_text(serial)
        for active in ((a,), (b,), (a, b)):
            with self.subTest(active=active), contextlib.ExitStack() as stack:
                modes = {a: usb.APP_USB_ID, b: usb.APP_USB_ID}
                def request(args):
                    self.assertEqual((args.serial, args.usb_port), ("A", a))
                    modes.clear()
                    modes.update(dict.fromkeys(active, usb.FEL_USB_ID))

                stack.enter_context(patch.object(epntool, "backend", return_value=usb))
                stack.enter_context(patch.object(epntool, "need_tools"))
                stack.enter_context(patch.object(epntool, "fel_present", return_value=True))
                stack.enter_context(patch.object(epntool, "request_usb_fel", side_effect=request))
                stack.enter_context(patch.object(usb, "USB_DEVICES", ports))
                stack.enter_context(patch.object(usb, "usb_id", side_effect=modes.get))
                stack.enter_context(patch.object(usb, "usb_accessible", return_value=True))
                stack.enter_context(patch.object(usb, "finish_fel"))
                nand = stack.enter_context(patch.object(usb, "flash_usb"))
                args = self.args("flash", "--via", "usb", "--serial", "A", "--only", "rootfs",
                                 "--timeout", "0.1")
                if active == (a,):
                    asyncio.run(epntool.flash(args))
                    self.assertEqual(nand.call_args.args[0].usb_location, a.name)
                else:
                    with self.assertRaises((RuntimeError, TimeoutError)):
                        asyncio.run(epntool.flash(args))
                    nand.assert_not_called()

    def test_flash_routes_keep_the_same_usb_port(self):
        usb = epntool.backend("flash")
        port = self.root / "7-1.4"
        port.mkdir()
        for initial, waits, flags, expected in (
            ((port, True), [None] * 4, ("--bmc",), ["request", "nand", "bridge", "peripherals", "finish"]),
            ((port, True), [None] * 3, ("--manual-fel",), ["nand", "bridge", "peripherals", "finish"]),
            ((port, False), [None] * 3, (), ["nand", "bridge", "peripherals", "finish"]),
            (None, [None] * 3, (), ["fel", "nand", "bridge", "peripherals", "finish"]),
            (None, [None, TimeoutError(), None, None], (), ["fel", "nand", "fel", "bridge", "peripherals", "finish"]),
        ):
            with self.subTest(initial=initial, flags=flags, expected=expected), contextlib.ExitStack() as stack:
                order = Mock()
                targets = [initial, (port, False), (port, False)]
                if initial is None:
                    targets.append((port, False))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(patch.object(epntool, "backend", return_value=usb))
                stack.enter_context(patch.object(epntool, "need_tools"))
                stack.enter_context(patch.object(epntool.importlib.util, "find_spec", return_value=True))
                stack.enter_context(patch.object(epntool, "flash_target", side_effect=targets))
                wait_usb = stack.enter_context(patch.object(epntool, "wait_flash_usb", side_effect=waits))
                stack.enter_context(patch.object(epntool, "ensure_fel", side_effect=order.fel))
                stack.enter_context(patch.object(epntool, "inject_bridge", side_effect=order.bridge))
                stack.enter_context(patch.object(epntool, "wait_flash_cdc", return_value="/dev/ttyACM9"))
                stack.enter_context(patch.object(usb, "bridge_device", return_value=port))
                stack.enter_context(patch.object(usb, "request_rescue_fel", side_effect=order.request))
                stack.enter_context(patch.object(usb, "flash_usb", side_effect=order.nand))
                stack.enter_context(patch.object(usb, "flash_peripherals", side_effect=order.peripherals))
                stack.enter_context(patch.object(usb, "finish_fel", side_effect=order.finish))
                asyncio.run(epntool.flash(self.args("flash", *flags)))
                self.assertEqual([call[0] for call in order.mock_calls], expected)
                self.assertEqual(order.nand.call_args.args[0].usb_location, port.name)
                options = order.peripherals.call_args.args[0]
                self.assertEqual(options.esp_port, "/dev/ttyACM9")
                self.assertIn("--clear-ota-pending", usb.esp_command(options))
                self.assertEqual(options.boot_logo, options.images / "boot-logo.c8.gz")
                self.assertEqual(options.esp, "--bmc" in flags)
                self.assertEqual(order.finish.call_args.args[0], port)
                after_dfu = wait_usb.await_args_list[2 if "request" in expected else 1]
                self.assertEqual(after_dfu.kwargs["app_fel"], initial is not None and "--manual-fel" not in flags)

    def test_mixed_update_uses_the_preloaded_bridge_without_a_second_fel(self):
        usb = epntool.backend("flash")
        port = self.root / "1-2"
        port.mkdir()
        (self.images / "uopbridge/bridge-srgncity.bin").write_bytes(bytes(12) + usb.BRIDGE_TAG + bytes(16))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(epntool, "backend", return_value=usb))
            stack.enter_context(patch.object(epntool, "need_tools"))
            stack.enter_context(patch.object(epntool.importlib.util, "find_spec", return_value=True))
            stack.enter_context(patch.object(epntool, "flash_target", return_value=(port, False)))
            wait = stack.enter_context(patch.object(epntool, "wait_flash_usb", new_callable=AsyncMock))
            stack.enter_context(patch.object(epntool, "wait_flash_cdc", return_value="/dev/ttyACM3"))
            inject = stack.enter_context(patch.object(epntool, "inject_bridge", new_callable=AsyncMock))
            stack.enter_context(patch.object(usb, "bridge_device", return_value=port))
            stack.enter_context(patch.object(usb, "flash_usb"))
            stack.enter_context(patch.object(usb, "wait_ram_bridge", return_value=True))
            write = stack.enter_context(patch.object(usb, "flash_peripherals"))
            stack.enter_context(patch.object(usb, "finish_fel"))
            asyncio.run(epntool.flash(self.args("flash", "--via", "usb")))
            self.assertEqual([c.args[2] for c in wait.await_args_list], [usb.FEL_USB_ID, usb.BRIDGE_USB_ID])
            inject.assert_not_called()
            self.assertEqual(write.call_args.args[0].esp_port, "/dev/ttyACM3")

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
        args = self.args("ota-ble", "--no-boot", "--no-rootfs")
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
            self.assertEqual(epntool.main(["usb", "--serial", "ABC", "exec", "--", "echo", "sid", "a b"]), 7)
        call.assert_called_once_with(["usbaiohost", "--serial", "ABC", "exec", "--", "echo", "sid", "a b"])

    def test_usb_sid_prints_d1s_c3_and_touch_ids(self):
        reply = Mock(returncode=0, stdout=" 01234567 89abcdef 00000000 ffffffff\n"
                     "bmc_ble_mac=02:12:34:56:78:9a\ntouch_signature=006206200123456789ABCDEF10325476\n")
        with patch.object(epntool, "need_tools"), patch.object(epntool.subprocess, "run", return_value=reply) as run, \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(epntool.main(["usb", "--serial=ABC", "--timeout", "2000", "sid"]), 0)
        self.assertEqual(run.call_args.args[0][:-1], ["usbaiohost", "--serial=ABC", "--timeout", "2000", "exec"])
        self.assertEqual(stdout.getvalue(), "epass_sid=0123456789abcdef00000000ffffffff\nc3_id=02123456789a\n"
                         "touch_chipid=00620620\ntouch_uid=0123456789abcdef10325476\n")

    def test_sid_reports_unavailable_touch(self):
        reply = Mock(returncode=0, stdout=" 01234567 89abcdef 00000000 ffffffff\n"
                     "bmc_ble_mac=02:12:34:56:78:9a\ntouch_signature=\n")
        with patch.object(epntool, "need_tools"), patch.object(epntool.subprocess, "run", return_value=reply) as run, \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(epntool.main(["sid", "--serial", "ABC"]), 0)
        self.assertEqual(run.call_args.args[0][:-1], ["usbaiohost", "--serial", "ABC", "exec"])
        self.assertTrue(stdout.getvalue().endswith("touch_chipid=unavailable\ntouch_uid=unavailable\n"))

    def test_usb_sid_propagates_error_and_rejects_incomplete_output(self):
        reply = Mock(returncode=7, stdout="")
        with patch.object(epntool, "need_tools"), patch.object(epntool.subprocess, "run", return_value=reply), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(epntool.main(["usb", "sid"]), 7)
            reply.returncode = 0
            reply.stdout = " 01234567 89abcdef 00000000 ffffffff\n"
            with self.assertRaisesRegex(ValueError, "格式无效"):
                epntool.main(["usb", "sid"])
            reply.stdout += "bmc_ble_mac=02:12:34:56:78:9a\ntouch_signature=00620620\n"
            with self.assertRaisesRegex(ValueError, "格式无效"):
                epntool.main(["usb", "sid"])
        self.assertEqual(stdout.getvalue(), "")

    def test_qc_missing_bundle_names_build_target(self):
        with patch.object(epntool, "HERE", self.root), self.assertRaisesRegex(ValueError, "make epass-factory-qc"):
            epntool.main(["qc"])

    def test_qc_forwards_arguments_cwd_and_exit_status_to_bundled_runner(self):
        runner = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
            "sys.exit(7)\n"
        )
        with zipfile.ZipFile(self.root / "epass-srgncity-qc.zip", "w") as bundle:
            bundle.writestr("epass-srgncity-qc/qc.py", runner)
        args = ["--auto", "--no-ble-radio", "--report-dir", "QC reports"]
        os.chdir(self.images)
        with patch.object(epntool, "HERE", self.root):
            self.assertEqual(epntool.main(["qc", *args]), 7)
        self.assertEqual(json.loads((self.images / "args.json").read_text()), args)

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
            "root/app_720": b"app720",
            "usr/sbin/usb_aio_handler": b"handler",
            "usr/sbin/usbaioctl": b"ctl",
            "usr/bin/epass-remote-disp": b"receiver",
            "usr/share/epass-remote-disp/drivers.iso": b"disc",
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
        self.assertIn("make epass-remote-disp-rebuild", text)
        self.assertIn("/usr/share/epass-remote-disp/drivers.iso -> /usr/local/epass-debug/components/display/", text)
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
                         [("cp", "quick_start", "/usr/local/epass-debug/app/")])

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
        uploaded = [command for command, _ in calls[1:] if command[3] != "exec"]
        self.assertEqual(uploaded[0][:4], ["usbaiohost", "--serial", "ABC", "put"])
        self.assertIn("/usr/local/epass-debug/components/drm_app/app_720", uploaded[0])
        self.assertEqual(uploaded[1], ["usbaiohost", "--serial", "ABC", "cp", "-r",
                                       str(self.root / "output/target/root/res"), "/usr/local/epass-debug/components/drm_app/"])


class FelCommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.usb = epntool.backend("flash")
        self.usb.USB_DEVICES = Path(directory.name)

    def device(self, location, usb_id, serial=None):
        port = self.usb.USB_DEVICES / location
        port.mkdir()
        for name, value in zip(("idVendor", "idProduct"), usb_id):
            (port / name).write_text(value)
        if serial:
            (port / "serial").write_text(serial)
        return port

    async def test_fel_routes_and_fallback(self):
        uop = self.device("1-2", self.usb.BRIDGE_USB_ID, self.usb.BRIDGE_SERIAL)
        self.device("1-3", self.usb.APP_USB_ID, "OTHER")
        app = self.device("1-4", self.usb.APP_USB_ID, "TARGET")
        for via, rejected, expected, target in (
            (None, (), ["uop", "usb"], uop),
            (None, ("uop",), ["uop", "app", "usb"], app),
            (None, ("usb",), ["uop", "usb", "app", "usb"], app),
            (None, ("uop", "app"), ["uop", "app", "ble"], None),
            ("uop", (), ["uop", "usb"], uop),
            ("app", (), ["app", "usb"], app),
            ("ble", (), ["ble"], None),
        ):
            with self.subTest(via=via, rejected=rejected), contextlib.ExitStack() as stack:
                order = Mock()
                for route in rejected:
                    getattr(order, route).side_effect = OSError("request rejected")
                if "usb" in rejected:
                    order.usb.side_effect = [TimeoutError("FEL did not enumerate"), None]
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                need_tools = stack.enter_context(patch.object(epntool, "need_tools"))
                stack.enter_context(patch.object(epntool, "backend", return_value=self.usb))
                stack.enter_context(patch.object(self.usb, "request_rescue_fel", side_effect=order.uop))
                stack.enter_context(patch.object(epntool, "request_usb_fel", side_effect=order.app))
                stack.enter_context(patch.object(epntool, "wait_flash_usb", side_effect=order.usb))
                stack.enter_context(patch.object(epntool, "device_command", side_effect=order.ble))
                options = ["--via", via] if via else []
                args = epntool.parser().parse_args(["fel", "--serial", "TARGET", *options])
                self.assertEqual(await epntool.dispatch(args), 0)
                self.assertEqual([call[0] for call in order.mock_calls], expected)
                if target:
                    self.assertEqual(order.usb.call_args.args[1:3], (target, self.usb.FEL_USB_ID))
                if "app" in expected:
                    self.assertEqual(order.app.call_args.args[0].usb_port, app)
                if "ble" in expected:
                    order.ble.assert_called_once_with(args, "fel", lock=via == "ble")
                if via == "ble":
                    need_tools.assert_not_called()

    async def test_missing_usb_routes_fall_back_only_in_auto_mode(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                patch.object(epntool, "backend", return_value=self.usb), \
                patch.object(epntool, "need_tools"), \
                patch.object(epntool, "device_command", side_effect=RuntimeError("BLE unavailable")) as ble:
            args = epntool.parser().parse_args(["fel", "--via", "uop"])
            with self.assertRaisesRegex(RuntimeError, "未发现 uopbridge"):
                await epntool.dispatch(args)
            ble.assert_not_awaited()
            args = epntool.parser().parse_args(["fel"])
            with self.assertRaisesRegex(RuntimeError, "uop: .*；app: .*；ble: BLE unavailable"):
                await epntool.dispatch(args)
            ble.assert_awaited_once()

    async def test_existing_fel_needs_no_control_request(self):
        port = self.device("1-2", self.usb.FEL_USB_ID)
        with patch.object(epntool, "backend", return_value=self.usb), \
                patch.object(epntool, "need_tools"), \
                patch.object(epntool, "wait_flash_usb") as wait, \
                patch.object(self.usb, "bridge_device") as bridge:
            args = epntool.parser().parse_args(["fel"])
            await epntool.dispatch(args)
            wait.assert_awaited_once_with(self.usb, port, self.usb.FEL_USB_ID, "D1s FEL", args.timeout)
            bridge.assert_not_called()

    async def test_usb_boot_uses_the_existing_fel_or_bridge_port(self):
        for usb_id, serial in ((self.usb.FEL_USB_ID, None),
                               (self.usb.BRIDGE_USB_ID, self.usb.BRIDGE_SERIAL)):
            with self.subTest(usb_id=usb_id), tempfile.TemporaryDirectory() as directory:
                self.usb.USB_DEVICES = Path(directory)
                port = self.device("1-2", usb_id, serial)
                self.device("1-3", self.usb.APP_USB_ID)
                with contextlib.redirect_stdout(io.StringIO()), \
                        patch.object(epntool, "backend", return_value=self.usb), \
                        patch("epntool_device.operation_lock") as lock, \
                        patch.object(epntool, "device_command") as ble, \
                        patch.object(self.usb, "finish_fel") as finish:
                    args = epntool.parser().parse_args(["boot", "--via", "usb", "--bridge-bin", "bridge.bin"])
                    self.assertEqual(await epntool.guarded_dispatch(args), 0)
                    lock.assert_called_once_with()
                    ble.assert_not_called()
                    finish.assert_called_once_with(port, Path.cwd() / "output/images",
                                                   args.timeout, Path("bridge.bin"))

    async def test_usb_boot_requires_one_candidate_and_never_falls_back_to_ble(self):
        self.device("1-3", self.usb.APP_USB_ID)
        with patch.object(epntool, "backend", return_value=self.usb), \
                patch.object(epntool, "device_command") as ble, \
                patch.object(self.usb, "finish_fel") as finish:
            args = epntool.parser().parse_args(["boot", "--via", "usb"])
            with self.assertRaisesRegex(RuntimeError, "未发现 D1s 原生 FEL"):
                await epntool.dispatch(args)
            self.device("1-2", self.usb.FEL_USB_ID)
            self.device("1-4", self.usb.BRIDGE_USB_ID, self.usb.BRIDGE_SERIAL)
            with self.assertRaisesRegex(RuntimeError, "请只连接一台"):
                await epntool.dispatch(args)
            finish.assert_not_called()
            ble.assert_not_called()

    async def test_boot_defaults_to_ble(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                patch.object(epntool, "backend") as backend, \
                patch.object(epntool, "device_command") as ble:
            args = epntool.parser().parse_args(["boot"])
            self.assertEqual(await epntool.guarded_dispatch(args), 0)
            ble.assert_awaited_once_with(args, "boot")
            backend.assert_not_called()


class BleTest(unittest.IsolatedAsyncioTestCase):
    async def test_fel_already_present_avoids_ble(self):
        args = epntool.parser().parse_args(["flash"])
        with patch.object(epntool, "fel_present", return_value=True), patch.object(epntool, "connect_device") as connect:
            with contextlib.redirect_stdout(io.StringIO()):
                await epntool.ensure_fel(args)
        connect.assert_not_called()

    async def test_selection_even_for_single_device(self):
        device = Mock(address="AA:BB", name="EPASS-BMC")
        advert = Mock(local_name="EPASS-BMC", rssi=-40)
        with patch("builtins.input", return_value="1") as choose:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(await epntool.select_device([(device, advert)]), device)
        choose.assert_called_once()

    async def test_first_device_is_retained_through_service_discovery(self):
        target = Mock(address="AA:BB", name="EPASS-BMC")
        later = Mock(address="AA:BB", name="EPASS-BMC")
        advert = Mock(local_name="EPASS-BMC", service_uuids=[epntool.SERVICE], rssi=-40)
        for mac in ([], ["--mac", "aa:bb"]):
            events = []

            @contextlib.asynccontextmanager
            async def scan(callback):
                events.append("scan")
                callback(target, advert)
                callback(later, advert)
                yield
                events.append("scan stopped")

            @contextlib.asynccontextmanager
            async def connect(device, **kwargs):
                self.assertIs(device, target)
                self.assertEqual(events, ["scan"])
                events.append("services resolved")
                yield target

            args = epntool.parser().parse_args(["info", "--timeout", "0.01", *mac])
            with patch.object(epntool.sys.stdin, "isatty", return_value=True), \
                    patch.object(epntool, "ble_api", return_value=(connect, scan)), \
                    patch("builtins.input", return_value="1"), contextlib.redirect_stdout(io.StringIO()):
                async with epntool.connect_device(args, lock=False, authenticate=False) as client:
                    self.assertIs(client._raw, target)
                    self.assertEqual(events, ["scan", "services resolved", "scan stopped"])

    async def test_noninteractive_requires_mac(self):
        with patch.object(epntool.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(ValueError, "--mac"):
                async with epntool.connect_device(epntool.parser().parse_args(["info"])):
                    self.fail("must require a target")

    async def test_control_rejects_device_error(self):
        client = Mock(write_gatt_char=AsyncMock(), read_gatt_char=AsyncMock(return_value=b"ERROR refused"))
        with self.assertRaisesRegex(RuntimeError, "refused"):
            await epntool.control(client, "fel")

    async def test_sync_time_over_ble_with_and_without_force(self):
        peer = Mock()

        @contextlib.asynccontextmanager
        async def connect(args):
            yield peer

        parser = epntool.parser()
        base = ["sync-time", "--mac", "AA:BB"]
        self.assertEqual(parser.parse_args(base).via, "ble")
        with patch.object(epntool, "connect_device", connect), \
                patch.object(epntool, "control", new_callable=AsyncMock) as control:
            control.return_value = "disabled"
            with contextlib.redirect_stdout(io.StringIO()) as output:
                await epntool.sync_time(parser.parse_args(base))
            self.assertIn("自动校时已关闭", output.getvalue())
            self.assertRegex(control.call_args.args[1], r"^time ")

            control.reset_mock()
            control.side_effect = ["applied", "1 0 480 13 1796261400"]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                await epntool.sync_time(parser.parse_args(base + ["--force", "2026-12-03T09:30:00+08:00"]))
            self.assertEqual([call.args[1] for call in control.await_args_list],
                             ["date 1796261400 480", "time-status"])
            self.assertIn("2026-12-03 09:30:00+08:00", output.getvalue())


class BleSessionAndPairTest(unittest.IsolatedAsyncioTestCase):
    def _mock_bmc_server(self, mod, *, dev_id="020000001234", alias="", rescue=False, pairable=True, ticket=None, auto_confirm=True):
        crypto = mod.get_crypto_backend()
        dev_mac = bytes.fromhex(dev_id)
        bonds = {}
        state = {
            "reply": None,
            "auth_cb": None,
            "hs": {},
            "cipher_k_c2s": None,
            "cipher_k_s2c": None,
            "salt": None,
            "c2s_seq": {i: 0 for i in range(2, 10)},
            "s2c_seq": {i: 0 for i in range(2, 10)},
            "control_sealed": None,
            "alias": alias,
            "commands": [],
        }

        def build_hello():
            return json.dumps({
                "v": 1,
                "id": dev_id,
                "model": "ePass NEXT",
                "name": state["alias"],
                "pairable": pairable,
                "rescue": rescue,
                "app_ready": not rescue,
            }).encode("utf-8")

        def seal_s2c(chr_id, plain):
            seq = state["s2c_seq"][chr_id] + 1
            state["s2c_seq"][chr_id] = seq
            seq_le = struct.pack("<I", seq)
            nonce = bytes([1, chr_id, 0, 0]) + state["salt"] + seq_le
            aad = bytes([1, chr_id]) + seq_le
            return seq_le + crypto.aes128_gcm_seal(state["cipher_k_s2c"], nonce, aad, plain)

        def open_c2s(chr_id, pkt):
            seq = struct.unpack_from("<I", pkt, 0)[0]
            assert seq == state["c2s_seq"][chr_id] + 1
            seq_le = struct.pack("<I", seq)
            nonce = bytes([0, chr_id, 0, 0]) + state["salt"] + seq_le
            aad = bytes([0, chr_id]) + seq_le
            plain = crypto.aes128_gcm_open(state["cipher_k_c2s"], nonce, aad, pkt[4:])
            state["c2s_seq"][chr_id] = seq
            return plain

        def emit_auth(pkt):
            state["reply"] = pkt
            if state["auth_cb"]:
                state["auth_cb"](mod.AUTH_UUID, bytearray(pkt))

        def finalize_pair():
            hs = state["hs"]
            bond_id = bytes.fromhex("a1b2c3d4e5f60708")
            bonds[bond_id] = hs["ltk"]
            state["cipher_k_c2s"] = hs["k_c2s"]
            state["cipher_k_s2c"] = hs["k_s2c"]
            state["salt"] = hs["salt"]
            state["c2s_seq"] = {i: 0 for i in range(2, 10)}
            state["s2c_seq"] = {i: 0 for i in range(2, 10)}
            tag_s = mod.hmac_sha256(hs["k_conf"], b"PAIR-S2C" + bond_id + hs["nc"] + hs["ns"])[:16]
            return bytes([mod.OP_PAIR_STATUS, 0x00]) + bond_id + tag_s

        class FakeRawBleak:
            address = "02:00:00:00:12:34"
            is_connected = True
            mtu_size = 247
            services = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def start_notify(self, uuid, cb):
                if uuid.lower() == mod.AUTH_UUID:
                    state["auth_cb"] = cb

            async def stop_notify(self, uuid):
                if uuid.lower() == mod.AUTH_UUID:
                    state["auth_cb"] = None

            async def read_gatt_char(self, uuid):
                u = uuid.lower()
                if u == mod.AUTH_UUID:
                    return bytearray(state["reply"] if state["reply"] is not None else build_hello())
                if u == mod.CONTROL_UUID:
                    return bytearray(state["control_sealed"])
                raise AssertionError(f"unexpected read {uuid}")

            async def write_gatt_char(self, uuid, data, response=False):
                u = uuid.lower()
                raw = bytes(data)
                if u == mod.CONTROL_UUID:
                    cmd = open_c2s(4, raw).decode("utf-8")
                    state["commands"].append(cmd)
                    if cmd.startswith("ble-name-set "):
                        state["alias"] = cmd[13:]
                        state["control_sealed"] = seal_s2c(4, b"OK alias updated")
                    else:
                        state["control_sealed"] = seal_s2c(4, b"OK done")
                    return
                if u != mod.AUTH_UUID:
                    raise AssertionError(f"unexpected write {uuid}")
                op = raw[0]
                if op == mod.OP_PAIR_INIT:
                    mode = raw[2]
                    pk_c = raw[3:68]
                    sk_s, pk_s = crypto.p256_keygen()
                    ns = bytes(range(16))
                    commit = mod.compute_pair_commit(pk_s, pk_c, ns)
                    state["hs"] = {"mode": mode, "pk_c": pk_c, "sk_s": sk_s, "pk_s": pk_s, "ns": ns}
                    emit_auth(bytes([mod.OP_PAIR_COMMIT, mode]) + pk_s + commit)
                elif op == mod.OP_PAIR_NONCE:
                    state["hs"]["nc"] = raw[1:17]
                    emit_auth(bytes([mod.OP_PAIR_REVEAL]) + state["hs"]["ns"])
                elif op == mod.OP_PAIR_CONFIRM:
                    hs = state["hs"]
                    z = crypto.p256_ecdh(hs["sk_s"], hs["pk_c"])
                    ltk, k_c2s, k_s2c, k_conf, salt = mod.derive_pair_keys(
                        hs["mode"], dev_mac, hs["pk_c"], hs["pk_s"], hs["nc"], hs["ns"], z, ticket
                    )
                    expected = mod.hmac_sha256(k_conf, b"PAIR-C2S" + hs["nc"] + hs["ns"])[:16]
                    if expected != raw[9:25]:
                        emit_auth(bytes([mod.OP_ERROR, mod.ERR_AUTH_FAILED]))
                        return
                    hs.update({"ltk": ltk, "k_c2s": k_c2s, "k_s2c": k_s2c, "k_conf": k_conf, "salt": salt})
                    if hs["mode"] == mod.PAIR_MODE_QR:
                        emit_auth(finalize_pair())
                    else:
                        emit_auth(bytes([mod.OP_PAIR_STATUS, 0x01]))
                        if auto_confirm:
                            asyncio.get_running_loop().call_soon(lambda: emit_auth(finalize_pair()))
                elif op == mod.OP_RESUME_INIT:
                    bond_id = raw[2:10]
                    nc = raw[10:26]
                    pk_c = raw[26:91]
                    if bond_id not in bonds:
                        emit_auth(bytes([mod.OP_ERROR, mod.ERR_UNKNOWN_BOND]))
                        return
                    sk_s, pk_s = crypto.p256_keygen()
                    ns = bytes(range(16, 32))
                    salt = b"\x11\x22\x33\x44"
                    z = crypto.p256_ecdh(sk_s, pk_c)
                    k_c2s, k_s2c, k_conf = mod.derive_resume_keys(
                        dev_mac, bond_id, pk_c, pk_s, salt, nc, ns, z, bonds[bond_id]
                    )
                    state["hs"] = {"nc": nc, "ns": ns, "k_c2s": k_c2s, "k_s2c": k_s2c, "k_conf": k_conf, "salt": salt}
                    tag_s = mod.hmac_sha256(k_conf, b"S2C" + nc + ns)[:16]
                    emit_auth(bytes([mod.OP_RESUME_ACK, 0x00]) + salt + ns + pk_s + tag_s)
                elif op == mod.OP_RESUME_FIN:
                    hs = state["hs"]
                    expected = mod.hmac_sha256(hs["k_conf"], b"C2S" + hs["nc"] + hs["ns"])[:16]
                    assert expected == raw[1:17]
                    state["cipher_k_c2s"] = hs["k_c2s"]
                    state["cipher_k_s2c"] = hs["k_s2c"]
                    state["salt"] = hs["salt"]
                    state["c2s_seq"] = {i: 0 for i in range(2, 10)}
                    state["s2c_seq"] = {i: 0 for i in range(2, 10)}
                    emit_auth(bytes([mod.OP_AUTH_OK, 0x00]))

        return FakeRawBleak(), state, bonds

    async def test_qr_parser_and_bond_store_permissions(self):
        mod = epntool.ble_session_mod()
        import base64
        t = bytes(range(16))
        t_b64 = base64.urlsafe_b64encode(t).decode().rstrip("=")
        parsed = mod.parse_ble_pair_qr(f"https://epnext.iccmc.cc/pair#v=1&mode=ble&id=020000001234&ticket={t_b64}")
        self.assertEqual(parsed["id"], "020000001234")
        self.assertEqual(parsed["ticket"], t)
        for bad in (
            "https://epnext.iccmc.cc/pair#v=1&mode=ap&id=020000001234",
            f"https://epnext.iccmc.cc/pair#v=1&mode=ble&id=020000001234&ticket={t_b64}&url=http://x",
            "https://epnext.iccmc.cc/pair#v=1&mode=ble&id=short&ticket=abc",
        ):
            with self.assertRaises(ValueError):
                mod.parse_ble_pair_qr(bad)
        with tempfile.TemporaryDirectory() as td:
            store = mod.BondStore(Path(td) / "ble-bonds.json")
            store.put("020000001234", {"bond_id": "0102030405060708", "ltk": "aa" * 32})
            self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(store.get("020000001234")["bond_id"], "0102030405060708")
            self.assertTrue(store.delete("020000001234"))
            self.assertIsNone(store.get("020000001234"))

    async def test_pair_modes_resume_aead_and_epntool_pair_cli(self):
        mod = epntool.ble_session_mod()
        import base64
        ticket = bytes(range(16, 32))
        ticket_b64 = base64.urlsafe_b64encode(ticket).decode().rstrip("=")
        qr_url = f"https://epnext.iccmc.cc/pair#v=1&mode=ble&id=020000001234&ticket={ticket_b64}"

        with tempfile.TemporaryDirectory() as td:
            store = mod.BondStore(Path(td) / "ble-bonds.json")
            for backend_name in ("cryptography", "openssl-ctypes"):
                crypto = mod.get_crypto_backend(backend_name)
                raw, state, _bonds = self._mock_bmc_server(mod, ticket=ticket, pairable=True, rescue=True)
                client = mod.EncryptedBleClient(raw, bond_store=store, crypto=crypto)
                rec = await client.pair(mod.PAIR_MODE_QR, ticket=ticket, client_name="test-host")
                self.assertEqual(rec["device_id"], "020000001234")
                # Encrypted control + cached repeat read
                await client.write_gatt_char(mod.CONTROL_UUID, "ble-name-set 莫斯提马的通行证".encode("utf-8"), response=True)
                r1 = bytes(await client.read_gatt_char(mod.CONTROL_UUID))
                r2 = bytes(await client.read_gatt_char(mod.CONTROL_UUID))
                self.assertEqual(r1, b"OK alias updated")
                self.assertEqual(r2, b"OK alias updated")
                # Replay with modified ciphertext at same seq must fail
                orig = bytes(state["control_sealed"])
                state["control_sealed"] = orig[:-1] + bytes([orig[-1] ^ 0xFF])
                with self.assertRaises(mod.BleSecurityError):
                    await client.read_gatt_char(mod.CONTROL_UUID)
                # Fast RESUME with PFS
                state["reply"] = None
                client2 = mod.EncryptedBleClient(raw, bond_store=store, crypto=crypto)
                await client2.resume()
                await client2.write_gatt_char(mod.CONTROL_UUID, b"status", response=True)
                self.assertEqual(bytes(await client2.read_gatt_char(mod.CONTROL_UUID)), b"OK done")

                # MODE_NC and MODE_RESCUE
                nc_codes = []
                state["reply"] = None
                await client2.pair(mod.PAIR_MODE_NC, on_nc_code=lambda c, _h: nc_codes.append(c))
                self.assertEqual(len(nc_codes), 1)
                self.assertEqual(len(nc_codes[0]), 6)
                state["reply"] = None
                rescue_called = []
                await client2.pair(mod.PAIR_MODE_RESCUE, on_rescue_wait=lambda _h: rescue_called.append(True))
                self.assertEqual(rescue_called, [True])

            # Test epntool pair CLI (--qr + --name, --list, --forget)
            raw, state, _bonds = self._mock_bmc_server(mod, ticket=ticket)
            target = Mock(address="02:00:00:00:12:34", name="EPASS-1234")
            mfg = {mod.ADV_COMPANY_ID: bytes([1, mod.ADV_FLAG_PAIRABLE, 0x12, 0x34])}
            advert = Mock(local_name="EPASS-1234", service_uuids=[mod.SERVICE_UUID], manufacturer_data=mfg, rssi=-50)

            @contextlib.asynccontextmanager
            async def scan(cb):
                cb(target, advert)
                yield

            @contextlib.asynccontextmanager
            async def connect(_device, **_kw):
                yield raw

            with patch.dict(os.environ, {"XDG_CONFIG_HOME": td}), \
                    patch.object(epntool, "ble_api", return_value=(connect, scan)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    await epntool.pair_device(epntool.parser().parse_args(["pair", "--qr", qr_url, "--name", "莫斯提马的通行证"]))
                self.assertIn("配对成功：莫斯提马的通行证", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    await epntool.pair_device(epntool.parser().parse_args(["pair", "--list"]))
                self.assertIn("020000001234", out.getvalue())
                self.assertIn("莫斯提马的通行证", out.getvalue())

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    await epntool.pair_device(epntool.parser().parse_args(["pair", "--forget", "020000001234"]))
                self.assertIn("已移除本地绑定", out.getvalue())


if __name__ == "__main__":
    unittest.main()
