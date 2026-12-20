#!/usr/bin/env python3
import importlib.util
import gzip
import hashlib
import json
import struct
import tempfile
import unittest

from firmware_fixtures import boot_fit, esp_firmware
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('epass_flash', root / 'flash.py')
flash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flash)


class SelectionTest(unittest.TestCase):
    def test_default_all(self):
        self.assertEqual(flash.select_stages(), flash.DFU_STAGES)
        self.assertEqual(flash.detach_command(flash.select_stages())[-3:], ['-a', 'rootfs', '-e'])

    def test_subset_fixed_order_and_dedup(self):
        stages = flash.select_stages(['boot', 'opensbi', 'boot'])
        self.assertEqual(stages, flash.DFU_STAGES[:2])
        self.assertEqual(flash.detach_command(stages)[-3:], ['-a', 'boot', '-e'])

    def test_missing_only_selected_and_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory)
            stages = flash.select_stages(['opensbi'])
            self.assertEqual(flash.missing_images(images, stages),
                             ['srgnboot.bin', 'opensbi.itb'])
            for name in flash.required_images(stages):
                (images / name).write_bytes(b'fixture')
            self.assertEqual(flash.missing_images(images, stages), [])
            self.assertFalse((images / 'rootfs.ubi').exists())

    def test_scrub_requires_all(self):
        with self.assertRaisesRegex(ValueError, '--scrub requires all'):
            flash.select_stages(['opensbi', 'boot'], scrub=True)
        self.assertEqual(flash.select_stages(['rootfs', 'boot', 'opensbi'], scrub=True), flash.DFU_STAGES)
        self.assertEqual(flash.select_stages(scrub=True), flash.DFU_STAGES)

    def test_single_stage_detach(self):
        self.assertEqual(flash.detach_command(flash.select_stages(['boot']))[-3:], ['-a', 'boot', '-e'])

    def test_partial_mailbox_uses_fixed_alt_slots(self):
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory)
            mailbox = images / "mailbox.bin"
            (images / "boot.itb").write_bytes(bytes(0x12345))
            flash.make_mailbox(flash.BOOT_TYPE_NAND, 4, mailbox, images, flash.select_stages(["boot"]))
            self.assertEqual(mailbox.read_bytes(), b"Mostima_\x01\x04UI" +
                             struct.pack("<3I", 0, 0x12345, 0))


class UsbTest(unittest.TestCase):
    def test_finish_boots_from_fel_through_the_bridge_on_the_same_port(self):
        port = self.images / "1-2"
        port.mkdir()
        (port / "devnum").write_text("17")
        bridge = self.images / "bridge.bin"
        bridge.write_bytes(b"bridge")
        mode = flash.FEL_USB_ID

        def transfer(command, **kwargs):
            nonlocal mode
            if command[1] == "exec":
                mode = flash.BRIDGE_USB_ID

        def finish(path, request, value, index):
            nonlocal mode
            self.assertEqual((path, request, value, index), (port, 0x53, 0x4550, 1))
            mode = flash.APP_USB_ID

        with patch.object(flash, "USB_DEVICES", self.images), \
                patch.object(flash, "usb_id", side_effect=lambda path: mode if path == port else None), \
                patch.object(flash, "usb_accessible", return_value=True), \
                patch.object(flash, "is_bridge_device", return_value=True), \
                patch.object(flash.shutil, "which", return_value="/usr/bin/xfel"), \
                patch.object(flash, "d1_fel_present", return_value=True) as probe, \
                patch.object(flash.subprocess, "run", side_effect=transfer) as run, \
                patch.object(flash, "bridge_control", side_effect=finish) as control, \
                patch.object(flash.time, "sleep"), patch("builtins.print"):
            flash.finish_fel(port, self.images, 2, bridge)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [["xfel", "write", "0x20000", str(bridge)], ["xfel", "exec", "0x20000"]])
        control.assert_called_once()

    def test_finish_refuses_fel_from_a_different_soc(self):
        port = self.images / "1-2"
        port.mkdir()
        (port / "devnum").write_text("17")
        bridge = self.images / "bridge.bin"
        bridge.write_bytes(b"bridge")
        with patch.object(flash, "USB_DEVICES", self.images), \
                patch.object(flash, "usb_id", side_effect=lambda path: flash.FEL_USB_ID if path == port else None), \
                patch.object(flash, "usb_accessible", return_value=True), \
                patch.object(flash.shutil, "which", return_value="/usr/bin/xfel"), \
                patch.object(flash, "d1_fel_present", return_value=False), \
                patch.object(flash.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "未确认设备为 D1/F133"):
                flash.finish_fel(port, self.images, 2, bridge)
            run.assert_not_called()

    def test_finish_accepts_each_epass_runtime_mode_on_the_target_port(self):
        port = self.images / "1-2"
        for product in ("0200", "0203", "0204", "0205", "0206"):
            with self.subTest(product=product), \
                    patch.object(flash, "usb_id", return_value=("1d6b", product)) as usb_id, \
                    patch.object(flash, "usb_accessible", return_value=False) as accessible, \
                    patch("builtins.print") as report:
                flash.finish_fel(port, self.images, 2)
                usb_id.assert_called_once_with(port)
                accessible.assert_not_called()
                self.assertIn(f"1d6b:{product}", report.call_args.args[0])

    def test_finish_does_not_accept_an_unrelated_usb_device(self):
        port = self.images / "1-2"
        with patch.object(flash.time, "monotonic", side_effect=[0, 0, 2]), \
                patch.object(flash.time, "sleep"), \
                patch.object(flash, "usb_id", return_value=("1d6b", "0002")), \
                self.assertRaisesRegex(RuntimeError, "正常 USB 模式"):
            flash.finish_fel(port, self.images, 2)

    def test_finish_retries_after_bmc_startup_and_after_the_fallback_reset(self):
        port = self.images / "1-2"
        port.mkdir()
        (port / "devnum").write_text("17")
        for ready_at, expected in ((0.0, [1]), (3.0, [1, 1]), (None, [1, 1, 2, 1])):
            with self.subTest(ready_at=ready_at):
                now = [0.0]
                bmc_ready = [ready_at]
                app_ready = [float("inf")]
                actions = []
                def sleep(seconds):
                    now[0] += seconds
                def command(path, request, value, index):
                    self.assertEqual((path, request, value), (port, 0x53, 0x4550))
                    self.assertGreaterEqual(now[0], .4)
                    actions.append((now[0], index))
                    if index == 2:
                        bmc_ready[0] = now[0] + 3
                    elif bmc_ready[0] is not None and now[0] >= bmc_ready[0]:
                        app_ready[0] = now[0] + .8
                with patch.object(flash.time, "monotonic", side_effect=lambda: now[0]), \
                     patch.object(flash.time, "sleep", side_effect=sleep), \
                     patch.object(flash, "usb_id", side_effect=lambda _: flash.APP_USB_ID if now[0] >= app_ready[0] else flash.BRIDGE_USB_ID), \
                     patch.object(flash, "is_bridge_device", return_value=True), \
                     patch.object(flash, "usb_accessible", side_effect=lambda _: now[0] >= .4), \
                     patch.object(flash, "bridge_control", side_effect=command), \
                     patch("builtins.print"):
                    flash.finish_fel(port, self.images, 20)
                self.assertEqual([i for _, i in actions], expected)
                for (first, _), (second, _) in zip(actions, actions[1:]):
                    self.assertGreaterEqual(second - first, 4.0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.images = Path(self.tmp.name)
        for name in flash.required_images(flash.DFU_STAGES):
            (self.images / name).write_bytes(b"data")
        (self.images / "boot.itb").write_bytes(boot_fit())
        (self.images / "rootfs.ubi").write_bytes(bytes(128 << 10))
        srgnboot = bytearray(2048)
        struct.pack_into("<I8sII", srgnboot, 0, 0x0600006f, b"eGON.BT0", 0x5f0a6c39, len(srgnboot))
        struct.pack_into("<4sIII", srgnboot, 0x30, b"SC8L", len(srgnboot), 0x1e000, 0)
        struct.pack_into("<I", srgnboot, 12, sum(struct.unpack("<512I", srgnboot)) & 0xffffffff)
        (self.images / "srgnboot.bin").write_bytes(srgnboot)
        self.logo = self.images / "boot-logo.c8.gz"
        self.logo.write_bytes(gzip.compress(struct.pack("<I", 0xff000000) * 256 + bytes(480 * 480), mtime=0))
        fit = bytes.fromhex("d00dfeed00000028") + bytes(32)
        (self.images / "opensbi.itb").write_bytes(fit[:8] + b"ePass Next OpenSBI\0".ljust(32, b"\0"))
        (self.images / "ch32-touch.bin").write_bytes(b"touch123")
        (self.images / "bridge.bin").write_bytes(b"bridge")
        (self.images / "uopbridge").mkdir()
        (self.images / "uopbridge/bridge-srgncity.bin").write_bytes(b"bridge")

    def args(self, *extra):
        return flash.parser().parse_args(["--images", str(self.images), "--bridge-bin",
                                         str(self.images / "bridge.bin"), *extra])

    def test_system_only_does_not_require_the_peripheral_bridge(self):
        (self.images / "bridge.bin").unlink()
        for speed, expected in (("hs", 8), ("fs", 12)):
            args = self.args("--only", "boot", "--dfu-speed", speed)
            stages = flash.prepare(args)
            self.assertEqual(flash.mailbox_flags(args), expected)
            self.assertIsNone(args.ram_bridge)
            path = self.images / "mailbox"
            flash.make_mailbox(1, expected, path, self.images, stages)
            self.assertEqual(len(path.read_bytes()), 24)

    def test_nand_only_keeps_recovery_bridge_but_skips_esp_on_normal_boot(self):
        bridge = bytes(12) + flash.BRIDGE_TAG + bytes(24)
        (self.images / "bridge.bin").write_bytes(bridge)
        args = self.args("--only", "boot")
        flash.prepare(args)
        self.assertEqual(args.ram_bridge, bridge)
        self.assertEqual(flash.mailbox_flags(args), flash.FLAG_RAM_BRIDGE)
        with patch.object(flash, "usb_id", return_value=flash.APP_USB_ID), \
                patch.object(flash, "recover_pending") as recovery:
            flash.finish_fel(self.images, self.images, 1, nand_recovery=True)
        recovery.assert_not_called()

    def test_pending_recovery_only_after_nand_success_and_two_ignored_finish_frames(self):
        port = self.images / "1-2"
        port.mkdir()
        (port / "devnum").write_text("1")
        with patch.object(flash, "usb_id", side_effect=[flash.BRIDGE_USB_ID] * 3 + [flash.APP_USB_ID]), \
                patch.object(flash, "BRIDGE_FINISH_INTERVAL", 0), patch.object(flash.time, "sleep"), \
                patch.object(flash, "is_bridge_device", return_value=True), \
                patch.object(flash, "usb_accessible", return_value=True), \
                patch.object(flash, "bridge_control") as signal, \
                patch.object(flash, "recover_pending") as recovery:
            flash.finish_fel(port, self.images, 2, nand_recovery=True)
        self.assertEqual([c.args[-1] for c in signal.call_args_list], [1, 1])
        recovery.assert_called_once_with(port)

    def test_recovery_requires_original_bridge_and_never_requests_an_image(self):
        port = self.images / "1-2"
        with patch.object(flash, "bridge_device", return_value=port), \
                patch.object(flash.Path, "glob", return_value=[Path("/dev/ttyACM1")]), \
                patch.object(flash, "bridge_serial_device", return_value=self.images / "1-3") as serial, \
                patch.object(flash, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "原 USB"):
                flash.recover_pending(port)
            run.assert_not_called()
            serial.return_value = port.resolve()
            flash.recover_pending(port)
            args = run.call_args.args
            self.assertIn("--clear-ota-pending", args)
            self.assertEqual(args[args.index("--usb-location") + 1], port.name)
            for option in ("--app", "--bootloader", "--boot-logo", "--factory-port"):
                self.assertNotIn(option, args)

    def test_ram_bridge_descriptor_and_exit_paths_are_exclusive(self):
        bridge = bytes(12) + flash.BRIDGE_TAG + bytes(24)
        (self.images / "bridge.bin").write_bytes(bridge)
        args = self.args("--boot-logo", str(self.logo), "--esp-port", "/dev/mock")
        stages = flash.prepare(args)
        flags = flash.mailbox_flags(args)
        self.assertEqual(flags, 16)
        path = self.images / "mailbox"
        flash.make_mailbox(1, flags, path, self.images, stages, args.ram_bridge)
        self.assertEqual(path.read_bytes()[24:], struct.pack("<I", len(bridge)) + hashlib.sha256(bridge).digest())
        for bad in (b"", b"old bridge", bridge + bytes(32768)):
            with self.assertRaises(ValueError):
                flash.make_mailbox(1, flags, path, self.images, stages, bad)
        with self.assertRaises(ValueError):
            flash.make_mailbox(1, flags | flash.FLAG_COLD_BOOT, path, self.images, stages, bridge)

    def test_fel_reentry_checks_chip_even_at_the_same_location(self):
        port = self.images / "1-2"
        port.mkdir()
        generation = port / "devnum"
        generation.write_text("7\n")
        with patch.object(flash, "USB_DEVICES", self.images), \
                patch.object(flash, "usb_id", side_effect=lambda p: flash.FEL_USB_ID if p == port else None), \
                patch.object(flash, "usb_accessible", return_value=True), \
                patch.object(flash, "d1_fel_present", return_value=False) as probe:
            with self.assertRaisesRegex(RuntimeError, "D1/F133"):
                flash.wait_for_fel(1, expected=port)
            probe.return_value = True
            self.assertEqual(flash.wait_for_fel(1, expected=port), (port, "7"))
            generation.write_text("8")
            with self.assertRaisesRegex(RuntimeError, "重新枚举"):
                flash.check_fel(port, "7")
            probe.side_effect = lambda: generation.write_text("9")
            with self.assertRaisesRegex(RuntimeError, "探测期间"):
                flash.check_fel(port, "8")
            with self.assertRaisesRegex(RuntimeError, "位置"):
                flash.wait_for_fel(1, expected=self.images / "1-3")

    def test_dfu_generation_is_pinned_without_listing_other_usb_devices(self):
        port = self.images / "1-3"
        port.mkdir()
        (port / "devnum").write_text("11")
        with patch.object(flash, "usb_id", return_value=flash.DFU_USB_ID), \
                patch.object(flash, "usb_accessible", return_value=True), \
                patch.object(flash.subprocess, "run") as run:
            generation = flash.wait_for_dfu(port, 1)
            flash.check_dfu(port, generation)
            (port / "devnum").write_text("12")
            with self.assertRaises(RuntimeError):
                flash.check_dfu(port, generation)
            run.assert_not_called()

    def test_reject_wrong_boot_fit_before_usb(self):
        data = boot_fit()
        for image in ((self.images / "opensbi.itb").read_bytes(), data[:40], data[:1 << 20],
                      data[1 << 20:], data[:-1], boot_fit(platform=b"other"), boot_fit(kernel_address=0),
                      data.replace(b"riscv", b"other"), data.replace(b"crc32", b"other")):
            with self.subTest(size=len(image)), self.assertRaises(ValueError):
                (self.images / "boot.itb").write_bytes(image)
                flash.prepare(self.args("--only", "boot"))

    def test_usb_defaults_keep_peripherals(self):
        args = self.args()
        self.assertEqual(flash.prepare(args), flash.DFU_STAGES)
        self.assertFalse(args.esp)

    def test_one_esp_session_for_logo_and_optional_bmc(self):
        receipt = {"gzip_len": self.logo.stat().st_size, "egon_len": 4096, "egon_checksum": 0xfe123456}
        (self.images / "esp").mkdir()
        firmware = self.images / "esp/epass_bmc.bin"
        firmware.write_bytes(esp_firmware())

        for with_bmc in (False, True):
            with self.subTest(with_bmc=with_bmc):
                args = self.args("--no-system", "--boot-logo", str(self.logo), "--esp-port", "/dev/mock",
                                 *(["--esp"] if with_bmc else []))
                self.assertEqual(flash.prepare(args), [])
                def write_receipt(*argv):
                    self.assertIn("--usb-bridge", argv)
                    self.assertEqual(argv[argv.index("--connect-mode") + 1], "no-reset")
                    self.assertEqual(argv[argv.index("--after") + 1], "no-reset")
                    self.assertEqual(argv.count("--boot-logo"), 1)
                    self.assertEqual(Path(argv[argv.index("--boot-logo") + 1]), self.logo)
                    self.assertEqual(Path(argv[argv.index("--srgnboot") + 1]), self.images / "srgnboot.bin")
                    self.assertEqual("--app" in argv, with_bmc)
                    if with_bmc:
                        self.assertEqual(Path(argv[argv.index("--app") + 1]), firmware)
                    self.assertNotIn("--bootloader", argv)
                    Path(argv[argv.index("--logo-result") + 1]).write_text(json.dumps(receipt))
                with patch.object(flash, "bridge_present", return_value=True), \
                        patch.object(flash, "is_bridge_port", return_value=True), \
                        patch.object(flash, "run", side_effect=write_receipt) as run:
                    self.assertEqual(flash.flash_peripherals(args), receipt)
                run.assert_called_once()

    def test_bad_logo_receipt_cannot_be_accepted(self):
        args = self.args("--no-system", "--boot-logo", str(self.logo), "--esp-port", "/dev/mock")
        flash.prepare(args)
        valid = dict(gzip_len=self.logo.stat().st_size, egon_len=4096, egon_checksum=0x1234)
        for bad in (None, {}, {**valid, "egon_len": True}, {**valid, "gzip_len": 1},
                    {**valid, "egon_len": 4097}, {**valid, "egon_len": 0x20000},
                    {**valid, "egon_checksum": -1}):
            with self.subTest(receipt=bad):
                def write_bad(*argv):
                    Path(argv[argv.index("--logo-result") + 1]).write_text(json.dumps(bad))
                with patch.object(flash, "bridge_present", return_value=True), \
                        patch.object(flash, "is_bridge_port", return_value=True), \
                        patch.object(flash, "run", side_effect=write_bad), \
                        self.assertRaisesRegex(ValueError, "凭据"):
                    flash.flash_peripherals(args)

    def test_maintenance_fit_cannot_be_written_as_opensbi(self):
        (self.images / "opensbi.itb").write_bytes(bytes.fromhex("d00dfeed00000028") + bytes(32))
        with self.assertRaisesRegex(ValueError, "独立"):
            flash.prepare(self.args("--only", "opensbi"))

    def test_usb_uses_the_buildroot_bridge_by_default(self):
        bridge = self.images / "uopbridge/bridge-srgncity.bin"
        args = flash.parser().parse_args(["--images", str(self.images), "--no-system", "--boot-logo", str(self.logo), "--esp-port", "/dev/mock"])
        self.assertEqual(flash.prepare(args), [])
        self.assertEqual(args.bridge_bin, bridge)

    def test_esp_default_image_and_required_port(self):
        (self.images / "esp").mkdir()
        firmware = self.images / "esp/epass_bmc.bin"
        firmware.write_bytes(b"fixture")
        for baud in (None, "115200", "500000"):
            with self.subTest(baud=baud):
                extra = ["--esp-baud", baud] if baud else []
                args = self.args("--no-system", "--esp", "--esp-port", "/dev/mock", *extra)
                with patch.object(flash.importlib.util, "module_from_spec") as helper, \
                        patch.object(flash.importlib.util, "spec_from_file_location"):
                    self.assertEqual(flash.prepare(args), [])
                helper.return_value.validate_firmware.assert_called_once_with(firmware, role="app")
                self.assertEqual(args.esp_image, firmware)
                command = flash.esp_command(args)
                self.assertNotIn("--clear-ota-pending", command)
                if baud is None:
                    self.assertNotIn("--baud", command)
                else:
                    self.assertEqual(command[command.index("--baud") + 1], baud)
        with self.assertRaisesRegex(ValueError, "esp-port"):
            flash.prepare(self.args("--no-system", "--esp"))

    def test_reject_invalid_combinations_before_io(self):
        with self.assertRaises(SystemExit):
            self.args("--esp-baud", "460800")
        cases = [
            ("--no-system",),
            ("--no-system", "--only", "boot"),
            ("--esp",),
            ("--esp-baud", "500000"),
            ("--esp-image", "not-selected.bin"),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError), patch.object(flash, "run") as run:
                flash.prepare(self.args(*case))
                run.assert_not_called()

    def test_touch_belongs_to_bmc(self):
        for flags in (["--wch"], ["--wch-image", "image.bin"], ["--openocd", "foo"]):
            with self.assertRaises(SystemExit):
                self.args(*flags)

    def test_missing_esp_does_not_start_system(self):
        with patch.object(flash.sys, "argv", ["flash.py", "--images", str(self.images), "--esp",
                                             "--esp-port", "/dev/mock", "--esp-image", "missing.bin"]), \
                patch.object(flash, "flash_usb") as usb, self.assertRaises(SystemExit):
            flash.main()
        usb.assert_not_called()

    def test_snapshot_preserves_generator_but_copies_initial_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            esp = root / "source/images/esp"
            esp.mkdir(parents=True)
            bootloader = esp / "bootloader.bin"
            for name in ("partition-table.bin", "ota_data_initial.bin", "bootloader.bin"):
                (esp / name).write_bytes(b"before")
            generator = root / "source/host/opt/esp-idf/venv/bin/python"
            generator.parent.mkdir(parents=True)
            generator.touch()
            args = self.args("--no-system", "--esp", "--esp-port", "/dev/mock",
                             "--esp-bootloader", str(bootloader), "--initial-model", "Test")
            args.bridge_bin = self.images / "bridge.bin"
            with patch.object(flash, "prepare"):
                flash.snapshot(args, [], root / "snapshot")
            self.assertTrue((args.images.parent / "host/opt/esp-idf/venv/bin/python").samefile(generator))
            for file in esp.iterdir():
                file.write_bytes(b"after")
                self.assertEqual((args.images / "esp" / file.name).read_bytes(), b"before")

    def test_dry_run_never_connects_or_creates_workdir(self):
        with patch.object(flash.sys, "argv", ["flash.py", "--images", str(self.images), "--dry-run"]), \
                patch.object(flash.subprocess, "run") as run:
            flash.main()
        run.assert_not_called()
        self.assertFalse((self.images / ".flash").exists())

    def test_bridge_selection_excludes_wch_probe_and_rejects_duplicate_bridges(self):
        usb = self.images / "usb"
        usb.mkdir()

        def device(port, serial):
            directory = usb / port
            directory.mkdir()
            for attribute, value in (("idVendor", "1a86"), ("idProduct", "8010"), ("serial", serial)):
                (directory / attribute).write_text(value)
            return directory

        with patch.object(flash, "USB_DEVICES", usb):
            device("1-2", "786D8F06FE0A")
            self.assertFalse(flash.bridge_present())
            bridge = device("1-3", "D1S-C3-0001")
            self.assertEqual(flash.bridge_device(), bridge)
            device("1-4", "D1S-C3-0001")
            with self.assertRaisesRegex(SystemExit, "多个 uopbridge"):
                flash.bridge_device()

    def test_wrong_esp_port_prevents_any_peripheral_write(self):
        args = self.args("--no-system", "--esp")
        args.esp = True
        args.esp_port = "/dev/not-the-bridge"
        with patch.object(flash, "bridge_present", return_value=True), \
                patch.object(flash, "is_bridge_port", return_value=False), \
                patch.object(flash.time, "monotonic", side_effect=[0, 200]), \
                patch.object(flash, "run") as run, \
                self.assertRaisesRegex(SystemExit, "不是已枚举"):
            flash.flash_peripherals(args)
        run.assert_not_called()

    def test_factory_touch_requires_erased_tail_before_resume(self):
        usb = self.images / "usb"
        bridge = usb / "1-3"
        bridge.mkdir(parents=True)
        for attribute, value in (("idVendor", "1a86"), ("idProduct", "8010"),
                                 ("serial", flash.BRIDGE_SERIAL)):
            (bridge / attribute).write_text(value)
        args = self.args("--factory")
        args.openocd = Path("/mock/openocd")
        args.touch_image = self.images / "ch32-touch.bin"
        args.touch_image.write_bytes(b"APP!")

        def dump(*command, cwd, timeout):
            self.assertIn(f"dump_image readback.bin 0x00000000 {flash.CH32_FLASH_SIZE}", command)
            (cwd / "readback.bin").write_bytes(b"APP!".ljust(flash.CH32_FLASH_SIZE, b"\xff")[:-1] + b"\x00")

        with patch.object(flash, "USB_DEVICES", usb), patch.object(flash, "run", side_effect=dump) as run:
            with self.assertRaisesRegex(ValueError, "CH32 主 Flash 回读不一致"):
                flash.flash_touch(args, bridge)
        run.assert_called_once()

    def test_system_failure_stops_peripheral_stage(self):
        args = self.args("--boot-logo", str(self.logo), "--esp-port", "/dev/mock")
        with patch.object(flash, "parser") as parser, \
                patch.object(flash.shutil, "which", return_value="/mock/tool"), \
                patch.object(flash, "flash_usb", side_effect=SystemExit("DFU failed")), \
                patch.object(flash, "flash_peripherals") as peripherals, \
                self.assertRaisesRegex(SystemExit, "DFU failed"):
            parser.return_value.parse_args.return_value = args
            flash.main()
        peripherals.assert_not_called()

    def test_system_completes_before_peripherals(self):
        args = self.args("--boot-logo", str(self.logo), "--esp-port", "/dev/mock")
        order = []
        with patch.object(flash, "parser") as parser, \
                patch.object(flash.shutil, "which", return_value="/mock/tool"), \
                patch.object(flash, "flash_usb", side_effect=lambda *a: order.append("system")), \
                patch.object(flash, "flash_peripherals", side_effect=lambda *a: order.append("peripherals")), \
                patch.object(flash, "finish_fel", side_effect=lambda *a, **kw: order.append("normal")):
            parser.return_value.parse_args.return_value = args
            flash.main()
        self.assertEqual(order, ["system", "peripherals", "normal"])


    def test_wireless_options_are_rejected(self):
        for arguments in (["--transport", "wifi"], ["--transport", "ble"],
                          ["--address", "AA"], ["--wifi-sta", "ssid"],
                          ["--wifi-ap"], ["--url", "http://example"],
                          ["--att-payload", "20"], ["--ota-tool", "ota.py"]):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                self.args(*arguments)

if __name__ == "__main__":
    unittest.main()
