import hashlib
import importlib.util
import json
import struct
import sys
from pathlib import Path
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
BUILDROOT = PACKAGE.parents[1]
sys.path.insert(0, str(BUILDROOT / "flasher/tests"))
from firmware_fixtures import large_partition_table, unified_spl
SCRIPT = BUILDROOT / "board/rhodesisland/epass-next/scripts/release-manifest.py"
SPEC = importlib.util.spec_from_file_location("epass_release_manifest", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
ENABLED = "BR2_PACKAGE_EPASS_BMC_FIRMWARE=y\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def recovery(tag=1):
    data = bytearray(1024)
    data[4:12] = b"eGON.BT0"
    data[-1] = tag
    struct.pack_into("<II", data, 12, 0x5F0A6C39, len(data))
    struct.pack_into("<I", data, 12, sum(struct.unpack("<256I", data)) & 0xffffffff)
    return data


def application(version, elf_hash, embedded=None):
    embedded = embedded or recovery()
    data = bytearray(320 + len(embedded))
    data[288:296] = b"EPN-LAY2"
    data[304:-16] = embedded
    data[:2] = b"\xe9\x01"
    struct.pack_into("<H", data, 12, 5)
    struct.pack_into("<III", data, 24, 0x3c000020, 272 + len(embedded), 0xABCD5432)
    struct.pack_into("<32s32s", data, 48, version.encode(), b"epass_bmc")
    data[176:208] = bytes.fromhex(elf_hash)
    data[-1] = 0xef
    for value in data[32:-16]:
        data[-1] ^= value
    return data


class ReleaseManifestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.images = Path(self.temporary.name)
        self.esp = self.images / "esp"
        self.esp.mkdir()
        self.recovery = self.images / "uopbridge/d1s-recovery-spl.bin"
        self.recovery.parent.mkdir()
        self.recovery.write_bytes(recovery())
        source = release.bmc_source(PACKAGE)
        elf_hash = digest(b"test ELF")
        for name in ("srgnboot.bin", "opensbi.itb", "boot.itb", "rootfs.ubi",
                     "boot-logo.c8.gz"):
            (self.images / name).write_bytes(name.encode())
        artifacts = {}
        for name in ("epass_bmc.bin", "bootloader.bin", "partition-table.bin", "ota_data_initial.bin",
                     "flash_args.json"):
            data = ("fixture " + name).encode()
            if name == "epass_bmc.bin":
                data = application(source["version"], elf_hash)
            elif name == "partition-table.bin":
                data = large_partition_table()
            elif name == "ota_data_initial.bin":
                data = b"\xff" * 8192
            (self.esp / name).write_bytes(data)
            artifacts[name] = {"bytes": len(data), "sha256": digest(data)}
        self.manifest = {
            "schema_version": 1, "chip": "esp32c3", "idf_version": "6.0.2",
            "source_lock_sha256": None,
            "recovery_spl_sha256": digest(recovery()),
            "srgnboot_sha256": digest(b"srgnboot.bin"),
            "sdk_lock_sha256": digest((PACKAGE.parent / "esp-idf/esp-idf.hash").read_bytes()),
            "ota_target": "bmc", "wire_target": 7, "ota_file": "epass_bmc.bin",
            "requires_explicit_selection": True, "artifacts": artifacts,
            "app_elf_sha256": elf_hash,
            "bmc_layout": 2, "bmc_bytes": artifacts["epass_bmc.bin"]["bytes"],
            **source,
        }
        self.write_manifest()

    def write_manifest(self):
        (self.esp / "manifest.json").write_text(json.dumps(self.manifest))

    def test_release_includes_independent_usb_boot_logo(self):
        for config in ("", ENABLED):
            with self.subTest(config=config):
                manifest = release.generate(self.images, config)
                asset = self.images / "boot-logo.c8.gz"
                self.assertEqual(manifest["artifacts"][asset.name], {
                    "bytes": asset.stat().st_size, "sha256": digest(asset.read_bytes()),
                    "usb_target": "boot_logo", "ota_target": None})
                self.assertNotIn("boot_logo", manifest["default_ota_targets"])
                self.assertNotIn("boot_logo", manifest["optional_ota_targets"])

    def test_release_requires_boot_logo(self):
        (self.images / "boot-logo.c8.gz").unlink()
        with self.assertRaises(FileNotFoundError):
            release.generate(self.images, ENABLED)

    def test_disabled_ignores_even_stale_esp_artifacts(self):
        (self.esp / "manifest.json").write_text("invalid stale manifest")
        for config in ("", "# BR2_PACKAGE_EPASS_BMC_FIRMWARE is not set\n",
                       "BR2_PACKAGE_EPASS_BMC_FIRMWARE=n\n"):
            with self.subTest(config=config):
                result = release.generate(self.images, config)
                self.assertNotIn("esp_firmware", result)
                self.assertNotIn("bmc", result["optional_ota_targets"])
                self.assertFalse(any(name.startswith("esp/") for name in result["artifacts"]))
                self.assertEqual(result["default_ota_targets"], ["boot", "rootfs"])

    def test_enabled_includes_verified_esp_as_optional_only(self):
        result = release.generate(self.images, ENABLED)
        self.assertEqual(result["default_ota_targets"], ["boot", "rootfs"])
        self.assertEqual(result["optional_ota_targets"], ["opensbi", "bmc"])
        self.assertNotIn("u-boot.itb", result["artifacts"])
        self.assertEqual(result["artifacts"]["opensbi.itb"]["ota_target"], "opensbi")
        self.assertEqual(result["esp_firmware"], self.manifest)
        for name, artifact in self.manifest["artifacts"].items():
            expected = dict(artifact, requires_explicit_selection=True,
                            ota_target="bmc" if name == "epass_bmc.bin" else None)
            self.assertEqual(result["artifacts"]["esp/" + name], expected)
        self.assertNotIn("bmc", result["default_ota_targets"])
        self.assertEqual(result["artifacts"]["boot.itb"]["ota_target"], "boot")

    def test_same_size_corruption_rejected_for_each_esp_artifact(self):
        for name in self.manifest["artifacts"]:
            with self.subTest(name=name):
                path = self.esp / name
                original = path.read_bytes()
                path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                try:
                    with self.assertRaisesRegex(ValueError, "stale ESP artifact"):
                        release.generate(self.images, ENABLED)
                finally:
                    path.write_bytes(original)

    def test_release_layout_fields_must_match_real_images(self):
        for key, value in (("bmc_layout", 1), ("bmc_layout", 2.0), ("bmc_bytes", 1)):
            with self.subTest(key=key):
                old = self.manifest[key]
                self.manifest[key] = value
                self.write_manifest()
                with self.assertRaisesRegex(ValueError, "BMC layout"):
                    release.generate(self.images, ENABLED)
                self.manifest[key] = old

    def test_changed_size_rejected(self):
        with (self.esp / "epass_bmc.bin").open("ab") as stream:
            stream.write(b"extra")
        with self.assertRaisesRegex(ValueError, "stale ESP artifact"):
            release.generate(self.images, ENABLED)

    def test_unified_release_rechecks_gear_bridge(self):
        spl, bridge = unified_spl()
        app = application(self.manifest["version"], self.manifest["app_elf_sha256"], spl)
        self.recovery.unlink()
        path = self.recovery.with_name("bridge-srgncity.bin")
        path.write_bytes(bridge)
        (self.images / "srgnboot.bin").write_bytes(spl)
        (self.esp / "epass_bmc.bin").write_bytes(app)
        self.manifest["artifacts"]["epass_bmc.bin"] = {"bytes": len(app), "sha256": digest(app)}
        self.manifest.update(bmc_bytes=len(app), srgnboot_sha256=digest(spl), recovery_bridge_sha256=digest(bridge))
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "recovery SPL manifest"):
            release.generate(self.images, ENABLED)
        del self.manifest["recovery_spl_sha256"]
        self.write_manifest()
        self.assertEqual(release.generate(self.images, ENABLED)["esp_firmware"], self.manifest)
        path.write_bytes(bridge + b"x")
        self.manifest["recovery_bridge_sha256"] = digest(path.read_bytes())
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "bridge"):
            release.generate(self.images, ENABLED)

    def test_stale_recovery_rejected_even_with_changed_manifest(self):
        self.recovery.write_bytes(recovery(2))
        for recorded in (recovery(), recovery(2)):
            self.manifest["recovery_spl_sha256"] = digest(recorded)
            self.write_manifest()
            with self.assertRaisesRegex(ValueError, "does not contain"):
                release.generate(self.images, ENABLED)

    def test_missing_or_incorrect_recovery_digest_rejected(self):
        self.manifest.pop("recovery_spl_sha256")
        for field in (None, digest(recovery(2))):
            if field:
                self.manifest["recovery_spl_sha256"] = field
            self.write_manifest()
            with self.assertRaisesRegex(ValueError, "recovery SPL manifest"):
                release.generate(self.images, ENABLED)

    def test_stale_sdk_lock_rejected(self):
        for key in ("sdk_lock_sha256",):
            original = self.manifest[key]
            with self.subTest(key=key):
                self.manifest[key] = "0" * 64
                self.write_manifest()
                try:
                    with self.assertRaisesRegex(ValueError, "stale or incompatible ESP"):
                        release.generate(self.images, ENABLED)
                finally:
                    self.manifest[key] = original
                    self.write_manifest()

    def test_stale_git_provenance_rejected(self):
        for key, value in (("source_revision", "0" * 40), ("source_url", "ssh://wrong/repo.git"),
                           ("version", "br-stale")):
            original = self.manifest[key]
            with self.subTest(key=key):
                self.manifest[key] = value
                self.write_manifest()
                with self.assertRaisesRegex(ValueError, "ESP Git provenance"):
                    release.generate(self.images, ENABLED)
                self.manifest[key] = original
                self.write_manifest()

    def test_wrong_ota_identity_rejected(self):
        for key, value in (("ota_target", "touch"), ("wire_target", 6), ("ota_file", "bootloader.bin")):
            original = self.manifest[key]
            with self.subTest(key=key):
                self.manifest[key] = value
                self.write_manifest()
                try:
                    with self.assertRaisesRegex(ValueError, "stale or incompatible ESP"):
                        release.generate(self.images, ENABLED)
                finally:
                    self.manifest[key] = original
                    self.write_manifest()

    def test_manifest_cannot_relabel_app_even_with_updated_artifact_hash(self):
        for version, elf in (("br-wrong", self.manifest["app_elf_sha256"]),
                             (self.manifest["version"], digest(b"other ELF"))):
            data = application(version, elf)
            (self.esp / "epass_bmc.bin").write_bytes(data)
            self.manifest["artifacts"]["epass_bmc.bin"]["sha256"] = digest(data)
            self.write_manifest()
            with self.assertRaisesRegex(ValueError, "descriptor"):
                release.generate(self.images, ENABLED)

    def test_release_requires_matching_override_content(self):
        local = self.images / "local"
        local.mkdir()
        (local / "sdkconfig").write_text("v1")
        with self.assertRaisesRegex(ValueError, "provenance"):
            release.generate(self.images, ENABLED, local)
        self.manifest.update(release.bmc_source(PACKAGE, local))
        data = application(self.manifest["version"], self.manifest["app_elf_sha256"])
        (self.esp / "epass_bmc.bin").write_bytes(data)
        self.manifest["artifacts"]["epass_bmc.bin"]["sha256"] = digest(data)
        self.write_manifest()
        result = release.generate(self.images, ENABLED, local)
        self.assertEqual(result["esp_firmware"]["source_url"], "local-override")
        with self.assertRaisesRegex(ValueError, "provenance"):
            release.generate(self.images, ENABLED)
        (local / "sdkconfig").write_text("v2")
        with self.assertRaisesRegex(ValueError, "provenance"):
            release.generate(self.images, ENABLED, local)

    def test_escaping_artifact_path_rejected(self):
        self.manifest["artifacts"]["../outside.bin"] = {"bytes": 1, "sha256": "0" * 64}
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "artifact"):
            release.generate(self.images, ENABLED)

    def test_missing_artifact_file_rejected(self):
        (self.esp / "epass_bmc.bin").unlink()
        with self.assertRaises((ValueError, OSError)):
            release.generate(self.images, ENABLED)

    def test_missing_app_entry_rejected(self):
        del self.manifest["artifacts"]["epass_bmc.bin"]
        self.write_manifest()
        with self.assertRaises(ValueError):
            release.generate(self.images, ENABLED)


if __name__ == "__main__":
    unittest.main()
