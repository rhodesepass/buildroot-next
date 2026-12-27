#!/usr/bin/env python3
"""Flash an Arknights ePass Next over USB FEL/DFU.

srgnboot 初始化 DDR 后返回 FEL。主机写入 Mostima 信箱，再调用同一首级的 DFU 入口。

USB 系统需要 xfel/dfu-util；ESP 与 CH32 通过 uopbridge 烧录。

Usage: ./flash.py [--esp | --no-esp]
"""

import argparse
import errno
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
import tempfile
import zlib
from pathlib import Path

FIT_SPEC = importlib.util.spec_from_file_location("boot_fit", Path(__file__).with_name("boot_fit.py"))
boot_fit = importlib.util.module_from_spec(FIT_SPEC)
FIT_SPEC.loader.exec_module(boot_fit)

HERE = Path(__file__).resolve().parent
IMAGES = HERE.parent if (HERE.parent / "srgnboot.bin").is_file() else HERE.parent / "output" / "images"
USB_DEVICES = Path("/sys/bus/usb/devices")
FEL_USB_ID = ("1f3a", "efe8")
APP_USB_ID = ("1d6b", "0203")
EPASS_RUNTIME_USB_MODES = {
    ("1d6b", "0200"): "MTP",
    APP_USB_ID: "APP",
    ("1d6b", "0204"): "FIDO",
    ("1d6b", "0205"): "Electric Pass",
    ("1d6b", "0206"): "Quick Start",
}
BRIDGE_USB_ID = ("1a86", "8010")
BRIDGE_SERIAL = "D1S-C3-0001"
WCH_OPENOCD_CONFIG = HERE / "wch-uopbridge.cfg"
CH32_FLASH_SIZE = 62 * 1024
# The BMC waits three seconds before deciding its boot mode.
BRIDGE_FINISH_INTERVAL = 4.0

FLAG_WIPE_USERDATA = 0x01
FLAG_NAND_SCRUB = 0x02  # 全片不跳坏块强制擦除后重扫坏块; 隐含 WIPE_USERDATA
FLAG_DFU_FULL_SPEED = 0x04
FLAG_COLD_BOOT = 0x08
FLAG_RAM_BRIDGE = 0x10
BRIDGE_TAG = b"EPBRG001"
BRIDGE_LIMIT = 32 * 1024

BOOT_TYPE_NAND = 0x01
BOOT_TYPE_SD = 0x02  # 本板没有卡座, 号段保留给和 F1C 共用的 flasher

SPL_ADDR = 0x00020000  # SRAM A1, where the BROM loads boot0 from too
MSTM_ADDR = 0x40100000
BRIDGE_ADDR = MSTM_ADDR + 0x10000
FEL_MAINTENANCE_ENTRY = 0x20064

DFU_USB_ID = ("1f3a", "1010")
DFU_VIDPID = ":".join(DFU_USB_ID)
# Keep a stable write order; detach targets the last selected stage.
DFU_STAGES = [
    ("opensbi", "opensbi.itb"),
    ("boot", "boot.itb"),
    ("rootfs", "rootfs.ubi"),
]


def run(*cmd, **kw):
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        sys.exit(f"failed: {' '.join(cmd)}")
    return r


def make_mailbox(boot_type, flags, out, images, stages, bridge=None):
    # DFU_DNLOAD 只传当前块长度。即使只刷一个分区也保留固定的 alt 槽位。
    sizes = {alt: (images / name).stat().st_size for alt, name in stages}
    data = struct.pack("<8sBB2s3I", b"Mostima_", boot_type, flags, b"UI",
                       *(sizes.get(alt, 0) for alt, _ in DFU_STAGES))
    if flags & FLAG_RAM_BRIDGE:
        if flags & FLAG_COLD_BOOT or not valid_ram_bridge(bridge):
            raise ValueError("无效的 DFU 退出路径或外设桥镜像")
        data += struct.pack("<I32s", len(bridge), hashlib.sha256(bridge).digest())
    out.write_bytes(data)


def valid_ram_bridge(data):
    return bool(data and 24 <= len(data) <= BRIDGE_LIMIT and data[12:20] == BRIDGE_TAG)


def dfu_exit_plan(args):
    if args.ram_bridge:
        return "DFU 完成后直接进入 RAM 中的 uopbridge"
    if not (args.esp or args.boot_logo):
        return "DFU 完成后由 srgnboot 通知 BMC 正常启动"
    return "外设桥没有维护入口，DFU 后通过 FEL 加载 uopbridge"


def make_spl_fel(src, out):
    """Select the DDR-only FEL entry on the copy sent to SRAM."""
    d = bytearray(src.read_bytes())
    if d[4:12] != b"eGON.BT0":
        sys.exit(f"{src} does not look like an SPL (magic {d[4:12]!r})")
    d[4:12] = b"eGON.FEL"
    out.write_bytes(bytes(d))


def check_fel(port, generation=None):
    if unique_fel_port() != port:
        raise RuntimeError("FEL 设备位置已变化，停止烧录")
    current = (port / "devnum").read_text().strip()
    if generation is not None and current != generation:
        raise RuntimeError("FEL 设备重新枚举，停止本次操作")
    if not d1_fel_present():
        raise RuntimeError(f"{port.name}：xfel 未确认设备为 D1/F133")
    if unique_fel_port() != port or (port / "devnum").read_text().strip() != current:
        raise RuntimeError("FEL 探测期间设备已变化，停止烧录")
    return current


def wait_for_fel(timeout=20, expected=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ports = [p for p in USB_DEVICES.iterdir() if usb_id(p) == FEL_USB_ID]
        if len(ports) > 1:
            raise RuntimeError("检测到多个 FEL 设备，停止烧录")
        if ports:
            port = ports[0]
            if expected is not None and port != expected:
                raise RuntimeError("FEL 设备位置已变化，停止烧录")
            if usb_accessible(port):
                return port, check_fel(port)
        time.sleep(0.4)
    sys.exit("no FEL device -- hold the FEL button and power-cycle the board")


def d1_fel_present():
    result = subprocess.run(["xfel", "version"], capture_output=True, text=True, timeout=5)
    return result.returncode == 0 and bool(re.search(
        r"(?<![A-Z0-9])(?:D1S?|F133|(?:0X)?0000000018590000)(?![A-Z0-9])",
        result.stdout, re.IGNORECASE))


def wait_for_dfu(port, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if usb_id(port) == DFU_USB_ID and usb_accessible(port):
            try:
                return (port / "devnum").read_text().strip()
            except FileNotFoundError:
                pass
        time.sleep(.15)
    raise TimeoutError(f"{port.name}：DFU 未枚举或无法访问")


def check_dfu(port, generation):
    if (usb_id(port) != DFU_USB_ID or
            (port / "devnum").read_text().strip() != generation):
        raise RuntimeError(f"{port.name}：DFU 设备已变化，停止本次刷写")


def select_stages(only=None, scrub=False):
    names = {alt for alt, _ in DFU_STAGES}
    selected = names if only is None else set(only)
    if not selected or selected - names:
        raise ValueError("select at least one valid partition")
    if scrub and selected != names:
        raise ValueError("--scrub requires all partitions; cannot combine with partial --only")
    return [stage for stage in DFU_STAGES if stage[0] in selected]


def required_images(stages):
    bootstrap = ["srgnboot.bin"]
    return list(dict.fromkeys(bootstrap + [filename for _, filename in stages]))


def missing_images(images, stages):
    return [name for name in required_images(stages) if not (images / name).is_file()]


def dfu_target(location):
    return ["dfu-util", "-d", DFU_VIDPID, *(["-p", location] if location else [])]


def detach_command(stages, location=None):
    return [*dfu_target(location), "-a", stages[-1][0], "-e"]


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dfu-speed", choices=("hs", "fs"), default="hs",
                    help="srgnboot DFU 默认允许高速 hs，USB 不稳定时用全速 fs（12 Mbps）")
    ap.add_argument(
        "--wipe", action="store_true", help="erase the user data partition too"
    )
    ap.add_argument(
        "--scrub",
        action="store_true",
        help="full-chip force erase and bad block rescan; implies --wipe",
    )
    ap.add_argument("--images", type=Path, default=IMAGES)
    ap.add_argument("--only", nargs="+", choices=[alt for alt, _ in DFU_STAGES],
                    help="write only these partitions (default: all)")
    ap.add_argument("--system", action=argparse.BooleanOptionalAction, default=True,
                    help="是否烧录 D1s 系统（默认全部分区）")
    ap.add_argument("--esp", action=argparse.BooleanOptionalAction, default=False,
                    help="是否烧录 ESP 应用（默认否，仅 USB）")
    ap.add_argument("--esp-image", type=Path, help="ESP 应用 bin，默认 images/esp/epass_bmc.bin")
    ap.add_argument("--boot-logo", type=Path, help="通过同一 USB 桥写入 ESP 的开机 Logo 资产")
    ap.add_argument("--esp-bootloader", type=Path, help="同时更新 ESP bootloader，默认保留")
    ap.add_argument("--esp-port", help="uopbridge CDC 串口，如 /dev/ttyACM0")
    ap.add_argument("--esp-baud", type=int, choices=(115200, 250000, 500000, 750000, 1500000),
                    help="ESP 握手后的写入和回读波特率，默认 115200，提速可选 500000")
    ap.add_argument("--factory", action="store_true", help="整片擦写 D1s NAND、ESP NOR 和 CH32")
    ap.add_argument("--bridge-bin", type=Path, help="默认 images/uopbridge/bridge-srgncity.bin")
    ap.add_argument("--initial-model", help="仅在初始化空片或出厂全擦时写入 BMC NVS 的型号")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--dry-run", action="store_true", help="验证文件并显示计划，不连接设备")
    return ap


def prepare(args):
    args.large_bmc = False
    if args.factory:
        if not args.system or args.only:
            raise ValueError("--factory 必须完整刷写系统")
        args.wipe = args.scrub = args.esp = True
        args.esp_bootloader = args.esp_bootloader or args.images / "esp/bootloader.bin"
        args.boot_logo = args.boot_logo or args.images / "boot-logo.c8.gz"
        args.touch_image = args.images / "ch32-touch.bin"
        args.openocd = args.images.resolve().parent / "host/opt/wch-riscv-toolchain/openocd/bin/openocd"
    esp_access = bool(args.esp or args.boot_logo)
    if not (args.system or esp_access):
        raise ValueError("至少选择 --system、--esp 或 --boot-logo 中的一项")
    if not args.system and (args.only or args.wipe or args.scrub):
        raise ValueError("--no-system 不能与 --only/--wipe/--scrub 同用")
    if args.timeout <= 0:
        raise ValueError("timeout 必须为正数")
    if (args.esp_image or args.esp_bootloader) and not args.esp:
        raise ValueError("ESP 参数需要 --esp")
    if args.initial_model is not None and not args.esp_bootloader:
        raise ValueError("--initial-model 需要 ESP bootloader 和初始分区表")
    if args.esp_port and not esp_access:
        raise ValueError("--esp-port 需要 --esp 或 --boot-logo")
    if args.esp_baud is not None and not esp_access:
        raise ValueError("--esp-baud 需要 --esp 或 --boot-logo")
    if esp_access and not args.esp_port:
        raise ValueError("访问 ESP 需要 --esp-port")
    if args.esp:
        args.esp_image = args.esp_image or args.images / "esp/epass_bmc.bin"
    selected = args.only
    stages = select_stages(selected, args.scrub) if args.system else []
    args.full_nand = stages == DFU_STAGES
    files = [args.images / name for _, name in stages]
    if args.system:
        files += [args.images / name for name in required_images(stages)]
    if esp_access:
        files.append(HERE / "flash_esp.py")
    if args.esp:
        files.append(args.esp_image)
    if args.esp_bootloader:
        files.append(args.esp_bootloader)
    if args.boot_logo:
        files.extend([args.boot_logo, args.images / "srgnboot.bin"])
    if args.factory:
        files.extend([args.touch_image, WCH_OPENOCD_CONFIG])
    args.bridge_bin = args.bridge_bin or args.images / "uopbridge/bridge-srgncity.bin"
    if esp_access or getattr(args, "model", None):
        files.append(args.bridge_bin)
    for path in dict.fromkeys(files):
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"镜像或工具不存在/为空：{path}")
    args.ram_bridge = None
    # A pending BMC ignores DFU-DONE. Keep the USB bridge available for
    # recovery after NAND-only DFU too, without requiring it on older kits.
    if args.system and args.bridge_bin.is_file():
        bridge = args.bridge_bin.read_bytes()
        if valid_ram_bridge(bridge):
            args.ram_bridge = bridge
    if args.factory and (args.touch_image.stat().st_size > CH32_FLASH_SIZE or args.touch_image.stat().st_size % 4):
        raise ValueError("CH32 镜像必须为 4 字节对齐、最多 62 KiB 的 raw bin")
    limits = {"opensbi": 1 << 20, "boot": 10 << 20, "rootfs": 28 << 20}
    for target, name in stages:
        size = (args.images / name).stat().st_size
        if size > limits[target] or (target == "rootfs" and size % (128 << 10)):
            raise ValueError(f"{name} 大小越界或未按 128 KiB 对齐")
        if target == "boot":
            boot_fit.validate_boot((args.images / name).read_bytes())
        if target == "opensbi":
            with (args.images / name).open("rb") as image:
                head = image.read(512)
            if len(head) < 40 or struct.unpack_from(">II", head) != (0xd00dfeed, size) or b"ePass Next OpenSBI\0" not in head:
                raise ValueError("opensbi 分区需要独立的 opensbi.itb")
    if args.esp_bootloader and args.esp_bootloader.stat().st_size > 0x8000:
        raise ValueError("ESP bootloader 超出 0x8000 字节")
    if esp_access:
        spec = importlib.util.spec_from_file_location("flash_esp", HERE / "flash_esp.py")
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        if args.boot_logo:
            logo = helper.validate_logo(args.boot_logo, args.images / "srgnboot.bin")
        if args.esp:
            app = helper.validate_firmware(args.esp_image, role="app")
            args.large_bmc = len(app) > 0x180000
            if args.large_bmc:
                helper.validate_app_target(app, 2)
        if args.esp_bootloader:
            bootloader = helper.validate_firmware(args.esp_bootloader, role="bootloader")
            initial = helper.startup_layout(args.esp_bootloader, check_logo=bool(args.boot_logo),
                                            required=args.factory or args.initial_model is not None)
            args.can_initialize = initial is not None
            if initial:
                table, slots, _, _, _ = initial
                if args.factory:
                    helper.prepare_images(slots, 0, args.esp_image, args.esp_bootloader, (app, bootloader))
                else:
                    args.can_initialize = (len(app) <= slots[0][1] and
                                           (slots != helper.LARGE_SLOTS or app[288:296] == helper.LAYOUT_MARKER))
                if args.initial_model is not None:
                    helper.initial_model_image(table, args.initial_model, args.esp_bootloader)
        if args.factory:
            helper.logo_for_app(app, logo)
    if args.system:
        if (args.images / "srgnboot.bin").read_bytes()[4:12] != b"eGON.BT0":
            raise ValueError("srgnboot.bin 缺少 eGON.BT0 头")
    return stages


def initialization_report(args):
    if not args.esp_bootloader:
        return "保留 bootloader，仅支持已有分区布局的 ESP"
    if args.can_initialize:
        return "ESP 首刷文件已核对，空片将选择 ota_0，已有布局沿用设备选槽"
    return "ESP 首刷文件不齐或与应用不匹配，仅支持已有分区布局，空片将停止写入"


def snapshot(args, stages, directory):
    """Pin every DFU and peripheral input before entering maintenance mode."""
    source, images = args.images, Path(directory) / "images"

    def copy(path, name):
        target = images / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        return target

    for _, name in stages:
        copy(source / name, name)
    if stages or args.boot_logo:
        copy(source / "srgnboot.bin", "srgnboot.bin")
    if args.boot_logo:
        args.boot_logo = copy(args.boot_logo, "boot-logo.c8.gz")
    if args.esp_image:
        args.esp_image = copy(args.esp_image, "esp/epass_bmc.bin")
    if args.esp_bootloader:
        if args.initial_model is not None:
            # ESP's NVS generator locates its virtual environment relative to the
            # bootloader. Preserve only that tool path outside the image snapshot.
            venv = Path("host/opt/esp-idf/venv")
            original = args.esp_bootloader.resolve().parent.parent.parent / venv
            if original.is_dir():
                link = images.parent / venv
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(original, target_is_directory=True)
        for name in ("partition-table.bin", "ota_data_initial.bin"):
            sibling = args.esp_bootloader.with_name(name)
            if sibling.is_file():
                copy(sibling, "esp/" + name)
        args.esp_bootloader = copy(args.esp_bootloader, "esp/bootloader.bin")
    if args.factory:
        copy(args.touch_image, "ch32-touch.bin")
        openocd = args.openocd
    bridge = "uopbridge/bridge-srgncity.bin"
    args.bridge_bin = copy(args.bridge_bin, bridge) if args.bridge_bin.is_file() else images / bridge
    args.images = images
    # Check the bytes in the private copy, even when no release manifest exists.
    prepare(args)
    if args.factory:
        args.openocd = openocd


def esp_command(args, *, logo_result=None, model_result=None):
    cmd = [sys.executable, str(HERE / "flash_esp.py"), "--port", args.esp_port]
    if args.factory:
        cmd += ["--factory-port", args.usb_location, "--after", "no-reset"]
    else:
        cmd += ["--usb-bridge", "--connect-mode", "no-reset", "--after", "no-reset"]
        if args.full_nand:
            cmd.append("--clear-ota-pending")
        if getattr(args, "usb_location", None):
            cmd += ["--usb-location", args.usb_location]
    if args.esp:
        cmd += ["--app", str(args.esp_image)]
    if args.boot_logo:
        cmd += ["--boot-logo", str(args.boot_logo), "--srgnboot", str(args.images / "srgnboot.bin")]
        if logo_result:
            cmd += ["--logo-result", str(logo_result)]
    if args.esp_bootloader:
        cmd += ["--bootloader", str(args.esp_bootloader)]
    if getattr(args, "initial_model", None) is not None:
        cmd += [f"--initial-model={args.initial_model}"]
        if model_result:
            cmd += ["--model-result", str(model_result)]
    if getattr(args, "esp_baud", None):
        cmd += ["--baud", str(args.esp_baud)]
    return cmd


def usb_id(device):
    try:
        return tuple((device / name).read_text().strip() for name in ("idVendor", "idProduct"))
    except FileNotFoundError:
        return None


def usb_accessible(device):
    try:
        bus, address = (int((device / name).read_text()) for name in ("busnum", "devnum"))
    except FileNotFoundError:
        return False
    return os.access(f"/dev/bus/usb/{bus:03d}/{address:03d}", os.R_OK | os.W_OK)


def is_bridge_device(device):
    try:
        return usb_id(device) == BRIDGE_USB_ID and (device / "serial").read_text().strip() == BRIDGE_SERIAL
    except FileNotFoundError:
        return False


def bridge_device():
    devices = [device for device in USB_DEVICES.iterdir() if is_bridge_device(device)]
    if len(devices) > 1:
        sys.exit("检测到多个 uopbridge，请只连接待烧录设备")
    return devices[0] if devices else None


def bridge_present():
    return bridge_device() is not None


def bridge_control(port, request, value, index):
    import usb.core
    import usb.util

    device = usb.core.find(idVendor=int(BRIDGE_USB_ID[0], 16),
                           idProduct=int(BRIDGE_USB_ID[1], 16),
                           bus=int((port / "busnum").read_text()),
                           address=int((port / "devnum").read_text()))
    if device is None:
        raise OSError(errno.ENODEV, "救援 USB 桥已断开")
    try:
        device.ctrl_transfer(0x40, request, value, index, b"", timeout=2000)
    except usb.core.USBError as error:
        if error.errno == errno.EPIPE:
            raise RuntimeError(f"当前 USB 桥不支持维护请求 {request:#04x}，请检查桥固件版本") from error
        raise
    finally:
        usb.util.dispose_resources(device)


def request_rescue_fel(port):
    bridge_control(port, 0x52, 0x4645, 0x4c)


def bridge_serial_device(port):
    interface = (Path("/sys/class/tty") / Path(port).resolve().name / "device").resolve()
    try:
        if (interface / "bInterfaceNumber").read_text().strip() == "01" and is_bridge_device(interface.parent):
            return interface.parent
    except OSError:
        pass
    return None


def is_bridge_port(port):
    return bridge_serial_device(port) is not None


def recover_pending(port):
    """Only called after successful NAND DFU when the bridge failed to exit."""
    ports = [p for p in Path("/dev").glob("ttyACM*") if bridge_serial_device(p) == port.resolve()]
    if bridge_device() != port or len(ports) != 1:
        raise RuntimeError("无法确认原 USB 桥串口，停止清除 ota_pending")
    print(f"{port.name}：刷写后仍停留在救援桥，检查 BMC 的 ota_pending。", flush=True)
    run(sys.executable, str(HERE / "flash_esp.py"), "--port", str(ports[0]),
        "--usb-bridge", "--clear-ota-pending", "--usb-location", port.name, "--baud", "500000")


def finish_fel(port, images, timeout, bridge_bin=None, *, nand_recovery=False):
    """Resume the embedded srgnboot through the same physical USB connector."""
    bridge = bridge_bin or images / "uopbridge/bridge-srgncity.bin"
    deadline = time.monotonic() + timeout
    injected = None
    bridge_generation = None
    signals_sent = 0
    next_action = 0.0
    reset_sent = False
    while time.monotonic() < deadline:
        kind = usb_id(port)
        if kind in EPASS_RUNTIME_USB_MODES:
            mode = EPASS_RUNTIME_USB_MODES[kind]
            print(f"{port.name}：ePass 已重新枚举（{mode}，{':'.join(kind)}）。", flush=True)
            return
        if kind == FEL_USB_ID and usb_accessible(port):
            generation = (port / "devnum").read_text().strip()
            if injected != generation:
                if unique_fel_port() != port:
                    raise RuntimeError("FEL 设备位置已变化，停止启动")
                if not bridge.is_file() or not bridge.stat().st_size:
                    raise ValueError(f"缺少 uopbridge 镜像：{bridge}；使用 --bridge-bin 指定")
                if not shutil.which("xfel"):
                    raise ValueError("缺少 xfel，无法从 D1s FEL 加载 USB 桥")
                check_fel(port, generation)
                subprocess.run(["xfel", "write", hex(SPL_ADDR), str(bridge)], check=True, timeout=5)
                check_fel(port, generation)
                subprocess.run(["xfel", "exec", hex(SPL_ADDR)], capture_output=True, timeout=5)
                injected = generation
        elif kind == BRIDGE_USB_ID and is_bridge_device(port) and usb_accessible(port):
            try:
                generation = (port / "devnum").read_text().strip()
                if bridge_generation != generation:
                    bridge_generation = generation
                    signals_sent = 0
                if time.monotonic() >= next_action:
                    if signals_sent >= 2 and not reset_sent:
                        if nand_recovery:
                            recover_pending(port)  # includes the normal BMC reset
                        else:
                            bridge_control(port, 0x53, 0x4550, 2)
                        reset_sent = True
                        signals_sent = 0
                        print(f"{port.name}：已请求 USB 桥复位 BMC，等待 BMC 启动后重发。", flush=True)
                    else:
                        bridge_control(port, 0x53, 0x4550, 1)
                        signals_sent += 1
                        if signals_sent <= 2:
                            print(f"{port.name}：已请求 USB 桥发送结束维护帧，等待 ePass 枚举。", flush=True)
                    next_action = time.monotonic() + BRIDGE_FINISH_INTERVAL
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.ENODEV, errno.ENOENT):
                    raise
        time.sleep(0.15)
    raise RuntimeError(f"USB 端口 {port.name} 在维护结束后未检测到 ePass 的正常 USB 模式")


def erase_touch(port):
    import usb.core
    import usb.util

    bridge = usb.core.find(idVendor=0x1a86, idProduct=0x8010,
                           bus=int((port / "busnum").read_text()),
                           address=int((port / "devnum").read_text()))
    if bridge is None or bridge.serial_number != BRIDGE_SERIAL:
        raise RuntimeError("CH32 擦除前未找到原 USB 桥")

    def command(request, expected):
        if bridge.write(0x01, request, timeout=2000) != len(request) or bytes(
                bridge.read(0x81, 64, timeout=5000)) != expected:
            raise RuntimeError("CH32V006 识别或主 Flash 擦除失败")

    try:
        # uopbridge 的 02/01 仅触发主 Flash mass erase，不下发 loader 或编程数据。
        command(bytes.fromhex("81 0d 01 02"), bytes.fromhex("82 0d 05 4e 00 62 06 20"))
        command(bytes.fromhex("81 02 01 01"), bytes.fromhex("82 02 01 01"))
        command(bytes.fromhex("81 0d 01 ff"), bytes.fromhex("82 0d 01 ff"))
    finally:
        usb.util.dispose_resources(bridge)


def flash_touch(args, port, *, erase_only=False):
    if not re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", port.name):
        raise ValueError("无法确定 CH32 烧录的 USB 物理端口")
    if [device for device in USB_DEVICES.iterdir() if usb_id(device) == BRIDGE_USB_ID] != [port]:
        raise RuntimeError("请断开其他同 USB 标识的 WCH-Link 或 ePass，再烧录 CH32")
    command = [str(args.openocd), "-f", str(WCH_OPENOCD_CONFIG),
               "-c", f"adapter serial {BRIDGE_SERIAL}", "-c", f"adapter usb location {port.name}",
               "-c", "gdb_port disabled; tcl_port disabled; telnet_port disabled", "-c", "init"]
    image = b"" if erase_only else args.touch_image.read_bytes()
    print("CH32 主 Flash 全片擦除和回读" if erase_only else "CH32 主 Flash 全片擦除、重写和回读", flush=True)
    with tempfile.TemporaryDirectory(prefix="epass-wch-") as directory:
        # 固定文件名避免把用户路径当成 Tcl 代码。
        work = Path(directory)
        program = []
        if erase_only:
            erase_touch(port)
            if bridge_device() != port:
                raise RuntimeError("CH32 回读前 USB 桥已变化")
        else:
            (work / "image.bin").write_bytes(image)
            program = ["-c", "program image.bin 0x00000000"]
        run(*command, "-c", "halt", *program,
            "-c", f"dump_image readback.bin 0x00000000 {CH32_FLASH_SIZE}", "-c", "shutdown",
            cwd=work, timeout=args.timeout)
        if (work / "readback.bin").read_bytes() != image.ljust(CH32_FLASH_SIZE, b"\xff"):
            raise ValueError("CH32 主 Flash 回读不一致")
    if erase_only:
        return
    if bridge_device() != port:
        raise RuntimeError("USB 桥设备位置已变化，停止 CH32 复位")
    run(*command, "-c", "wlink_reset_resume",
        "-c", 'set status [riscv dmi_read 0x11]; if {($status & 0xc0f) != 0xc02} '
              '{echo "CH32 did not resume after reset"; shutdown error}',
        "-c", "shutdown", timeout=args.timeout)


def flash_peripherals(args):
    if not bridge_present():
        print("请让 D1s 重新进入 FEL，将加载 uopbridge（不操作串口 RTS/DTR 复位 D1s）。", flush=True)
        port, generation = wait_for_fel(args.timeout)
        if getattr(args, "usb_location", port.name) != port.name:
            raise RuntimeError("外设桥加载前未在目标端口确认 D1/F133")
        args.usb_location = port.name
        run("xfel", "write", hex(SPL_ADDR), str(args.bridge_bin))
        check_fel(port, generation)
        # USB ownership changes inside exec, so its return code cannot prove boot success.
        subprocess.run(["xfel", "exec", hex(SPL_ADDR)])
        deadline = time.monotonic() + args.timeout
        while not bridge_present():
            if time.monotonic() >= deadline:
                sys.exit("uopbridge 未枚举，停止烧录")
            time.sleep(.2)
    if args.esp or args.boot_logo:
        deadline = time.monotonic() + args.timeout
        while not is_bridge_port(args.esp_port):
            if time.monotonic() >= deadline:
                sys.exit(f"{args.esp_port} 不是已枚举的 uopbridge CDC 串口，停止烧录")
            time.sleep(.2)
    if getattr(args, "usb_location", None):
        expected = USB_DEVICES / args.usb_location
        if bridge_device() != expected or bridge_serial_device(args.esp_port) != expected.resolve():
            raise RuntimeError("外设桥或 CDC 不在原 USB 端口，停止刷写")
    if args.factory:
        port = bridge_device()
        if port is None or port.name != args.usb_location or bridge_serial_device(args.esp_port) != port.resolve():
            raise RuntimeError("USB 桥设备位置已变化，停止外设烧录")
        flash_touch(args, port)
    receipt = None
    if args.boot_logo or args.esp:
        with tempfile.TemporaryDirectory(prefix="epass-logo-") as directory:
            result = Path(directory) / "verified.json"
            model_result = Path(directory) / "model"
            run(*esp_command(args, logo_result=result, model_result=model_result))
            if model_result.exists():
                if model_result.read_text(encoding="ascii") != args.initial_model:
                    raise ValueError("NVS 型号回读凭据不匹配")
                args.model_initialized = True
            if args.boot_logo:
                receipt = json.loads(result.read_text())
        if args.boot_logo:
            fields = ("gzip_len", "egon_len", "egon_checksum")
            if not isinstance(receipt, dict) or any(type(receipt.get(key)) is not int for key in fields):
                raise ValueError("未收到有效的 Logo 回读凭据")
            length = receipt["egon_len"]
            streaming = "spi_logo_crc32" in receipt
            if streaming and (type(receipt["spi_logo_crc32"]) is not int or
                              receipt["spi_logo_crc32"] != zlib.crc32(args.boot_logo.read_bytes())):
                raise ValueError("Logo 回读凭据与所选资产或 SRAM 布局不符")
            if (receipt["gzip_len"] != args.boot_logo.stat().st_size or
                    not 2048 + (0 if streaming else receipt["gzip_len"]) <= length <= 0x1e000 or
                    length % 1024 or not 0 <= receipt["egon_checksum"] <= 0xffffffff):
                raise ValueError("Logo 回读凭据与所选资产或 SRAM 布局不符")
    if args.factory:
        if bridge_device() != port:
            raise RuntimeError("USB 桥设备位置已变化，停止 ESP 复位")
        bridge_control(port, 0x53, 0x4550, 2)
    print("外设写入和回读完成。")
    return receipt


def main():
    ap = parser()
    args = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="epass-images-") as directory:
        run_flash(ap, args, directory)


def run_flash(ap, args, directory):
    try:
        stages = prepare(args)
        if not args.dry_run:
            snapshot(args, stages, directory)
    except (ValueError, OSError) as error:
        ap.error(str(error))
    print(f"通道=USB，系统={[name for name, _ in stages]}，ESP={args.esp}")
    if args.dry_run:
        if args.system:
            print(f"DFU {args.dfu_speed.upper()}, Mostima flags={mailbox_flags(args):#04x}")
            print(f"FEL SRAM: {args.images / 'srgnboot.bin'}")
        for target, filename in stages:
            print(f"USB FEL/DFU: {target} <- {args.images / filename}")
        if args.wipe or args.scrub:
            print(f"擦除用户数据：wipe={args.wipe}, scrub={args.scrub}")
        if stages:
            print(dfu_exit_plan(args))
        if args.esp:
            print(initialization_report(args))
        if args.esp or args.boot_logo:
            print(f"外设桥：{args.bridge_bin}")
        if args.factory:
            print(f"CH32 主 Flash 全片擦写：{args.touch_image}")
            print("ESP NOR 全片擦除，重写 bootloader、分区表、OTA 数据、BMC 应用及 Logo")
        elif args.esp or args.boot_logo:
            print(shlex.join(esp_command(args)))
            if args.boot_logo:
                print(f"ESP boot_logo <- {args.boot_logo}")
        return
    if stages and args.large_bmc and not args.factory:
        raise ValueError("FEL 无法在写入 NAND 前确认 BMC 槽容量，请先通过 --no-system 单独更新 BMC")
    for command in ["xfel"] + (["dfu-util"] if args.system else []) + ([args.openocd] if args.factory else []):
        if shutil.which(command) is None:
            ap.error(f"找不到工具：{command}")
    if (args.esp or args.boot_logo) and importlib.util.find_spec("esptool") is None:
        ap.error("当前 Python 缺少 esptool，请先安装再运行")
    nand_recovery = False
    if args.system:
        port = flash_usb(args, stages)
        if args.ram_bridge:
            direct = wait_ram_bridge(port, args.timeout)
            nand_recovery = args.full_nand and direct and not (args.esp or args.boot_logo)
    else:
        port = bridge_device()
        if port is None:
            port, _ = wait_for_fel(args.timeout)
    if args.factory:
        args.usb_location = port.name
    if args.esp or args.boot_logo:
        if port is not None:
            args.usb_location = port.name
        flash_peripherals(args)
    finish_fel(port, args.images, args.timeout, args.bridge_bin, nand_recovery=nand_recovery)


def unique_fel_port():
    devices = [p for p in USB_DEVICES.iterdir() if usb_id(p) == FEL_USB_ID]
    if len(devices) != 1:
        raise RuntimeError("未找到唯一的 D1s FEL USB 端口")
    return devices[0]


def mailbox_flags(args):
    flags = FLAG_DFU_FULL_SPEED if args.dfu_speed == "fs" else 0
    if args.ram_bridge:
        flags |= FLAG_RAM_BRIDGE
    elif not (args.esp or args.boot_logo):
        flags |= FLAG_COLD_BOOT
    if args.wipe:
        flags |= FLAG_WIPE_USERDATA
    if args.scrub:
        flags |= FLAG_NAND_SCRUB | FLAG_WIPE_USERDATA
    return flags


def wait_ram_bridge(port, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_bridge_device(port) and usb_accessible(port):
            if bridge_device() != port:
                raise RuntimeError("检测到多个外设桥，停止刷写")
            print(f"{port.name}：DFU 已直接切换到 uopbridge。", flush=True)
            return True
        if usb_id(port) == FEL_USB_ID and usb_accessible(port):
            print(f"{port.name}：维护引导回到 FEL，将核对端口再加载外设桥。", flush=True)
            return False
        time.sleep(.15)
    raise TimeoutError(f"{port.name}：等待 DFU 切换到外设桥超时")


def flash_usb(args, stages):
    flags = mailbox_flags(args)
    img = args.images
    missing = missing_images(img, stages)
    if missing:
        sys.exit(f"missing in {img}: {', '.join(missing)}")

    with tempfile.TemporaryDirectory(prefix="epass-fel-") as directory:
        work = Path(directory)
        make_mailbox(BOOT_TYPE_NAND, flags, work / "mailbox.bin", img, stages, args.ram_bridge)
        make_spl_fel(img / "srgnboot.bin", work / "srgnboot-fel.bin")

        print(f"刷写 NAND, DFU {args.dfu_speed.upper()}, flags={flags:#04x}")
        location = getattr(args, "usb_location", None)
        port, generation = wait_for_fel(args.timeout, USB_DEVICES / location if location else None)
        run("xfel", "write", hex(SPL_ADDR), str(work / "srgnboot-fel.bin"))
        check_fel(port, generation)
        run("xfel", "exec", hex(SPL_ADDR))
        # The SPL may leave and re-enter FEL. Only that transition permits a
        # new USB address, and the physical port and SoC must still match.
        _, generation = wait_for_fel(timeout=10, expected=port)
        run("xfel", "write", hex(MSTM_ADDR), str(work / "mailbox.bin"))
        if args.ram_bridge:
            path = work / "bridge.bin"
            path.write_bytes(args.ram_bridge)
            check_fel(port, generation)
            run("xfel", "write", hex(BRIDGE_ADDR), str(path))
        check_fel(port, generation)
        run("xfel", "exec", hex(FEL_MAINTENANCE_ENTRY))

    location = port.name
    generation = wait_for_dfu(port, args.timeout)
    for i, (alt, fname) in enumerate(stages):
        if i:
            time.sleep(2)
        check_dfu(port, generation)
        print(f"--- {alt} <- {fname} ---")
        run(*dfu_target(location), "-a", alt, "-D", str(img / fname))

    print("--- detach ---")
    check_dfu(port, generation)
    subprocess.run(detach_command(stages, location))
    print(dfu_exit_plan(args), flush=True)
    return port


if __name__ == "__main__":
    main()
