"""USB client for the board's EPPK transaction API."""
from copy import copy
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import zipfile

from epntool_device import UsbAbsent, UsbSession
from epntool_compat import PLATFORM, SCHEMA, compatibility, matches


def add_parser(commands):
    parser = commands.add_parser("package", help="查询固件、应用和组件，安装、修复或卸载 .eppk")
    parser.add_argument("operation", choices=("list", "info", "check", "plan", "install", "upgrade",
                                              "repair", "remove", "poll", "pack", "clear-debug", "retired",
                                              "export-retired", "remove-retired", "prefer", "bundle", "repository"))
    parser.add_argument("item", nargs="?", help="应用目录、包文件、包 ID 或作业 ID")
    parser.add_argument("--storage", choices=("nand","sd"), default="nand")
    parser.add_argument("--feed", type=Path, help="软件包目录，固件 ZIP 仅用于 check 和 repository")
    parser.add_argument("--revision", default=0, type=int)
    parser.add_argument("--scope", choices=("system","app"), help="限定系统包或用户应用")
    parser.add_argument("--allow-downgrade", action="store_true", help="允许安装明确选择的较低版本")
    parser.add_argument("--release", help="仓库中的固件发布版本")
    parser.add_argument("--changelog", action="append", metavar="目标=文件",
                        help="repository 更新日志，目标为 firmware 或完整包名，可重复指定")
    parser.add_argument("--channel", default="stable", help="仓库渠道")
    parser.add_argument("--serial")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output", type=Path, help="导出目录、系统 ZIP 或仓库路径")
    parser.add_argument("--confirm", action="store_true", help="确认删除指定隔离目录")


def request(session, **obj):
    reply = json.loads(session.client.package_command(json.dumps(obj).encode()))
    if reply.get("error") and reply.get("downgrade") and reply.get("error")==114:
        raise RuntimeError(f"降级 {reply['currentVersion']} → {reply['version']} 需要 --allow-downgrade")
    if reply.get("error") == 28 and (reply.get("request") or obj).get("storage") == "sd":
        raise RuntimeError("SD 卡空间不足，请为安装包、展开文件和剩余空间预留足够容量 (errno=28)")
    if reply.get("error") == 93:
        raise RuntimeError("软件包与本机的平台、架构或 ABI 不匹配 (errno=93)")
    if reply.get("error"):
        raise RuntimeError(f"{reply.get('message','作业失败')} (errno={reply['error']})")
    return reply


def catalog(session):
    session.command("/rom/usr/bin/epass-packages refresh")
    path = request(session, action="catalog")["path"]
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "catalog.json"
        session.client.file_get(path, file)
        return json.loads(file.read_bytes())


def result(args, job):
    args = copy(args)
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        try:
            with UsbSession(args) as session:
                # Bind before the first query: a lost response must not allow
                # the next attempt to pick a different board.
                if not args.serial:
                    args.serial = session.reconnect_serial()
                status = request(session, action="poll", job=job)
        except UsbAbsent:
            pass
        except OSError:
            if not args.serial:
                raise  # No known identity. Do not switch boards after a failed open.
        else:
            if not status["pending"]:
                return status
        time.sleep(0.5)
    raise TimeoutError(f"设备未确认，请重连原设备后运行 epntool package poll {job} --serial <原设备序列号>")


def verify_release(images, selected, *, contents=None):
    path = images / "release-manifest.json"
    if not path.exists() and not (images / "packages/packages.json").exists():
        return
    manifest = json.loads(path.read_bytes())
    if manifest.get("board") != "epass-next" or manifest.get("platform") != PLATFORM:
        raise ValueError("固件平台不匹配")
    for file in selected:
        name = Path(file).relative_to(images).as_posix()
        record = manifest["artifacts"].get(name)
        if name == "ch32-touch.bin" and manifest.get("touch_firmware", {}).get("file") == name:
            record = manifest["touch_firmware"]
        data = Path(file).read_bytes() if contents is None else contents[file]
        if not record or hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"发布清单与 {name} 不一致，请重新生成镜像")


def retired(session, args):
    base = "/overlay/system/retired"
    if args.operation == "retired":
        print(session.command(f"cd {base} && du -sk ./* 2>/dev/null || true"))
        return
    if not re.fullmatch(r"legacy|(?:pending|[a-f0-9]{64})\.[A-Za-z0-9]{6}",args.item):
        raise ValueError("请使用 retired 列出的完整目录名")
    name = args.item
    session.command(f"test -d {base}/{name} && test ! -L {base}/{name}")
    if args.operation == "remove-retired":
        if not args.confirm:
            raise ValueError("删除隔离目录不可撤销，需 --confirm")
        session.command(f"rm -r {base}/{name} && sync")
        return
    if not args.output or args.output.exists():
        raise ValueError("使用 --output 指定尚不存在的 tar.gz 文件")
    archive = "/overlay/.export-" + secrets.token_hex(16) + ".tar.gz"
    try:
        # The board ships gzip separately. An archive of a partial tar stream
        # can still pass both gzip and the transfer checksum.
        session.command(f"set -o pipefail && cd {base} && tar cf - {name} | gzip > {archive}")
        with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
            target = Path(tmp)/"retired.tar.gz"
            session.client.file_get(archive,target)
            remote = session.command(f"sha256sum {archive}").split()
            with target.open("rb") as data:
                digest = hashlib.file_digest(data, "sha256").hexdigest()
            if not remote or remote[0] != digest:
                raise RuntimeError("导出文件校验失败")
            target.rename(args.output)
    finally:
        session.command(f"if test -f {archive}; then rm {archive}; fi")


def catalog_items(data):
    if data.get("schema") != SCHEMA:
        raise ValueError("软件包目录格式不支持")
    for row in data["items"]:
        row["compatibility"] = compatibility(row.get("compatibility"))
    return data["items"]


def feed_items(feed):
    items = catalog_items(json.loads((feed / "packages.json").read_bytes()))
    for item in items:
        if not re.fullmatch(r"[a-z0-9_.+-]+[.]eppk", item["file"]):
            raise ValueError("软件包路径无效")
    return items


def release_catalog(archive):
    def read(name):
        entry = archive.getinfo(name)
        if not 0 < entry.file_size <= 1 << 20:
            raise ValueError(f"发布清单长度无效：{name}")
        return archive.read(entry)

    manifest = json.loads(read("release-manifest.json"))
    metadata = read("packages/packages.json")
    if manifest["board"] != "epass-next" or hashlib.sha256(metadata).hexdigest() != manifest["packages"]["sha256"]:
        raise ValueError("整机清单与组件版本清单不匹配")
    index = json.loads(metadata)
    items = catalog_items(index)
    if (not isinstance(index.get("platform_package"), dict) or
            manifest.get("platform") != index.get("platform") or
            type(index.get("abi")) is not int or not 1 <= index["abi"] <= 65535 or
            index["abi"] != manifest["packages"].get("abi")):
        raise ValueError("固件和内置组件平台或 ABI 不一致")
    compatibility(dict(platforms=[index.get("platform")], arch=[index.get("arch")]), firmware=True)
    if any(not matches(r["compatibility"], index["platform"], index["arch"], index["abi"]) for r in items):
        raise ValueError("固件包含不兼容的组件")
    return manifest, items


def verify_system_images(manifest):
    """Only complete builds can become a system ZIP or repository release."""
    required = {"boot": ("boot.itb", 10 << 20), "rootfs": ("rootfs.ubi", 28 << 20)}
    defaults = manifest.get("default_ota_targets")
    if (not isinstance(defaults, list) or len(defaults) != len(required) or
            any(target not in defaults for target in required)):
        raise ValueError("整机包的默认目标必须为 boot 和 rootfs")
    identity = manifest.get("packages", {}).get("rootfs_id")
    if not isinstance(identity, str) or not re.fullmatch("[a-f0-9]{64}", identity):
        raise ValueError("整机包缺少有效的 rootfs_id")
    artifacts = manifest.get("artifacts", {})
    if not isinstance(artifacts, dict) or any(not isinstance(item, dict) for item in artifacts.values()):
        raise ValueError("整机包的制品清单无效")
    for target, (name, limit) in required.items():
        row = artifacts.get(name, {})
        if (row.get("ota_target") != target or type(row.get("bytes")) is not int or
                not 0 < row["bytes"] <= limit or row.get("rootfs_id") != identity or
                sum(item.get("ota_target") == target for item in artifacts.values()) != 1):
            raise ValueError(f"整机包缺少有效的 {name} 或构建标识不一致，请重新构建")


def bmc_release_fields(archive, manifest):
    from epntool import backend
    helper = backend("flash_esp")
    app_name, table_name = "esp/epass_bmc.bin", "esp/partition-table.bin"
    firmware = manifest.get("esp_firmware", {})
    fields = {k: firmware[k] for k in ("bmc_layout","bmc_bytes") if k in firmware}
    names = [k for k,v in manifest["artifacts"].items() if v.get("ota_target") == "bmc"]
    if not names and not fields and app_name not in manifest["artifacts"]:
        return {}
    if names != [app_name] or app_name not in archive.namelist() or archive.getinfo(app_name).file_size > helper.LARGE_LIMIT:
        raise ValueError("BMC 制品或镜像长度无效")
    app = helper.validate_firmware(app_name, role="app", data=archive.read(app_name))
    if table_name in manifest["artifacts"]:
        actual = helper.release_bmc_fields(archive.read(table_name), app)
    else:
        if app[288:296] == helper.LAYOUT_MARKER:
            raise ValueError("新版 BMC 缺少分区表")
        helper.validate_app_target(app, 1)
        actual = {}
    if fields != actual or any(type(n) is not int for n in fields.values()):
        raise ValueError("BMC 分区布局或镜像字节数与发布清单不一致")
    return actual


def bundle(images, output):
    if not output or output.exists():
        raise ValueError("使用 --output 指定尚不存在的 zip 文件")
    manifest = json.loads((images / "release-manifest.json").read_bytes())
    verify_system_images(manifest)
    files = []
    for name in manifest["artifacts"]:
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or path.as_posix() != name or
                name.startswith("packages/") or name == "release-manifest.json" or name.lower().endswith(".eppk")):
            raise ValueError(f"无效的固件路径：{name}")
        files.append(images / path)
    verify_release(images, files)
    files += [images / "release-manifest.json", images / "packages/packages.json"]
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        path = Path(tmp)/"release.zip"
        with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
            for f in sorted(files):
                if f.is_symlink() or ".." in f.relative_to(images).parts:
                    raise ValueError(f"无效的发布路径：{f}")
                archive.write(f,f.relative_to(images).as_posix())
        with zipfile.ZipFile(path) as archive:
            packed, items = release_catalog(archive)
            if packed != manifest:
                raise ValueError("打包期间发布清单发生变化")
            bmc_release_fields(archive, packed)
            for name, row in packed["artifacts"].items():
                with archive.open(name) as payload:
                    if (archive.getinfo(name).file_size != row["bytes"] or
                            hashlib.file_digest(payload, "sha256").hexdigest() != row["sha256"]):
                        raise ValueError(f"压缩包内容与发布清单不一致：{name}")
        path.rename(output)
    print(f"{output}  内置组件版本清单 {len(items)} 项，SHA256={hashlib.sha256(output.read_bytes()).hexdigest()}")


def needs_default_feed(args):
    if args.feed:
        return False
    if args.operation in ("plan", "install", "upgrade", "repair"):
        return bool(args.item) and not Path(args.item).is_file()
    return args.operation == "check"


def dispatch(args, images):
    if args.operation == "repository":
        from epntool_repository import export
        return export(args, images)
    if args.feed and args.feed.is_file():
        if args.operation != "check":
            raise ValueError("固件 ZIP 只能比对版本，安装组件请指定独立 .eppk 或软件包目录")
        if args.scope == "app":
            raise ValueError("固件 ZIP 不包含用户应用版本")
        args.scope = "system"
        try:
            with zipfile.ZipFile(args.feed) as archive:
                _, versions = release_catalog(archive)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise ValueError("固件 ZIP 损坏或缺少清单") from exc
        return use_feed(args, images, None, versions)
    return use_feed(args, images, args.feed.resolve() if args.feed else None)


def use_feed(args, images, feed, versions=None):
    op, item = args.operation, args.item
    if op == "bundle":
        return bundle(images,args.output)
    if op not in ("list","check","clear-debug","retired") and not item:
        raise ValueError("缺少应用、包文件或作业 ID")
    if op == "pack":
        outputs = images or Path.cwd() / "output/images"
        if not feed or feed in ((outputs/"packages").resolve(), (outputs/"apps").resolve()):
            raise ValueError("使用 --feed 指定独立的输出目录")
        script = Path(__file__).resolve().with_name("epntool_pack.py")
        subprocess.run(["fakeroot", "--", sys.executable, script, "--revision", str(args.revision),
                        "--", item, feed], check=True)
        return

    if op == "poll":
        print(json.dumps(result(args, item), ensure_ascii=False))
        return
    def candidates():
        if not args.feed:
            for scope, folder in (("system", "packages"), ("app", "apps")):
                if args.scope and scope != args.scope:
                    continue
                for row in feed_items(images / folder):
                    yield row, images / folder
        else:
            for row in feed_items(feed):
                yield row, feed

    with UsbSession(args) as session:
        if op.endswith("retired"):
            return retired(session,args)
        if op == "prefer":
            print(json.dumps(request(session,action="prefer",uuid=item,storage=args.storage)))
            return
        if op == "clear-debug":
            session.command("if test -d /usr/local/epass-debug; then rm -r /usr/local/epass-debug; fi; "
                            "/rom/usr/bin/epass-packages refresh && epassctl app reload_list")
            return
        data = catalog(session)
        if op in ("list","info","check"):
            rows = [r for r in data["items"] if not args.scope or r["scope"] == args.scope]
            if op == "info":
                rows = [r for r in rows if item in (r["id"],r.get("uuid"),r.get("package"))]
                if not rows:
                    raise ValueError("未找到软件包")
            if op == "check":
                active = {r.get("package"):r for r in rows if r["selected"]}
                if versions is None:
                    versions = (r for r, _ in candidates())
                fw = data["firmware"]
                rows = [dict(r, current=active[r["package"]]["version"]) for r in versions
                        if r["package"] in active and matches(r["compatibility"], fw["platform"], fw["arch"], data["abi"]) and
                        subprocess.check_output(["apk","version","-t",r["version"],
                                                 active[r["package"]]["version"]], text=True).strip()==">"]
            if args.json or op != "list":
                print(json.dumps(dict(data,items=rows),ensure_ascii=False,indent=2))
            else:
                print(json.dumps(data["firmware"],ensure_ascii=False))
                for r in rows:
                    version = r.get("app_ver") or r.get("version", "?")
                    print(f"{r['scope']:7} {r['id']:22} {r['source']:12} {version:12} {r['state']}",
                          r["name"], "运行中" if r["running"] else "")
            return
        local = None
        if op != "remove":
            local = Path(item)
            if not local.is_file():
                row, folder = next(((r, f) for r, f in candidates() if item in (r["id"],r["package"])), (None, None))
                if not row:
                    raise ValueError("仓库中没有该软件包")
                local = folder/row["file"]
                if hashlib.sha256(local.read_bytes()).hexdigest()!=row["sha256"]:
                    raise ValueError("包摘要不匹配")
            if local.suffix.lower() != ".eppk":
                raise ValueError("请选择 .eppk 软件包")
        # Poll only the USB device which accepted this job. Refuse to
        # prepare anything if a reconnect cannot be tied to this session.
        target = copy(args)
        if not target.serial:
            target.serial = session.reconnect_serial()
        job = secrets.token_hex(16)
        opts = dict(job=job, storage=args.storage)
        if args.scope:
            opts["scope"] = args.scope
        if args.allow_downgrade:
            opts["allowDowngrade"] = True
        prepare = dict(opts)
        if args.storage == "sd":
            mount = data.get("sdMount")
            if type(mount) is not int or mount <= 0:
                raise RuntimeError("无法确认 SD 卡，请检查挂载并重试")
            prepare["mount"] = mount
            if data.get("sdBoot"):
                prepare["boot"] = data["sdBoot"]
        if local:
            prepare["bytes"] = local.stat().st_size
        prepared = request(session, action="prepare", **prepare)
        if local:
            root = "/sd/.epass/packages/.jobs" if args.storage == "sd" else "/overlay/persist/packages/jobs"
            stage = f"{root}/{job}/image.eppk"
            try:
                if prepared.get("stage") != stage:
                    raise RuntimeError("设备返回了错误的安装暂存路径，请更新设备固件并重试")
                session.client.file_put(local, stage, desire_storage=args.storage)
            except (Exception, KeyboardInterrupt):
                # No install has been submitted. If disconnected, the device
                # also reclaims abandoned uploads on boot or lease expiry.
                try:
                    request(session, action="discard", **opts)
                except Exception:
                    pass
                raise
        else:
            opts["id"] = item
        print(f"job={job}",file=sys.stderr,flush=True)
        request(session,action="install" if op=="upgrade" else op,**opts)
    print(json.dumps(result(target,job),ensure_ascii=False))
