"""Shared EPPK metadata, payload validation and APKv3 feed writer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import subprocess
import tempfile
import uuid

from epntool_compat import ABI, ARCH, PLATFORM, SCHEMA, compatibility, dependencies, matches, tags

PREINSTALLED = {"quick_start", "wifi_display"}
COMPONENTS = {
    "drm_app": ("主界面", "应用启动、文件管理和系统设置", ["root/app_720", "root/res"]),
    "usb": ("USB 服务", "USB 模式切换和设备管理", ["usr/sbin/usb_aio_handler", "usr/sbin/usbaioctl"]),
    "files": ("无线文件服务", "蓝牙和 Wi-Fi 文件传输", ["usr/bin/epnfiles"]),
    "display": ("远程显示服务", "USB 和无线副屏接收器", [
        "usr/bin/epass-remote-disp", "usr/share/epass-remote-disp/drivers.iso"]),
    "fonts": ("系统字体", "主界面和应用共用的字体", ["usr/share/fonts/epass"]),
}


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def validate_tree(path):
    files = set()
    seen = set()
    for f in sorted(path.rglob("*")):
        name = f.relative_to(path).as_posix()
        st = f.lstat()
        if (name.casefold() in seen or len(name.encode()) > 192 or
                not re.fullmatch(r"[a-zA-Z0-9_.+@ -]+", f.name) or f.name.endswith((" ", ".")) or
                re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", f.name, re.I)):
            raise ValueError(f"non-portable path: {name}")
        seen.add(name.casefold())
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size >= 2**32:
            raise ValueError(f"not a portable ordinary file: {name}")
        files.add(name)
    return files


def validate_usb_mode(config):
    """Match the launcher contract without adding plugin state to the catalog."""
    if "usb_mode" not in config:
        return
    mode = config["usb_mode"]
    if not isinstance(mode, dict) or config["type"] not in ("fg", "bg"):
        raise ValueError("usb_mode requires an fg or bg app and an object")
    ident = mode.get("id")
    if (not isinstance(ident, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", ident)
            or ident in {"greeter", "epass", "mtp", "fido", "charge", "none"}):
        raise ValueError("invalid or reserved usb_mode.id")
    for key, limit in (("name", 39), ("description", 383)):
        value = mode.get(key)
        if (not isinstance(value, str) or not value or len(value.encode()) > limit or "\0" in value
                or (key == "name" and re.search(r"[\r\n\t]", value))):
            raise ValueError(f"invalid usb_mode.{key}")
    if (mode.get("exclusive") is not True or mode.get("requires_host") is not True
            or mode.get("remember") is not False):
        raise ValueError("usb_mode requires exclusive=true, requires_host=true and remember=false")
    for key in ("hide_from_apps", "requires_bmc_hci"):
        if key in mode and not isinstance(mode[key], bool):
            raise ValueError(f"invalid usb_mode.{key}")


def package_record(path, kind, revision):
    slug = path.name
    if slug == "platform" or not re.fullmatch("[a-z][a-z0-9_-]{0,33}", slug):
        raise ValueError(f"invalid app directory {slug}")
    files = validate_tree(path)
    row = dict(id=slug, name=slug, package="epass-" + slug.replace("_", "-"), kind=kind, sd=False)
    spec = dict(platforms=[PLATFORM], arch=[ARCH], abi=[ABI])
    if kind == "app":
        config = json.loads((path / "appconfig.json").read_text())
        exe = config["executable"]
        exe = exe["file"] if isinstance(exe, dict) else exe
        if (config["version"] != 2 or config["type"] not in ("fg", "fg_ext", "bg") or
                exe not in files or "/" in exe or not os.access(path / exe, os.X_OK)):
            raise ValueError(f"invalid executable or config in {path}")
        validate_usb_mode(config)
        version = str(config["app_ver"])
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version) or len(version) > 31:
            raise ValueError(f"invalid app_ver in {path}")
        support = config.get("compatibility", {})
        if not isinstance(support, dict) or set(support) - set(spec):
            raise ValueError(f"invalid compatibility in {path}")
        spec.update(support)
        extensions = config.get("extensions", [])
        if not isinstance(extensions, list) or not all(isinstance(v, str) and v for v in extensions):
            raise ValueError(f"invalid extensions in {path}")
        icon = config.get("icon", "")
        if icon and icon not in files:
            raise ValueError(f"missing icon in {path}")
        row.update(name=config.get("name") or slug, description=config.get("description") or "(无描述)",
                   app_ver=version, uuid=str(uuid.UUID(config["uuid"])), entry=exe,
                   type=config["type"], icon=icon, extensions=extensions,
                   sd=config["type"] != "bg" and slug not in PREINSTALLED)
    else:
        row["name"], row["description"], _ = COMPONENTS[slug]
        version = "1"
    row["compatibility"] = compatibility(spec)
    if row["compatibility"]["arch"] != [ARCH]:
        raise ValueError(f"this toolchain targets {ARCH}")
    row["version"] = f"{version}-r{revision}"
    return row


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n")


def create_feed(feed, rows, system=False):
    feed.mkdir(parents=True, exist_ok=True)
    command = ["apk", "mkpkg", "-I", f"arch:{ARCH}"]
    with tempfile.TemporaryDirectory(dir=feed.parent) as tmp:
        staged = Path(tmp)

        def emit(name, version, options):
            out = staged / f"{name}-{version}.eppk"
            subprocess.run([*command, "-I", f"name:{name}", "-I", f"version:{version}",
                            *options, "-o", out], check=True)
            return dict(file=out.name, bytes=out.stat().st_size, sha256=digest(out))

        catalog = dict(schema=SCHEMA, platform=PLATFORM, arch=ARCH, abi=ABI, items=[])
        if system:
            catalog["platform_package"] = emit("epass-platform", f"{ABI}-r0", ["-I", f"provides:epass-abi={ABI}"])
        for row, directory in rows:
            spec = row["compatibility"]
            if system and not matches(spec, PLATFORM, ARCH, ABI):
                raise ValueError(f"incompatible built-in package: {row['id']}")
            with tempfile.TemporaryDirectory(dir=staged) as tree:
                base = Path(tree)
                sub = "app" if row["kind"] == "app" else "components"
                staged_app = base / sub / row["id"]
                shutil.copytree(directory, staged_app)
                if row["kind"] == "app":
                    config_path = staged_app / "appconfig.json"
                    config = json.loads(config_path.read_bytes())
                    if str(uuid.UUID(config["uuid"])) != row["uuid"]:
                        raise ValueError(f"application UUID changed while packaging {directory}")
                    if config["uuid"] != row["uuid"]:
                        config["uuid"] = row["uuid"]
                        dump(config_path, config)
                for f in [base, *base.rglob("*")]:
                    if f.is_dir():
                        f.chmod(0o755)
                    if f.stat().st_uid or f.stat().st_gid:
                        os.chown(f, 0, 0)
                pkg = emit(row["package"], row["version"], ["-I", "depends:" + " ".join(dependencies(spec)),
                           "-I", "tags:" + " ".join(tags(spec)),
                           "-I", "description:" + row["description"], "-F", tree])
                catalog["items"].append({**row, **pkg})
        dump(staged / "packages.json", catalog)
        for f in staged.glob("*.eppk"):
            f.replace(feed / f.name)
        (staged / "packages.json").replace(feed / "packages.json")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("app", type=Path)
    parser.add_argument("feed", type=Path)
    parser.add_argument("--revision", type=int, default=0)
    args = parser.parse_args()
    if args.revision < 0 or not os.getenv("FAKEROOTKEY"):
        parser.error("run using fakeroot and a nonnegative package revision")
    app = args.app.resolve()
    feed = args.feed.resolve()
    if feed.is_relative_to(app):
        parser.error("输出目录不能放在应用目录内")
    row = package_record(app, "app", args.revision)
    create_feed(feed, [(row, app)])
    print(feed / f"{row['package']}-{row['version']}.eppk")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"打包失败：{exc}")
