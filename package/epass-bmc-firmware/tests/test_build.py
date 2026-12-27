import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE.parents[1] / "flasher/tests"))
from firmware_fixtures import large_partition_table, unified_spl
SPEC = importlib.util.spec_from_file_location("epass_bmc_build", PACKAGE / "build.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def firmware(data=bytes(256)):
    header = bytearray(24)
    header[:2] = b"\xe9\x01"
    struct.pack_into("<H", header, 12, 5)
    checksum = 0xef
    for value in data:
        checksum ^= value
    return header + struct.pack("<II", 0x3C000000, len(data)) + data + bytes(15) + bytes([checksum])


def partition(kind, subtype, offset, size, name):
    return struct.pack("<HBBII16sI", 0x50AA, kind, subtype, offset, size, name.encode(), 0)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.images = self.root / "images"
        self.images.mkdir()
        self.sdk = self.root / "host/opt/esp-idf"
        self.sdk_lock = self.root / "sdk.hash"
        self.sdk_lock.write_text("locked SDK fixture\n")
        self.source_lock = self.root / "SOURCES.sha256"
        self.revision = "2651d5f4e3ef6c5a280bd61aef080b58c0e4d1b8"
        self.source_url = "git@github.com:rhodesepass/bmc_fw.git"
        for name, data in {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n",
            "sdkconfig": "CONFIG_IDF_TARGET=\"esp32c3\"\n",
            "sdkconfig.defaults": "CONFIG_IDF_TARGET=\"esp32c3\"\n",
            "main/CMakeLists.txt": "idf_component_register(SRCS main.c)\n",
            "main/main.c": "void app_main(void) {}\n",
        }.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        (self.source / "tools").mkdir()
        (self.source / "tools/pack_spl.py").write_text(
            "def pack_spls(images):\n"
            "    data = images[0]\n"
            "    if data[4:12] != b'eGON.BT0':\n"
            "        raise ValueError('invalid SPL fixture')\n"
            "    return data.ljust(0x20000, b'\\xff') * 2 + b'\\xff' * 0x40000\n"
        )
        (self.source / "partitions.csv").write_text("d1s_spl,data,0x40,0x320000,0x80000,\n")
        self.lock_source()
        self.work = self.source / "build"
        (self.work / "bootloader").mkdir(parents=True)
        (self.work / "partition_table").mkdir()
        (self.work / "epass_bmc.elf").write_bytes(b"fixture ELF")
        (self.work / "bootloader/bootloader.bin").write_bytes(firmware())
        table = b"".join([
            partition(1, 2, 0x9000, 0x6000, "nvs"),
            partition(1, 0, 0xF000, 0x2000, "otadata"),
            partition(1, 1, 0x11000, 0x1000, "phy_init"),
            partition(0, 0x10, 0x20000, 0x180000, "ota_0"),
            partition(0, 0x11, 0x1A0000, 0x180000, "ota_1"),
            partition(1, 0x40, 0x320000, 0x80000, "d1s_spl"),
            partition(1, 0x82, 0x3A0000, 0x60000, "storage"),
        ]).ljust(3072, b"\xff")
        (self.work / "partition_table/partition-table.bin").write_bytes(table)
        (self.work / "ota_data_initial.bin").write_bytes(b"\xff" * 8192)
        shutil.copyfile(self.source / "sdkconfig", self.work / "sdkconfig")
        self.layout = {
            "flash_files": {"0x0": "bootloader/bootloader.bin", "0x8000": "partition_table/partition-table.bin",
                            "0xf000": "ota_data_initial.bin", "0x20000": "epass_bmc.bin"},
            "write_flash_args": ["--flash_mode", "dio", "--flash_freq", "80m", "--flash_size", "4MB"],
        }
        self.write_layout()
        spl = bytearray(1024)
        spl[4:12] = b"eGON.BT0"
        struct.pack_into("<II", spl, 12, 0x5F0A6C39, len(spl))
        touch = b"dataTKV1" + struct.pack("<I", 123) + b"FR4\0"
        (self.images / "ch32-touch.bin").write_bytes(touch)
        spl[96:128] = hashlib.sha256(touch).digest()
        checksum = sum(struct.unpack("<256I", spl)) & 0xFFFFFFFF
        struct.pack_into("<I", spl, 12, checksum)
        (self.images / "srgnboot.bin").write_bytes(spl)
        (self.images / "uopbridge").mkdir()
        spl[-1] = 1
        struct.pack_into("<I", spl, 12, (checksum + (1 << 24)) & 0xffffffff)
        (self.images / "uopbridge/d1s-recovery-spl.bin").write_bytes(spl)
        self.write_app(builder.project_version(self.revision))
        self.args = SimpleNamespace(source=self.source, images=self.images, sdk=self.sdk,
                                    sdk_lock=self.sdk_lock, cmake="/private/bin/cmake",
                                    ninja="/private/bin/ninja", jobs=3,
                                    source_lock=self.source_lock, revision=self.revision,
                                    source_url=self.source_url,
                                    uopbridge_image=self.images / "uopbridge/d1s-recovery-spl.bin",
                                    srgnboot_image=self.images / "srgnboot.bin")

    def write_app(self, version, embed=True, marker=b""):
        desc = bytearray(256)
        struct.pack_into("<I", desc, 0, 0xABCD5432)
        struct.pack_into("<32s32s", desc, 16, version.encode(), b"epass_bmc")
        desc[144:176] = hashlib.sha256((self.work / "epass_bmc.elf").read_bytes()).digest()
        if marker:
            desc += marker.ljust(16, b"\0")
        if embed:
            spl = (self.images / "srgnboot.bin").read_bytes()
            desc += spl
            desc += (self.images / "ch32-touch.bin").read_bytes()
            if spl[48:52] != b"SC8S":
                desc += (self.images / "uopbridge/d1s-recovery-spl.bin").read_bytes()
        (self.work / "epass_bmc.bin").write_bytes(firmware(desc))

    def lock_source(self):
        entries = []
        for path in sorted(self.source.rglob("*")):
            if path.is_file() and "build" not in path.relative_to(self.source).parts:
                entries.append(f"{sha(path.read_bytes())}  {path.relative_to(self.source)}\n")
        self.source_lock.write_text("".join(entries))

    def write_layout(self):
        (self.work / "flasher_args.json").write_text(json.dumps(self.layout))

    def test_source_lock_valid_and_build_outputs_excluded(self):
        self.assertEqual(builder.check_source(self.source, self.source_lock), sha(self.source_lock.read_bytes()))

    def test_phone_migration_version_allowlist(self):
        helper = builder.load_module("esp_check", PACKAGE.parents[1] / "flasher/flash_esp.py")
        esp = self.images / "esp"
        esp.mkdir()
        (esp / "bootloader.bin").write_bytes(b"loader")
        table = esp / "partition-table.bin"
        version = builder.project_version(self.revision)
        with patch.multiple(builder, OLD_LOADER=sha(b"loader"), OLD_TABLE=sha(b"old"), NEW_TABLE=sha(b"new")):
            for tag, data in ((b"", b"old"), (b"EPN-LAY2", b"new")):
                self.write_app(version, marker=tag)
                shutil.copyfile(self.work / "epass_bmc.bin", esp / "epass_bmc.bin")
                table.write_bytes(data)
                self.assertEqual(builder.legacy_version(self.images, helper), version)
                for invalid in (b"unknown", b"old" if tag else b"new"):
                    table.write_bytes(invalid)
                    with self.assertRaises(ValueError):
                        builder.legacy_version(self.images, helper)
            table.write_bytes(b"new")
            for invalid, marker in (("local-dev", b"EPN-LAY2"), (version, b"EPN-MIG2")):
                self.write_app(invalid, marker=marker)
                shutil.copyfile(self.work / "epass_bmc.bin", esp / "epass_bmc.bin")
                with self.assertRaises(ValueError):
                    builder.legacy_version(self.images, helper)

    def test_git_tree_assets_are_locked_and_generated_metadata_excluded(self):
        for name in ("README.md", "docs/interfaces.md", "tests/test_client.py", "main/fel_spl.bin",
                     "web/vendor/LICENSE-xterm", "web/vendor/xterm.js", ".gitignore"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"locked source asset\x00\n")
        self.lock_source()
        for name in (".git/HEAD", ".applied_patches_list", ".stamp_patched",
                     ".files-list.before", "tools/__pycache__/pack_spl.pyc"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"generated metadata")
        self.assertEqual(builder.check_source(self.source, self.source_lock), sha(self.source_lock.read_bytes()))
        (self.source / "web/vendor/xterm.js").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "source changed"):
            builder.check_source(self.source, self.source_lock)

    def test_old_embedded_source_lock_is_not_implicitly_trusted(self):
        (self.source / "SOURCES.sha256").write_text("obsolete embedded lock\n")
        with self.assertRaisesRegex(ValueError, "Unlisted"):
            builder.check_source(self.source, self.source_lock)

    def test_locked_symlink_cannot_reference_external_files(self):
        external = self.root / "external.c"
        external.write_text("external source\n")
        (self.source / "main/external.c").symlink_to(external)
        self.lock_source()
        with self.assertRaisesRegex(ValueError, "leaves the source tree"):
            builder.check_source(self.source, self.source_lock)

    def test_revision_requires_full_git_commit_before_build_or_install(self):
        for revision in ("main", "2651d5f4e3ef", "g" * 40, "a" * 41):
            self.args.revision = revision
            with self.subTest(revision=revision), patch.object(builder.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "40-character"):
                    builder.build(self.args)
                with self.assertRaisesRegex(ValueError, "40-character"):
                    builder.install(self.args)
                run.assert_not_called()
                self.assertFalse((self.images / "esp/manifest.json").exists())

    def test_cli_passes_external_source_identity_to_both_actions(self):
        for action, extra in (("build", ["--sdk", str(self.sdk), "--cmake", "cmake", "--ninja", "ninja",
                                        "--uopbridge-image", str(self.args.uopbridge_image),
                                        "--srgnboot-image", str(self.args.srgnboot_image)]),
                              ("install", ["--images", str(self.images), "--sdk-lock", str(self.sdk_lock)])):
            argv = ["build.py", action, "--source", str(self.source),
                    "--source-lock", str(self.source_lock), "--revision", self.revision.upper(),
                    "--source-url", self.source_url, *extra]
            with self.subTest(action=action), patch("sys.argv", argv), patch.object(builder, action) as call:
                builder.main()
            args = call.call_args.args[0]
            self.assertEqual(args.source_lock, self.source_lock)
            self.assertEqual(args.revision, self.revision)
            self.assertEqual(args.source_url, self.source_url)

    def test_changed_source_rejected_before_compiler(self):
        (self.source / "main/main.c").write_text("void changed(void) {}\n")
        with patch.object(builder.subprocess, "run") as run, self.assertRaises(ValueError):
            builder.build(self.args)
        run.assert_not_called()

    def test_branch_build_and_install_accept_unlocked_source_changes(self):
        self.args.revision = "origin/master"
        self.args.source_lock = None
        (self.source / "main/main.c").write_text("void changed(void) {}\n")
        with patch.object(builder.subprocess, "run") as run:
            builder.build(self.args)
        self.assertIn("-DPROJECT_VER=br-master", run.call_args_list[0].args[0])
        self.write_app("br-master")
        builder.install(self.args)
        manifest = json.loads((self.images / "esp/manifest.json").read_text())
        self.assertEqual(manifest["source_revision"], "origin/master")
        self.assertIsNone(manifest["source_lock_sha256"])

    def test_unlisted_build_inputs_are_rejected(self):
        for name in ("main/new.c", "main/new.S", "main/extra.cmake", "main/Kconfig.projbuild", "extra.cmake"):
            with self.subTest(name=name):
                path = self.source / name
                path.write_text("unlisted build input\n")
                try:
                    with self.assertRaisesRegex(ValueError, "Unlisted"):
                        builder.check_source(self.source, self.source_lock)
                finally:
                    path.unlink()

    def test_override_tracks_git_worktree_and_synced_copy(self):
        local = self.root / "checkout"
        shutil.copytree(self.source, local, ignore=shutil.ignore_patterns("build"))
        def git(*args):
            return subprocess.check_output(["git", "-C", local, *args], text=True).strip()
        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=fixture", "-c", "user.email=test@example.org",
            "commit", "-q", "-m", "fixture")
        self.args.override_source = local
        self.args.source_lock = None
        identity = builder.source_identity(self.args)
        self.assertEqual(identity["source_revision"], git("rev-parse", "HEAD"))
        self.assertFalse(identity["source_dirty"])
        self.assertTrue(identity["version"].startswith("local-" + identity["source_revision"][:12]))
        self.assertLess(len(identity["version"]), 32)
        (local / "build-idf").mkdir()
        (local / "build-idf/log").write_text("ignored")
        (self.source / ".stamp_rsynced").touch()
        (local / "sdkconfig").write_text("updated")
        with self.assertRaisesRegex(ValueError, "synced source"):
            builder.build(self.args)
        shutil.copyfile(local / "sdkconfig", self.source / "sdkconfig")
        dirty = builder.source_identity(self.args)
        self.assertTrue(dirty["source_dirty"])
        self.assertNotEqual(identity["version"], dirty["version"])
        # Exercise real argument handling and post-build checks without invoking IDF.
        cmake = self.root / "mock-cmake"
        cmake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "' + str(self.root / "args") + '"\n')
        cmake.chmod(0o755)
        self.args.cmake = str(cmake)
        builder.build(self.args)
        self.assertIn("-DPROJECT_VER=" + dirty["version"], (self.root / "args").read_text().splitlines())
        with self.assertRaisesRegex(ValueError, "descriptor"):
            builder.install(self.args)
        self.write_app(dirty["version"])
        builder.install(self.args)
        manifest = json.loads((self.images / "esp/manifest.json").read_text())
        self.assertEqual({key: manifest[key] for key in dirty}, dirty)
        self.assertNotIn(str(local), json.dumps(manifest))
        (self.work / "epass_bmc.elf").write_bytes(b"different ELF")
        with self.assertRaisesRegex(ValueError, "ELF digest"):
            builder.install(self.args)
        (self.source / "stale.c").touch()
        with self.assertRaisesRegex(ValueError, "synced source"):
            builder.install(self.args)
        (local / "stale.c").touch()
        with self.assertRaisesRegex(ValueError, "changed since build"):
            builder.install(self.args)

    def test_recipe_selects_one_source_for_build_install_and_release(self):
        recipe = PACKAGE / "epass-bmc-firmware.mk"
        makefile = self.root / "Makefile"
        makefile.write_text("EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR = $(LOCAL_CHECKOUT)\n" +
                            f"include {recipe}\n" + """
EPASS_BMC_FIRMWARE_DL_VERSION = $(EPASS_BMC_FIRMWARE_VERSION)
$(info $(EPASS_BMC_FIRMWARE_BUILD_CMDS))
$(info $(EPASS_BMC_FIRMWARE_INSTALL_IMAGES_CMDS))
show:
	@echo "post-image=$$EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR"
""")
        for local in ("", str(self.source)):
            result = subprocess.check_output(["make", "-s", "-j2", "-f", makefile, "show",
                                              f"LOCAL_CHECKOUT={local}"], text=True)
            self.assertEqual(result.count("--override-source"), 2 if local else 0)
            self.assertEqual(result.count("--revision"), 0 if local else 2)
            self.assertEqual(result.count("--source-url"), 0 if local else 2)
            self.assertIn(f"post-image={local}\n", result)
            if local:
                self.assertEqual(result.count(f'--override-source "{local}"'), 2)

    def test_invalid_lock_paths_and_duplicates_rejected(self):
        lock = self.source_lock
        original = lock.read_text()
        digest = sha((self.source / "main/main.c").read_bytes())
        for extra in (f"{digest}  ../outside.c\n", f"{digest}  /tmp/outside.c\n", original.splitlines()[0] + "\n"):
            with self.subTest(extra=extra):
                lock.write_text(original + extra)
                with self.assertRaises(ValueError):
                    builder.check_source(self.source, self.source_lock)
        lock.write_text("")
        with self.assertRaisesRegex(ValueError, "Empty"):
            builder.check_source(self.source, self.source_lock)

    def test_environment_uses_private_sdk_and_removes_host_overrides(self):
        keys = ("IDF_PATH", "IDF_TOOLS_PATH", "IDF_PYTHON_ENV_PATH", "ESP_IDF_VERSION", "PYTHONPATH",
                "PYTHONHOME", "PIP_INDEX_URL", "VIRTUAL_ENV", "CC", "CXX", "CPP", "AR", "AS", "LD",
                "CFLAGS", "CPPFLAGS", "CXXFLAGS", "LDFLAGS", "CROSS_COMPILE", "CMAKE_TOOLCHAIN_FILE",
                "CMAKE_PREFIX_PATH", "CMAKE_MODULE_PATH", "CMAKE_GENERATOR", "PKG_CONFIG_PATH",
                "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH", "COMPILER_PATH",
                "GCC_EXEC_PREFIX", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_SYSROOT_DIR")
        contaminated = {key: "/user/custom" for key in keys}
        contaminated.update(PATH="/user/idf/bin:/user/venv/bin", HOME="/user/home", SOURCE_DATE_EPOCH="1")
        with patch.dict(os.environ, contaminated, clear=True):
            env = builder.build_environment(self.sdk)
        self.assertEqual(env["IDF_PATH"], str(self.sdk / "sdk"))
        self.assertEqual(env["IDF_TOOLS_PATH"], str(self.sdk / "tools"))
        self.assertEqual(env["IDF_PYTHON_ENV_PATH"], str(self.sdk / "venv"))
        self.assertEqual(env["PYTHONNOUSERSITE"], "1")
        self.assertEqual(env["IDF_COMPONENT_MANAGER"], "0")
        self.assertEqual(env["IDF_TARGET"], "esp32c3")
        self.assertNotEqual(env["SOURCE_DATE_EPOCH"], "1")
        self.assertNotIn("/user", env["PATH"])
        self.assertEqual(env["PATH"].split(os.pathsep)[:3], [str(self.sdk / "venv/bin"), str(self.sdk / "toolchain/bin"), str(self.sdk.parents[1] / "bin")])
        for key in keys:
            if key not in ("IDF_PATH", "IDF_TOOLS_PATH", "IDF_PYTHON_ENV_PATH"):
                self.assertNotIn(key, env)

    def test_build_invokes_only_private_sdk_and_preserves_source_config(self):
        original = (self.source / "sdkconfig").read_bytes()
        with patch.dict(os.environ, {"IDF_PATH": "/user/idf", "PATH": "/user/bin"}), \
                patch.object(builder.subprocess, "run") as run:
            builder.build(self.args)
        self.assertEqual(run.call_count, 2)
        configure, compile = run.call_args_list
        command = configure.args[0]
        self.assertEqual(command[0], self.args.cmake)
        self.assertIn(f"-DPYTHON={self.sdk / 'venv/bin/python'}", command)
        self.assertIn(f"-DCMAKE_MAKE_PROGRAM={self.args.ninja}", command)
        self.assertIn(f"-DSDKCONFIG={self.work / 'sdkconfig'}", command)
        self.assertIn("-DIDF_TARGET=esp32c3", command)
        self.assertIn("-DPROJECT_VER=br-" + self.revision[:12], command)
        self.assertIn(f"-DEPASS_UOPBRIDGE_IMAGE={self.args.uopbridge_image}", command)
        self.assertIn(f"-DEPASS_SRGNBOOT_IMAGE={self.args.srgnboot_image}", command)
        self.assertEqual(compile.args[0], [self.args.cmake, "--build", str(self.work), "--parallel", "3"])
        for call in run.call_args_list:
            self.assertTrue(call.kwargs["check"])
            self.assertEqual(call.kwargs["env"]["IDF_PATH"], str(self.sdk / "sdk"))
            self.assertNotIn("/user", call.kwargs["env"]["PATH"])
        self.assertEqual((self.source / "sdkconfig").read_bytes(), original)

    def test_failed_configure_does_not_build(self):
        with patch.object(builder.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "cmake")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                builder.build(self.args)
        self.assertEqual(run.call_count, 1)

    def test_install_manifest_hashes_and_initial_flash_layout(self):
        builder.install(self.args)
        output = self.images / "esp"
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["chip"], "esp32c3")
        self.assertEqual(manifest["source_lock_sha256"], sha(self.source_lock.read_bytes()))
        self.assertEqual(manifest["source_revision"], self.revision)
        self.assertEqual(manifest["source_url"], self.source_url)
        self.assertEqual(manifest["sdk_lock_sha256"], sha(self.sdk_lock.read_bytes()))
        self.assertEqual(manifest["sdkconfig_sha256"], sha((self.work / "sdkconfig").read_bytes()))
        self.assertEqual(manifest["version"], "br-" + self.revision[:12])
        self.assertEqual((manifest["ota_target"], manifest["wire_target"], manifest["ota_file"]), ("bmc", 7, "epass_bmc.bin"))
        self.assertTrue(manifest["requires_explicit_selection"])
        expected = {"epass_bmc.bin", "bootloader.bin", "partition-table.bin", "ota_data_initial.bin", "flash_args.json"}
        self.assertEqual(set(manifest["artifacts"]), expected)
        for name, entry in manifest["artifacts"].items():
            data = (output / name).read_bytes()
            self.assertEqual(entry, {"bytes": len(data), "sha256": sha(data)})
        layout = json.loads((output / "flash_args.json").read_text())
        self.assertTrue(layout["initial_install_only"])
        self.assertEqual(layout["chip"], "esp32c3")
        self.assertEqual({int(address, 0): name for address, name in layout["flash_files"].items()},
                         {0: "bootloader.bin", 0x8000: "partition-table.bin", 0xF000: "ota_data_initial.bin",
                          0x20000: "epass_bmc.bin"})
        self.assertEqual(layout["write_flash_args"], self.layout["write_flash_args"])
        self.assertEqual(manifest["recovery_spl_sha256"], sha(self.args.uopbridge_image.read_bytes()))
        self.assertEqual(manifest["srgnboot_sha256"], sha(self.args.srgnboot_image.read_bytes()))
        self.assertNotIn("d1s_spl.bin", layout["flash_files"].values())

    def test_invalid_app_and_bootloader_rejected(self):
        for name in ("epass_bmc.bin", "bootloader/bootloader.bin"):
            path = self.work / name
            original = path.read_bytes()
            with self.subTest(name=name):
                path.write_bytes(b"not an ESP firmware")
                with self.assertRaises(ValueError):
                    builder.install(self.args)
                self.assertFalse((self.images / "esp/manifest.json").exists())
                path.write_bytes(original)

    def test_oversized_bootloader_rejected(self):
        (self.work / "bootloader/bootloader.bin").write_bytes(firmware().ljust(0x8001, b"\xff"))
        with self.assertRaises(ValueError):
            builder.install(self.args)

    def test_app_larger_than_ota_slot_rejected(self):
        path = self.work / "epass_bmc.bin"
        path.write_bytes(path.read_bytes().ljust(0x180001, b"\xff"))
        with self.assertRaisesRegex(ValueError, "OTA slot"):
            builder.install(self.args)

    def test_large_layout_requires_marker_and_ota_zero_at_high_address(self):
        (self.work / "partition_table/partition-table.bin").write_bytes(large_partition_table())
        with self.assertRaisesRegex(ValueError, "旧版 BMC"):
            builder.install(self.args)
        self.write_app(builder.project_version(self.revision), marker=b"EPN-LAY2")
        path = self.work / "epass_bmc.bin"
        path.write_bytes(path.read_bytes().ljust(0x1e0000, b"\xff"))
        with self.assertRaisesRegex(ValueError, "flasher_args"):
            builder.install(self.args)
        files = self.layout["flash_files"]
        files["0x220000"] = files.pop("0x20000")
        self.write_layout()
        builder.install(self.args)
        release = json.loads((self.images / "esp/manifest.json").read_bytes())
        self.assertEqual((release["bmc_layout"], release["bmc_bytes"]), (2, 0x1e0000))
        path.write_bytes(path.read_bytes() + b"\xff")
        with self.assertRaisesRegex(ValueError, "OTA slot"):
            builder.install(self.args)

    def test_initial_metadata_size_checked(self):
        (self.work / "ota_data_initial.bin").write_bytes(b"\xff" * 4096)
        with self.assertRaisesRegex(ValueError, "metadata"):
            builder.install(self.args)

    def test_wrong_flash_addresses_or_missing_targets_rejected(self):
        original = dict(self.layout["flash_files"])
        for address, replacement in (("0x20000", "0x9000"), ("0x0", "0x1000"), ("0xf000", None)):
            with self.subTest(address=address, replacement=replacement):
                mapping = dict(original)
                name = mapping.pop(address)
                if replacement:
                    mapping[replacement] = name
                self.layout["flash_files"] = mapping
                self.write_layout()
                with self.assertRaises(ValueError):
                    builder.install(self.args)

    def test_recovery_rebuild_invalidates_bmc(self):
        makefile = self.root / "Makefile"
        makefile.write_text(f"""BR2_PACKAGE_EPASS_BMC_FIRMWARE = y
EPASS_BMC_FIRMWARE_TARGET_BUILD = built
include {PACKAGE}/epass-bmc-firmware.mk
UOPBRIDGE_TARGET_INSTALL_IMAGES = recovery
SRGNBOOT_TARGET_INSTALL_IMAGES = normal
CH32_TOUCH_FIRMWARE_TARGET_INSTALL_IMAGES = touch
built:
	@echo rebuild
	@touch built
""")
        files = [self.root / name for name in ("recovery", "normal", "touch", "built")]
        for file in files:
            file.touch()
            os.utime(file, (12345, 12345))
        def run():
            return subprocess.check_output(["make", "-s", "-j2", "built"], cwd=self.root, text=True)
        self.assertEqual(run(), "")
        for file in files[:-1]:
            os.utime(self.root / "built", (12345, 12345))
            os.utime(file, (12346, 12346))
            self.assertEqual(run(), "rebuild\n")
            self.assertEqual(run(), "")
            os.utime(file, (12345, 12345))

    def test_unified_build_without_standalone_recovery(self):
        spl, bridge = unified_spl(hashlib.sha256((self.images / "ch32-touch.bin").read_bytes()).digest())
        self.args.srgnboot_image.write_bytes(spl)
        self.args.uopbridge_image.unlink()
        path = self.images / "uopbridge/bridge-srgncity.bin"
        path.write_bytes(bridge)
        self.write_app(builder.project_version(self.revision))
        with patch.object(builder.subprocess, "run") as run:
            builder.build(self.args)
            self.assertIn("-DEPASS_UOPBRIDGE_IMAGE=", run.call_args_list[0].args[0])
        builder.install(self.args)
        metadata = json.loads((self.images / "esp/manifest.json").read_bytes())
        self.assertNotIn("recovery_spl_sha256", metadata)
        self.assertEqual(metadata["recovery_bridge_sha256"], sha(bridge))
        path.write_bytes(bridge + b"x")
        with self.assertRaisesRegex(ValueError, "bridge"):
            builder.install(self.args)

    def test_recovery_corruption_rejected_before_install(self):
        original = self.args.uopbridge_image.read_bytes()
        for data in (b"", original[:-1], original[:-1] + b"X"):
            self.args.uopbridge_image.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "recovery SPL"):
                builder.install(self.args)
            self.assertFalse((self.images / "esp/manifest.json").exists())

    def test_new_recovery_requires_matching_app_before_publish(self):
        builder.install(self.args)
        published = self.images / "esp"
        original = {p.name: p.read_bytes() for p in published.iterdir()}
        replacement = bytearray(self.args.uopbridge_image.read_bytes())
        replacement[-1] = 2
        struct.pack_into("<I", replacement, 12, 0x5F0A6C39)
        struct.pack_into("<I", replacement, 12, sum(struct.unpack("<256I", replacement)) & 0xffffffff)
        self.args.uopbridge_image.write_bytes(replacement)
        with self.assertRaisesRegex(ValueError, "does not contain.*recovery SPL"):
            builder.install(self.args)
        self.assertEqual({p.name: p.read_bytes() for p in published.iterdir()}, original)

        self.write_app(builder.project_version(self.revision))
        builder.install(self.args)
        manifest = json.loads((published / "manifest.json").read_text())
        self.assertEqual(manifest["recovery_spl_sha256"], sha(replacement))
        self.assertIn(replacement, (published / "epass_bmc.bin").read_bytes())

    def test_invalid_spl_rejected(self):
        self.args.srgnboot_image.write_bytes(b"not a sunxi SPL")
        with self.assertRaises(ValueError):
            builder.install(self.args)

    def test_app_missing_srgnboot_rejected(self):
        self.write_app(builder.project_version(self.revision), embed=False)
        with self.assertRaisesRegex(ValueError, "srgnboot"):
            builder.install(self.args)

    def test_missing_build_product_does_not_publish(self):
        (self.work / "bootloader/bootloader.bin").unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            builder.install(self.args)
        self.assertFalse((self.images / "esp/manifest.json").exists())

    def test_failed_install_keeps_previously_published_artifacts(self):
        builder.install(self.args)
        output = self.images / "esp"
        original = {path.name: path.read_bytes() for path in output.iterdir()}
        (self.work / "epass_bmc.bin").write_bytes(b"invalid replacement")
        with self.assertRaises(ValueError):
            builder.install(self.args)
        self.assertEqual({path.name: path.read_bytes() for path in output.iterdir()}, original)


if __name__ == "__main__":
    unittest.main()
