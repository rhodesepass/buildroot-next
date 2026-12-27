import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
import zlib

from firmware_fixtures import esp_firmware, unified_spl


SPEC = importlib.util.spec_from_file_location("flash_esp", Path(__file__).resolve().parents[1] / "flash_esp.py")
flash_esp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flash_esp)


def partition(kind, subtype, address, size, label=None, flags=0):
    if label is None:
        label = {(0, 0x10): b"ota_0", (0, 0x11): b"ota_1", (1, 0): b"otadata",
                 (1, 1): b"phy_init", (1, 2): b"nvs", (1, 0x82): b"storage"}.get((kind, subtype), b"test")
    return struct.pack("<HBBII16sI", 0x50AA, kind, subtype, address, size, label, flags)


def table(*entries):
    return b"".join(entries).ljust(4096, b"\xff")


COMMON = [partition(1, 2, 0x9000, 0x6000), partition(1, 0, 0xf000, 8192),
          partition(1, 1, 0x11000, 0x1000)]
LEGACY = COMMON + [partition(0, 0x10, 0x20000, 0x180000),
                   partition(0, 0x11, 0x1a0000, 0x180000), partition(1, 0x82, 0x3a0000, 0x60000)]
LARGE = COMMON + [partition(1, 0x82, 0x12000, 0x1d000),
                  partition(1, 0x42, 0x2f000, 0x1000, b"logo_meta"),
                  partition(1, 0x41, 0x30000, 0x10000, b"boot_logo"),
                  partition(0, 0x11, 0x40000, 0x1e0000),
                  partition(0, 0x10, 0x220000, 0x1e0000)]


def metadata(first, second, corrupt=False):
    data = bytearray(b"\xff" * 8192)
    for pos, sequence in ((0, first), (4096, second)):
        if sequence is not None:
            encoded = struct.pack("<I", sequence)
            data[pos:pos + 4] = encoded
            struct.pack_into("<II", data, pos + 24, 2, zlib.crc32(encoded, 0xFFFFFFFF) ^ int(corrupt))
    return bytes(data)


def nvs_item(namespace, key, value, kind=1, span=1):
    item = bytearray(struct.pack("<BBBBI16sB7x", namespace, kind, span, 255, 0, key, value))
    struct.pack_into("<I", item, 4, zlib.crc32(item[:4] + item[8:], 0xffffffff))
    return bytes(item)


def nvs_page(*items):
    data = bytearray(b"\xff" * 4096)
    struct.pack_into("<IIB", data, 0, 0xfffffffe, 1, 0xfe)
    struct.pack_into("<I", data, 28, zlib.crc32(data[4:28], 0xffffffff))
    for i, item in enumerate(items):
        data[32 + i // 4] &= ~(1 << (2 * (i % 4)))
        data[64 + i * 32:96 + i * 32] = item
    return data


class PendingTest(unittest.TestCase):
    layout = table(*LEGACY)
    namespace = nvs_item(0, b"app_ota", 7)
    pending = nvs_item(7, b"pending", 1)

    def test_clear_only_live_pending_bit_and_verify_all_nvs(self):
        page = nvs_page(nvs_item(0, b"other", 3), nvs_item(3, b"pending", 1),
                        nvs_item(3, b"payload", 32, 0x42, 2), self.pending, self.namespace)
        page[0] = 0xfc  # full page, namespace and key on different pages
        second = nvs_page(*(nvs_item(3, str(i).encode(), i) for i in range(15)), self.pending)
        data = (page + second).ljust(0x6000, b"\xff")
        expected = bytearray(data)
        expected[4096 + 35] &= 0x7f
        esp = Mock()
        esp.get_flash_encryption_enabled.return_value = False
        esp.read_status.side_effect = [2, 0]
        read = Mock(side_effect=[bytes(data), bytes(expected), bytes(expected)])
        for _ in range(2):
            flash_esp.clear_ota_pending(esp, read, self.layout)
        self.assertEqual(esp.run_spiflash_command.call_args_list, [
            call(6), call(2, bytes(expected[4128:4132]), addr=0xa020, addr_len=24)])
        self.assertEqual(read.call_args_list, [call(esp, 0x9000, 0x6000, no_progress=True)] * 3)

    def test_partition_marker_is_recognized_after_full_recovery(self):
        for mask in range(8):
            entry = nvs_item(7, b"pending", 0x80 | mask)
            self.assertIsNotNone(flash_esp.pending_word(nvs_page(self.namespace, entry)))
        with self.assertRaises(ValueError):
            flash_esp.pending_word(nvs_page(self.namespace, nvs_item(7, b"pending", 0x88)))

    def test_missing_zero_or_erased_is_already_clear(self):
        page = nvs_page(self.namespace, self.pending)
        page[32] &= ~8
        for data in (page, b"\xff" * 4096, nvs_page(self.namespace),
                     nvs_page(self.namespace, nvs_item(7, b"pending", 0))):
            self.assertIsNone(flash_esp.pending_word(data))

    def test_ambiguous_corrupt_or_encrypted_never_written(self):
        esp = Mock()
        esp.get_flash_encryption_enabled.return_value = False
        bad = [nvs_page(self.namespace, self.pending, self.pending),
               nvs_page(self.namespace, nvs_item(0, b"other", 7), self.pending),
               nvs_page(self.namespace, nvs_item(7, b"pending", 1, 4)),
               nvs_page(self.namespace, nvs_item(7, b"pending", 1, 1, 200))]
        for pos in (4, 28, 64 + 4, 96 + 24):
            data = nvs_page(self.namespace, self.pending)
            data[pos] ^= 1
            bad.append(data)
        for page in bad:
            with self.assertRaises(ValueError):
                flash_esp.clear_ota_pending(esp, Mock(return_value=page.ljust(0x6000, b"\xff")), self.layout)
        esp.get_flash_encryption_enabled.return_value = True
        with self.assertRaisesRegex(ValueError, "加密"):
            flash_esp.clear_ota_pending(esp, Mock(), self.layout)
        esp.run_spiflash_command.assert_not_called()

    def test_bad_readback_is_an_error(self):
        data = nvs_page(self.namespace, self.pending).ljust(0x6000, b"\xff")
        esp = Mock()
        esp.get_flash_encryption_enabled.return_value = False
        esp.read_status.side_effect = [2, 0]
        with self.assertRaisesRegex(ValueError, "回读不一致"):
            flash_esp.clear_ota_pending(esp, Mock(return_value=data), self.layout)


def firmware():
    header = bytearray(24)
    header[0:2] = bytes((0xE9, 1))
    struct.pack_into("<H", header, 12, 5)
    header[23] = 1
    image = header + struct.pack("<II", 0x3C000000, 4) + b"\x01\x02\x03\x04"
    image += b"\x00" * (15 - len(image) % 16) + bytes((0xEF ^ 1 ^ 2 ^ 3 ^ 4,))
    return bytes(image) + hashlib.sha256(image).digest()


class FlashEspTests(unittest.TestCase):
    def setUp(self):
        self.entries = LEGACY

    def test_model_validation_and_nvs_partition_selection(self):
        for value in ("", "a\nmodel=b", "A" * 49, " A", "A ", "中文", "\x7f"):
            with self.assertRaises(ValueError):
                flash_esp.validate_model(value)
        for value in ("ArkEPassNext R0.6", "X" * 48, 'A,"B"'):
            self.assertEqual(flash_esp.validate_model(value), value)
        valid = partition(1, 2, 0x9000, 0x6000, b"nvs")
        parts = flash_esp.parse_layout(table(*self.entries), with_nvs=True)
        self.assertEqual(parts[2], (0x9000, 0x6000))
        for bad in [(), (partition(1, 2, 0x9000, 0x2000, b"nvs"),),
                    (partition(1, 2, 0x9000, 0x6000, b"nvs", 1),),
                    (partition(1, 1, 0x9000, 0x6000, b"nvs"),),
                    (valid, partition(1, 2, 0x320000, 0x3000, b"nvs"))]:
            with self.assertRaises(ValueError):
                flash_esp.parse_layout(table(*self.entries[1:], *bad), with_nvs=True)

    def test_initial_model_uses_real_idf_generator_when_available(self):
        boot = Path(__file__).resolve().parents[2] / "output/images/esp/bootloader.bin"
        if not (boot.parents[2] / "host/opt/esp-idf/venv/bin/python").is_file():
            self.skipTest("需要本地 ESP-IDF SDK")
        layout = table(*self.entries)
        model = 'ArkEPassNext R0.6, "test"'
        address, _, image = flash_esp.initial_model_image(layout, model, boot)
        self.assertEqual((address, len(image)), (0x9000, 0x6000))
        self.assertIn(b"bootinfo\0", image)
        self.assertIn(b"model\0", image)
        self.assertIn(model.encode() + b"\0", image)

    def test_initial_model_is_written_only_to_empty_nvs_before_table_commit(self):
        layout = table(*self.entries)
        erased = b"\xff" * 4096
        otadata = erased * 2
        nvs = b"N" * 0x6000
        for mode in ("empty", "existing", "nonempty-nvs", "bad-readback"):
            esp = Mock()
            esp.run_stub.return_value = esp
            api = ModuleType("esptool")
            api.attach_flash = Mock()
            api.write_flash = Mock()
            if mode == "existing":
                reads = [layout, otadata, b"BOOT", b"APP", otadata, layout]
            else:
                previous = nvs if mode == "bad-readback" else erased * 6
                if mode == "nonempty-nvs":
                    previous = b"S" * 0x6000
                reads = [erased, previous, b"BOOT", b"APP", b"bad" if mode == "bad-readback" else nvs,
                         otadata, layout, otadata, layout]
            api.read_flash = Mock(side_effect=reads)
            target = ModuleType("esptool.targets.esp32c3")
            target.ESP32C3ROM = Mock(return_value=esp)
            modules = {"esptool": api, "esptool.targets": ModuleType("esptool.targets"),
                       "esptool.targets.esp32c3": target}
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, modules):
                directory = Path(tmp)
                (directory / "partition-table.bin").write_bytes(layout[:3072])
                (directory / "ota_data_initial.bin").write_bytes(otadata)
                receipt = directory / "receipt"
                args = SimpleNamespace(port="test", baud=115200, connect_mode="no-reset",
                                       app=directory / "app.bin", bootloader=directory / "bootloader.bin",
                                       initial_model="Test Model", model_result=receipt, after="no-reset")
                with patch.object(flash_esp, "validate_firmware", side_effect=[b"APP", b"BOOT"]), \
                        patch.object(flash_esp, "initial_model_image", return_value=(0x9000, Path("model.bin"), nvs)) as generate:
                    if mode in ("bad-readback", "nonempty-nvs"):
                        with self.assertRaises(ValueError):
                            flash_esp.flash(args)
                    else:
                        flash_esp.flash(args)
                writes = [call.args[1] for call in api.write_flash.call_args_list]
                self.assertEqual(receipt.exists(), mode == "empty")
                if mode == "existing":
                    generate.assert_not_called()
                    self.assertEqual(writes, [[(0, b"BOOT"), (0x20000, b"APP")]])
                elif mode == "nonempty-nvs":
                    self.assertFalse(writes)
                elif mode == "bad-readback":
                    self.assertEqual(len(writes), 1)
                else:
                    self.assertEqual(receipt.read_text(), "Test Model")
                    self.assertIn((0x9000, nvs), writes[0])
                    self.assertEqual(writes[1], [(0x8000, layout)])

    def test_dynamic_layout_and_newest_sequence(self):
        slots, ota = flash_esp.parse_layout(table(*self.entries))
        self.assertEqual(ota, (0xF000, 8192))
        self.assertEqual(slots[flash_esp.active_slot(metadata(3, 4))][0], 0x1A0000)
        self.assertEqual(flash_esp.active_slot(metadata(5, 4)), 0)

    def test_reversed_ota_slots_and_exact_map(self):
        for entries in (LARGE, [*LARGE[:-2], LARGE[-1], LARGE[-2]]):
            slots, ota = flash_esp.parse_layout(table(*entries))
            self.assertEqual(ota, (0xf000, 0x2000))
            self.assertEqual(slots, {0: (0x220000, 0x1e0000), 1: (0x40000, 0x1e0000)})
        for bad in (LARGE[:4] + LARGE[5:], LARGE[:5] + LARGE[6:],
                    LARGE[:3] + LARGE[4:], LARGE[:-2] + LEGACY[3:5],
                    LARGE + [partition(1, 0x40, 0x320000, 0x80000, b"d1s_spl")],
                    LARGE[:-1] + [partition(0, 0x10, 0x220000, 0x1d0000)],
                    LARGE[:-1] + [partition(0, 0x10, 0x220000, 0x1e0000, b"ota_1")],
                    LEGACY + [b"\xff" * 32, LARGE[5]]):
            with self.subTest(entries=bad), self.assertRaises(ValueError):
                flash_esp.parse_layout(table(*bad))
        with self.assertRaises(ValueError):
            flash_esp.parse_layout(table(*LARGE), capacity=2<<20)

    def test_existing_table_controls_slot_and_rejects_incompatible_bmc_before_writes(self):
        old = esp_firmware()
        current = esp_firmware(marker=b"EPN-LAY2")
        oversized = current.ljust(0x180001, b"\xff")
        bridge = esp_firmware(marker=b"EPN-MIG2")
        for layout, payload, address in (
                (LARGE, current, 0x40000), (LEGACY, current, 0x1a0000), (LEGACY, old, 0x1a0000),
                (LARGE, old, None), (LARGE, bridge, None), (LEGACY, bridge, None),
                (LEGACY, oversized, None), (LARGE[:-1], current, None)):
            with self.subTest(size=len(payload), address=address), tempfile.TemporaryDirectory() as tmp:
                app = Path(tmp) / "image.bin"
                app.write_bytes(payload)
                selected = metadata(1, 2)
                esp = Mock()
                esp.run_stub.return_value = esp
                api = ModuleType("esptool")
                api.attach_flash = Mock()
                api.write_flash = Mock()
                api.read_flash = Mock(side_effect=[table(*layout), selected, payload, selected, table(*layout)])
                target = ModuleType("esptool.targets.esp32c3")
                target.ESP32C3ROM = Mock(return_value=esp)
                modules = {"esptool":api, "esptool.targets":ModuleType("esptool.targets"),
                           "esptool.targets.esp32c3":target}
                args = SimpleNamespace(port="test", baud=115200, connect_mode="no-reset",
                                       app=app, bootloader=None, after="no-reset")
                with patch.dict(sys.modules, modules):
                    if address is None:
                        with self.assertRaises(ValueError):
                            flash_esp.flash(args)
                        api.write_flash.assert_not_called()
                    else:
                        flash_esp.flash(args)
                        self.assertEqual(api.write_flash.call_count,1)
                        self.assertEqual(api.write_flash.call_args.args[1],[(address,payload)])

    def test_erased_metadata_selects_first_ota_slot(self):
        self.assertEqual(flash_esp.active_slot(metadata(None, None)), 0)

    def test_invalid_metadata_rejected(self):
        for data in (metadata(1, 2, corrupt=True), metadata(0, None)):
            with self.assertRaises(ValueError):
                flash_esp.active_slot(data)

    def test_one_invalid_record_uses_other(self):
        self.assertEqual(flash_esp.active_slot(metadata(None, 6)), 1)

    def test_overlap_and_missing_slot_rejected(self):
        with self.assertRaises(ValueError):
            flash_esp.parse_layout(table(*self.entries, partition(1, 2, 0x20000, 4096)))
        with self.assertRaises(ValueError):
            flash_esp.parse_layout(table(*self.entries[:2]))

    def test_capacity_and_bootloader_limit(self):
        slots = {0: (0x20000, 4096)}
        with patch.object(flash_esp, "validate_firmware", return_value=b"A" * 4097):
            with self.assertRaises(ValueError):
                flash_esp.prepare_images(slots, 0, "app.bin")
        with patch.object(flash_esp, "validate_firmware", side_effect=[b"APP", b"B" * 32769]):
            with self.assertRaises(ValueError):
                flash_esp.prepare_images(slots, 0, "app.bin", "bootloader.bin")
        with patch.object(flash_esp, "validate_firmware", side_effect=[b"APP", b"BOOT"]):
            images = flash_esp.prepare_images(slots, 0, "app.bin", "bootloader.bin")
        self.assertEqual([(address, data) for address, _, data in images], [(0, b"BOOT"), (0x20000, b"APP")])

    def test_chunked_readback_and_failure(self):
        read = Mock(side_effect=[b"A" * 65536, b"B"])
        flash_esp.verify_image(None, read, 0x20000, b"A" * 65536 + b"B")
        self.assertEqual(read.call_args.args[1:3], (0x30000, 1))
        with self.assertRaisesRegex(ValueError, "readback mismatch"):
            flash_esp.verify_image(None, Mock(return_value=b"X"), 0x20000, b"A")

    def test_flash_preserves_metadata_and_checks_it_before_reset(self):
        original_table = table(*self.entries)
        original_metadata = metadata(3, 4)
        for changed in (False, True):
            with self.subTest(changed=changed):
                esp = Mock()
                esp.run_stub.return_value = esp
                api = ModuleType("esptool")
                api.attach_flash = Mock()
                api.write_flash = Mock()
                api.read_flash = Mock(side_effect=[original_table, original_metadata, b"APP",
                                                  b"corrupted" if changed else original_metadata,
                                                  original_table])
                target = ModuleType("esptool.targets.esp32c3")
                target.ESP32C3ROM = Mock(return_value=esp)
                modules = {"esptool": api, "esptool.targets": ModuleType("esptool.targets"),
                           "esptool.targets.esp32c3": target}
                bridge = modules["flash"] = ModuleType("flash")
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                port = Path(tmp.name)
                (port / "devnum").write_text("7")
                bridge.bridge_device = Mock(return_value=port)
                bridge.bridge_serial_device = Mock(return_value=port.resolve())
                bridge.bridge_control = Mock()
                args = SimpleNamespace(port="test", baud=115200, connect_mode="no-reset",
                                       app="app.bin", bootloader=None, after="no-reset", usb_bridge=True,
                                       clear_ota_pending=True)
                with patch.dict(sys.modules, modules), patch.object(flash_esp, "validate_firmware", return_value=b"APP"), \
                        patch.object(flash_esp, "clear_ota_pending") as clear:
                    if changed:
                        with self.assertRaisesRegex(ValueError, "metadata changed"):
                            flash_esp.flash(args)
                        clear.assert_not_called()
                    else:
                        flash_esp.flash(args)
                        clear.assert_called_once_with(esp, api.read_flash, original_table)
                esp.connect.assert_called_once_with(mode="no-reset")
                esp.hard_reset.assert_not_called()
                expected = [call(port, 0x53, 0x4550, 3)]
                if not changed:
                    expected.append(call(port, 0x53, 0x4550, 2))
                self.assertEqual(bridge.bridge_control.call_args_list, expected)
                self.assertEqual(api.write_flash.call_args.args[1], [(0x1A0000, b"APP")])
                esp._port.close.assert_called_once()

    def test_optional_initial_layout_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootloader.bin"
            self.assertIsNone(flash_esp.startup_layout(boot, check_logo=False))
            with self.assertRaisesRegex(FileNotFoundError, "partition-table.bin"):
                flash_esp.startup_layout(boot, check_logo=False, required=True)
            boot.with_name("partition-table.bin").write_bytes(table(*self.entries))
            self.assertIsNone(flash_esp.startup_layout(boot, check_logo=False))
            with self.assertRaisesRegex(FileNotFoundError, "ota_data_initial.bin"):
                flash_esp.startup_layout(boot, check_logo=False, required=True)
            initial = boot.with_name("ota_data_initial.bin")
            initial.write_bytes(metadata(3, 4))
            with self.assertRaisesRegex(ValueError, "ota_0"):
                flash_esp.startup_layout(boot, check_logo=False)
            initial.write_bytes(metadata(None, None))
            self.assertEqual(flash_esp.startup_layout(boot, check_logo=False)[0], table(*self.entries))
            boot.with_name("partition-table.bin").write_bytes(b"broken")
            with self.assertRaisesRegex(ValueError, "分区表"):
                flash_esp.startup_layout(boot, check_logo=False)

    def test_early_failure_resets_only_unwritten_original_bridge(self):
        for reason in ("baud", "changed", "moved", "blank", "write"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                port = Path(tmp)
                gen = port / "devnum"
                gen.write_text("7")
                args = SimpleNamespace(port="test", baud=500000, connect_mode="no-reset",
                                       app="app.bin", bootloader=port / "boot.bin" if reason == "blank" else None,
                                       after="no-reset", usb_bridge=True, usb_location=port.name)
                esp = Mock()
                esp.run_stub.return_value = esp
                bridge = ModuleType("flash")
                bridge.bridge_device = Mock(return_value=port)
                bridge.bridge_serial_device = Mock(return_value=port.resolve())
                bridge.bridge_control = Mock()
                def baud(_):
                    if reason == "changed":
                        gen.write_text("8")
                    if reason == "moved":
                        bridge.bridge_serial_device.return_value = port / "other"
                    if reason not in ("blank", "write"):
                        raise OSError("baud")
                esp.change_baud.side_effect = baud
                api = ModuleType("esptool")
                api.attach_flash = Mock()
                api.write_flash = Mock(side_effect=OSError("write"))
                api.read_flash = Mock(side_effect=([b"\xff" * 4096] if reason == "blank" else
                                                  [table(*self.entries), metadata(3, 4)]))
                target = ModuleType("esptool.targets.esp32c3")
                target.ESP32C3ROM = Mock(return_value=esp)
                modules = {"esptool": api, "esptool.targets": ModuleType("esptool.targets"),
                           "esptool.targets.esp32c3": target, "flash": bridge}
                message = "空白 ESP" if reason == "blank" else ("write" if reason == "write" else "baud")
                with patch.dict(sys.modules, modules), patch.object(flash_esp, "validate_firmware", return_value=b"APP"), \
                        patch.object(flash_esp.time, "sleep"), self.assertRaisesRegex((OSError, ValueError), message):
                    flash_esp.flash(args)
                self.assertEqual(api.write_flash.call_count, int(reason == "write"))
                self.assertEqual([c.args[-1] for c in bridge.bridge_control.call_args_list],
                                 [3, 2] if reason in ("baud", "blank") else [3])
                esp._port.close.assert_called_once()

    def test_image_roles_before_download(self):
        for image, role, valid in ((esp_firmware(), "app", True),
                                   (esp_firmware(True), "bootloader", True),
                                   (esp_firmware(True), "app", False),
                                   (esp_firmware(), "bootloader", False),
                                   (esp_firmware(project=b"another_project"), "app", False)):
            with self.subTest(role=role, valid=valid), patch.object(Path, "read_bytes", return_value=image):
                if valid:
                    self.assertEqual(flash_esp.validate_firmware("fixture", role=role), image)
                else:
                    with self.assertRaises(ValueError):
                        flash_esp.validate_firmware("fixture", role=role)

    def test_valid_c3_firmware(self):
        image = firmware()
        with patch.object(Path, "read_bytes", return_value=image):
            self.assertEqual(flash_esp.validate_firmware("app.bin"), image)

    def test_factory_erases_before_writing_and_ignores_installed_layout(self):
        layout = table(*LARGE)
        app = esp_firmware(marker=b"EPN-LAY2")
        erased_metadata = metadata(None, None)
        events = Mock()
        esp = Mock(secure_download_mode=False)
        esp.run_stub.return_value = esp
        api = ModuleType("esptool")
        api.attach_flash = Mock()
        api.erase_flash = events.erase
        api.write_flash = events.write
        api.read_flash = events.read
        api.read_flash.side_effect = [b"BOOT", app, erased_metadata, layout, erased_metadata, layout]
        targets = ModuleType("esptool.targets.esp32c3")
        targets.ESP32C3ROM = Mock(return_value=esp)
        cmds = ModuleType("esptool.cmds")
        cmds.detect_flash_size = Mock(return_value="4MB")
        util = ModuleType("esptool.util")
        util.flash_size_bytes = Mock(return_value=4 << 20)
        bridge = ModuleType("flash")
        port = Path("/sys/bus/usb/devices/1-2")
        bridge.bridge_device = Mock(return_value=port)
        bridge.bridge_serial_device = Mock(return_value=port.resolve())
        bridge.bridge_control = events.control
        modules = {"esptool": api, "esptool.cmds": cmds, "esptool.util": util,
                   "esptool.targets": ModuleType("esptool.targets"),
                   "esptool.targets.esp32c3": targets, "flash": bridge}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, modules):
            directory = Path(tmp)
            (directory / "partition-table.bin").write_bytes(layout[:3072])
            (directory / "ota_data_initial.bin").write_bytes(erased_metadata)
            args = SimpleNamespace(port="/dev/ttyACM0", baud=115200, connect_mode="no-reset",
                                   app=directory / "app.bin", bootloader=directory / "bootloader.bin",
                                   boot_logo=directory / "logo.gz", srgnboot=directory / "srgnboot.bin",
                                   after="no-reset", factory_port=port.name)
            with patch.object(flash_esp, "validate_firmware", side_effect=[app, b"BOOT"]), \
                    patch.object(flash_esp, "validate_logo", return_value=b"logo"), \
                    patch.object(flash_esp, "logo_for_app", return_value=(b"firmware", (1, 2, 3))), \
                    patch.object(flash_esp, "write_logo"), patch.object(flash_esp.time, "sleep"):
                flash_esp.flash(args)
        self.assertEqual([call[0] for call in events.mock_calls[:3]], ["control", "erase", "write"])
        self.assertEqual(api.write_flash.call_args_list[0].args[1],
                         [(0, b"BOOT"), (0x220000, app), (0xf000, erased_metadata)])
        self.assertEqual(api.write_flash.call_args_list[1].args[1], [(0x8000, layout)])
        esp.hard_reset.assert_not_called()

    def test_first_install_commits_table_after_verified_images(self):
        erased = b"\xff" * 4096
        original = table(*LARGE)
        app = esp_firmware(marker=b"EPN-LAY2")
        esp = Mock()
        esp.run_stub.return_value = esp
        api = ModuleType("esptool")
        api.attach_flash = Mock()
        api.write_flash = Mock()
        api.read_flash = Mock(side_effect=[erased, b"BOOT", app, erased * 2,
                                           original, erased * 2, original])
        target = ModuleType("esptool.targets.esp32c3")
        target.ESP32C3ROM = Mock(return_value=esp)
        modules = {"esptool": api, "esptool.targets": ModuleType("esptool.targets"),
                   "esptool.targets.esp32c3": target}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, modules):
            directory = Path(tmp)
            (directory / "partition-table.bin").write_bytes(original[:3072])
            (directory / "ota_data_initial.bin").write_bytes(erased * 2)
            args = SimpleNamespace(port="test", baud=115200, connect_mode="no-reset",
                                   app=directory / "app.bin", bootloader=directory / "bootloader.bin",
                                   after="hard-reset")
            with patch.object(flash_esp, "validate_firmware", side_effect=[app, b"BOOT"]):
                flash_esp.flash(args)
        writes = [call.args[1] for call in api.write_flash.call_args_list]
        self.assertEqual(writes, [[(0, b"BOOT"), (0x220000, app), (0xf000, erased * 2)],
                                  [(0x8000, original)]])
        esp.hard_reset.assert_called_once()

    def test_invalid_firmware_rejected(self):
        image = firmware()
        wrong_chip = bytearray(image)
        wrong_chip[12] = 0
        bad_checksum = bytearray(image)
        bad_checksum[47] ^= 1
        bad_hash = bytearray(image)
        bad_hash[-1] ^= 1
        overflow = bytearray(image)
        struct.pack_into("<I", overflow, 28, 0xFFFFFFFC)
        for data in (b"not an ESP firmware", image[:23], image[:28], image[:35],
                     image[:40], image[:-1], wrong_chip, bad_checksum, bad_hash, overflow):
            with self.subTest(length=len(data)), patch.object(Path, "read_bytes", return_value=data):
                with self.assertRaises(ValueError):
                    flash_esp.validate_firmware("bad.bin")


def logo_asset(index=0):
    return gzip.compress(bytes.fromhex("332211ff") * 256 + bytes([index]) * (480 * 480), mtime=0)


def bare_srgnboot(size=2048, limit=0x1E000):
    image = bytearray(size)
    struct.pack_into("<I8sII", image, 0, 0x0600006F, b"eGON.BT0", 0x5F0A6C39, size)
    struct.pack_into("<4sIII", image, 48, b"SC8L", size, limit, 0)
    struct.pack_into("<I", image, 12, sum(struct.unpack(f"<{size // 4}I", image)) & 0xffffffff)
    return bytes(image)


def logo_app(boot):
    drom = bytearray(257)
    struct.pack_into("<I", drom, 0, 0xABCD5432)
    drom[48:57] = b"epass_bmc"
    drom[144:176] = bytes(range(32))
    drom += b"eGON.BT0 is an unrelated string in this image. " + boot
    header = bytearray(24)
    header[0:2] = bytes((0xe9, 1))
    struct.pack_into("<H", header, 12, 5)
    drom.extend(bytes(-len(drom) % 4))
    image = header + struct.pack("<II", 0x3c000020, len(drom)) + drom
    checksum = 0xef
    for value in drom:
        checksum ^= value
    return bytes(image + bytes(15 - len(image) % 16) + bytes([checksum]))


class LogoNor:
    def __init__(self, single=False):
        self.base = 0x2f000 if single else 0x320000
        self.data = bytearray(b"\xff" * (0x11000 if single else 0x80000))
        self.operations = []
        self.write_enabled = False

    def read(self, esp, address, size, no_progress):
        assert esp is self and no_progress
        start = address - self.base
        assert 0 <= start <= len(self.data) - size
        return bytes(self.data[start:start + size])

    def write(self, esp, images, **options):
        assert esp is self and options["flash_size"] == "keep"
        for address, data in images:
            start = address - self.base
            sectors = (len(data) + 4095) // 4096
            assert start % 4096 == 0 and 0 <= start <= len(self.data) - 4096 * sectors
            self.data[start:start + 4096 * sectors] = b"\xff" * (4096 * sectors)
            self.operations.append(("erase", start))
            for i in range(0, len(data), 64):
                chunk = data[i:i + 64]
                self.data[start + i:start + i + len(chunk)] = chunk
                self.operations.append(("program", start + i))

    def run_spiflash_command(self, command, data=b"", addr=None, addr_len=0):
        self.operations.append(("command", command))
        if command == 0x06:
            self.write_enabled = True
            return
        assert command == 0x02 and addr_len == 24 and self.write_enabled
        assert addr == self.base or self.base == 0x320000 and addr == 0x360000
        start = addr - self.base
        for i, byte in enumerate(data):
            self.data[start + i] &= byte
            self.operations.append(("commit", i))
        self.write_enabled = False

    def read_status(self, count):
        assert count == 1
        return 2 if self.write_enabled else 0

    def record(self, index):
        return self.read(self, self.base + index * flash_esp.LOGO_SPAN // 2,
                         flash_esp.LOGO_RECORD.size + 4, True)


class FlashLogoTests(unittest.TestCase):
    def setUp(self):
        self.data = logo_asset()
        self.boot = bare_srgnboot()
        self.info = flash_esp.base_info(self.boot)
        self.fingerprint = bytes(range(32))
        self.nor = LogoNor()

    def store(self, data=None):
        nor = self.nor
        return flash_esp.write_logo(nor, nor.read, nor.write, self.data if data is None else data,
                                    self.fingerprint, self.info, slots=flash_esp.LEGACY_SLOTS)

    def test_layout_and_unregistered_hole(self):
        entries = LEGACY
        flash_esp.parse_layout(table(*entries), check_logo=True)
        for kind, name in ((0x40, b"d1s_spl"), (0x41, b"boot_logo")):
            logo = struct.pack("<HBBII16sI", 0x50aa, 1, kind, 0x320000, 0x80000, name, 0)
            flash_esp.parse_layout(table(*entries, logo), check_logo=True)
        for offset, span, name, flags in ((0x320000, 0x80000, b"other", 0),
                                           (0x320000, 0x40000, b"boot_logo", 0),
                                           (0x360000, 0x40000, b"other", 0),
                                           (0x320000, 0x80000, b"boot_logo", 1)):
            logo = struct.pack("<HBBII16sI", 0x50aa, 1, 0x41, offset, span, name, flags)
            with self.assertRaisesRegex(ValueError, "conflict"):
                flash_esp.parse_layout(table(*entries, logo), check_logo=True)

    def test_single_logo_invalidates_before_data_and_commits_after_readback(self):
        nor = LogoNor(single=True)
        slots, _ = flash_esp.parse_layout(table(*LARGE))
        def store(data, read=nor.read):
            return flash_esp.write_logo(nor, read, nor.write, data, self.fingerprint, self.info, slots=slots)
        store(self.data)
        self.assertEqual(flash_esp.newest_logo([nor.record(0)]), (0, 1))
        nor.operations.clear()
        store(self.data)
        self.assertEqual(nor.operations, [])
        def bad_payload(target, address, length, no_progress):
            if address == 0x30000:
                self.assertEqual(nor.record(0)[:4], bytes(4))
                return bytes(length)
            return nor.read(target,address,length,no_progress)
        with self.assertRaisesRegex(ValueError, "readback mismatch"):
            store(logo_asset(5), bad_payload)
        self.assertEqual(flash_esp.newest_logo([nor.record(0)]), (None, 0))
        self.assertEqual([op for op in nor.operations if op[0] == "erase"], [("erase",4096)])
        nor.operations.clear()
        store(bytes([1]) * 65536)
        self.assertEqual(nor.data[4096:], bytes([1]) * 65536)
        self.assertEqual([op for op in nor.operations if op[0] == "erase"], [("erase",4096),("erase",0)])
        self.assertEqual(nor.operations[-4:], [("commit", i) for i in range(4)])

    def test_bind_to_actual_drom_and_capacity(self):
        app = logo_app(self.boot)
        self.assertEqual(flash_esp.active_boot_info(lambda p, n: app[p:p + n], len(app)),
                         (self.fingerprint, self.info))
        for bad in (b"no", logo_app(b"not an srgnboot"), app[:-1000]):
            with self.assertRaises(ValueError):
                flash_esp.active_boot_info(lambda p, n: bad[p:p + n], len(bad))
        corrupt = bytearray(self.boot)
        corrupt[-1] ^= 0x80
        with self.assertRaisesRegex(ValueError, "checksum"):
            flash_esp.base_info(corrupt)
        with self.assertRaisesRegex(ValueError, "capacity"):
            flash_esp.logo_record(1, self.data, self.fingerprint, (2048, 0, 2048))

    def test_combined_values_match_rom_checksum(self):
        result = self.store()
        candidate = bytearray(self.boot + self.data)
        candidate += bytes(-len(candidate) % 1024)
        struct.pack_into("<I", candidate, 12, 0x5f0a6c39)
        struct.pack_into("<I", candidate, 16, len(candidate))
        struct.pack_into("<I", candidate, 0x3c, len(self.data))
        expected = sum(struct.unpack(f"<{len(candidate) // 4}I", candidate)) & 0xffffffff
        self.assertEqual(result, {"gzip_len": len(self.data), "egon_len": len(candidate),
                                  "egon_checksum": expected})
        records = [self.nor.record(0), self.nor.record(1)]
        self.assertEqual(flash_esp.newest_logo(records), (0, 1))
        self.assertEqual(records[0][36:68], self.fingerprint)
        self.nor.operations.clear()
        self.assertEqual(self.store(), result)
        self.assertFalse(self.nor.operations)
        self.nor.data[4096] ^= 1
        self.store()
        self.assertEqual(flash_esp.newest_logo([self.nor.record(0), self.nor.record(1)]), (1, 2))

    def test_streamed_logo_keeps_full_capacity_and_bare_header(self):
        spl, bridge = unified_spl()
        self.assertEqual(flash_esp.recovery_bridge(spl), bridge)
        firmware, base = flash_esp.logo_for_app(logo_app(spl), bytes(65536))
        self.assertTrue(base.spi_logo)
        data = bytes([1]) * 65536
        for single in (True, False):
            nor = LogoNor(single=single)
            slots = flash_esp.LARGE_SLOTS if single else flash_esp.LEGACY_SLOTS
            receipt = flash_esp.write_logo(nor, nor.read, nor.write, data, firmware, base, slots=slots)
            self.assertEqual(receipt, dict(gzip_len=65536, egon_len=len(spl), egon_checksum=base.checksum,
                                           spi_logo_crc32=zlib.crc32(data)))
            fields = flash_esp.LOGO_RECORD.unpack_from(nor.record(0))
            self.assertEqual(fields[5:7], fields[7:9])
        with self.assertRaisesRegex(ValueError, "capacity"):
            flash_esp.logo_record(0, data + b"x", firmware, base)

    def test_invalid_recovery_rejected_even_with_valid_egon_checksum(self):
        spl, _ = unified_spl()
        offset, length = struct.unpack_from("<II", spl, 68)
        for at in (64, 70, 73, 77, 120, 128, offset + 3, offset + length - 8):
            with self.subTest(at=at):
                bad = bytearray(spl)
                bad[at] ^= 0x40
                struct.pack_into("<I", bad, 12, 0x5f0a6c39)
                struct.pack_into("<I", bad, 12, flash_esp.word_sum(bad))
                with self.assertRaisesRegex(ValueError, "bridge|BootInfo"):
                    flash_esp.base_info(bad)

    def test_rollover_and_torn_metadata(self):
        before, _ = flash_esp.logo_record(0xffffffff, self.data, self.fingerprint, self.info)
        self.nor.data[:len(before)] = before
        self.nor.data[4096:4096 + len(self.data)] = self.data
        newer = logo_asset(5)
        self.store(newer)
        after = self.nor.record(1)
        self.assertEqual(flash_esp.newest_logo([before, after]), (1, 0))
        self.assertEqual(self.nor.record(0), before)
        # At each possible interruption while programming a fresh record body or magic,
        # the firmware must keep selecting the previously committed bank.
        for n in range(len(after)):
            torn = after[:n] + b"\xff" * (len(after) - n)
            self.assertEqual(flash_esp.newest_logo([before, torn]), (0, 0xffffffff))
        for n in range(4):
            torn = after[:n] + b"\xff" * (4 - n) + after[4:]
            self.assertEqual(flash_esp.newest_logo([before, torn]), (0, 0xffffffff))
        self.assertEqual(self.nor.operations[-6:], [("command", 6), ("command", 2)] +
                         [("commit", n) for n in range(4)])

    def test_fail_before_commit_on_corrupt_payload(self):
        self.store()
        old = self.nor.record(0)
        read = self.nor.read

        def wrong(esp, addr, size, no_progress):
            data = read(esp, addr, size, no_progress)
            if addr == flash_esp.LOGO_BASE + flash_esp.LOGO_SPAN // 2 + 4096:
                return bytes(size)
            return data

        with self.assertRaisesRegex(ValueError, "readback"):
            flash_esp.write_logo(self.nor, wrong, self.nor.write, logo_asset(4),
                                 self.fingerprint, self.info, slots=flash_esp.LEGACY_SLOTS)
        self.assertEqual(flash_esp.newest_logo([old, self.nor.record(1)]), (0, 1))

    def test_commit_timeout_and_protection(self):
        esp = Mock()
        with self.assertRaisesRegex(ValueError, "bank address"):
            flash_esp.commit_logo_magic(esp, flash_esp.TABLE_ADDRESS)
        esp.run_spiflash_command.assert_not_called()
        esp.read_status.return_value = 0
        with self.assertRaisesRegex(ValueError, "write enable"):
            flash_esp.commit_logo_magic(esp, flash_esp.LOGO_BASE)
        self.assertEqual(esp.run_spiflash_command.call_count, 1)
        esp.read_status.side_effect = [2, 1, 1]
        with patch.object(flash_esp.time, "monotonic", side_effect=[0, 3]), self.assertRaises(TimeoutError):
            flash_esp.commit_logo_magic(esp, flash_esp.LOGO_BASE)

    def test_preflight_uses_gzip_and_real_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            logo = Path(tmp) / "boot-logo.c8.gz"
            boot = Path(tmp) / "srgnboot.bin"
            logo.write_bytes(self.data)
            boot.write_bytes(self.boot)
            self.assertEqual(flash_esp.validate_logo(logo, boot), self.data)
            logo.write_bytes(self.data[:-1])
            with self.assertRaises(ValueError):
                flash_esp.validate_logo(logo, boot)


    def test_logo_only_and_combined_single_rom_session(self):
        slots = [(0x20000, 0x180000), (0x1a0000, 0x180000)]
        parts = table(*LEGACY)
        ota = metadata(1, 2)
        for update_app in (False, True):
            with self.subTest(update_app=update_app), tempfile.TemporaryDirectory() as tmp:
                esp = self.nor = LogoNor()
                esp._port = Mock()
                esp.connect = Mock()
                esp.run_stub = Mock(return_value=esp)
                esp.hard_reset = Mock()
                esp.get_flash_encryption_enabled = Mock(return_value=False)
                drom_app = logo_app(self.boot)
                # A replacement BMC can introduce Logo support on a pre-Falcon board.
                app = bytearray(firmware() if update_app else drom_app)
                writes = []

                def read(target, addr, size, no_progress):
                    if addr >= flash_esp.LOGO_BASE:
                        return esp.read(target, addr, size, no_progress)
                    if addr == flash_esp.TABLE_ADDRESS:
                        return parts
                    if addr == 0xf000:
                        return ota
                    pos = addr - slots[1][0]
                    self.assertGreaterEqual(pos, 0)
                    return bytes(app[pos:pos + size])

                def write(target, chunks, **options):
                    for address, data in chunks:
                        writes.append(address)
                        if address == slots[1][0]:
                            app[:] = data
                        else:
                            esp.write(target, [(address, data)], **options)

                target = ModuleType("esptool.targets.esp32c3")
                target.ESP32C3ROM = Mock(return_value=esp)
                api = ModuleType("esptool")
                api.attach_flash = Mock()
                api.read_flash, api.write_flash = read, write
                cmds, util = ModuleType("esptool.cmds"), ModuleType("esptool.util")
                cmds.detect_flash_size = Mock(return_value="4MB")
                util.flash_size_bytes = Mock(return_value=4 << 20)
                modules = {"esptool": api, "esptool.cmds": cmds, "esptool.util": util,
                           "esptool.targets": ModuleType("esptool.targets"),
                           "esptool.targets.esp32c3": target}
                folder = Path(tmp)
                boot, logo, fw, result = (folder / n for n in ("srgnboot", "logo", "app", "result"))
                boot.write_bytes(self.boot)
                logo.write_bytes(self.data)
                fw.write_bytes(drom_app)
                args = SimpleNamespace(port="test", baud=115200, connect_mode="default-reset",
                                       after="hard-reset", app=fw if update_app else None,
                                       bootloader=None, srgnboot=boot, boot_logo=logo, logo_result=result)
                with patch.dict(sys.modules, modules):
                    flash_esp.flash(args)
                target.ESP32C3ROM.assert_called_once()
                esp.run_stub.assert_called_once()
                esp.hard_reset.assert_called_once()
                esp._port.close.assert_called_once()
                expected = [slots[1][0]] if update_app else []
                self.assertEqual(writes, expected + [flash_esp.LOGO_BASE, flash_esp.LOGO_BASE + 4096])
                _, expected_result = flash_esp.logo_record(1, self.data, self.fingerprint, self.info)
                self.assertEqual(json.loads(result.read_text()), expected_result)


if __name__ == "__main__":
    unittest.main()
