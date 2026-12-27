#!/usr/bin/env python3
"""Build and describe BMC Git sources using the private SDK."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_source(source, lock_path):
    listed = set()
    for line in lock_path.read_text().splitlines():
        expected, name = line.split("  ", 1)
        path = source / name
        if (Path(name).is_absolute() or ".." in Path(name).parts or name in listed
                or not re.fullmatch(r"[0-9a-f]{64}", expected)):
            raise ValueError(f"Invalid source lock entry: {name}")
        if not path.resolve().is_relative_to(source.resolve()):
            raise ValueError(f"Source lock path leaves the source tree: {name}")
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"BMC source changed without updating its lock: {name}")
        listed.add(name)
    if not listed:
        raise ValueError("Empty source lock")
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if (relative.parts[0] in ("build", ".git") or "__pycache__" in relative.parts or
                path.name.startswith((".stamp_", ".files-list")) or
                str(relative) == ".applied_patches_list"):
            continue
        if path.is_file() and str(relative) not in listed:
            raise ValueError(f"Unlisted BMC source: {path}")
    return digest(lock_path)


def validate_revision(value):
    if value == "origin/master":
        return value
    if not re.fullmatch(r"[0-9a-fA-F]{40}", value):
        raise ValueError("BMC revision must be a complete 40-character hexadecimal Git commit")
    return value.lower()


def project_version(revision):
    return "br-" + revision.removeprefix("origin/")[:12]


def tree_digest(root):
    """Hash the files copied by Buildroot, excluding build and rsync metadata."""
    files = {}
    skip = {".git", ".svn", ".hg", ".bzr", "CVS", ".venv", ".pytest_cache", "__pycache__"}
    for directory, subdirs, names in os.walk(root, onerror=raise_walk_error):
        folder = Path(directory)
        subdirs[:] = [name for name in subdirs if name not in skip and not (
            folder == root and (name == "build" or name.startswith("build-")))]
        for name in subdirs + names:
            if name in skip or (folder == root and (
                    name in {"sdkconfig.old", ".applied_patches_list"} or
                    name.startswith((".stamp_", ".files-list")))):
                continue
            path = folder / name
            if path.is_symlink():
                raise ValueError(f"Cannot verify symlink in BMC override: {path.relative_to(root)}")
            if path.is_file():
                files[str(path.relative_to(root))] = digest(path)
            elif not path.is_dir():
                raise ValueError(f"Unsupported BMC source entry: {path.relative_to(root)}")
    if not files:
        raise ValueError("Empty BMC source tree")
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def raise_walk_error(error):
    raise error


def override_identity(root, synced=None):
    root = root.resolve()
    tree = tree_digest(root)
    if synced is not None and tree_digest(synced) != tree:
        raise ValueError("BMC override differs from the synced source tree; run "
                         "epass-bmc-firmware-dirclean then rebuild")
    revision = dirty = None
    if (root / ".git").exists():
        def git(*args):
            return subprocess.check_output(["git", "--no-optional-locks", "-C", root, *args]).strip()
        revision = validate_revision(git("rev-parse", "HEAD").decode())
        dirty = bool(git("status", "--porcelain", "--untracked-files=normal"))
    # esp_app_desc_t.version[32] includes the terminating NUL.
    base = revision[:12] if revision else "tree"
    version = f"local-{base}-{tree[:12]}"
    return {"source_url": "local-override", "source_revision": revision, "source_dirty": dirty,
            "source_tree_sha256": tree, "version": version}


def source_identity(args):
    if getattr(args, "override_source", None) is not None:
        return override_identity(args.override_source, args.source.resolve())
    revision = validate_revision(args.revision)
    return {"version": project_version(revision), "source_revision": revision, "source_url": args.source_url}


def build_environment(sdk):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("IDF_", "ESP_", "PYTHON", "PIP_")) or key in (
                "CC", "CXX", "CPP", "AR", "AS", "LD", "CFLAGS", "CPPFLAGS", "CXXFLAGS",
                "LDFLAGS", "CROSS_COMPILE", "CMAKE_TOOLCHAIN_FILE", "VIRTUAL_ENV",
                "CMAKE_PREFIX_PATH", "CMAKE_MODULE_PATH", "CMAKE_GENERATOR",
                "PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_SYSROOT_DIR",
                "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH",
                "COMPILER_PATH", "GCC_EXEC_PREFIX"):
            env.pop(key, None)
    env.update(IDF_PATH=str(sdk / "sdk"), IDF_TOOLS_PATH=str(sdk / "tools"),
               IDF_PYTHON_ENV_PATH=str(sdk / "venv"), IDF_COMPONENT_MANAGER="0",
               IDF_PYTHON_CHECK_CONSTRAINTS="no",
               IDF_TARGET="esp32c3", PYTHONNOUSERSITE="1", SOURCE_DATE_EPOCH="1789862400")
    env["PATH"] = os.pathsep.join([str(sdk / "venv/bin"), str(sdk / "toolchain/bin"),
                                  str(sdk.parents[1] / "bin"), os.defpath])
    return env


def build(args):
    source = args.source.resolve()
    identity = source_identity(args)
    if args.source_lock is not None:
        check_source(source, args.source_lock)
    work = source / "build"
    work.mkdir(exist_ok=True)
    if "source_tree_sha256" in identity:
        (work / "bmc-source.json").unlink(missing_ok=True)
    compile_image(args, source, work, identity["version"])
    if "source_tree_sha256" in identity:
        if source_identity(args) != identity:
            raise ValueError("BMC override changed during build")
        (work / "bmc-source.json").write_text(json.dumps(identity, sort_keys=True))


def compile_image(args, source, work, version, *, migrator=False):
    if migrator:
        # Flash verification runs on the main task before the radio starts.
        config = (source / "sdkconfig").read_text()
        for key in ("ESP_MAIN_TASK_STACK_SIZE", "MAIN_TASK_STACK_SIZE"):
            config = re.sub(rf"(?m)^CONFIG_{key}=\d+$", f"CONFIG_{key}=8192", config)
        (work / "sdkconfig").write_text(config)
    else:
        shutil.copyfile(source / "sdkconfig", work / "sdkconfig")
    sdk = args.sdk.resolve()
    env = build_environment(sdk)
    python = sdk / "venv/bin/python"
    recovery = args.uopbridge_image or args.srgnboot_image.parent / "uopbridge/d1s-recovery-spl.bin"
    combined = args.srgnboot_image.read_bytes()[48:52] == b"SC8S"
    subprocess.run([args.cmake, "-S", str(source), "-B", str(work), "-G", "Ninja",
                    f"-DCMAKE_MAKE_PROGRAM={args.ninja}", f"-DPYTHON={python}",
                    "-DIDF_TARGET=esp32c3", f"-DSDKCONFIG={work / 'sdkconfig'}",
                    f"-DSDKCONFIG_DEFAULTS={source / 'sdkconfig.defaults'}",
                    f"-DPROJECT_VER={version}", "-DPYTHON_DEPS_CHECKED=1",
                    f"-DEPASS_LAYOUT_MIGRATOR={'ON' if migrator else 'OFF'}",
                    f"-DEPASS_UOPBRIDGE_IMAGE={'' if combined else recovery.resolve()}",
                    f"-DEPASS_SRGNBOOT_IMAGE={args.srgnboot_image.resolve()}"],
                   env=env, check=True)
    subprocess.run([args.cmake, "--build", str(work), "--parallel", str(args.jobs)], env=env, check=True)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_app(path, version, elf_hash):
    helper = load_module("esp_image_check", Path(__file__).resolve().parents[2] / "flasher/flash_esp.py")
    app = helper.validate_firmware(path, role="app")
    # The first DROM segment starts at 32. Offsets in esp_app_desc_t are 16 and 144.
    if app[48:80] != version.encode("ascii").ljust(32, b"\0") or app[176:208].hex() != elf_hash:
        raise ValueError("BMC application descriptor version or ELF digest mismatch")
    return app


def layout_fields(directory, app):
    helper = load_module("esp_image_check", Path(__file__).resolve().parents[2] / "flasher/flash_esp.py")
    table = (directory / "partition-table.bin").read_bytes()
    fields = helper.release_bmc_fields(table, app)
    if helper.active_slot((directory / "ota_data_initial.bin").read_bytes()) != 0:
        raise ValueError("Initial OTA metadata must select ota_0")
    return fields


def recovery_fields(images, app):
    spl = (images / "srgnboot.bin").read_bytes()
    if spl[48:52] == b"SC8S":
        helper = load_module("esp_image_check", Path(__file__).resolve().parents[2] / "flasher/flash_esp.py")
        helper.base_info(spl)
        bridge = helper.recovery_bridge(spl)
        if spl not in app or bridge != (images / "uopbridge/bridge-srgncity.bin").read_bytes():
            raise ValueError("BMC unified srgnboot and recovery bridge do not match the current build")
        return {"recovery_bridge_sha256": hashlib.sha256(bridge).hexdigest()}

    data = (images / "uopbridge/d1s-recovery-spl.bin").read_bytes()
    if (not 0x400 <= len(data) <= 0x20000 or len(data) % 0x400 or
            data[4:12] != b"eGON.BT0" or struct.unpack_from("<I", data, 16)[0] != len(data)):
        raise ValueError("invalid uopbridge recovery SPL header")
    words = struct.unpack(f"<{len(data) // 4}I", data)
    if (sum(words) - words[3] + 0x5F0A6C39) & 0xffffffff != words[3]:
        raise ValueError("invalid uopbridge recovery SPL checksum")
    if data not in app:
        raise ValueError("BMC app does not contain the current uopbridge recovery SPL")
    return {"recovery_spl_sha256": hashlib.sha256(data).hexdigest()}


def prepare_install(args, output):
    source = args.source.resolve()
    identity = source_identity(args)
    source_hash = check_source(source, args.source_lock) if args.source_lock is not None else None
    build_dir = source / "build"
    if "source_tree_sha256" in identity:
        record = build_dir / "bmc-source.json"
        if not record.is_file() or json.loads(record.read_text()) != identity:
            raise ValueError("BMC override changed since build or build record missing")
    images = args.images.resolve()
    files = {"epass_bmc.bin": "epass_bmc.bin", "bootloader.bin": "bootloader/bootloader.bin",
             "partition-table.bin": "partition_table/partition-table.bin",
             "ota_data_initial.bin": "ota_data_initial.bin"}
    for name, built in files.items():
        path = build_dir / built
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing BMC build product: {path}")
        shutil.copyfile(path, output / name)
    helper = load_module("esp_image_check", Path(__file__).resolve().parents[2] / "flasher/flash_esp.py")
    elf_hash = digest(build_dir / "epass_bmc.elf")
    app = validate_app(output / "epass_bmc.bin", identity["version"], elf_hash)
    srgnboot = (images / "srgnboot.bin").read_bytes()
    if (len(srgnboot) < 0x400 or len(srgnboot) > 0x20000 or len(srgnboot) % 0x400 or
            srgnboot[4:12] != b"eGON.BT0" or struct.unpack_from("<I", srgnboot, 16)[0] != len(srgnboot)
            or srgnboot not in app):
        raise ValueError("BMC app does not contain the current srgnboot image")
    recovery = recovery_fields(images, app)
    touch = (images / "ch32-touch.bin").read_bytes()
    touch_hash = hashlib.sha256(touch).digest()
    if (not touch or touch not in app or touch_hash not in srgnboot):
        raise ValueError("BMC and srgnboot must contain matching FR4 firmware and digest")
    helper.validate_firmware(output / "bootloader.bin")
    if (output / "bootloader.bin").stat().st_size > 0x8000:
        raise ValueError("ESP bootloader overlaps partition table")
    table = (output / "partition-table.bin").read_bytes().ljust(4096, b"\xff")
    slots, (ota_offset, ota_size) = helper.parse_layout(table)
    if (output / "ota_data_initial.bin").stat().st_size != ota_size:
        raise ValueError("Initial OTA metadata has unexpected size")
    fields = layout_fields(output, app)
    layout = json.loads((build_dir / "flasher_args.json").read_text())
    built_files = {built: name for name, built in files.items()}
    flash_files = {address: built_files[path] for address, path in layout["flash_files"].items()}
    expected_layout = {0: "bootloader.bin", 0x8000: "partition-table.bin",
                       ota_offset: "ota_data_initial.bin", slots[0][0]: "epass_bmc.bin"}
    if {int(address, 0): name for address, name in flash_files.items()} != expected_layout:
        raise ValueError("ESP flasher_args.json does not match partition layout")
    initial = {"chip": "esp32c3", "initial_install_only": True,
               "flash_files": flash_files, "write_flash_args": layout["write_flash_args"]}
    (output / "flash_args.json").write_text(json.dumps(initial, indent=2) + "\n")
    artifacts = {}
    for name in [*files, "flash_args.json"]:
        path = output / name
        artifacts[name] = {"bytes": path.stat().st_size, "sha256": digest(path)}
    manifest = {"schema_version": 1, "chip": "esp32c3", "idf_version": "6.0.2",
                **identity, **fields, "source_lock_sha256": source_hash, "app_elf_sha256": elf_hash,
                "sdk_lock_sha256": digest(args.sdk_lock),
                "sdkconfig_sha256": digest(build_dir / "sdkconfig"),
                "ota_target": "bmc", "wire_target": 7, "ota_file": "epass_bmc.bin",
                "touch_sha256": touch_hash.hex(),
                "touch_version": struct.unpack_from("<I", touch, len(touch)-8)[0],
                **recovery,
                "srgnboot_sha256": hashlib.sha256(srgnboot).hexdigest(),
                "requires_explicit_selection": True, "artifacts": artifacts}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(f"BMC images: {output}, app {artifacts['epass_bmc.bin']['bytes']} bytes")


def install(args):
    images = args.images.resolve()
    images.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".esp-stage-", dir=images) as directory:
        staging = Path(directory)
        prepare_install(args, staging)
        output = images / "esp"
        output.mkdir(exist_ok=True)
        # Publish metadata last so interrupted copies cannot validate as a complete new release.
        for path in sorted(staging.iterdir(), key=lambda path: path.name == "manifest.json"):
            path.replace(output / path.name)
        (output / "d1s_spl.bin").unlink(missing_ok=True)


OLD_LOADER = "d03b10649c5b2abb65761cd9fdeff91f4517efa7baf7995dfdf74423207adc29"
OLD_TABLE = "93440517a2e5c2bcde8cc3ee3be0cae3ec27e50995a566018b45b7c38f06d2b8"
NEW_TABLE = "2f945b340086c49e7ca216687a970f81b59b91bbe722b35c806d7907c73696d9"


def legacy_version(path, helper):
    def check(read):
        table = hashlib.sha256(read("esp/partition-table.bin")).hexdigest()
        if (hashlib.sha256(read("esp/bootloader.bin")).hexdigest() != OLD_LOADER or
                table not in (OLD_TABLE, NEW_TABLE)):
            raise ValueError(f"Unsupported legacy bootloader or partition table: {path}")
        app = helper.validate_firmware(path, data=read("esp/epass_bmc.bin"), role="app")
        # A small v2 application can be installed over USB without changing the device table.
        if (table == NEW_TABLE) != (app[288:296] == b"EPN-LAY2"):
            raise ValueError(f"Application and bundled partition table disagree: {path}")
        version = app[48:80].split(b"\0", 1)[0].decode("ascii")
        if len(app) > 0x180000 or not re.fullmatch("br-[0-9a-f]{12}", version):
            raise ValueError(f"Not a pinned legacy build: {path}")
        return version
    if path.is_dir():
        return check(lambda name: (path / name).read_bytes())
    with zipfile.ZipFile(path) as archive:
        return check(archive.read)


def migration(args):
    helper = load_module("esp_image_check", Path(__file__).resolve().parents[2] / "flasher/flash_esp.py")
    versions = sorted({legacy_version(path, helper) for path in args.legacy})
    source, work = args.source.resolve(), args.work.resolve()
    if work.is_relative_to(source) or args.staging.resolve().is_relative_to(source):
        raise ValueError("Build and stage the migration outside the BMC source tree")
    work.mkdir(parents=True, exist_ok=True)
    out = args.buildroot_output.resolve()
    args.sdk = out / "host/opt/esp-idf"
    args.ninja = out / "host/bin/ninja"
    args.srgnboot_image = out / "images/srgnboot.bin"
    args.uopbridge_image = None
    inputs = [args.srgnboot_image, out / "images/ch32-touch.bin"]
    recovery = "bridge-srgncity.bin" if args.srgnboot_image.read_bytes()[48:52] == b"SC8S" else "d1s-recovery-spl.bin"

    def fingerprint():
        key = tree_digest(source) + digest(out / "images/uopbridge" / recovery) + "".join(map(digest, inputs))
        return hashlib.sha256(key.encode()).hexdigest()

    stamp = fingerprint()
    version = "mig2-" + stamp[:16]
    compile_image(args, source, work, version, migrator=True)
    app = helper.validate_firmware(work / "epass_bmc.bin")
    table = (work / "partition_table/partition-table.bin").read_bytes()
    if stamp != fingerprint():
        raise ValueError("BMC migration source or payload changed during the build")
    recovery_fields(out / "images", app)
    if (digest(work / "bootloader/bootloader.bin") != OLD_LOADER or
            hashlib.sha256(table).hexdigest() != NEW_TABLE or table not in app or
            not 296 <= len(app) <= 0x180000 or app[288:296] != b"EPN-MIG2" or
            app[48:80] != version.encode().ljust(32, b"\0") or
            app[80:112] != b"epass_bmc".ljust(32, b"\0") or
            app[176:208].hex() != digest(work / "epass_bmc.elf") or
            any(path.read_bytes() not in app for path in inputs)):
        raise ValueError("Invalid migration application, source, layout or bootloader")
    sha = hashlib.sha256(app).hexdigest()
    name = f"bmc-migrate-v2-{sha}.bin"
    manifest = dict(schema=1, platform="srgncity", to=2, versions=versions,
                    bridge=dict(path=name, bytes=len(app), sha256=sha, version=version))
    manifest["from"] = 1
    dest = args.staging.resolve() / "migrations"
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as directory:
        tmp = Path(directory)
        (tmp / name).write_bytes(app)
        (tmp / "v2.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        (tmp / name).replace(dest / name)
        (tmp / "v2.json").replace(dest / "v2.json")
    print(f"Migration {version}: {len(app)} bytes, {dest / 'v2.json'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    move = commands.add_parser("migration", help="stage a separate phone migration, never a regular OTA")
    for key in ("source", "work", "staging", "buildroot-output"):
        move.add_argument("--" + key, type=Path, required=True)
    move.add_argument("--legacy", type=Path, action="append", required=True,
                      help="trusted ZIP or images directory for each build allowed on the old layout")
    move.add_argument("--cmake", default=shutil.which("cmake") or "cmake")
    move.add_argument("--jobs", type=int, default=1)
    compile = commands.add_parser("build")
    compile.add_argument("--source", type=Path, required=True)
    compile.add_argument("--sdk", type=Path, required=True)
    compile.add_argument("--cmake", required=True)
    compile.add_argument("--ninja", required=True)
    compile.add_argument("--uopbridge-image", type=Path, help="external recovery SPL for legacy srgnboot")
    compile.add_argument("--srgnboot-image", type=Path, required=True)
    compile.add_argument("--jobs", type=int, default=1)
    output = commands.add_parser("install")
    output.add_argument("--source", type=Path, required=True)
    output.add_argument("--images", type=Path, required=True)
    output.add_argument("--sdk-lock", type=Path, required=True)
    for command in (compile, output):
        command.add_argument("--source-lock", type=Path)
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("--revision", type=validate_revision)
        source.add_argument("--override-source", type=Path)
        command.add_argument("--source-url")
    args = parser.parse_args()
    if args.command == "migration":
        return migration(args)
    if bool(args.revision) != bool(args.source_url):
        parser.error("--source-url is only required with --revision")
    (build if args.command == "build" else install)(args)


if __name__ == "__main__":
    main()
