"""Export immutable artifacts and a versioned static ePass repository."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from PIL import Image
from epntool_compat import SCHEMA, compatibility, dependencies, overlap, tags


def apk_order(version):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)*)-r([0-9]+)", version)
    if not match:
        raise ValueError("包版本须为数字版本加 -r 修订号")
    return tuple(map(int, match[1].split("."))), int(match[2])


def put(root, folder, suffix, contents):
    digest = hashlib.sha256(contents).hexdigest()
    name = f"{folder}/{digest}.{suffix}"
    path = root / name
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"仓库文件损坏：{name}")
    else:
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
            tmp.write(contents)
        os.chmod(tmp.name, 0o644)
        os.replace(tmp.name, path)
    return dict(path=name, bytes=len(contents), sha256=digest)


def icon(root, pkg, row):
    if row["kind"] != "app" or not row.get("icon"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["apk", "--no-network", "--allow-untrusted", "extract",
                        "--destination", tmp, str(pkg)], check=True, stdout=subprocess.DEVNULL)
        base = Path(tmp) / "app" / row["id"]
        path = (base / row["icon"]).resolve()
        if not path.is_relative_to(Path(tmp).resolve()) or not path.is_relative_to(base.resolve()):
            raise ValueError("应用图标路径越界")
        with Image.open(path) as source:
            if max(source.size) > 4096:
                raise ValueError("应用图标尺寸超限")
            source.thumbnail((96, 96), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            source.convert("RGBA").save(out, format="PNG", optimize=True)
        return put(root, "icons", "png", out.getvalue())


def read_changelogs(specs):
    notes = {}
    for spec in specs or ():
        key, sep, path = spec.partition("=")
        if not sep or not path or not key or key in notes:
            raise ValueError("请为每个目标指定一次 --changelog 目标=文件")
        text = Path(path).read_text(encoding="utf-8-sig").strip()
        if not text or len(text) > 4096:
            raise ValueError(f"{key} 更新日志应为 1 到 4096 个字符")
        notes[key] = text
    return notes


def add_version(versions, entry, order):
    order(entry["version"])
    for existing in versions:
        if existing["version"] == entry["version"] and overlap(existing["compatibility"], entry["compatibility"]):
            if "changelog" in existing and "changelog" not in entry:
                entry = dict(entry, changelog=existing["changelog"])
            if existing != entry:
                raise ValueError(f"版本 {entry['version']} 已存在且内容不同，请提高版本或修订号")
            return
    versions.append(entry)
    versions.sort(key=lambda r: order(r["version"]), reverse=True)


def verify_package(pkg, row):
    raw = subprocess.check_output(["apk", "--no-network", "--allow-untrusted", "adbdump",
                                   "--format", "json", str(pkg)])
    info = json.loads(raw)["info"]
    spec = row["compatibility"]
    if (info["name"] != row["package"] or info["version"] != row["version"]
            or [info["arch"]] != spec["arch"] or sorted(info.get("tags", [])) != sorted(tags(spec))
            or sorted(info.get("depends", [])) != sorted(dependencies(spec))):
        raise ValueError(f"包头与兼容条件不匹配：{pkg.name}")


def add_firmware(root, manifest, archive, version, changelog=None):
    from epntool_packages import bmc_release_fields, release_catalog, verify_system_images
    if not version or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise ValueError("请用 --release 指定数字发布版本，例如 2026.12.13.1")
    payload = archive.read_bytes()
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        data, _ = release_catalog(z)
        verify_system_images(data)
        index = json.loads(z.read("packages/packages.json"))
        names = z.namelist()
        expected = {"release-manifest.json", "packages/packages.json", *data["artifacts"]}
        if any(name.lower().endswith(".eppk") for name in names):
            raise ValueError("固件 ZIP 不应携带 .eppk，请单独发布组件")
        if set(names) != expected or len(names) != len(expected):
            raise ValueError("固件 ZIP 文件与发布清单不一致")
        targets = {}
        for name, record in data["artifacts"].items():
            target = record.get("ota_target")
            blob = z.read(name)
            if len(blob) != record["bytes"] or hashlib.sha256(blob).hexdigest() != record["sha256"]:
                raise ValueError(f"固件内容与清单不符：{name}")
            if target in ("boot", "rootfs", "opensbi", "bmc"):
                targets[target] = record["sha256"]
        row = dict(version=version, rootfs=data["packages"]["rootfs_id"], abi=data["packages"]["abi"],
                   compatibility=compatibility(dict(platforms=[index["platform"]], arch=[index["arch"]]), firmware=True),
                   linux=data.get("linux_version", ""), bmc=data.get("esp_firmware", {}).get("version", ""),
                   touch=data.get("touch_firmware", {}).get("firmware_version", ""), targets=targets,
                   **bmc_release_fields(z, data), artifact=put(root, "firmware", "zip", payload))
    if changelog:
        row["changelog"] = changelog
    add_version(manifest["firmware"], row, lambda v: tuple(map(int, v.split("."))))


def export(args, images):
    root = args.output
    if not root or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.channel):
        raise ValueError("需要 --output 目录和有效的 --channel")
    root.mkdir(parents=True, exist_ok=True)
    # manifest.json itself is replaced. Lock the stable directory inode from
    # the first read through conflict checks and the final atomic publication.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _export_locked(args, images, root)
    finally:
        os.close(fd)


def _export_locked(args, images, root):
    from epntool_packages import bundle, feed_items
    notes = read_changelogs(getattr(args, "changelog", None))
    path = root / "manifest.json"
    header = dict(schema=SCHEMA, channel=args.channel)
    doc = json.loads(path.read_bytes()) if path.exists() else dict(header, packages=[], firmware=[])
    if any(doc.get(k) != v for k, v in header.items()):
        raise ValueError("已有仓库的格式或渠道不同")
    if args.feed and args.feed.is_file():
        if args.scope:
            raise ValueError("导入固件 ZIP 时无需指定包范围")
        add_firmware(root, doc, args.feed, args.release, notes.pop("firmware", None))
    else:
        if args.feed and not args.scope:
            raise ValueError("单独导入目录需要指定 --scope system 或 app")
        for scope, folder in (("system", "packages"), ("app", "apps")):
            if args.scope and args.scope != scope:
                continue
            feed = args.feed or images / folder
            for row in feed_items(feed):
                pkg = feed / row["file"]
                if pkg.stat().st_size != row["bytes"] or hashlib.sha256(pkg.read_bytes()).hexdigest() != row["sha256"]:
                    raise ValueError(f"包内容不匹配：{pkg.name}")
                identity = {k: row[k] for k in ("package", "id", "kind", "uuid") if k in row}
                identity["scope"] = scope
                if scope == "app" and identity["kind"] != "app":
                    raise ValueError("系统组件不能放入用户应用源")
                item = next((r for r in doc["packages"] if r["package"] == row["package"]), None)
                if item is None:
                    item = dict(identity, releases=[])
                    doc["packages"].append(item)
                if any(item.get(k) != v for k, v in identity.items()):
                    raise ValueError(f"包身份或分区变更：{pkg.name}")
                verify_package(pkg, row)
                entry = {k: row[k] for k in ("name", "description", "version", "app_ver", "compatibility",
                                              "sd", "extensions", "type") if k in row}
                entry["artifact"] = put(root, "packages", "eppk", pkg.read_bytes())
                if row["package"] in notes:
                    entry["changelog"] = notes.pop(row["package"])
                thumb = icon(root, pkg, row)
                if thumb:
                    entry["icon"] = thumb
                add_version(item["releases"], entry, apk_order)
        if not args.scope:
            with tempfile.TemporaryDirectory() as work:
                archive = Path(work) / "system.zip"
                bundle(images, archive)
                add_firmware(root, doc, archive, args.release, notes.pop("firmware", None))
    if notes:
        raise ValueError("未导入更新日志对应的目标：" + ", ".join(notes))
    doc["packages"].sort(key=lambda item: (item["scope"], item["package"]))
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(doc, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
    os.chmod(tmp.name, 0o644)
    os.replace(tmp.name, path)
    print(f"{path}  {len(doc['packages'])} 个包，{len(doc['firmware'])} 个固件版本")
