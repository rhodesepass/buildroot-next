#!/usr/bin/env python3
"""ePass 主机烧录与调试工具。"""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
import getpass
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
CONTROL = "6e400004-b5a3-f393-e0a9-e50e24dcca9e"
LOG = "6e400005-b5a3-f393-e0a9-e50e24dcca9e"
FEL_ROUTES = ("uop", "app", "ble")

# 工作区内构建且可通过 USB 文件接口上板的包。BMC（含触控） 走 flash/OTA。
SYNC_APPS = (
    {
        "name": "srgnvdec",
        "make": "srgnvdec-rebuild",
        "uploads": (
            ("file", "usr/bin/srgnvdec_play", "/usr/bin/srgnvdec_play"),
        ),
    },
    {
        "name": "epass_drm_app",
        "make": "epass_drm_app-rebuild",
        "uploads": (
            ("file", "root/app_720", "/root/app_720"),
            ("dir", "root/res", "/root/"),
        ),
    },
    {
        "name": "epass_applications",
        "make": "epass_applications-rebuild",
        "uploads": (
            ("apps", "app", "/app/"),
        ),
    },
    {
        "name": "epass-remote-disp",
        "make": "epass-remote-disp-rebuild",
        "uploads": (
            ("file", "usr/bin/epass-remote-disp", "/usr/bin/epass-remote-disp"),
            ("dir", "usr/share/epass-remote-disp", "/usr/share/"),
        ),
    },
    {
        "name": "usb_aio_handler",
        "make": "usb_aio_handler-rebuild",
        "uploads": (
            ("file", "usr/sbin/usb_aio_handler", "/usr/sbin/usb_aio_handler"),
            ("file", "usr/sbin/usbaioctl", "/usr/sbin/usbaioctl"),
        ),
    },
)
MAKE_STRIP_ENV = (
    "AR", "AS", "CC", "CPP", "CXX", "FC", "F77", "LD", "NM", "OBJCOPY", "OBJDUMP",
    "RANLIB", "READELF", "STRIP", "CFLAGS", "CPPFLAGS", "CXXFLAGS", "FCFLAGS",
    "FFLAGS", "LDFLAGS", "PKG_CONFIG", "ARCH", "CROSS_COMPILE", "KERNELDIR",
)


def backend(name, source_directory=None):
    directory = HERE / "flasher"
    if not directory.is_dir():
        directory = source_directory or HERE.parent.parent / "flasher"
    spec = importlib.util.spec_from_file_location(f"epntool_{name}", directory / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def logo_codec():
    return backend("srgnlogo", HERE.parent.parent / "board/rhodesisland/epass-next/scripts")


async def boot_logo(args):
    codec = logo_codec()
    if args.logo_action == "encode":
        codec.encode(args)
        return

    data = None
    if args.logo_action == "set":
        with args.input.open("rb") as src:
            compressed = src.read(2) == b"\x1f\x8b"
        if args.rgb565:
            data = codec.from_rgb565(args.input)
        elif compressed:
            if args.colors is not None:
                raise ValueError("--colors 仅用于原始图片")
            data = codec.read_asset(args.input)

    if args.url:
        url = args.url
        token = os.environ.get("BMC_TOKEN") or getpass.getpass("Wi-Fi 会话令牌：")
    else:
        from epntool_device import UsbSession
        with UsbSession(args) as session:
            info = session.wifi_status()
        if info.get("state") != "ready" or not info.get("url") or not info.get("token"):
            raise ValueError("BMC Wi-Fi 会话尚未就绪，请先用 epntool wifi 配网")
        url, token = info["url"], info["token"]
    client = backend("bmc_ota").HttpUploader(url, token, timeout=args.timeout)
    method = {"status": "GET", "set": "PUT", "reset": "DELETE"}[args.logo_action]
    try:
        if args.logo_action == "set":
            status = json.loads(await client.request("GET", "/v1/boot-logo"))
            capacity = status.get("capacity") if isinstance(status, dict) else None
            if type(capacity) is not int or not 0 <= capacity <= codec.MAX_BYTES:
                raise RuntimeError("BMC 未返回有效的 Logo 容量")
            if data is None:
                colors = 256 if args.colors is None else args.colors
                data = codec.from_image(args.input, colors, capacity)
            else:
                codec.fit_budget(data, capacity)
        response = json.loads(await client.request(method, "/v1/boot-logo", data))
    finally:
        client.close()
    if not isinstance(response, dict) or response.get("source") not in ("custom", "default"):
        raise RuntimeError("BMC Logo 状态回复格式错误")
    if data is not None and (response["source"] != "custom" or response.get("gzip_len") != len(data)
                             or response.get("gzip_crc32") != zlib.crc32(data)):
        raise RuntimeError("BMC 回复的 Logo 与上传内容不符，请用 logo status 查询")
    if args.logo_action == "reset" and response["source"] != "default":
        raise RuntimeError("BMC 未确认恢复默认启动界面")
    print(json.dumps(response, ensure_ascii=False, indent=2))


def buildroot():
    root = Path.cwd()
    if not all((root / item).exists() for item in ("Makefile", "Config.in", "package", ".config")):
        raise ValueError("烧录命令必须在已配置的 Buildroot 根目录执行")
    images = root / "output/images"
    if not images.is_dir():
        raise ValueError(f"缺少构建产物目录：{images}")
    return images


def need_tools(*names):
    for name in names:
        if not shutil.which(str(name)):
            raise ValueError(f"缺少主机工具：{name}；执行 epntool doctor 检查环境")


def ble_session_mod():
    return backend("ble_session")


def ble_api():
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        raise RuntimeError("缺少 bleak；请使用 Buildroot 安装的 epntool 或安装 bleak") from None
    if sys.platform.startswith("linux"):
        class _LeScanner(BleakScanner):
            def __init__(self, *args, **kwargs):
                kwargs.setdefault("bluez", {"filters": {"Transport": "le"}})
                super().__init__(*args, **kwargs)

            @classmethod
            async def discover(cls, *args, **kwargs):
                kwargs.setdefault("bluez", {"filters": {"Transport": "le"}})
                return await super().discover(*args, **kwargs)

        return BleakClient, _LeScanner
    return BleakClient, BleakScanner


async def discover(timeout):
    _, scanner = ble_api()
    devices = await scanner.discover(timeout=timeout, return_adv=True)
    return sorted([(device, advert) for device, advert in devices.values()
                   if is_bmc(device, advert)],
                  key=lambda item: item[0].address)


def is_bmc(device, advert):
    return ble_session_mod().is_epass_advert(device, advert)


def format_device_line(device, advert):
    mod = ble_session_mod()
    mfg = mod.parse_manufacturer_data(getattr(advert, "manufacturer_data", None))
    name = getattr(advert, "local_name", None) or getattr(device, "name", None) or "EPASS"
    tags = []
    if mfg:
        if mfg["rescue"]:
            tags.append("[救援]")
        if mfg["pairable"]:
            tags.append("[可配对]")
    tag_str = f" {' '.join(tags)}" if tags else ""
    id_str = f"  EPASS-{mfg['id_tail'].upper()}" if mfg else ""
    return f"{name}{tag_str}{id_str}  {device.address}  RSSI={advert.rssi}"


def show_devices(devices):
    for index, (device, advert) in enumerate(devices, 1):
        print(f"{index:2}. {format_device_line(device, advert)}")


async def select_device(devices):
    if not devices:
        raise RuntimeError("未发现 ePass；检查蓝牙适配器、设备供电及其他 BLE 客户端占用")
    show_devices(devices)
    choice = await asyncio.to_thread(input, "选择设备编号（q 退出）：")
    if choice.strip().lower() == "q":
        raise KeyboardInterrupt
    if not choice.isdigit() or not 1 <= int(choice) <= len(devices):
        raise ValueError("设备编号无效")
    return devices[int(choice) - 1][0]


@asynccontextmanager
async def connect_device(args, *, lock=True, disconnected_callback=None, authenticate=True):
    from epntool_device import operation_lock

    if not args.mac and not sys.stdin.isatty():
        raise ValueError("非交互模式需要 --mac；可先运行 epntool scan")
    client_type, scanner_type = ble_api()
    mod = ble_session_mod()
    address = args.mac.casefold() if args.mac else None
    found = asyncio.get_running_loop().create_future()
    devices = {}

    def observe(device, advert):
        if address:
            if device.address.casefold() == address and not found.done():
                found.set_result(device)
        elif is_bmc(device, advert):
            devices.setdefault(device.address, (device, advert))

    async with AsyncExitStack() as connection:
        if lock and address:
            connection.enter_context(operation_lock(args.mac))
        async with scanner_type(observe):
            if address:
                try:
                    device = await asyncio.wait_for(found, args.timeout)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"未发现指定的 BLE 设备：{args.mac}") from None
            else:
                print("正在扫描 ePass BLE 设备……")
                await asyncio.sleep(min(args.timeout, 10))
                device = await select_device(sorted(devices.values(), key=lambda item: item[0].address))
            args.mac = device.address
            if lock and not address:
                connection.enter_context(operation_lock(args.mac))
            # Releasing the scan early can make BlueZ switch to classic discovery.
            raw_client = await connection.enter_async_context(client_type(
                device, timeout=args.timeout, disconnected_callback=disconnected_callback))
        enc = mod.EncryptedBleClient(raw_client, timeout=args.timeout)
        if authenticate:
            try:
                await enc.resume()
            except mod.UnknownBondError as exc:
                raise RuntimeError(f"{exc}（可使用 epntool pair --mac {args.mac} 配对）") from None
            except mod.BleSecurityError as exc:
                if exc.code == mod.ERR_UNKNOWN_BOND:
                    raise RuntimeError(
                        f"设备不认识本地绑定，请重新运行 epntool pair --mac {args.mac}"
                    ) from None
                raise RuntimeError(str(exc)) from None
        yield enc


async def pair_device(args):
    mod = ble_session_mod()
    store = mod.BondStore()
    if args.list:
        bonds = store.load_all()
        if not bonds:
            print("尚无已配对的 ePass 设备。")
            return
        for dev_id, rec in sorted(bonds.items()):
            display = rec.get("alias") or rec.get("default_name") or dev_id
            print(f"{dev_id}  {display}  bond={rec.get('bond_id', '-')}  "
                  f"addr={rec.get('last_address', '-')}  paired={rec.get('paired_at', '-')}")
        return
    if args.forget:
        target = args.forget.strip()
        if target.lower() == "all":
            store.clear()
            print("已清除全部本地 BLE 绑定。")
            return
        bonds = store.load_all()
        matched = None
        for dev_id, rec in bonds.items():
            if target.lower() in (
                dev_id,
                str(rec.get("bond_id", "")).lower(),
                str(rec.get("last_address", "")).lower(),
            ):
                matched = dev_id
                break
        if matched is None:
            raise ValueError(f"未找到本地绑定：{target}")
        store.delete(matched)
        print(f"已移除本地绑定：{matched}")
        return

    qr_info = mod.parse_ble_pair_qr(args.qr) if args.qr else None
    client_type, scanner_type = ble_api()
    want_mac = args.mac.casefold() if args.mac else None
    want_id = qr_info["id"] if qr_info else None
    found = asyncio.get_running_loop().create_future()
    devices = {}

    def observe(device, advert):
        mfg = mod.parse_manufacturer_data(getattr(advert, "manufacturer_data", None))
        if want_mac and device.address.casefold() == want_mac and not found.done():
            found.set_result(device)
            return
        if want_id and mfg and want_id.endswith(mfg["id_tail"]) and not found.done():
            found.set_result(device)
            return
        if is_bmc(device, advert):
            devices[device.address] = (device, advert)

    async with AsyncExitStack() as stack:
        async with scanner_type(observe):
            if want_mac or want_id:
                try:
                    device = await asyncio.wait_for(found, min(args.timeout, 15))
                except asyncio.TimeoutError:
                    hint = args.mac or want_id
                    raise RuntimeError(f"未扫描到待配对设备：{hint}") from None
            else:
                print("正在扫描可配对 / 救援态的 ePass 设备……")
                await asyncio.sleep(min(args.timeout, 6))
                candidates = sorted(devices.values(), key=lambda item: item[0].address)
                preferred = [
                    item for item in candidates
                    if (mod.parse_manufacturer_data(getattr(item[1], "manufacturer_data", None)) or {}).get("pairable")
                    or (mod.parse_manufacturer_data(getattr(item[1], "manufacturer_data", None)) or {}).get("rescue")
                ]
                chosen_pool = preferred or candidates
                if len(chosen_pool) == 1 and not sys.stdin.isatty():
                    device = chosen_pool[0][0]
                elif len(preferred) == 1 and len(candidates) == 1:
                    print(f"发现唯一待配对设备：{format_device_line(*preferred[0])}")
                    device = preferred[0][0]
                else:
                    device = await select_device(chosen_pool)
            args.mac = device.address
            raw_client = await stack.enter_async_context(client_type(device, timeout=args.timeout))
        enc = mod.EncryptedBleClient(raw_client, bond_store=store, timeout=args.timeout)
        try:
            hello = await enc.read_hello()
            if qr_info and hello["id"].lower() != qr_info["id"]:
                raise RuntimeError(f"设备 ID 不匹配：二维码为 {qr_info['id']}，设备为 {hello['id']}")
            if qr_info:
                mode = mod.PAIR_MODE_QR
                ticket = qr_info["ticket"]
            elif hello.get("rescue"):
                mode = mod.PAIR_MODE_RESCUE
                ticket = None
            elif hello.get("pairable"):
                mode = mod.PAIR_MODE_NC
                ticket = None
            else:
                raise RuntimeError("设备未开启配对窗口：请在设备「设置 → 蓝牙与设备 → 配对新设备」开启，或长按电源键 5 秒进入齿轮救援态")

            def on_nc(code, _hello):
                print(f"\n请核对设备屏幕上的 6 位配对码：{code[:3]} {code[3:]}")
                print("在设备侧键确认后将继续……", flush=True)

            def on_rescue(_hello):
                print("\n设备处于统一齿轮救援态：请在 15 秒内短按一次设备电源键确认配对……", flush=True)

            record = await enc.pair(
                mode,
                ticket=ticket,
                client_name=args.client_name,
                on_nc_code=on_nc,
                on_rescue_wait=on_rescue,
                confirm_timeout=min(max(args.timeout, 20), 60),
            )
            if args.name is not None:
                req = "ble-name-set" if args.name == "" else f"ble-name-set {args.name}"
                await control(enc, req, args.timeout)
                record["alias"] = args.name
                store.put(record["device_id"], record)
            display = record.get("alias") or record.get("default_name") or record["device_id"]
            print(f"配对成功：{display} (id={record['device_id']}, bond={record['bond_id']})")
        finally:
            await enc._stop_auth_notify()


async def control(client, request, timeout=10):
    await client.write_gatt_char(CONTROL, request.encode(), response=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reply = bytes(await client.read_gatt_char(CONTROL)).decode(errors="replace")
        if reply.startswith("OK "):
            return reply[3:].strip()
        if not reply.startswith("BUSY "):
            raise RuntimeError(f"BMC {request}：{reply}")
        await asyncio.sleep(.1)
    raise TimeoutError(f"BMC {request} 回复超时")


async def device_command(args, request, *, lock=True):
    async with connect_device(args, lock=lock) as client:
        return await control(client, request, args.timeout)


def forced_time(value):
    try:
        if len(value) < 16 or value[10] not in ("T", " "):
            raise ValueError
        return datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("日期时间格式无效，如 2026-12-03T09:30:00+08:00") from None


def usb_port_path(value):
    if not re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", value):
        raise argparse.ArgumentTypeError("USB 端口格式无效，如 1-2.1")
    return Path("/sys/bus/usb/devices") / value


def time_request(force):
    value = force if isinstance(force, datetime) else datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.astimezone()
    offset = value.utcoffset().total_seconds()
    if not 2020 <= value.year < 2100 or offset % 60 or not -720 <= offset // 60 <= 840:
        raise ValueError("时间须在 2020–2099 年内，UTC 偏移须在 -12:00 到 +14:00 之间且以分钟为单位")
    return f"{'time' if force is None else 'date'} {int(value.timestamp())} {int(offset // 60)}"


def time_status(reply):
    try:
        valid, automatic, offset, revision, epoch = map(int, reply.split())
    except ValueError:
        raise RuntimeError("BMC 返回了无效的时间状态") from None
    if (valid not in (0, 1) or automatic not in (0, 1) or not -720 <= offset <= 840
            or (valid and not (0 < revision < 2**32 and 1577786400 <= epoch < 4102488000))
            or (not valid and (revision or epoch))):
        raise RuntimeError("BMC 返回了无效的时间状态")
    return valid, automatic, offset, revision, epoch


def usb_identity(session):
    info = session.client.devinfo()
    if info.get("platform") != "srgncity" or info.get("arch") != "riscv64":
        raise RuntimeError("需要 D1s ePass Next（srgncity/riscv64），请核对 USB 设备和系统版本")
    return info


def sync_time_usb(args):
    from epntool_device import UsbSession

    with UsbSession(args) as session:
        usb_identity(session)
        query = "cat /sys/class/power_supply/epass-bmc/time_status"
        _, _, _, before_revision, _ = time_status(session.command(query))
        session.control(time_request(args.force))
        after = time_status(session.command(query))
    _, automatic, _, revision, _ = after
    if before_revision == revision:
        if args.force is None and not automatic:
            return None
        raise RuntimeError("BMC 未确认写入新时间")
    return after


async def sync_time(args):
    if args.via == "usb":
        state = await asyncio.to_thread(sync_time_usb, args)
    else:
        async with connect_device(args) as client:
            reply = await control(client, time_request(args.force), args.timeout)
            if reply == "disabled" and args.force is None:
                state = None
            elif reply == "applied":
                state = time_status(await control(client, "time-status", args.timeout))
            else:
                raise RuntimeError(f"BMC 返回了未知的校时结果：{reply}")
    if state is None:
        print("设备自动校时已关闭，跳过。")
        return
    valid, _, offset, _, epoch = state
    if not valid:
        raise RuntimeError("BMC 校时后返回的时间仍无效")
    local = datetime.fromtimestamp(epoch, timezone(timedelta(minutes=offset)))
    print(f"设备时间已设置为 {local.isoformat(sep=' ', timespec='seconds')}")


def fel_present():
    need_tools("xfel")
    return backend("flash").d1_fel_present()


def require_large_slots(info):
    if (not isinstance(info, dict) or info.get("bmc_migration", 0) != 0 or
            type(info.get("bmc_layout")) is not int or info["bmc_layout"] != 2 or
            type(info.get("bmc_slot_size")) is not int or info["bmc_slot_size"] != 0x1e0000):
        raise RuntimeError("未确认新版 BMC 大槽，已在写入 NAND 前停止。请先单独更新 BMC")


async def ensure_fel(args, *, large_bmc=False):
    if await asyncio.to_thread(fel_present):
        if large_bmc:
            raise RuntimeError("已进入 FEL，无法确认大槽容量。请先用 --only bmc 单独更新")
        print("已在 FEL，跳过 BLE。")
        return
    if args.manual_fel:
        print("等待手动进入 FEL……")
    elif getattr(args, "via", "ble") == "usb":
        await asyncio.to_thread(request_usb_fel, args)
    elif large_bmc:
        async with connect_device(args, lock=False) as client:
            require_large_slots(json.loads(await control(client, "device-info", args.timeout)))
            print(await control(client, "fel", args.timeout))
    else:
        print(await device_command(args, "fel", lock=False))
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        if await asyncio.to_thread(fel_present):
            return
        await asyncio.sleep(.3)
    raise TimeoutError("未检测到 D1s FEL；检查 USB 线、权限及设备模式")


def request_usb_fel(args):
    from epntool_device import UsbSession
    with UsbSession(args) as session:
        if getattr(args, "large_bmc", False):
            usb_identity(session)
            info = {}
            lines = session.command("tr -d '\\000' </proc/device-tree/chosen/srgn,bootinfo")
            for line in lines.splitlines():
                key, _, value = line.partition("=")
                if key in ("bmc_layout", "bmc_slot_size", "bmc_migration"):
                    if key in info or not re.fullmatch("[0-9]{1,8}", value):
                        raise RuntimeError("启动信息中的 BMC 分区参数无效")
                    info[key] = int(value)
            require_large_slots(info)
        print(session.execute("fel"))


def fel_app_port(usb, serial):
    ports = [port for port in usb.USB_DEVICES.iterdir() if usb.usb_id(port) == usb.APP_USB_ID]
    if serial:
        matches = []
        for port in ports:
            try:
                if (port / "serial").read_text().strip() == serial:
                    matches.append(port)
            except FileNotFoundError:
                continue
        ports = matches
    if len(ports) > 1:
        raise RuntimeError("检测到多个 USB APP 设备，请使用 --serial 指定目标")
    return ports[0] if ports else None


async def enter_fel(args):
    usb = backend("flash")
    existing = [port for port in usb.USB_DEVICES.iterdir() if usb.usb_id(port) == usb.FEL_USB_ID]
    if len(existing) > 1:
        raise RuntimeError("检测到多个 FEL 设备，请只连接目标板")
    if existing:
        await wait_flash_usb(usb, existing[0], usb.FEL_USB_ID, "D1s FEL", args.timeout)
        return

    errors = []
    for via in (args.via,) if args.via else FEL_ROUTES:
        if via == "ble":
            port = None
        elif via == "uop":
            port = usb.bridge_device()
        else:
            port = fel_app_port(usb, args.serial)
        try:
            if via == "ble":
                print(await device_command(args, "fel", lock=args.via == "ble"))
            else:
                if port is None:
                    raise RuntimeError("未发现 uopbridge USB 桥" if via == "uop" else "未发现 USB APP 设备")
                need_tools("xfel")
                print(f"{port.name}：通过 {via} 请求进入 FEL。", flush=True)
                if via == "uop":
                    await asyncio.to_thread(usb.request_rescue_fel, port)
                else:
                    target = argparse.Namespace(usb_port=port, serial=args.serial, timeout=args.timeout)
                    await asyncio.to_thread(request_usb_fel, target)
                await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL", args.timeout)
            return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            if args.via:
                raise
            errors.append(f"{via}: {error}")
    raise RuntimeError("各通道进入 FEL 均失败（" + "；".join(errors) + "）")


def bridge_image(args, images=None):
    if args.bridge_bin:
        return args.bridge_bin.resolve()
    return (images if images is not None else buildroot()) / "uopbridge/bridge-srgncity.bin"


async def load_bridge(args, image):
    usb = backend("flash")
    target = flash_target(usb)
    if target and target[1]:
        raise RuntimeError("在 FEL 注入前已发现 uopbridge，请断开正在运行桥接的设备")
    if args.serial and (target or args.manual_fel or args.via != "usb"):
        raise RuntimeError("指定 --serial 时需通过 --via usb 从 APP 模式请求 FEL")
    port = target[0] if target else None
    if not target and args.via == "usb" and not args.manual_fel:
        port = fel_app_port(usb, args.serial)
        if port is None:
            raise RuntimeError("未发现目标 APP USB 设备")
        await asyncio.to_thread(request_usb_fel, argparse.Namespace(usb_port=port, serial=args.serial,
                                                                    timeout=args.timeout))
    else:
        await ensure_fel(args)
    await inject_bridge(usb, image, args.timeout, port)


async def inject_bridge(usb, image, timeout, port):
    if usb.bridge_present():
        raise RuntimeError("在 FEL 注入前已发现 uopbridge，请断开正在运行桥接的设备")
    port, generation = await asyncio.to_thread(usb.wait_for_fel, timeout, port)
    subprocess.run(["xfel", "write", hex(usb.SPL_ADDR), str(image)], check=True, timeout=timeout)
    await asyncio.to_thread(usb.check_fel, port, generation)
    subprocess.run(["xfel", "exec", hex(usb.SPL_ADDR)], capture_output=True, timeout=timeout)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        bridge = usb.bridge_device()
        if bridge:
            if bridge != port:
                raise RuntimeError("uopbridge 不在原 FEL 端口，停止操作")
            return
        await asyncio.sleep(.2)
    raise TimeoutError("uopbridge 未枚举，注入结果未确认")


def bridge_port(usb, requested=None):
    candidates = [Path(requested)] if requested else sorted(Path("/dev").glob("ttyACM*"))
    ports = [str(port) for port in candidates if usb.is_bridge_port(port)]
    if len(ports) != 1:
        raise RuntimeError("无法唯一确定 uopbridge 串口；请使用 --port 指定")
    return ports[0]


def flash_options(args, images, usb):
    options = ["--images", str(images),
               "--dfu-speed", args.dfu_speed,
               "--bridge-bin", str(bridge_image(args, images)), "--timeout", str(args.timeout)]
    if args.factory:
        if args.only or args.no_logo or not args.bmc_bootloader or args.bmc is False:
            raise ValueError("--factory 不能与 --only、--no-logo、--no-bmc 或 --no-bmc-bl 同用")
        options.append("--factory")
    for name in ("wipe", "scrub"):
        if getattr(args, name):
            options.append(f"--{name}")
    if args.no_logo and args.only and "logo" in args.only:
        raise ValueError("--only logo 与 --no-logo 冲突")
    bmc_selected = "bmc" in (args.only or ())
    if bmc_selected and args.bmc is False:
        raise ValueError("--only bmc 与 --no-bmc 冲突")
    write_bmc = args.bmc or bmc_selected
    write_logo = not args.no_logo and (args.only is None or "logo" in args.only)
    if args.only:
        nand = [name for name in args.only if name not in ("logo", "bmc")]
        options += ["--only", *nand] if nand else ["--no-system"]
    if write_logo:
        options += ["--boot-logo", str(images / "boot-logo.c8.gz")]
    if write_bmc:
        options.append("--esp")
        if args.bmc_bootloader:
            options += ["--esp-bootloader", str(images / "esp/bootloader.bin")]
    if args.model is not None:
        backend("flash_esp").validate_model(args.model)
        if args.factory or (write_bmc and args.bmc_bootloader):
            options.append(f"--initial-model={args.model}")
    if write_bmc or write_logo:
        options += ["--esp-port", args.port or "/dev/ttyACM-epntool-pending"]
    result = usb.parser().parse_args(options)
    stages = usb.prepare(result)
    return result, stages


async def flash(args):
    images = buildroot()
    usb = backend("flash")
    options, stages = flash_options(args, images, usb)
    with tempfile.TemporaryDirectory(prefix="epntool-flash-") as directory:
        usb.snapshot(options, stages, directory)
        await flash_snapshot(args, images, usb, options, stages)


async def flash_snapshot(args, source, usb, options, stages):
    from epntool_packages import verify_release
    images = options.images
    files = [images / filename for _, filename in stages]
    if stages or options.boot_logo:
        files.append(images / "srgnboot.bin")
    if options.esp_bootloader:
        for name in ("partition-table.bin", "ota_data_initial.bin"):
            file = options.esp_bootloader.with_name(name)
            if file.exists() or options.factory or options.initial_model is not None:
                files.append(file)
    if options.factory:
        files.append(options.touch_image)
    files.extend(f for f in (options.esp_image, options.esp_bootloader, options.boot_logo) if f)
    contents = {source / file.relative_to(images): file.read_bytes() for file in files}
    verify_release(source, contents.keys(), contents=contents)
    del contents
    if options.esp:
        print(usb.initialization_report(options))
    bootloader = "及 bootloader" if options.esp_bootloader else ""
    if stages:
        print(f"USB DFU 写入 {' / '.join(name for name, _ in stages)}（{options.dfu_speed.upper()}）")
    if options.boot_logo:
        print(f"USB 写入 ESP boot_logo 分区：{options.boot_logo.name}（{options.boot_logo.stat().st_size} 字节）")
    if options.factory:
        print("出厂重置：D1s NAND 全片 scrub 并重扫坏块，重装 opensbi、boot、rootfs")
        print("ESP NOR 全片擦除，重写分区表、bootloader、初始 OTA 数据、BMC 应用及发布 Logo")
        print(f"CH32 主 Flash 全片擦除，重写并回读 {options.touch_image.name}")
    elif options.esp:
        print(f"外设更新包含 BMC 应用{bootloader}")
    if args.model is not None:
        print(f"平台 srgncity，BMC 型号：{args.model}。已有配置通过 APP USB 单键更新，变更后重启核对。")
    if not options.factory:
        print(f"用户数据：{'清除' if options.wipe or options.scrub else '保留'}；全片强擦={options.scrub}")
        if not options.full_nand:
            print("未完整刷写 NAND，保留 BMC 的 ota_pending")
        elif options.esp or options.boot_logo:
            print("固件回读通过后检查并清除 BMC 的 ota_pending")
        elif stages and options.ram_bridge:
            print("DFU 成功后若仍停留在救援桥，检查并清除 BMC 的 ota_pending")
    if args.dry_run:
        print(f"镜像校验通过：{source}")
        print("入口探测：原生 FEL → uopbridge USB 桥 → 请求 FEL")
        if stages:
            print("由 srgnboot 直接运行 DFU")
            print(usb.dfu_exit_plan(options))
        return
    need_tools("xfel", *(["dfu-util"] if stages else []))
    if options.factory:
        need_tools(options.openocd)
    if (options.esp or options.boot_logo) and importlib.util.find_spec("esptool") is None:
        raise RuntimeError("当前 Python 缺少 esptool>=5,<6")
    target = flash_target(usb)
    requested_fel = target is None
    large_bmc = bool(stages and options.large_bmc and not options.factory)
    if large_bmc and (target or args.manual_fel):
        raise RuntimeError("维护模式下无法在写入 NAND 前确认 BMC 槽容量，请先用 --only bmc 单独更新")
    if args.serial and (target or args.manual_fel or args.via != "usb"):
        raise RuntimeError("指定 --serial 时需通过 --via usb 从 APP 模式请求 FEL，请断开其他维护设备")
    if requested_fel:
        if args.via == "usb" and not args.manual_fel:
            port = fel_app_port(usb, args.serial)
            if port is None:
                raise RuntimeError("未发现目标 APP USB 设备")
            request = argparse.Namespace(usb_port=port, serial=args.serial, timeout=args.timeout, large_bmc=large_bmc)
            await asyncio.to_thread(request_usb_fel, request)
            target = (port, False)
        else:
            if large_bmc:
                await ensure_fel(args, large_bmc=True)
            else:
                await ensure_fel(args)
            target = flash_target(usb)
            if target is None or target[1]:
                raise RuntimeError("未能定位请求进入 FEL 的 USB 端口")
    port, bridge_running = target
    options.usb_location = port.name
    options.esp_baud = 500000
    if bridge_running and stages and not args.manual_fel:
        await wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "uopbridge USB 桥", args.timeout)
        await asyncio.to_thread(usb.request_rescue_fel, port)
        print(f"{port.name}：uopbridge 已确认切换请求。", flush=True)
    elif bridge_running and stages:
        print(f"{port.name}：请手动让 D1s 进入原生 FEL。", flush=True)
    if stages or not bridge_running:
        await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL", args.timeout)
        if flash_target(usb) != (port, False):
            raise RuntimeError("FEL 设备位置已变化，停止烧录")
    if stages:
        await asyncio.to_thread(usb.flash_usb, options, stages)
    direct = bool(stages and options.ram_bridge) and await asyncio.to_thread(
        usb.wait_ram_bridge, port, args.timeout)
    if options.esp or options.boot_logo:
        if stages and not direct:
            try:
                await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL (DFU 后)",
                                     min(3, args.timeout) if requested_fel else args.timeout,
                                     app_fel=not requested_fel and not args.manual_fel,
                                     serial=args.serial)
            except TimeoutError:
                if not requested_fel or usb.usb_id(port) == usb.FEL_USB_ID:
                    raise
                if args.via != "usb" or args.manual_fel:
                    await ensure_fel(args)
                await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL (DFU 后)", args.timeout,
                                     app_fel=args.via == "usb" and not args.manual_fel,
                                     serial=args.serial)
            if flash_target(usb) != (port, False):
                raise RuntimeError("FEL 设备位置已变化，停止烧录")
        if not direct and (stages or not bridge_running):
            await inject_bridge(usb, options.bridge_bin, args.timeout, port)
        await wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "外设烧录 USB 桥", args.timeout)
        options.esp_port = await wait_flash_cdc(usb, args.port, args.timeout)
        if usb.bridge_device() != port:
            raise RuntimeError("USB 桥设备位置已变化，停止外设烧录")
        await asyncio.to_thread(usb.flash_peripherals, options)
    await asyncio.to_thread(usb.finish_fel, port, images, args.timeout, options.bridge_bin,
                            nand_recovery=options.full_nand and direct and not (options.esp or options.boot_logo))
    if args.model is not None:
        if getattr(options, "model_initialized", False):
            # Quick Start 没有 APP 的管理接口，首刷时已回读整个初始 NVS。
            if usb.usb_id(port) == usb.APP_USB_ID and usb.usb_accessible(port):
                await asyncio.to_thread(check_usb_model, args, port, False)
        else:
            await set_usb_model(args, usb, port, options.bridge_bin)


def check_usb_model(args, port, save):
    from epntool_device import UsbSession
    request = argparse.Namespace(usb_port=port, serial=args.serial, timeout=args.timeout)
    with UsbSession(request) as session:
        info = usb_identity(session)
        if info.get("model") == args.model:
            print(f"{port.name}：已确认 srgncity 型号 {args.model}")
            return True
        if not save:
            raise RuntimeError(f"重启后型号与写入值不一致：{info.get('model')!r}")
        session.control(f"bootinfo-set model={args.model}")
        session.execute("fel")
        return False


async def set_usb_model(args, usb, port, bridge):
    await wait_flash_usb(usb, port, usb.APP_USB_ID, "APP USB 管理模式", args.timeout)
    if flash_target(usb) is not None:
        raise RuntimeError("另有设备处于维护模式，请仅连接目标设备")
    if await asyncio.to_thread(check_usb_model, args, port, True):
        return
    # BMC 只在自身启动时缓存 bootinfo。单独重启 Linux 仍会读到旧型号。
    await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL", args.timeout)
    if flash_target(usb) != (port, False):
        raise RuntimeError("型号已保存，FEL 位置变化，未重启 BMC")
    await inject_bridge(usb, bridge, args.timeout, port)
    await wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "uopbridge USB 桥", args.timeout)
    if usb.bridge_device() != port:
        raise RuntimeError("型号已保存，USB 桥位置变化，未重启 BMC")
    await asyncio.to_thread(usb.bridge_control, port, 0x53, 0x4550, 2)
    await asyncio.sleep(usb.BRIDGE_FINISH_INTERVAL)
    await asyncio.to_thread(usb.finish_fel, port, Path.cwd() / "output/images", args.timeout, bridge)
    await wait_flash_usb(usb, port, usb.APP_USB_ID, "APP USB 管理模式", args.timeout)
    await asyncio.to_thread(check_usb_model, args, port, False)


async def model_set(args):
    backend("flash_esp").validate_model(args.model)
    image = bridge_image(args)
    if not image.is_file() or not image.stat().st_size:
        raise ValueError(f"缺少型号生效所需的 USB 桥镜像：{image}")
    if args.dry_run:
        print(f"通过 APP USB 写入 BMC NVS 型号 {args.model}，经 {image.name} 重启并核对。")
        return
    need_tools("xfel")
    usb = backend("flash")
    port = args.usb_port or fel_app_port(usb, args.serial)
    if port is None:
        raise RuntimeError("未找到 APP USB 管理设备")
    await set_usb_model(args, usb, port, image)


def flash_target(usb):
    fel = [port for port in usb.USB_DEVICES.iterdir() if usb.usb_id(port) == usb.FEL_USB_ID]
    bridge = usb.bridge_device()
    if len(fel) + bool(bridge) > 1:
        raise RuntimeError("请只连接一台处于 uopbridge 或原生 FEL 模式的 ePass")
    if fel:
        return fel[0], False
    if bridge:
        return bridge, True
    return None


async def boot_usb(args):
    usb = backend("flash")
    target = flash_target(usb)
    if target is None:
        raise RuntimeError("未发现 D1s 原生 FEL 或 uopbridge USB 救援桥")
    port, bridge_running = target
    mode = "uopbridge USB 救援桥" if bridge_running else "D1s FEL"
    print(f"{port.name}：从 {mode} 请求正常启动。", flush=True)
    await asyncio.to_thread(usb.finish_fel, port, Path.cwd() / "output/images",
                            args.timeout, args.bridge_bin)


async def wait_flash_usb(usb, port, mode, label, timeout, *, app_fel=False, serial=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = usb.usb_id(port)
        if current == mode and usb.usb_accessible(port):
            if mode != usb.FEL_USB_ID or await asyncio.to_thread(fel_present):
                print(f"{port.name}：{label} 已枚举。", flush=True)
                return
        if app_fel and current == usb.APP_USB_ID and usb.usb_accessible(port):
            request = argparse.Namespace(usb_port=port, serial=serial, timeout=timeout)
            await asyncio.to_thread(request_usb_fel, request)
            app_fel = False
        await asyncio.sleep(.25)
    if usb.usb_id(port) == mode:
        raise TimeoutError(f"{port.name}：{label} 已枚举，但无法建立连接，检查 USB 权限及设备型号")
    raise TimeoutError(f"{port.name}：未等到 {label} 重新枚举")


async def wait_flash_cdc(usb, requested, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            serial_port = bridge_port(usb, requested)
        except RuntimeError:
            pass
        else:
            if os.access(serial_port, os.R_OK | os.W_OK):
                return serial_port
        await asyncio.sleep(.25)
    raise TimeoutError("未等到可读写的救援桥 CDC 串口")


def ota_options(args, images, module):
    selected = [name for name in ("opensbi", "boot", "rootfs") if getattr(args, name)]
    options = ["--images", str(images), "--transport", "wifi" if args.action == "ota-wifi" else "ble",
               "--address", args.mac or "dry-run", "--timeout", str(args.timeout),
               "--att-payload", str(args.att_payload)]
    options += ["--only", *selected] if selected else ["--no-system"]
    options += ["--esp" if args.bmc else "--no-esp"]
    if args.no_reboot:
        options.append("--no-boot")
    if args.action == "ota-wifi":
        if args.url:
            options += ["--url", args.url]
        elif args.ssid is not None:
            options += ["--wifi-sta", args.ssid]
        else:
            options.append("--wifi-ap")
    result = module.prepare(module.parser().parse_args(options))
    if args.action == "ota-wifi" and args.ssid is not None and args.psk is not None:
        module.client.wifi_command(args.ssid, args.psk)
    return result


def ota_fields(reply):
    fields = {}
    for item in reply.split():
        key, _, value = item.partition("=")
        pattern = r"-?[0-9]{1,10}" if key == "guard_error" else r"[0-9]{1,10}"
        if not key or key in fields or not re.fullmatch(pattern, value) or not -0x80000000 <= int(value) <= 0xffffffff:
            raise RuntimeError("OTA 状态字段无效，停止操作")
        fields[key] = int(value)
    required = {"pending", "requested", "stage", "state", "session", "ack", "consumed",
                "durable", "error", "bmc_staged", "bmc_committed"}
    if set(fields) not in (required, required | {"repair", "finished"},
                           required | {"repair", "finished", "guard_error"}):
        raise RuntimeError("OTA 状态不完整或格式未知，停止操作")
    return fields


def ota_committed(fields, args):
    """Require the END of this framed transfer, never an unframed HTTP staging slot."""
    bmc = int(args.target != "system")
    expected = {"stage": 3 if args.target == "bmc" else 2, "state": 4, "error": 0,
                "session": args.session, "ack": 2 + (args.size + 2015) // 2016,
                "consumed": args.size, "durable": args.size, "bmc_staged": bmc}
    if fields.get("guard_error", 0) or fields.get("repair", 0) or any(fields[k] != v for k, v in expected.items()):
        raise RuntimeError("OTA 目标、会话或 END 回执不符，或仍需修复分区，停止操作")
    state = fields["pending"], fields["requested"], fields["bmc_committed"]
    if state == (1, 1, 0) and not fields.get("finished", 0):
        return False
    if state == (0, 0, bmc) and fields.get("finished", bmc) == 1:
        return True
    raise RuntimeError("OTA 提交状态不一致，停止操作")


async def ota_recover(args):
    query = args.action == "ota-status"
    if not query:
        limit = backend("flash_esp").LARGE_LIMIT if args.target == "bmc" else 28 << 20
        if not (0 < args.session <= 0xffffffff and 0 < args.size <= limit):
            raise ValueError("需要本轮 END 回执的正整数会话号和有效字节数")
    async with connect_device(args) as client:
        owner = client.device_id
        if not owner or not re.fullmatch(r"[0-9a-f]{12}", owner) or (
                args.device_id and owner != args.device_id.lower()):
            raise RuntimeError("已认证的设备 ID 与预期不符，停止操作")

        async def inspect():
            reply = await control(client, "ota-status", args.timeout)
            return ota_fields(reply)

        fields = await inspect()
        if query:
            print(json.dumps({"device_id": owner, **fields}, ensure_ascii=False, indent=2))
            return
        committed = ota_committed(fields, args)
        if args.action == "ota-finish":
            if not committed:
                try:
                    await control(client, "ota-finish", args.timeout)
                    committed = ota_committed(await inspect(), args)
                except Exception as error:
                    raise RuntimeError("提交结果未知，请用 ota-status 查询同一设备，不要重新上传") from error
                if not committed:
                    raise RuntimeError("尚未确认提交，请用 ota-status 查询同一设备，不要重新上传")
            print("已提交待重启，请用 ota-reboot 加原 END 回执" if args.target != "system"
                  else "系统更新已提交，请用 boot 启动原设备")
            return
        if args.action != "ota-reboot" or args.target == "system" or not committed:
            raise RuntimeError("没有已提交待重启的 BMC 更新，未发送重启命令")
        try:
            await control(client, "ota-reboot", args.timeout)
        except Exception as error:
            raise RuntimeError("已提交，已请求但未确认重启。请重新连接并核对运行版本，不要重发或重新上传") from error
        print("已确认重启请求，请重新连接并核对运行版本")


async def ota(args):
    images = buildroot()
    module = backend("ota")
    options = ota_options(args, images, module)
    from epntool_packages import verify_release
    files = [Path(item.split("=",1)[1]) for item in options.extra_images]
    contents = {file: data for file, (data, _) in zip(files, options.loaded_images, strict=True)}
    verify_release(images, files, contents=contents)
    print("OTA 更新：" + ", ".join(item.split("=", 1)[0] for item in options.extra_images))
    print("系统更新由 BMC 内的 srgnboot 直接执行。")
    if args.dry_run:
        print(f"镜像校验通过：{images}；未连接设备。")
        return
    usb_wifi = args.action == "ota-wifi" and args.via == "usb" and not args.url
    if not getattr(args, "url", None) and not usb_wifi:
        options.ble_connection = lambda: connect_device(args, lock=False)
    if getattr(args, "ssid", None) is not None:
        options.wifi_password = args.psk if args.psk is not None else getpass.getpass("Wi-Fi 密码：")
        module.client.wifi_command(args.ssid, options.wifi_password)
    if getattr(args, "url", None):
        options.token = os.environ.get("BMC_TOKEN") or getpass.getpass("Wi-Fi 会话令牌：")
    if usb_wifi:
        from epntool_device import provision_usb
        request = "wifi-ap" if args.ap else module.client.wifi_command(args.ssid, options.wifi_password)
        info = await asyncio.to_thread(provision_usb, args, request)
        show_wifi(info)
        if args.ap:
            await asyncio.to_thread(input, "电脑连接到设备热点后按 Enter 开始 OTA：")
        options.url, options.token = info["url"], info["token"]
        options.wifi_ap = False
        options.wifi_sta = options.wifi_password = None
    await module.client.run(options)


def show_wifi(info, show_token=False):
    print(f"Wi-Fi state={info.get('state')} mode={info.get('mode')} SSID={info.get('ssid')} URL={info.get('url')}")
    if info.get("mode") == "ap" and info.get("ap_password"):
        print(f"设备热点密码：{info['ap_password']}")
    if show_token and info.get("token"):
        print(f"BMC_TOKEN={info['token']}")


async def wifi(args):
    module = backend("ota")
    if args.status:
        request = "wifi-status"
    elif args.stop:
        request = "wifi-stop"
    elif args.ap:
        request = "wifi-ap"
    else:
        password = args.psk if args.psk is not None else getpass.getpass("Wi-Fi 密码：")
        request = module.client.wifi_command(args.ssid, password)
    if args.via == "usb":
        from epntool_device import UsbSession, provision_usb
        if args.status or args.stop:
            def query():
                with UsbSession(args) as session:
                    if args.stop:
                        session.control(request)
                    return session.wifi_status()
            info = await asyncio.to_thread(query)
        else:
            info = await asyncio.to_thread(provision_usb, args, request)
    else:
        async with connect_device(args) as client:
            if args.status or args.stop:
                info = json.loads(await module.client.ble_command(client, request, args.timeout))
            else:
                options = argparse.Namespace(wifi_ap=args.ap, wifi_sta=args.ssid,
                                             wifi_password=None if args.ap else password, timeout=args.timeout)
                await module.client.provision_wifi(client, options)
                info = json.loads(await module.client.ble_command(client, "wifi-status", args.timeout))
    show_wifi(info, args.show_token)


def doctor():
    missing = False
    for name in ("xfel", "dfu-util", "tmux", "usbaiohost"):
        path = shutil.which(name)
        print(f"{name}: {path or '缺失'}")
        missing |= path is None
    for name in ("bleak", "esptool", "usb"):
        present = importlib.util.find_spec(name) is not None
        print(f"Python {name}: {'可用' if present else '缺失'}")
        missing |= not present
    adapters = sorted(path for path in Path("/sys/class/bluetooth").glob("hci*")
                      if path.name[3:].isdigit())
    print("BLE 适配器：" + (", ".join(path.name for path in adapters) or "未发现"))
    print("还需 BlueZ 服务与 USB/BLE 访问权限；适配器枚举不代表链路验证通过。")
    return 1 if missing or not adapters else 0


def buildroot_root():
    buildroot()
    return Path.cwd()


def make_env():
    env = os.environ.copy()
    for name in MAKE_STRIP_ENV:
        env.pop(name, None)
    return env


def sync_app_names():
    return {package["name"] for package in SYNC_APPS}


def resolve_sync_packages(only):
    if not only:
        return list(SYNC_APPS), {}
    packages = []
    app_filters = {}
    known = sync_app_names()
    selected = {package["name"] for package in packages}
    for item in only:
        matched = next((package for package in SYNC_APPS if package["name"] == item), None)
        if matched:
            if matched["name"] not in selected:
                packages.append(matched)
                selected.add(matched["name"])
            continue
        owner = next((package for package in SYNC_APPS
                      if any(kind == "apps" for kind, *_ in package["uploads"])), None)
        if owner is None:
            raise ValueError(f"未知包或应用：{item}；可选：{', '.join(sorted(known))}")
        app_filters.setdefault(owner["name"], set()).add(item)
        if owner["name"] not in selected:
            packages.append(owner)
            selected.add(owner["name"])
    order = {package["name"]: index for index, package in enumerate(SYNC_APPS)}
    packages.sort(key=lambda package: order[package["name"]])
    return packages, app_filters


def debug_path(remote):
    root = "/usr/local/epass-debug"
    for prefix, directory in (("/root/", "/components/drm_app/"), ("/app/", "/app/"),
                              ("/usr/sbin/", "/components/usb/"),
                              ("/usr/bin/epass-remote-disp", "/components/display/epass-remote-disp")):
        if remote.startswith(prefix):
            return root + directory + remote[len(prefix):]
    return remote


def collect_sync_uploads(root, package, app_filter=None):
    target = root / "output/target"
    uploads = []
    for kind, relative, remote in package["uploads"]:
        local = target / relative
        remote = debug_path(remote)
        if kind == "file":
            if not local.is_file():
                raise ValueError(f"缺少产物：{local}")
            uploads.append(("put", local, remote))
        elif kind == "dir":
            if not local.is_dir():
                raise ValueError(f"缺少产物目录：{local}")
            if relative == "usr/share/epass-remote-disp":
                uploads.append(("put", local / "drivers.iso", "/usr/local/epass-debug/components/display/drivers.iso"))
            else:
                uploads.append(("cp", local, remote))
        elif kind == "apps":
            if not local.is_dir():
                raise ValueError(f"缺少应用目录：{local}")
            names = sorted(path.name for path in local.iterdir() if path.is_dir())
            if app_filter is not None:
                missing = sorted(app_filter - set(names))
                if missing:
                    raise ValueError(f"应用不存在：{', '.join(missing)}")
                names = [name for name in names if name in app_filter]
            if not names:
                raise ValueError(f"{package['name']} 没有可同步的应用")
            for name in names:
                uploads.append(("cp", local / name, remote))
        else:
            raise ValueError(f"未知上传类型：{kind}")
    return uploads


def usbaio_command(serial, *arguments):
    command = ["usbaiohost"]
    if serial:
        command += ["--serial", serial]
    command += list(arguments)
    return command


def usb_command_index(arguments):
    index = 0
    while index < len(arguments):
        option, equals, _ = arguments[index].partition("=")
        if option not in ("--vid", "--pid", "--serial", "--interface", "--timeout"):
            break
        index += 1 if equals else 2
    return index


def usb_sid(options):
    command = (
        "od -An -v -N16 -tx4 /sys/bus/nvmem/devices/sunxi-sid*/nvmem && "
        "{ tr -d '\\000' </proc/device-tree/chosen/srgn,bootinfo | grep '^bmc_ble_mac=' || "
        "{ echo '无法从启动信息读取 C3 BLE MAC' >&2; exit 1; }; } && "
        "{ signature=/proc/device-tree/chosen/srgn,touch-signature; "
        "printf 'touch_signature='; "
        "if [ -e \"$signature\" ]; then tr -d '\\000' <\"$signature\" || exit 1; fi; "
        "printf '\\n'; }"
    )
    result = subprocess.run(["usbaiohost", *options, "exec", "LC_ALL=C " + command],
                            stdout=subprocess.PIPE, encoding="ascii", errors="replace")
    if result.returncode:
        return result.returncode
    match = re.fullmatch(r"\s*([0-9a-f]{8}(?:[ \t]+[0-9a-f]{8}){3})\n"
                         r"bmc_ble_mac=([0-9a-f]{2}(?::[0-9a-f]{2}){5})\n"
                         r"touch_signature=(?:([0-9a-f]{8})([0-9a-f]{24}))?\n?",
                         result.stdout, re.IGNORECASE)
    if not match:
        raise ValueError("设备返回的 D1s、C3 或触控芯片标识格式无效")
    print("epass_sid=" + "".join(match[1].lower().split()))
    print("c3_id=" + match[2].lower().replace(":", ""))
    print("touch_chipid=" + (match[3].lower() if match[3] else "unavailable"))
    print("touch_uid=" + (match[4].lower() if match[4] else "unavailable"))
    return 0


def rebuild_sync_package(root, package):
    print(f"rebuild {package['name']}")
    subprocess.run(["make", package["make"]], cwd=root, env=make_env(), check=True)


def upload_sync_item(serial, action, local, remote):
    if action == "put":
        command = usbaio_command(serial, "put", "--perm", format(local.stat().st_mode & 0o777, "04o"),
                                 str(local), remote)
    else:
        command = usbaio_command(serial, "cp", "-r", str(local), remote)
    # Keep an automatically discovered SID out of the progress log.
    print(action, local, "->", remote)
    subprocess.run(command, check=True)


def sync_apps(args):
    root = buildroot_root()
    packages, app_filters = resolve_sync_packages(args.only)
    plan = []
    for package in packages:
        uploads = collect_sync_uploads(root, package, app_filters.get(package["name"]))
        plan.append((package, uploads))
    print("sync-apps：" + ", ".join(package["name"] for package, _ in plan))
    if args.dry_run:
        for package, uploads in plan:
            if not args.skip_rebuild:
                print(f"make {package['make']}")
            for action, local, remote in uploads:
                print(f"{action} {local} -> {remote}")
        return 0
    # Every usbaiohost command enumerates USB again, including the
    # final reload. Resolve the target once before rebuilding or writing.
    from epntool_device import reconnect_serial, select_usb_device, usb_client_module
    need_tools("usbaiohost")
    serial = args.serial or reconnect_serial(select_usb_device(usb_client_module(), args))
    for package, uploads in plan:
        if not args.skip_rebuild:
            rebuild_sync_package(root, package)
            uploads = collect_sync_uploads(root, package, app_filters.get(package["name"]))
        for action, local, remote in uploads:
            if remote.startswith("/usr/local/epass-debug/"):
                parent = remote if action == "cp" else str(Path(remote).parent)
                subprocess.run(usbaio_command(serial, "exec", "mkdir -p " + parent), check=True)
            upload_sync_item(serial, action, local, remote)
    subprocess.run(usbaio_command(serial, "exec", "/rom/usr/bin/epass-packages refresh && epassctl app reload_list"), check=True)
    print("本版调试覆盖已启用，重启对应进程后生效。epntool package clear-debug 可撤销。")
    return 0


async def dispatch(args):
    if args.action == "scan":
        devices = await discover(min(args.timeout, 10))
        show_devices(devices)
        if not devices:
            raise RuntimeError("未发现 ePass BLE 设备")
    elif args.action == "pair":
        await pair_device(args)
    elif args.action == "flash":
        await flash(args)
    elif args.action == "erase":
        import epntool_erase
        await epntool_erase.erase(args)
    elif args.action == "model":
        await model_set(args)
    elif args.action in ("ota-ble", "ota-wifi"):
        await ota(args)
    elif args.action in ("ota-status", "ota-finish", "ota-reboot"):
        await ota_recover(args)
    elif args.action == "wifi":
        await wifi(args)
    elif args.action == "logo":
        await boot_logo(args)
    elif args.action == "verify":
        from epntool_device import verify_system
        await asyncio.to_thread(verify_system, args, buildroot())
    elif args.action == "package":
        import epntool_packages
        images = None
        if args.operation == "bundle" or (args.operation == "repository" and not args.feed):
            images = buildroot()
        elif epntool_packages.needs_default_feed(args):
            try:
                images = buildroot()
            except ValueError:
                raise ValueError("请用 --feed 指定软件包目录，或在安装时直接指定 .eppk 文件") from None
        return await asyncio.to_thread(epntool_packages.dispatch, args, images)
    elif args.action == "sync-apps":
        return await asyncio.to_thread(sync_apps, args)
    elif args.action == "sync-time":
        await sync_time(args)
    elif args.action == "fel":
        await enter_fel(args)
    elif args.action == "boot" and args.via == "usb":
        await boot_usb(args)
    elif args.action == "uop":
        image = bridge_image(args)
        if not image.is_file() or not image.stat().st_size:
            raise ValueError(f"缺少 uopbridge 镜像：{image}；使用 --bridge-bin 指定")
        if args.dry_run:
            print(f"FEL → uopbridge：{image}，平台 srgncity。未连接设备。")
            return
        need_tools("xfel")
        await load_bridge(args, image)
        print("uopbridge USB 已枚举。")
    elif args.action == "monitor":
        need_tools("tmux")
        if not sys.stdin.isatty():
            raise ValueError("monitor 需要交互终端")
        from epntool_monitor import monitor
        await monitor(args)
    elif args.action == "info":
        async with connect_device(args) as client:
            result = {"address": args.mac}
            for request in ("status", "power-status", "charger-status", "pm-status", "ble-adv-status"):
                result[request] = await control(client, request, args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.action == "doctor":
        return doctor()
    else:
        print(await device_command(args, args.action))
    return 0


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--version", action="version", version=f"epntool {VERSION}")
    commands = result.add_subparsers(dest="action", required=True)
    logo = commands.add_parser("logo", help="编码或设置 BMC 开机 Logo")
    actions = logo.add_subparsers(dest="logo_action", required=True)
    for operation, help_text in (
            ("encode", "将图片编码为 C8 启动资产"),
            ("set", "上传自定义图并在下次正常启动时居中显示"),
            ("status", "查询设备上的开机图资产"),
            ("reset", "清除自定义图")):
        item = actions.add_parser(operation, help=help_text)
        item.set_defaults(timeout=30)
        if operation in ("encode", "set"):
            item.add_argument("input", type=Path)
            fmt = item.add_mutually_exclusive_group()
            fmt.add_argument("--colors", type=int, help="图片量化颜色数（2 到 256）")
            fmt.add_argument("--rgb565", action="store_true", help="输入为 480×480 RGB565 LE 或其 gzip")
        if operation == "encode":
            item.add_argument("--max-bytes", type=int, default=65536, help="gzip 字节上限（默认 65536）")
            item.add_argument("output", type=Path)
        else:
            item.add_argument("--url", help="已连接的 BMC Wi-Fi 根 URL；省略时通过 APP USB 读取当前会话")
            item.add_argument("--serial", help="用于读取 Wi-Fi 会话的 APP USB 序列号")
            item.add_argument("--timeout", type=float, default=30)
    erase = commands.add_parser("erase", help="清空三颗芯片并返回 FEL 待刷，不重装系统",
                                description="不可撤销：擦除 D1s NAND 可用块、CH32 主 Flash、ESP NOR，清空型号和配对。")
    erase.add_argument("--dry-run", action="store_true", help="仅检查擦除工具并预览范围，不连接设备")
    erase.add_argument("--usb-port", type=usb_port_path, metavar="PORT", help="指定原 USB 物理端口")
    erase.add_argument("--timeout", type=float, default=120, help="每次 USB 切换和外设操作的超时秒数")
    for name, description in (("ota-status", "通过蓝牙查询 OTA 会话和提交状态"),
                              ("ota-finish", "确认同一设备的分帧 OTA 提交"),
                              ("ota-reboot", "重启已提交的分帧 BMC 更新")):
        command = commands.add_parser(name, help=description)
        command.add_argument("--mac", "--address", help="BLE 地址，省略时交互选择")
        command.add_argument("--timeout", type=float, default=30)
        command.add_argument("--device-id", required=name != "ota-status", help="本轮 OTA 的 12 位十六进制设备 ID")
        if name != "ota-status":
            choices = ("bmc", "combined") if name == "ota-reboot" else ("bmc", "combined", "system")
            command.add_argument("--target", required=True, choices=choices, help="本轮更新的目标组合")
            command.add_argument("--session", required=True, type=int, help="最后一份 END 回执的十进制会话号")
            command.add_argument("--size", required=True, type=int, help="最后一份 END 回执的镜像字节数")
    for name in ("flash", "ota-ble", "ota-wifi", "monitor", "uop", "info", "scan", "pair",
                 "doctor", "fel", "boot", "reset", "wifi", "verify", "sync-apps"):
        command = commands.add_parser(name, aliases=["rescue"] if name == "flash" else [])
        if name == "flash":
            command.set_defaults(action="flash")
        command.add_argument("--mac", "--address", help="BLE 地址；省略时交互选择")
        command.add_argument("--timeout", type=float, default=30 if name == "pair" else 120)
        if name == "pair":
            command.add_argument("--qr", help="设备屏幕上显示的 mode=ble 配对二维码链接")
            command.add_argument("--name", help="配对后设置设备自定义名称（空字符串清除）")
            command.add_argument("--client-name", help="上报给设备的本机名称（默认 epntool@主机名）")
            pair_ops = command.add_mutually_exclusive_group()
            pair_ops.add_argument("--list", action="store_true", help="列出本机已保存的 BLE 绑定")
            pair_ops.add_argument("--forget", metavar="ID|all", help="删除本机保存的指定绑定或全部绑定")
        if name in ("flash", "ota-ble", "ota-wifi", "uop", "verify", "sync-apps"):
            command.add_argument("--dry-run", action="store_true")
        if name == "fel":
            command.add_argument("--via", choices=FEL_ROUTES, help="控制通道，默认依次尝试 uop、app、ble")
        if name == "boot":
            command.add_argument("--via", choices=("ble", "usb"), default="ble",
                                 help="通过 BLE 启动，或通过 USB 从 FEL / 救援桥启动")
            command.add_argument("--bridge-bin", type=Path, help="USB 路径从 FEL 加载的 srgncity 桥镜像")
        if name in ("flash", "uop", "wifi", "ota-wifi"):
            command.add_argument("--via", choices=("ble", "usb"), default="usb" if name == "wifi" else "ble",
                                 help="进入 FEL 或 Wi-Fi 配网的控制通道")
        if name in ("flash", "uop", "fel", "wifi", "ota-wifi", "verify", "sync-apps"):
            command.add_argument("--serial", help="USB APP 序列号")
        if name == "verify":
            command.add_argument("--only", nargs="+", choices=("opensbi", "boot", "rootfs"))
        if name == "flash":
            command.add_argument("--only", nargs="+", choices=("opensbi", "boot", "rootfs", "logo", "bmc"),
                                 help="仅写指定目标，默认写 opensbi、boot、rootfs 和 logo。bmc 含 bootloader，可用 --no-bmc-bl 保留")
            command.add_argument("--no-logo", action="store_true", help="保留设备目前的启动 Logo")
        if name == "sync-apps":
            command.add_argument("--only", nargs="+",
                                 help="限定包名或 /app 下应用名，例如 epass_applications quick_start")
            command.add_argument("--skip-rebuild", action="store_true",
                                 help="跳过 make <pkg>-rebuild，只上传已有 output/target 产物")
        if name in ("flash", "uop"):
            command.add_argument("--manual-fel", action="store_true", help="无 BLE 时手动进入 FEL")
            command.add_argument("--bridge-bin", type=Path)
        if name == "flash":
            command.add_argument("--model", help="本机显示型号，留空时保留现有 BMC NVS")
            command.add_argument("--dfu-speed", choices=("hs", "fs"), default="hs",
                                 help="srgnboot DFU 默认允许高速 hs，USB 不稳定时用全速 fs（12 Mbps）")
            command.add_argument("--port", help="BMC 桥接串口；默认自动识别")
            command.add_argument("--wipe", action="store_true", help="清除 APP 用户数据")
            command.add_argument("--scrub", action="store_true", help="APP NAND 全片强擦，隐含 wipe")
            command.add_argument("--factory", action="store_true",
                                 help="出厂重置：整片擦写 D1s NAND、ESP NOR 和 CH32，清除设备数据")
            command.add_argument("--no-bmc-bl", dest="bmc_bootloader", action="store_false",
                                 help="跳过 BMC bootloader 烧录")
        if name in ("flash", "ota-ble", "ota-wifi"):
            for target in ("bmc",):
                command.add_argument(f"--{target}", action=argparse.BooleanOptionalAction,
                                     default=None if name == "flash" else False)
        if name in ("ota-ble", "ota-wifi"):
            for target in ("opensbi", "boot", "rootfs"):
                command.add_argument(f"--{target}", action=argparse.BooleanOptionalAction,
                                     default=target != "opensbi")
            command.add_argument("--no-reboot", action="store_true", help="提交后不重启")
            command.add_argument("--att-payload", type=int, default=20)
        if name in ("ota-wifi", "wifi"):
            route = command.add_mutually_exclusive_group(required=True)
            route.add_argument("--ap", action="store_true")
            route.add_argument("--ssid")
            if name == "ota-wifi":
                route.add_argument("--url", help="复用已有 Wi-Fi OTA 会话，不使用 BLE")
            else:
                route.add_argument("--status", action="store_true")
                route.add_argument("--stop", action="store_true")
                command.add_argument("--show-token", action="store_true", help="显式输出 Wi-Fi 会话令牌")
            command.add_argument("--psk", help="Wi-Fi 密码；省略则隐藏输入")
        if name == "monitor":
            command.add_argument("--log-dir", type=Path, help="分别保存 APP/BMC 原始日志")
    import epntool_packages
    epntool_packages.add_parser(commands)
    model = commands.add_parser("model", help="设置 BMC NVS 中的显示型号")
    model.add_argument("operation", choices=("set",))
    model.add_argument("model", help="显示型号，如 'ArkEPassNext R0.6'")
    model.add_argument("--serial", help="USB APP 序列号")
    model.add_argument("--usb-port", type=usb_port_path, metavar="PORT", help="指定 USB 物理端口")
    model.add_argument("--timeout", type=float, default=120)
    model.add_argument("--bridge-bin", type=Path)
    model.add_argument("--dry-run", action="store_true")
    commands.add_parser("usb", help="sid 读取 D1s、C3 和触控芯片标识；其他命令交给 usbaiohost")
    commands.add_parser("sid", help="通过 USB 读取 D1s、C3 和触控芯片标识")
    commands.add_parser("qc", help="运行已构建的出厂 QC 工位包，参数原样传给 qc.py")
    clock = commands.add_parser("sync-time", help="给 ePass Next 校时")
    clock.add_argument("--usb", dest="via", action="store_const", const="usb", default="ble",
                       help="通过 USB 校时（默认 BLE）")
    clock.add_argument("--usb-port", type=usb_port_path, metavar="PORT", help="按 USB 物理端口选择设备，如 1-2.1")
    clock.add_argument("--serial", help="USB APP 序列号")
    clock.add_argument("--mac", "--address", help="BLE 地址；省略时交互选择")
    clock.add_argument("--timeout", type=float, default=15)
    clock.add_argument("--force", nargs="?", const=True, type=forced_time, metavar="TIME",
                       help="跳过自动校时开关；省略 TIME 使用电脑当前时间，可指定 ISO 8601 日期时间")
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "qc":
        bundle = HERE / "epass-srgncity-qc.zip"
        if not bundle.is_file():
            raise ValueError("缺少出厂 QC 包，请在对应的 Buildroot 构建树运行 make epass-factory-qc")
        with tempfile.TemporaryDirectory(prefix="epass-qc-") as work:
            with zipfile.ZipFile(bundle) as archive:
                archive.extractall(work)
            runner = Path(work) / "epass-srgncity-qc" / "qc.py"
            if not runner.is_file():
                raise ValueError("工位包缺少 qc.py，请重新运行 make epass-factory-qc")
            return subprocess.call([sys.executable, str(runner), *argv[1:]])
    if argv and argv[0] in ("usb", "sid"):
        arguments = argv[1:]
        index = usb_command_index(arguments)
        direct = argv[0] == "sid"
        sid = direct or arguments[index:index + 1] == ["sid"]
        if sid:
            sid_parser = argparse.ArgumentParser(
                prog="epntool sid [USB 选项]" if direct else "epntool usb [USB 选项] sid",
                description="读取 D1s SID、C3 BLE MAC、触控 Chip ID 和 UID")
            sid_parser.parse_args(arguments[index if direct else index + 1:])
        need_tools("usbaiohost")
        from epntool_device import operation_lock
        with operation_lock():
            if sid:
                return usb_sid(arguments[:index])
            return subprocess.call(["usbaiohost", *arguments])
    if argv and argv[0] == "_pane":
        from epntool_monitor import pane
        return pane(*argv[1:])
    command = parser()
    args = command.parse_args(argv)
    if args.timeout <= 0:
        command.error("timeout 必须为正数")
    if args.action in ("ota-wifi", "wifi") and args.psk is not None and args.ssid is None:
        command.error("--psk 需要 --ssid")
    if args.action == "sync-time" and (
            (args.via == "usb" and args.mac) or (args.via == "ble" and (args.usb_port or args.serial))):
        command.error("--mac 用于默认 BLE 通道，--usb-port 和 --serial 需要 --usb")
    if args.action == "boot" and (
            (args.via == "usb" and args.mac) or (args.via == "ble" and args.bridge_bin)):
        command.error("--mac 用于 BLE 通道，--bridge-bin 需要 --via usb")
    return asyncio.run(guarded_dispatch(args))


async def guarded_dispatch(args):
    if (getattr(args, "dry_run", False) or getattr(args, "operation", None) in ("pack", "bundle", "repository")
            or args.action in ("scan", "doctor", "pair")
            or getattr(args, "logo_action", None) == "encode"):
        return await dispatch(args)
    from epntool_device import operation_lock
    ble_only = (args.action in ("info", "monitor", "boot", "reset", "fel", "wifi", "sync-time",
                                "ota-status", "ota-finish", "ota-reboot") and getattr(args, "via", "ble") == "ble")
    if ble_only:
        return await dispatch(args)
    with operation_lock():
        return await dispatch(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"epntool：{error}", file=sys.stderr)
        sys.exit(1)
