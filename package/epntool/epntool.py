#!/usr/bin/env python3
"""ePass 主机烧录与调试工具。"""

import argparse
import asyncio
import getpass
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
VERSION = "0.1.0"
SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
CONTROL = "6e400004-b5a3-f393-e0a9-e50e24dcca9e"
LOG = "6e400005-b5a3-f393-e0a9-e50e24dcca9e"

# local.mk 里当前走 OVERRIDE_SRCDIR、且产物可用 USB 文件接口上板的包。
# BMC/touch 走 flash/OTA，不在这里。改 local.mk 时同步改这份表。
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
            ("file", "root/app_360", "/root/app_360"),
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


def backend(name):
    directory = HERE / "flasher"
    if not directory.is_dir():
        directory = HERE.parent.parent / "flasher"
    spec = importlib.util.spec_from_file_location(f"epntool_{name}", directory / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def ble_api():
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        raise RuntimeError("缺少 bleak；请使用 Buildroot 安装的 epntool 或安装 bleak") from None
    return BleakClient, BleakScanner


async def discover(timeout):
    _, scanner = ble_api()
    devices = await scanner.discover(timeout=timeout, return_adv=True)
    return sorted([(device, advert) for device, advert in devices.values()
                   if SERVICE in [uuid.lower() for uuid in advert.service_uuids]
                   or (advert.local_name or device.name or "").startswith("EPASS-BMC")],
                  key=lambda item: item[0].address)


def show_devices(devices):
    for index, (device, advert) in enumerate(devices, 1):
        print(f"{index:2}. {advert.local_name or device.name or 'EPASS-BMC'}  "
              f"{device.address}  RSSI={advert.rssi}")


async def select_device(args):
    if args.mac:
        return args.mac
    if not sys.stdin.isatty():
        raise ValueError("非交互模式需要 --mac；可先运行 epntool scan")
    print("正在扫描 ePass BLE 设备……")
    devices = await discover(min(args.timeout, 10))
    if not devices:
        raise RuntimeError("未发现 ePass；检查蓝牙适配器、设备供电及其他 BLE 客户端占用")
    show_devices(devices)
    choice = await asyncio.to_thread(input, "选择设备编号（q 退出）：")
    if choice.strip().lower() == "q":
        raise KeyboardInterrupt
    if not choice.isdigit() or not 1 <= int(choice) <= len(devices):
        raise ValueError("设备编号无效")
    return devices[int(choice) - 1][0].address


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


async def device_command(args, request):
    address = await select_device(args)
    client_type, _ = ble_api()
    async with client_type(address, timeout=args.timeout) as client:
        return await control(client, request, args.timeout)


def fel_present():
    need_tools("xfel")
    result = subprocess.run(["xfel", "version"], capture_output=True, text=True, timeout=5)
    return result.returncode == 0 and any(
        marker in result.stdout.upper() for marker in ("D1", "F133", "0000000018590000"))


async def ensure_fel(args):
    if await asyncio.to_thread(fel_present):
        print("已在 FEL，跳过 BLE。")
        return
    if args.manual_fel:
        print("等待手动进入 FEL……")
    elif getattr(args, "via", "ble") == "usb":
        await asyncio.to_thread(request_usb_fel, args)
    else:
        args.mac = await select_device(args)
        print(await device_command(args, "fel"))
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        if await asyncio.to_thread(fel_present):
            return
        await asyncio.sleep(.3)
    raise TimeoutError("未检测到 D1s FEL；检查 USB 线、权限及设备模式")


def request_usb_fel(args):
    from epntool_device import UsbSession
    with UsbSession(args) as session:
        print(session.execute("fel"))


def bridge_image(args, images=None):
    if args.bridge_bin:
        return args.bridge_bin.resolve()
    return (images if images is not None else buildroot()) / "uopbridge/bridge-n0.5.bin"


async def load_bridge(args, image):
    await ensure_fel(args)
    await inject_bridge(backend("flash"), image, args.timeout)


async def inject_bridge(usb, image, timeout):
    if usb.bridge_present():
        raise RuntimeError("在 FEL 注入前已发现 uopbridge，请断开正在运行桥接的设备")
    subprocess.run(["xfel", "write", "0x20000", str(image)], check=True)
    subprocess.run(["xfel", "exec", "0x20000"], capture_output=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if usb.bridge_present():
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
    options = ["--images", str(images), "--rev", args.rev, "--screen", args.screen,
               "--bridge-bin", str(bridge_image(args, images)), "--timeout", str(args.timeout)]
    if args.openocd:
        options += ["--openocd", args.openocd]
    for name in ("wipe", "scrub"):
        if getattr(args, name):
            options.append(f"--{name}")
    options += ["--esp", "--wch", "--esp-port", args.port or "/dev/ttyACM-epntool-pending"]
    if args.bmc_bootloader:
        options += ["--esp-bootloader", str(images / "esp/bootloader.bin")]
    result = usb.parser().parse_args(options)
    stages = usb.prepare(result)
    return result, stages


async def flash(args):
    images = buildroot()
    usb = backend("flash")
    options, stages = flash_options(args, images, usb)
    bootloader = "及 bootloader" if options.esp_bootloader else ""
    print(f"USB 全量：APP SPL/U-Boot/boot/rootfs + BMC 应用{bootloader} + touch；板型={args.rev}")
    print(f"用户数据：{'清除' if args.wipe or args.scrub else '保留'}；全片强擦={args.scrub}")
    if args.dry_run:
        print(f"镜像校验通过：{images}；桥接：{options.bridge_bin}")
        print("入口探测：原生 FEL → 齿轮救援桥 → 请求 FEL")
        print("刷写：RAM U-Boot DFU → FEL → USB 桥 → touch/BMC 回读")
        return
    need_tools("xfel", "dfu-util", options.openocd)
    if importlib.util.find_spec("esptool") is None:
        raise RuntimeError("当前 Python 缺少 esptool>=5,<6")
    target = flash_target(usb)
    requested_fel = target is None
    if requested_fel:
        await ensure_fel(args)
        target = flash_target(usb)
        if target is None or target[1]:
            raise RuntimeError("未能定位请求进入 FEL 的 USB 端口")
    port, gear = target
    options.usb_location = port.name
    options.esp_baud = 500000
    if gear:
        await wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "齿轮救援 USB 桥", args.timeout)
        await asyncio.to_thread(usb.request_rescue_fel, port)
        print(f"{port.name}：齿轮救援桥已确认切换请求。", flush=True)
    await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL", args.timeout)
    if flash_target(usb) != (port, False):
        raise RuntimeError("FEL 设备位置已变化，停止烧录")
    await asyncio.to_thread(usb.flash_usb, options, stages)
    try:
        await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL (DFU 后)",
                             min(3, args.timeout) if requested_fel else args.timeout,
                             app_fel=not gear and not requested_fel and not args.manual_fel,
                             serial=args.serial)
    except TimeoutError:
        if not requested_fel or usb.usb_id(port) == usb.FEL_USB_ID:
            raise
        await ensure_fel(args)
        await wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL (DFU 后)", args.timeout)
    if flash_target(usb) != (port, False):
        raise RuntimeError("FEL 设备位置已变化，停止烧录")
    await inject_bridge(usb, options.bridge_bin, args.timeout)
    await wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "外设烧录 USB 桥", args.timeout)
    options.esp_port = await wait_flash_cdc(usb, args.port, args.timeout)
    if usb.bridge_device() != port:
        raise RuntimeError("USB 桥设备位置已变化，停止外设烧录")
    await asyncio.to_thread(usb.flash_peripherals, options)
    if gear:
        await wait_flash_usb(usb, port, usb.APP_USB_ID, "正常 APP USB", args.timeout)
        from epntool_device import verify_system
        verification = argparse.Namespace(usb_port=port, serial=args.serial, timeout=args.timeout,
                                          only=None, dry_run=False)
        await asyncio.to_thread(verify_system, verification, images, boot_ready=True)
        print("USB 救援完成，D1s、BMC 和触控固件均已回读。")
    else:
        print("APP/BMC/touch 写入流程完成。")


def flash_target(usb):
    fel = [port for port in usb.USB_DEVICES.iterdir() if usb.usb_id(port) == usb.FEL_USB_ID]
    bridge = usb.bridge_device()
    if len(fel) + bool(bridge) > 1:
        raise RuntimeError("请只连接一台处于齿轮救援或原生 FEL 的 ePass")
    if fel:
        return fel[0], False
    if bridge:
        return bridge, True
    return None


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
    selected = [name for name in ("uboot", "boot", "rootfs") if not getattr(args, f"no_{name}")]
    options = ["--images", str(images), "--transport", "wifi" if args.action == "ota-wifi" else "ble",
               "--address", args.mac or "dry-run", "--timeout", str(args.timeout),
               "--att-payload", str(args.att_payload)]
    options += ["--only", *selected] if selected else ["--no-system"]
    options += ["--no-esp" if args.no_bmc else "--esp", "--no-wch" if args.no_touch else "--wch"]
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


async def ota(args):
    images = buildroot()
    module = backend("ota")
    options = ota_options(args, images, module)
    print("OTA 更新：" + ", ".join(item.split("=", 1)[0] for item in options.extra_images))
    print("保留 SPL、BMC bootloader 和用户数据；各芯片更新不是原子事务。")
    if args.dry_run:
        print(f"镜像校验通过：{images}；未连接设备。")
        return
    usb_wifi = args.action == "ota-wifi" and args.via == "usb" and not args.url
    if not getattr(args, "url", None) and not usb_wifi:
        options.address = await select_device(args)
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
        args.mac = await select_device(args)
        client_type, _ = ble_api()
        async with client_type(args.mac, timeout=args.timeout) as client:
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
    usb = backend("flash")
    output = HERE.parents[2] if (HERE / "flasher").is_dir() else HERE.parents[1] / "output"
    openocd = usb.default_openocd(output / "images")
    present = shutil.which(openocd) is not None and usb.WCH_OPENOCD_CONFIG.is_file()
    print(f"WCH OpenOCD: {openocd if present else '缺失'}")
    missing |= not present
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


def collect_sync_uploads(root, package, app_filter=None):
    target = root / "output/target"
    uploads = []
    for kind, relative, remote in package["uploads"]:
        local = target / relative
        if kind == "file":
            if not local.is_file():
                raise ValueError(f"缺少产物：{local}")
            uploads.append(("put", local, remote))
        elif kind == "dir":
            if not local.is_dir():
                raise ValueError(f"缺少产物目录：{local}")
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


def rebuild_sync_package(root, package):
    print(f"rebuild {package['name']}")
    subprocess.run(["make", package["make"]], cwd=root, env=make_env(), check=True)


def upload_sync_item(serial, action, local, remote):
    if action == "put":
        command = usbaio_command(serial, "put", "--perm", format(local.stat().st_mode & 0o777, "04o"),
                                 str(local), remote)
    else:
        command = usbaio_command(serial, "cp", "-r", str(local), remote)
    print(" ".join(command))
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
    need_tools("usbaiohost")
    for package, uploads in plan:
        if not args.skip_rebuild:
            rebuild_sync_package(root, package)
            uploads = collect_sync_uploads(root, package, app_filters.get(package["name"]))
        for action, local, remote in uploads:
            upload_sync_item(args.serial, action, local, remote)
    print("产物已上传；正在运行的进程不会自动重启。")
    return 0


async def dispatch(args):
    if args.action == "scan":
        devices = await discover(min(args.timeout, 10))
        show_devices(devices)
        if not devices:
            raise RuntimeError("未发现 ePass BLE 设备")
    elif args.action == "flash":
        await flash(args)
    elif args.action in ("ota-ble", "ota-wifi"):
        await ota(args)
    elif args.action == "wifi":
        await wifi(args)
    elif args.action == "verify":
        from epntool_device import verify_system
        await asyncio.to_thread(verify_system, args, buildroot())
    elif args.action == "sync-apps":
        return await asyncio.to_thread(sync_apps, args)
    elif args.action == "fel" and args.via == "usb":
        args.manual_fel = False
        await ensure_fel(args)
    elif args.action == "uop":
        image = bridge_image(args)
        if not image.is_file() or not image.stat().st_size:
            raise ValueError(f"缺少 uopbridge 镜像：{image}；使用 --bridge-bin 指定")
        if args.dry_run:
            print(f"FEL → uopbridge：{image}，板型={args.rev}；未连接设备。")
            return
        need_tools("xfel")
        await load_bridge(args, image)
        print("uopbridge USB 已枚举。")
    elif args.action == "monitor":
        need_tools("tmux")
        if not sys.stdin.isatty():
            raise ValueError("monitor 需要交互终端")
        args.mac = await select_device(args)
        from epntool_monitor import monitor
        await monitor(args)
    elif args.action == "info":
        args.mac = await select_device(args)
        client_type, _ = ble_api()
        result = {"address": args.mac}
        async with client_type(args.mac, timeout=args.timeout) as client:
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
    for name in ("flash", "ota-ble", "ota-wifi", "monitor", "uop", "info", "scan",
                 "doctor", "fel", "boot", "reset", "wifi", "verify", "sync-apps"):
        command = commands.add_parser(name, aliases=["rescue"] if name == "flash" else [])
        if name == "flash":
            command.set_defaults(action="flash")
        command.add_argument("--mac", "--address", help="BLE 地址；省略时交互选择")
        command.add_argument("--timeout", type=float, default=120)
        if name in ("flash", "ota-ble", "ota-wifi", "uop", "verify", "sync-apps"):
            command.add_argument("--dry-run", action="store_true")
        if name in ("flash", "uop", "fel", "wifi", "ota-wifi"):
            command.add_argument("--via", choices=("ble", "usb"), default="usb" if name == "wifi" else "ble",
                                 help="进入 FEL 或 Wi-Fi 配网的控制通道")
        if name in ("flash", "uop", "fel", "wifi", "ota-wifi", "verify", "sync-apps"):
            command.add_argument("--serial", help="USB APP 序列号")
        if name == "verify":
            command.add_argument("--only", nargs="+", choices=("spl", "uboot", "boot", "rootfs"))
        if name == "sync-apps":
            command.add_argument("--only", nargs="+",
                                 help="限定包名或 /app 下应用名，例如 epass_applications quick_start")
            command.add_argument("--skip-rebuild", action="store_true",
                                 help="跳过 make <pkg>-rebuild，只上传已有 output/target 产物")
        if name in ("flash", "uop"):
            command.add_argument("--manual-fel", action="store_true", help="无 BLE 时手动进入 FEL")
            command.add_argument("--rev", choices=("n0.5",), default="n0.5")
            command.add_argument("--bridge-bin", type=Path)
        if name == "flash":
            command.add_argument("--screen", default="boe_035")
            command.add_argument("--port", help="BMC 桥接串口；默认自动识别")
            command.add_argument("--openocd", help="指定 WCH 版 OpenOCD；默认用 Buildroot 主机工具链")
            command.add_argument("--wipe", action="store_true", help="清除 APP 用户数据")
            command.add_argument("--scrub", action="store_true", help="APP NAND 全片强擦，隐含 wipe")
            command.add_argument("--no-bmc-bl", dest="bmc_bootloader", action="store_false",
                                 help="跳过 BMC bootloader 烧录")
        if name in ("ota-ble", "ota-wifi"):
            for target in ("uboot", "boot", "rootfs", "bmc", "touch"):
                command.add_argument(f"--no-{target}", action="store_true")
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
    commands.add_parser("usb", help="其余参数原样交给 usbaiohost")
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "usb":
        need_tools("usbaiohost")
        from epntool_device import operation_lock
        with operation_lock():
            return subprocess.call(["usbaiohost", *argv[1:]])
    if argv and argv[0] == "_pane":
        from epntool_monitor import pane
        return pane(*argv[1:])
    command = parser()
    args = command.parse_args(argv)
    if args.timeout <= 0:
        command.error("timeout 必须为正数")
    if args.action in ("ota-wifi", "wifi") and args.psk is not None and args.ssid is None:
        command.error("--psk 需要 --ssid")
    return asyncio.run(guarded_dispatch(args))


async def guarded_dispatch(args):
    if getattr(args, "dry_run", False) or args.action in ("scan", "doctor"):
        return await dispatch(args)
    from epntool_device import operation_lock
    ble_only = args.action in ("info", "monitor", "boot", "reset", "fel", "wifi") and getattr(args, "via", "ble") == "ble"
    if ble_only:
        args.mac = await select_device(args)
    with operation_lock(args.mac if ble_only else None):
        return await dispatch(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"epntool：{error}", file=sys.stderr)
        sys.exit(1)
