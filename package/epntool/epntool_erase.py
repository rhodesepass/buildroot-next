"""将 srgncity 板恢复为空片，不写入任何启动镜像。"""

import asyncio
import hashlib
import importlib.util
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time

import epntool as tool

HEADER = struct.Struct("<IIIIi4I")
PROBE, ERASE = 1, 2
SUPPORTED_BLOCKS = (1024, 2048, 4096)
BATCH = 8


def fel_sid(usb, port):
    if usb.unique_fel_port() != port or not usb.d1_fel_present():
        raise RuntimeError("原 USB 端口未识别为 D1s FEL")
    sid = subprocess.run(["xfel", "sid"], check=True, capture_output=True,
                         text=True, timeout=5).stdout.strip().lower()
    if not re.fullmatch("[0-9a-f]{32}", sid) or sid in ("0" * 32, "f" * 32):
        raise RuntimeError("D1s SID 无效")
    return sid


def erase_nand(usb, port, image, sid):
    generation = (port / "devnum").read_text()
    words = tuple(int(sid[i:i + 8], 16) for i in range(0, 32, 8))

    def fel(*args):
        if usb.unique_fel_port() != port or (port / "devnum").read_text() != generation:
            raise RuntimeError("擦除期间 FEL 设备已变化")
        subprocess.run(["xfel", *map(str, args)], check=True, stdout=subprocess.DEVNULL, timeout=12)

    def read(address, size):
        reply = work / "reply"
        reply.unlink(missing_ok=True)
        fel("read", address, size, reply)
        data = reply.read_bytes()
        if len(data) != size:
            raise RuntimeError("FEL 回执长度错误")
        return data

    with tempfile.TemporaryDirectory(prefix="epass-erase-") as tmp:
        work = Path(tmp)
        fel("write", "0x20060", image)
        if read("0x20060", image.stat().st_size) != image.read_bytes():
            raise RuntimeError("NAND 擦除程序 SRAM 回读失败")

        def execute(command, start, skipped, blocks):
            request = work / "request"
            request.write_bytes(HEADER.pack(command, start, skipped, blocks, -1, *words))
            fel("write", "0x20000", request)
            fel("exec", "0x20060")
            magic, end, bad, total, rc, *actual = HEADER.unpack(read("0x20000", HEADER.size))
            if magic != 0x454e4f44 or tuple(actual) != words:
                raise RuntimeError("NAND 回执标识或 D1s SID 不匹配")
            if command == PROBE:
                if rc or end or bad or total not in SUPPORTED_BLOCKS:
                    raise RuntimeError(f"NAND 容量探测失败，返回块数 {total}，状态 {rc}")
            elif total != blocks:
                raise RuntimeError(f"NAND 容量变化，预计 {blocks} 块，返回 {total} 块")
            elif rc or end != start + BATCH or not skipped <= bad <= skipped + BATCH:
                raise RuntimeError(f"NAND 擦除或空白校验失败，起始块 {start}，返回块 {end}，状态 {rc}")
            return end, bad, total

        _, skipped, blocks = execute(PROBE, 0, 0, 0)
        print(f"NAND 容量 {blocks // 8} MiB，共 {blocks} 个 128 KiB 擦除块", flush=True)
        for start in range(0, blocks, BATCH):
            end, skipped, _ = execute(ERASE, start, skipped, blocks)
            if end % 64 == 0:
                print(f"NAND 擦除及逐页校验 {end}/{blocks}，保留坏块 {skipped}", flush=True)
        if skipped == blocks:
            raise RuntimeError("NAND 没有可用块")


def erase_peripherals(usb, port, cdc, args):
    from esptool import attach_flash, erase_flash
    from esptool.cmds import detect_flash_size
    from esptool.targets.esp32c3 import ESP32C3ROM
    from esptool.util import flash_size_bytes

    generation = (port / "devnum").read_text()

    def check_bridge():
        if (usb.bridge_device() != port or usb.bridge_serial_device(cdc) != port.resolve()
                or (port / "devnum").read_text() != generation):
            raise RuntimeError("外设擦除期间 USB 桥或串口已变化")

    check_bridge()
    esp = ESP32C3ROM(cdc, 115200)
    try:
        check_bridge()
        usb.bridge_control(port, 0x53, 0x4550, 3)
        time.sleep(.2)
        esp.connect(mode="no-reset")
        esp = esp.run_stub()
        attach_flash(esp)
        size = detect_flash_size(esp)
        capacity = flash_size_bytes(size) if size else 0
        if (capacity != 4 << 20 or esp.secure_download_mode or esp.get_flash_encryption_enabled()
                or esp.get_secure_boot_enabled()):
            raise RuntimeError("ESP NOR 容量不符或启用了安全保护，停止擦除")
        # C3 最后擦。前面的步骤失败时，原 BMC 仍可控制供电和 FEL。
        check_bridge()
        usb.flash_touch(args, port, erase_only=True)
        check_bridge()
        print("CH32 主 Flash 全部为空，开始擦除 ESP NOR", flush=True)
        erase_flash(esp)
        if esp.flash_md5sum(0, capacity) != hashlib.md5(b"\xff" * capacity).hexdigest():
            raise RuntimeError("ESP NOR 全片空白校验失败")
        print("ESP NOR 全片空白校验通过", flush=True)
    finally:
        esp._port.close()
    check_bridge()
    usb.bridge_control(port, 0x53, 0x4550, 2)
    time.sleep(.3)
    check_bridge()
    usb.request_rescue_fel(port)


def app_fel(args):
    from epntool_device import UsbSession
    with UsbSession(args) as session:
        info = tool.usb_identity(session)
        sid = "".join(session.command("od -An -v -N16 -tx4 /sys/bus/nvmem/devices/sunxi-sid0/nvmem").split())
        if not re.fullmatch("[0-9a-f]{32}", sid):
            raise RuntimeError("管理 APP 未返回有效的 D1s SID")
        print(f"{args.usb_port.name}：已核对 srgncity，型号 {info.get('model')}，请求 FEL", flush=True)
        session.execute("fel")
        return sid


async def erase(args):
    usb = tool.backend("flash")
    images = tool.buildroot()
    worker = images / "erase-nand.bin"
    bridge = images / "uopbridge/bridge-srgncity.bin"
    args.openocd = images.parent / "host/opt/wch-riscv-toolchain/openocd/bin/openocd"
    if not worker.is_file() or not 128 <= worker.stat().st_size <= 0x8000 or worker.read_bytes()[4:12] != b"EPNER002":
        raise ValueError("缺少匹配的 erase-nand.bin，请运行 make srgnboot-rebuild")
    if not usb.valid_ram_bridge(bridge.read_bytes()) or not usb.WCH_OPENOCD_CONFIG.is_file():
        raise ValueError("缺少配套的 uopbridge 或 WCH 配置")
    tool.need_tools("xfel", args.openocd)
    if any(importlib.util.find_spec(name) is None for name in ("esptool", "usb.core")):
        raise RuntimeError("缺少 esptool 或 PyUSB，请重新安装 host-epntool")
    print("不可撤销：清空 D1s NAND 可用块、CH32 主 Flash 和 ESP NOR。")
    print("系统、用户数据、型号、BMC 配置和配对全部清除；保留 NAND 坏块标记和 SD 卡。")
    print("不重装固件，完成后停在 D1s FEL。", flush=True)
    if args.dry_run:
        return

    modes = (usb.FEL_USB_ID, usb.APP_USB_ID, usb.BRIDGE_USB_ID)
    devices = [p for p in usb.USB_DEVICES.iterdir() if usb.usb_id(p) in modes]
    if len(devices) != 1 or (args.usb_port and args.usb_port != devices[0]):
        raise RuntimeError("请仅连接一台目标板，退出快速上手，选择管理 APP，或从原生 FEL / 救援桥开始")
    port = args.usb_port = devices[0]
    initial = usb.usb_id(port)
    expected = None
    if initial == usb.APP_USB_ID:
        expected = await asyncio.to_thread(app_fel, args)
    elif initial == usb.BRIDGE_USB_ID:
        if usb.bridge_device() != port:
            raise RuntimeError("未识别为 ePass 救援桥")
        usb.request_rescue_fel(port)
    elif initial != usb.FEL_USB_ID:
        raise RuntimeError("设备模式已变化")
    await tool.wait_flash_usb(usb, port, usb.FEL_USB_ID, "D1s FEL", args.timeout)
    sid = fel_sid(usb, port)
    if expected and sid != expected:
        raise RuntimeError("管理 APP 与 FEL 的 D1s SID 不一致")
    print(f"{port.name}：开始擦除 NAND 并逐页检查空白", flush=True)
    await asyncio.to_thread(erase_nand, usb, port, worker, sid)
    if fel_sid(usb, port) != sid:
        raise RuntimeError("加载桥前 D1s SID 已变化")
    await tool.inject_bridge(usb, bridge, args.timeout, port)
    await tool.wait_flash_usb(usb, port, usb.BRIDGE_USB_ID, "uopbridge", args.timeout)
    cdc = await tool.wait_flash_cdc(usb, None, args.timeout)
    await asyncio.to_thread(erase_peripherals, usb, port, cdc, args)
    await tool.wait_flash_usb(usb, port, usb.FEL_USB_ID, "待刷 FEL", args.timeout)
    if fel_sid(usb, port) != sid:
        raise RuntimeError("擦除后的 D1s SID 不一致")
    print(f"{port.name}：三芯片空白校验通过，已返回原生 FEL，可开始首次刷机。")
