"""USB APP 控制、只读 NAND 校验和进程互斥。"""

from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
import time


@contextmanager
def operation_lock(identity=None):
    directory = Path(tempfile.gettempdir()) / f"epntool-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"锁目录权限不正确：{directory}")
    descriptors = []
    try:
        names = [("transport", fcntl.LOCK_SH if identity else fcntl.LOCK_EX)]
        if identity:
            key = hashlib.sha256(identity.upper().replace("-", ":").encode()).hexdigest()
            names.append((key, fcntl.LOCK_EX))
        for name, mode in names:
            descriptor = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            descriptors.append(descriptor)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RuntimeError("锁文件类型不正确")
            try:
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("设备正被另一个 epntool 操作占用；请先退出 monitor 或等待操作完成") from None
        yield
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def usb_client_module():
    here = Path(__file__).resolve().parent
    candidates = [here.parent / "usbaiohost", here.parent.parent.parent / "usb_aio_handler/pyhost"]
    directory = next((path for path in candidates if (path / "client.py").is_file()), None)
    if directory is None:
        raise RuntimeError("缺少 usbaiohost Python 客户端；请构建 host-usb_aio_handler")
    sys.path.insert(0, str(directory))
    try:
        spec = importlib.util.spec_from_file_location("epntool_usbaio", directory / "client.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(directory))


class UsbSession:
    def __init__(self, args):
        module = usb_client_module()
        devices = list(module.usb.core.find(find_all=True, idVendor=0x1d6b, idProduct=0x0203))
        serial = getattr(args, "serial", None)
        if serial:
            devices = [device for device in devices if device.serial_number == serial]
        if len(devices) != 1:
            raise RuntimeError("无法唯一确定 USB APP 设备；请连接一台设备或使用 --serial 指定")
        port = getattr(args, "usb_port", None)
        if port is not None:
            expected = tuple(int((port / name).read_text()) for name in ("busnum", "devnum"))
            if (devices[0].bus, devices[0].address) != expected:
                raise RuntimeError("正常 APP USB 设备位置与救援端口不一致")
        self.client = module.UsbResponderClient(0x1d6b, 0x0203, serial=serial,
                                               timeout_ms=int(args.timeout * 1000))
        self.timeout_ms = int(args.timeout * 1000)

    def __enter__(self):
        return self

    def __exit__(self, *ignored):
        self.client.close()

    def execute(self, *arguments):
        return self.command(shlex.join(["/usr/bin/epnbmc", *map(str, arguments)]))

    def command(self, command):
        result = self.client.command_exec(command, timeout_ms=self.timeout_ms,
                                          max_stdout=4096, max_stderr=2048)
        if result.timed_out or result.exit_code:
            detail = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"APP 控制失败（需安装新版 epnbmc/内核/BMC）：{detail or result.exit_code}")
        return result.stdout.decode(errors="strict").strip()

    def control(self, request):
        return self.execute("control", request)

    def wifi_status(self):
        return json.loads(self.execute("wifi-status"))


def provision_usb(args, request):
    with UsbSession(args) as session:
        session.control(request)
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            info = session.wifi_status()
            if info.get("state") == "ready":
                if not info.get("url") or not info.get("token"):
                    raise RuntimeError("Wi-Fi 就绪回复缺少 URL 或令牌")
                return info
            if info.get("state") == "error" or info.get("error"):
                raise RuntimeError(f"Wi-Fi 配网失败：{info.get('error')}")
            time.sleep(.5)
    raise TimeoutError("USB 配网等待 Wi-Fi 就绪超时")


def verify_system(args, images, *, boot_ready=False):
    filenames = {"spl": ("boot0", "sunxi-spl.bin"), "uboot": ("uboot", "u-boot.itb"),
                 "boot": ("boot", "boot.itb"), "rootfs": ("rootfs", "rootfs.ubi")}
    selected = list(dict.fromkeys(args.only or filenames))
    expected = []
    for name in selected:
        partition, filename = filenames[name]
        data = (images / filename).read_bytes()
        if not data:
            raise ValueError(f"镜像为空：{filename}")
        expected.append((partition, len(data), hashlib.sha256(data).hexdigest()))
    if args.dry_run:
        for partition, length, digest in expected:
            print(f"只读校验计划：{partition}，{length} 字节，SHA256={digest}")
        return
    with UsbSession(args) as session:
        for partition, length, digest in expected:
            output = session.execute("hash", partition, length)
            if not re.fullmatch(r"[0-9a-fA-F]{64}\s+[-*]?[-]", output):
                raise RuntimeError(f"{partition} 返回了无效 SHA256")
            actual = output.split()[0].lower()
            if actual != digest:
                raise RuntimeError(f"{partition} 校验失败：设备={actual}，镜像={digest}")
            print(f"VERIFIED {partition} {length} SHA256={digest}")
        if boot_ready:
            status = session.command("cd /sys/class/power_supply/epass-bmc && cat boot_ready bmc_version")
            ready, _, version = status.partition("\n")
            if ready != "1" or not version:
                raise RuntimeError("APP 已枚举，但未确认 BMC READY 或版本")
            print(f"APP boot_ready={ready}，BMC 版本={version}")
    if not boot_ready:
        print("所选 APP NAND 镜像内容一致；未校验 BMC/touch、data、分区尾部或运行功能。")
