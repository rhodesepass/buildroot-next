#!/usr/bin/env python3
"""Build the D1s system and optional application packages from a private fakeroot tree."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "package/epntool"))
from epntool_compat import ABI, ARCH, PLATFORM, SCHEMA
from epntool_pack import COMPONENTS, PREINSTALLED, create_feed, digest, dump, package_record


def prepare_mounts(root):
    # Git does not preserve empty directories. PID 1 cannot create them on
    # the read-only lower filesystem, even before the first overlay mount.
    empty_mounts = ("overlay", "newroot", "rom", "assets", "dispimg")
    for name in ("dev", "proc", "sys", "root", "app", *empty_mounts):
        path = root / name
        if name in empty_mounts and not path.is_symlink() and not path.exists():
            path.mkdir(mode=0o755)
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"/preinit requires a real directory at /{name}")


def image_id(root):
    h = hashlib.sha256()
    for f in sorted(root.rglob("*")):
        name = f.relative_to(root).as_posix()
        if name in ("usr/lib/epass/rootfs-id", "THIS_IS_NOT_YOUR_ROOT_FILESYSTEM"):
            continue
        st = f.lstat()
        payload = os.readlink(f) if f.is_symlink() else digest(f) if f.is_file() else ""
        h.update(json.dumps([name, st.st_mode, st.st_uid, st.st_gid, payload]).encode() + b"\0")
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tree", type=Path)
    parser.add_argument("--app-feed", type=Path, help="build just this app into an independent repository")
    parser.add_argument("--revision", type=int, default=int(os.getenv("EPASS_PACKAGE_REVISION", "2")))
    args = parser.parse_args()
    if args.revision < 0 or not os.getenv("FAKEROOTKEY"):
        parser.error("run using fakeroot and a nonnegative package revision")
    root = args.tree.resolve()
    if args.app_feed:
        create_feed(args.app_feed.resolve(), [(package_record(root, "app", args.revision), root)])
        return
    if not (root / "usr/bin/apk").is_file() or not (root / "usr/bin/epass-packages").is_file():
        raise ValueError("enable BR2_PACKAGE_EPASS_PACKAGES")
    prepare_mounts(root)
    version = (Path(__file__).resolve().parents[1] / "release-version").read_text().strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError("invalid ePass release version")
    (root / "usr/lib/os-release").write_text(
        f'NAME="ePass Next"\nID=epass-next\nVERSION="{version}"\n'
        f'VERSION_ID={version}\nPRETTY_NAME="ePass Next {version}"\n'
    )
    images = Path(os.environ["BINARIES_DIR"])
    feed = images / "packages"
    base = root / "usr/lib/epass"
    apps = base / "apps"
    apps.mkdir(parents=True)
    rows, optional = [], []
    for directory in sorted((root / "app").iterdir()):
        row = package_record(directory, "app", args.revision)
        if directory.name in PREINSTALLED:
            rows.append((row, directory.rename(apps / directory.name)))
        else:
            optional.append((row, directory))
    if not (apps / "quick_start").is_dir():
        raise ValueError("missing quick_start")
    for slug, (_, _, files) in COMPONENTS.items():
        dest = base / "components" / slug
        dest.mkdir(parents=True)
        for name in files:
            f = root / name
            if not f.exists():
                raise ValueError(f"missing component: {f}")
            f.rename(dest / f.name)
            if slug != "drm_app":
                f.symlink_to(f"/run/epass-packages/live/{slug}/{f.name}")
        rows.append((package_record(dest, "component", args.revision), dest))
    for field in ("uuid", "package", "id"):
        values = [r[field] for r, _ in rows + optional if field in r]
        if len(set(values)) != len(values):
            raise ValueError(f"duplicate {field}")
    for directory in (feed, images / "apps"):
        previous = directory / "packages.json"
        if not previous.exists():
            continue
        old = json.loads(previous.read_text())
        for entry in [*old["items"], old.get("platform_package", {})]:
            name = entry.get("file", "")
            if re.fullmatch(r"epass-[a-z0-9_.+-]+[.](apk|eppk)", name):
                (directory / name).unlink(missing_ok=True)
    for name in ("packages.sig", "packages.adb", "keys/epass.rsa.pub"):
        (feed / name).unlink(missing_ok=True)
    create_feed(images / "apps", optional)
    for _, directory in optional:
        shutil.rmtree(directory)
    create_feed(feed, rows, system=True)
    shutil.copyfile(feed / f"epass-platform-{ABI}-r0.eppk", base / "platform.eppk")
    dump(root / "usr/share/epass/packages.json", dict(schema=SCHEMA, platform=PLATFORM, arch=ARCH,
                                                     abi=ABI, items=[r for r, _ in rows]))
    rid = image_id(root)
    (base / "rootfs-id").write_text(rid + "\n")
    (feed / "rootfs-id").write_text(rid + "\n")
    print(f"ePass rootfs {rid} ({len(rows)} system packages, {len(optional)} optional apps)")


if __name__ == "__main__":
    main()
