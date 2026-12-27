#!/usr/bin/env python3
"""ePass Next srgncity FEL 出厂 QC（Linux 工位，Python 标准库）。"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unicodedata
from datetime import datetime
from pathlib import Path

KIT = Path(__file__).resolve().parent
USB = Path("/sys/bus/usb/devices")
CHECKS = {
    "nand": "SPI NAND 分区和页读取", "temp": "片内温度采样", "bmc": "C3 固件和 SPI 响应",
    "battery": "电池电压采样", "sd": "microSD 卡读取",
    "touch": "CH32 I²C 有效快照", "keys": "按键输入设备", "audio": "音频 PCM",
    "display": "DSI 720×1280 色条提交",
}
RAM_CHECKS = {"bmc_uart": "C3 ROM 下载及 RAM 程序应答", "charger": "充电芯片只读检查",
              "touch_ram": "CH32 RAM 加载与回读", "xtal_ppm": "C3 相对 D1s 时基频偏"}
MANUAL = {
    "visual": "观察色条、背光由暗变亮，检查缺行、颜色及闪烁",
    "stereo": "接耳机，确认低音在左、高音在右，均清晰",
    "slide": "沿右侧触控条从上端连续滑到下端后松手",
    "press": "短按并松开电源键",
}


def attr(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def use_color(stream=None):
    stream = sys.stdout if stream is None else stream
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def red(text, stream=None):
    return f"\033[1;31m{text}\033[0m" if use_color(stream) else text


class ProgressBar:
    """仅使用标准库的 TTY 进度条，退出时自动清除。"""

    def __init__(self, stream=None, *, width=20, min_interval=0.05):
        self.stream = sys.stderr if stream is None else stream
        self.width = max(4, width)
        self.min_interval = min_interval
        self.enabled = bool(getattr(self.stream, "isatty", lambda: False)()) and os.environ.get("TERM") != "dumb"
        encoding = (getattr(self.stream, "encoding", None) or "").lower()
        self.fill, self.empty = ("█", "░") if "utf" in encoding else ("#", "-")
        self._active = False
        self._last_render = 0.0
        self._last_key = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.clear()

    @staticmethod
    def _display_width(text):
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)

    @classmethod
    def _truncate(cls, text, max_cols):
        if cls._display_width(text) <= max_cols:
            return text
        if max_cols <= 1:
            return ""
        used = 0
        kept = []
        for ch in text:
            w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            if used + w > max_cols - 1:
                break
            kept.append(ch)
            used += w
        return "".join(kept) + "…"

    @staticmethod
    def _format_counter(current, total, unit):
        if unit == "bytes":
            if total >= 1024 * 1024:
                return f"{current / 1048576:.1f}/{total / 1048576:.1f} MiB"
            if total >= 1024:
                return f"{int(current) // 1024}/{int(total) // 1024} KiB"
            return f"{int(current)}/{int(total)} B"
        if unit == "s":
            return f"{current:.1f}/{total:.0f}s"
        return f"{int(current)}/{int(total)} {unit}" if unit else f"{int(current)}/{int(total)}"

    def _emit(self, text):
        max_cols = max(20, shutil.get_terminal_size((80, 24)).columns - 1)
        self.stream.write("\r\033[2K" + self._truncate(text, max_cols))
        self.stream.flush()
        self._active = True

    def update(self, current, total, *, label="", unit="", note=""):
        if not self.enabled:
            return
        total = max(total, 1e-9 if unit == "s" else 1)
        bounded = max(0.0, min(float(current), float(total)))
        ratio = bounded / total
        filled = min(self.width, int(round(ratio * self.width)))
        pct = min(100, int(round(ratio * 100)))
        bar = self.fill * filled + self.empty * (self.width - filled)
        now = time.monotonic()
        key = ("update", label, note)
        if key == self._last_key and 0 < bounded < total and now - self._last_render < self.min_interval:
            return
        self._last_key = key
        self._last_render = now
        counter = self._format_counter(bounded, total, unit)
        suffix = f" ({note})" if note else ""
        prefix = f"{label} " if label else ""
        self._emit(f"{prefix}[{bar}] {pct:3d}% {counter}{suffix}")

    def pulse(self, label, elapsed):
        if not self.enabled:
            return
        now = time.monotonic()
        key = ("pulse", label)
        if key == self._last_key and now - self._last_render < self.min_interval:
            return
        self._last_key = key
        self._last_render = now
        span = min(4, self.width)
        travel = max(1, self.width - span)
        step = int(elapsed * 8) % (travel * 2)
        pos = step if step <= travel else travel * 2 - step
        bar = self.empty * pos + self.fill * span + self.empty * (self.width - span - pos)
        prefix = f"{label} " if label else ""
        self._emit(f"{prefix}[{bar}] {elapsed:.1f}s")

    def clear(self):
        if self.enabled and self._active:
            self.stream.write("\r\033[2K")
            self.stream.flush()
            self._active = False


def fel(*args, timeout=30, on_progress=None):
    cmd = ["xfel", *map(str, args)]
    if on_progress is None:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout = bytearray()
    stderr = bytearray()
    pending = bytearray()
    last_pct = None
    progress_re = re.compile(rb"(?:^|[\r\n ])(\d{1,3})%")
    pipes = {proc.stdout.fileno(): (proc.stdout, stdout), proc.stderr.fileno(): (proc.stderr, stderr)}
    deadline = time.monotonic() + timeout
    try:
        while pipes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout, output=bytes(stdout), stderr=bytes(stderr))
            ready, _, _ = select.select(list(pipes), [], [], remaining)
            if not ready:
                raise subprocess.TimeoutExpired(cmd, timeout, output=bytes(stdout), stderr=bytes(stderr))
            for fd in ready:
                stream, sink = pipes[fd]
                chunk = os.read(fd, 4096)
                if not chunk:
                    stream.close()
                    del pipes[fd]
                    continue
                sink.extend(chunk)
                pending.extend(chunk)
                for match in progress_re.finditer(pending):
                    pct = min(100, int(match[1]))
                    if pct != last_pct:
                        last_pct = pct
                        on_progress(pct)
                cut = max(pending.rfind(b"\r"), pending.rfind(b"\n"), pending.rfind(b"%"))
                if cut >= 0:
                    del pending[:cut + 1]
                elif len(pending) > 64:
                    del pending[:-64]
        rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        for stream, _ in list(pipes.values()):
            stream.close()
    out, err = bytes(stdout), bytes(stderr)
    if rc:
        raise subprocess.CalledProcessError(rc, cmd, output=out, stderr=err)
    return subprocess.CompletedProcess(cmd, rc, out, err)


def verify_kit():
    names = {}
    for line in (KIT / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        if hashlib.sha256((KIT / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"工位包校验失败 {name}")
        names[name] = digest
    return names


def installed_matches(reference, detail):
    # Check all three observed lengths and hashes, including the flattened
    # panel receipt. A successful return code alone describes the RAM kit.
    lines = []
    fields = iter(detail.split())
    for partition in ("opensbi", "boot", "rootfs"):
        name, length, digest = (next(fields, "") for _ in range(3))
        if (name != partition or not re.fullmatch(r"[1-9][0-9]*", length) or
                not re.fullmatch(r"[0-9a-f]{64}", digest)):
            return False
        lines.append(f"{name} {length} {digest}\n")
        # epnbmc hashes stdin via sha256sum, whose final field is '-'.
        marker = next(fields, "")
        if marker not in ("-", "*-"):
            return False
    return next(fields, None) is None and hashlib.sha256("".join(lines).encode()).hexdigest() == reference


def pick_usb(product):
    found = [p for p in USB.iterdir() if attr(p / "idVendor") + ":" + attr(p / "idProduct") == product]
    if len(found) != 1:
        raise ValueError(f"需要一台 {product} 设备，当前 {len(found)} 台")
    return found[0]


def result_status(name, rc):
    if rc == 0:
        return "MEASURED" if name == "xtal_ppm" else "PASS"
    return "SKIP" if rc == 2 else "FAIL"


def verdict(results, required):
    if any(results.get(k, {}).get("status") == "FAIL" for k in required):
        return "FAIL"
    if all(results.get(k, {}).get("status") == result_status(k, 0) for k in required):
        return "PASS"
    return "INCOMPLETE"


def inject(port, sid, record, *, panel=False, installed=False, ble_radio=True):
    import c3_ble
    import c3_loader
    from fel_uart import FelUART

    generation = attr(port / "devnum")
    def transfer(*cmd, on_progress=None):
        if pick_usb("1f3a:efe8") != port or attr(port / "devnum") != generation:
            raise ValueError("FEL USB 端口发生变化")
        if on_progress is not None:
            return fel(*cmd, on_progress=on_progress)
        return fel(*cmd)

    # Validate every segment before changing EN/BOOT on the target.
    image = (KIT / "c3-qc.bin").read_bytes()
    c3_loader.parse_image(image)
    ble_image = (KIT / "c3-ble.bin").read_bytes()
    c3_loader.parse_image(ble_image)
    try:
        with FelUART(KIT / "fel-uart.bin", port, sid) as uart:
            with ProgressBar() as bar:
                ble_result, clock = c3_ble.run_combo(
                    uart, ble_image, scan=ble_radio,
                    load_progress=lambda cur, tot: bar.update(cur, tot, label="加载 C3 BLE 固件", unit="bytes"),
                    scan_progress=lambda cur, tot: bar.update(cur, tot, label="C3 BLE 广播扫描", unit="s"),
                    clock_progress=lambda cur, tot: bar.update(cur, tot, label="C3 时基频偏测量", unit="轮"),
                )
        generation = uart.generation[1]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        if pick_usb("1f3a:efe8") != port or fel("sid").stdout.decode().strip().lower() != sid:
            raise ValueError("C3 扫描或时基测量期间目标已改变") from err
        generation = attr(port / "devnum")
        ble_result = (1, f"C3 RAM BLE 扫描失败：{err}") if ble_radio else (2, "操作员跳过 C3 BLE 扫描")
        clock = (1, f"C3 时基测量失败：{err}", {"error": str(err), "samples": []})
    record("ble", result_status("ble", ble_result[0]), ble_result[1])
    record("xtal_ppm", result_status("xtal_ppm", clock[0]), clock[1], measurement=clock[2])
    try:
        with FelUART(KIT / "fel-uart.bin", port, sid) as uart:
            with ProgressBar() as bar:
                measurements = c3_loader.run(
                    uart, image,
                    progress=lambda cur, tot: bar.update(cur, tot, label="加载 C3 QC 固件", unit="bytes"),
                )
        generation = uart.generation[1]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        if transfer("sid").stdout.decode().strip().lower() != sid:
            raise ValueError("C3 下载期间目标已改变") from err
        measurements = {"bmc_uart": (1, str(err))}
        for name in ("bmc", "charger", "battery"):
            measurements[name] = (2, "C3 RAM 载荷未确认运行")
    for name, (rc, detail) in measurements.items():
        record(name, "PASS" if not rc else "SKIP" if rc == 2 else "FAIL", detail)
    measurements["ble"] = ble_result
    measurements["xtal_ppm"] = clock[:2]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        transfer("write", "0x20000", KIT / "ddr.bin")
        transfer("exec", "0x20000")
        transfer("read", "0x20040", "16", work / "ddr-status")
        magic, size, reg, value = struct.unpack("<4I", (work / "ddr-status").read_bytes())
        if magic != 0x51434452 or size != 64 << 20:
            detail = f"srgnboot 标记={magic:#x} 容量={size} 超时寄存器={reg:#x} 读值={value:#x}"
            record("ddr", "FAIL", detail)
            raise ValueError(detail)
        samples = {}
        for offset in (0, 1, 2, 4, 8, 16, 32, 63):
            address = hex(0x40000000 + (offset << 20))
            samples[address] = os.urandom(4096)
            (work / "sample").write_bytes(samples[address])
            transfer("write", address, work / "sample")
        for address, data in samples.items():
            transfer("read", address, len(data), work / "read")
            if (work / "read").read_bytes() != data:
                record("ddr", "FAIL", address)
                raise ValueError(f"DDR 抽检失败 {address}")
        record("ddr", "PASS", "64 MiB 内八个地址，独立随机数据各 4096 字节，全部写后回读一致")
        fw = KIT / "touch-ram.bin"
        length = fw.stat().st_size
        if not 0 < length <= 8192 or length % 4:
            raise ValueError("CH32 SRAM 镜像大小无效")
        transfer("write", "0x41000000", fw)
        transfer("write32", "0x20054", hex(length))
        transfer("write32", "0x20050", "0x5143544b")
        transfer("exec", "0x20000")
        transfer("read", "0x20050", "8", work / "touch-status")
        receipt, rc = struct.unpack("<2I", (work / "touch-status").read_bytes())
        if receipt != 0x544b444e or rc:
            detail = f"CH32 SRAM 回执={receipt:#x} 阶段={rc}"
            record("touch_ram", "FAIL", detail)
            measurements["touch_ram"] = (1, detail)
        else:
            detail = f"SWIO 芯片识别、{length} 字节 SRAM 回读、I²C 临时快照通过"
            record("touch_ram", "PASS", detail)
            measurements["touch_ram"] = (0, detail)
        dt = (KIT / "qc.dtb").read_bytes()
        marker = b"epass_qc_sid=" + b"X" * 32
        if dt.count(marker) != 1:
            raise ValueError("工位 DTB 缺少 SID 参数")
        dt = dt.replace(marker, b"epass_qc_sid=" + sid.encode())
        seed_marker = b"EPASS_QC_SEED".ljust(32, b"_")
        if dt.count(seed_marker) != 1 or dt.count(b"qcr-seed\0") != 1:
            raise ValueError("QC 设备树缺少启动随机种子交接区")
        dt = dt.replace(seed_marker, os.urandom(32)).replace(b"qcr-seed\0", b"rng-seed\0")
        compat = b"epass,bmc\0"
        if dt.count(compat) != 1:
            raise ValueError("工位 DTB 缺少唯一 BMC 节点")
        dt = dt.replace(compat, b"epass,qcs\0")
        if measurements["touch_ram"][0]:
            compat = b"epass,ch32-touch-slider\0"
            if dt.count(compat) != 1:
                raise ValueError("QC 设备树缺少唯一的触控节点")
            dt = dt.replace(compat, b"epass,qc-no-touch".ljust(len(compat), b"\0"))
        if panel:
            dt = dt.replace(b"epass_qc_ui=0", b"epass_qc_ui=1")
        if installed:
            dt = dt.replace(b"epass_qc_hash=0", b"epass_qc_hash=1")
        for name, (rc, detail) in measurements.items():
            placeholder = ("QC_" + name).ljust(224, "_").encode()
            if dt.count(placeholder) != 1:
                raise ValueError(f"缺少板端交接属性 {name}")
            status = result_status(name, rc)
            value = (status + "\t" + " ".join(detail.split())).encode()
            dt = dt.replace(placeholder, value[:223].decode(errors="ignore").encode().ljust(224, b"\0"))
        (work / "board.dtb").write_bytes(dt)
        linux_images = []
        for address, image, limit in (
            (0x40000000, KIT / "fw_dynamic.bin", 2 << 20), (0x43800000, KIT / "Image.gz", 8 << 20),
            (0x42000000, work / "board.dtb", 8 << 20), (0x42b00000, KIT / "root.cpio.gz", 13 << 20),
        ):
            size = image.stat().st_size
            if not 0 < size <= limit:
                raise ValueError(f"{image.name} 大小越界")
            linux_images.append((address, image, size))
        total_bytes = sum(size for _, _, size in linux_images)
        loaded = 0
        with ProgressBar() as bar:
            bar.update(0, total_bytes, label="加载 D1s RAM 系统", unit="bytes")
            for address, image, size in linux_images:
                bar.update(loaded, total_bytes, label="加载 D1s RAM 系统", unit="bytes", note=image.name)
                transfer("write", hex(address), image,
                         on_progress=lambda pct, base=loaded, sz=size, name=image.name: bar.update(
                             base + int(sz * pct / 100), total_bytes,
                             label="加载 D1s RAM 系统", unit="bytes", note=name))
                loaded += size
                bar.update(loaded, total_bytes, label="加载 D1s RAM 系统", unit="bytes", note=image.name)
        transfer("write32", "0x2005c", hex(linux_images[1][2]))
        transfer("write32", "0x20058", "0x5143475a")
        try:
            transfer("exec", "0x20068")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass  # USB 控制器从 BootROM 移交给 Linux 时可中断最后一个事务。


class BoardExited(Exception):
    pass


class Session:
    def __init__(self, port, sid):
        started = time.monotonic()
        deadline = started + 35
        last_open_error = None
        with ProgressBar() as bar:
            while time.monotonic() < deadline:
                if attr(port / "product") == "ePass srgncity factory QC" and attr(port / "serial") == sid:
                    for node in Path("/sys/class/tty").glob("ttyACM*"):
                        if port.resolve() in (node / "device").resolve().parents:
                            # sysfs can publish the new ACM device before udev grants dialout access.
                            try:
                                self.fd = os.open("/dev/" + node.name, os.O_RDWR | os.O_NOCTTY)
                            except (FileNotFoundError, PermissionError) as err:
                                last_open_error = err
                                continue
                            fcntl.flock(self.fd, fcntl.LOCK_EX)
                            try:
                                tty.setraw(self.fd)
                                termios.tcflush(self.fd, termios.TCIFLUSH)
                            finally:
                                fcntl.flock(self.fd, fcntl.LOCK_UN)
                            return
                bar.pulse("等待板端 Linux 启动", time.monotonic() - started)
                time.sleep(0.05)
        if last_open_error is not None:
            raise last_open_error
        raise TimeoutError(f"{port.name} 未枚举此 SID 的 QC 串口")

    def command(self, name, timeout=22, on_line=None):
        # --exit and the screen report collector can share the same CDC port.
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            rc, response = self._command(name, timeout, on_line)
            if rc and name != "ui-status" and {"PAGE exit", "EXIT-REQUESTED"}.intersection(response.splitlines()):
                raise BoardExited
            return rc, response
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def _command(self, name, timeout, on_line):
        os.write(self.fd, (name + "\n").encode())
        marker = re.compile(rb"(?:^|\n)QC-END " + name.encode() + rb" (\d+)\r?\n")
        data = bytearray()
        pos = 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.fd], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(self.fd, 4096)
            if not chunk:
                raise OSError("QC 串口已断开")
            data.extend(chunk)
            if on_line:
                while (end := data.find(b"\n", pos)) >= 0:
                    on_line(data[pos:end].decode(errors="replace").strip())
                    pos = end + 1
            match = marker.search(data)
            if match:
                return int(match[1]), data[:match.start()].decode(errors="replace").strip()
        raise TimeoutError(f"等待 {name} 响应超时")


def choice(prompt, choices, session):
    while True:
        print(f"{prompt} [{'/'.join(choices)}] ", end="", flush=True)
        if sys.stdin.isatty():
            while not select.select([sys.stdin], [], [], 1)[0]:
                _, snapshot = session.command("ui-status")
                if {"PAGE exit", "PAGE exiting"}.intersection(snapshot.splitlines()):
                    raise BoardExited
        reply = input().strip().lower()
        if reply in choices:
            return reply


def manual(session, results, record, automatic):
    for key, title in MANUAL.items():
        if key in results:
            continue
        dep = {"visual": "display", "stereo": "audio", "slide": "touch", "press": "keys"}[key]
        if results[dep]["status"] != "PASS" or automatic:
            record(key, "SKIP", title)
            continue
        while True:
            print(title, flush=True)
            if choice("开始、跳过", ("y", "s"), session) == "s":
                record(key, "SKIP", "操作员跳过")
                break
            rc, evidence = 0, ""
            if key == "visual":
                rc, evidence = session.command("dim")
                time.sleep(1.2)
                if rc == 0:
                    rc, evidence = session.command("bright")
            elif key == "stereo":
                rc, evidence = session.command("tone")
            elif key in ("slide", "press"):
                print("请现在操作（15 秒）", flush=True)
                rc, evidence = session.command(key)
                if rc == 0:
                    record(key, "PASS", evidence)
                    break
            if rc:
                reply = choice("操作未通过，重试或记失败", ("r", "n"), session)
            else:
                reply = choice("确认通过、失败、重试或跳过", ("y", "n", "r", "s"), session)
            if reply != "r":
                record(key, {"y": "PASS", "n": "FAIL", "s": "SKIP"}[reply], evidence or title)
                break


def previous_run(directory, current, sid, boot_id, *, inputs=False):
    for path in sorted(directory.glob(f"{sid}-*.json"), reverse=True):
        if path == current:
            continue
        try:
            old = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (isinstance(old, dict) and old.get("sid") == sid and old.get("boot_id") == boot_id
                and isinstance(old.get("results"), dict) and (inputs or old.get("scope") != "inputs")):
            return path, old
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--auto", action="store_true", help="只跑自动项，人工项记 SKIP")
    ap.add_argument("--terminal", action="store_true", help="在电脑终端操作；默认使用 ePass 屏幕")
    ap.add_argument("--inputs", action="store_true", help="同时监听滑条和电源键，单独记录输入复测")
    entry = ap.add_mutually_exclusive_group()
    entry.add_argument("--resume", action="store_true", help="连接已经在跑的 RAM QC")
    entry.add_argument("--exit", action="store_true", help="结束当前 RAM QC 的测试并保存结果")
    ap.add_argument("--verify-installed", action="store_true", help="与打包时的 NAND 三个系统镜像逐项核对")
    ap.add_argument("--ble-radio", action=argparse.BooleanOptionalAction, default=None,
                    help="默认由板上 C3 被动扫描附近 BLE 广播；--no-ble-radio 跳过扫描，仍测相对频偏")
    ap.add_argument("--report-dir", type=Path, default=Path("qc-reports"))
    args = ap.parse_args()
    attached = args.resume or args.exit
    if args.ble_radio is not None and attached:
        ap.error("BLE 扫描选项用于从原生 FEL 启动的测试")
    if args.exit and (args.inputs or args.auto or args.terminal or args.verify_installed):
        ap.error("--exit 单独结束当前 RAM QC")
    contents = verify_kit()
    if args.verify_installed and "installed.sha256" not in contents:
        ap.error("此 ZIP 未打包发布基准；构建时指定 EPASS_QC_REFERENCE_DIR 才能核对已安装内容")
    if args.inputs and args.verify_installed:
        ap.error("--inputs 仅复测输入，请单独执行 --verify-installed")
    reference = contents["installed.sha256"] if "installed.sha256" in contents else None
    panel = not (args.auto or args.inputs or args.terminal)
    port = pick_usb("1d6b:0104" if attached else "1f3a:efe8")
    if attached:
        if attr(port / "product") != "ePass srgncity factory QC":
            raise ValueError("USB 产品不是 srgncity QC")
        sid = attr(port / "serial")
    else:
        version = fel("version").stdout.decode().strip()
        if "0x00185900" not in version:
            raise ValueError(f"非 D1/F133 FEL：{version}")
        sid = fel("sid").stdout.decode().strip().lower()
    if not re.fullmatch("[0-9a-f]{32}", sid):
        raise ValueError("无效 FEL SID")
    started = datetime.now().astimezone()
    args.report_dir.mkdir(parents=True, exist_ok=True)
    report = args.report_dir / f"{sid}-{started:%Y%m%d-%H%M%S-%f}.json"
    results = {}
    state = dict(sid=sid, port=port.name, started=started.isoformat(), results=results, verdict="INCOMPLETE")
    if args.inputs:
        state["scope"] = "inputs"

    def save():
        tmp = report.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(report)

    def record(name, status, detail, *, measurement=None):
        if name == "installed" and status == "PASS":
            if not installed_matches(reference, detail):
                status, detail = "SKIP", "安装回执与当前工位包基准不符，请使用匹配的工位包重新自检"
            else:
                state["installed_reference"] = reference
        entry = results.setdefault(name, {})
        if measurement is None and (entry.get("status"), entry.get("detail")) == (status, detail):
            return
        entry.update(status=status, detail=detail)
        if measurement is not None:
            entry["measurement"] = measurement
        label = "C3 BLE 广播扫描" if name == "ble" else CHECKS.get(name, RAM_CHECKS.get(name, MANUAL.get(name, name)))
        line = f"[{status}] {label}  {detail}"
        print(red(line) if status == "FAIL" else line, flush=True)
        save()

    def record_exit(lines):
        state["exited"] = True
        state["park"] = {}
        diagnostics = []
        for line in lines:
            if not line.startswith("PARK "):
                continue
            detail = line.removeprefix("PARK ").removeprefix("PARK ").strip()
            if re.fullmatch(r"STATUS [0-9]+", detail):
                state["park_status"] = int(detail.split()[1])
            elif detail and not detail.startswith(("C3 ", "CH32 ")):
                diagnostics.append(detail)
        if state.get("park_status"):
            diagnostics.append(f"停测进程退出码 {state['park_status']}")
        if diagnostics:
            state["park_details"] = diagnostics
            print(red("停测诊断：" + "；".join(diagnostics)), flush=True)
        for chip in ("C3", "CH32"):
            tag = f"PARK {chip} "
            receipt = next((line[len(tag):] for line in lines if line.startswith(tag)), "")
            if not receipt and "timeout" in diagnostics:
                receipt = "UNKNOWN timeout 停测超时"
            state["park"][chip] = receipt or "UNKNOWN 缺少板端静默回执"
            line = f"{chip} 退出回执：{state['park'][chip]}"
            ok = receipt.partition(" ")[0] in ("OK", "PASS")
            print(line if ok else red(line), flush=True)
        save()

    print(f"工位 {port.name}，板号 {sid}\n报告 {report}", flush=True)
    save()
    session = None
    try:
        if not attached:
            record("fel", "PASS", version)
            inject(port, sid, record, panel=panel, installed=args.verify_installed,
                   ble_radio=args.ble_radio is not False)
        session = Session(port, sid)
        rc, hello = session.command("hello")
        if rc or hello != f"EPASS-QC-1 {sid}":
            raise ValueError(f"QC 握手不匹配 {hello!r}")
        rc, boot_id = session.command("boot-id")
        if rc or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
            raise ValueError("RAM QC 启动标识无效")
        state["boot_id"] = boot_id
        if args.verify_installed:
            rc, digest = session.command("installed-reference")
            if rc or digest != reference:
                raise ValueError("运行中的 RAM 自检基准与当前工位包不符或无法确认，请从当前工位包重新启动自检")
            state["installed_reference"] = reference
        if attached:
            previous = previous_run(args.report_dir, report, sid, boot_id, inputs=args.inputs or args.exit)
            if previous:
                state["source_report"] = previous[0].name
                if args.exit and previous[1].get("interface") != "ePass":
                    results.update(previous[1]["results"])
                    if "installed" in results and results["installed"].get("status") == "PASS":
                        record("installed", "PASS", results["installed"].get("detail", ""))
                    if previous[1].get("scope") == "inputs":
                        state["scope"] = "inputs"
                else:
                    for key in {"fel", "ddr", "battery", "ble", *RAM_CHECKS}:
                        if key in previous[1]["results"]:
                            results[key] = previous[1]["results"][key]
            if "ddr" not in results:
                record("ddr", "SKIP", "本次连接未取到此轮 FEL 的 DDR 抽检凭据")
        rc, board = session.command("board")
        if rc or board.splitlines()[:1] != ["srgncity riscv64"]:
            raise ValueError(f"板型不匹配 {board}")
        record("linux_usb", "PASS", board)
        if panel or args.exit:
            if args.exit:
                state["operation"] = "exit"
                if previous and "interface" in previous[1]:
                    state["interface"] = previous[1]["interface"]
                rc, detail = session.command("exit-qc")
                if rc: raise ValueError(detail)
                exit_deadline = time.monotonic() + 30
            else:
                state["interface"] = "ePass"
                print("请按 ePass 屏幕上的提示操作。", flush=True)
            while True:
                rc, snapshot = session.command("ui-status")
                if rc: raise ValueError(snapshot)
                lines = snapshot.splitlines()
                if not args.exit and "PAGE terminal" in lines:
                    raise ValueError("当前是终端 QC，请用 --resume --terminal 或 --exit")
                for line in lines:
                    if line.startswith("ERROR "):
                        raise ValueError(line + " " + session.command("ui-log")[1])
                    fields = line.split("\t", 2)
                    if len(fields) != 3:
                        continue
                    name, status, detail = fields
                    if status not in (result_status(name, 0), "FAIL", "SKIP"):
                        continue
                    record(name, status, detail)
                if "PAGE exit" in lines:
                    record_exit(lines)
                    break
                if not args.exit and "PAGE summary" in lines and "AUTO-DONE" in lines:
                    break
                if args.exit and time.monotonic() >= exit_deadline:
                    raise TimeoutError("板端未确认 QC 已结束")
                time.sleep(0.1 if args.exit or "PAGE exiting" in lines else 0.5)
            required = {"ddr","linux_usb","screen","video","motion","press","slide","visual","stereo","ble",
                        "nand","temp","sd","keys","audio","touch","bmc","battery", *RAM_CHECKS}
            if args.verify_installed or "installed" in results: required.add("installed")
            complete = (required <= results.keys() and "AUTO-DONE" in lines and
                        ("PAGE summary" in lines or "SUMMARY-DONE" in lines))
            if complete:
                state["verdict"] = verdict(results, required)
            elif (args.exit and previous and previous[1].get("completed") and
                  previous[1].get("interface") != "ePass" and
                  results.get("installed", {}).get("status") != "SKIP"):
                state["verdict"] = previous[1]["verdict"]
                complete = True
            state["completed"] = complete
            summary = f'{state["verdict"]}  {report}'
            print(red(summary) if state["verdict"] == "FAIL" else summary, flush=True)
            return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[state["verdict"]]
        if args.inputs:
            rc, detail = session.command("display")
            if rc:
                print(red(f"色条未显示：{detail}"), flush=True)
            rc, detail = session.command("inputs-start")
            if rc or "INPUTS READY" not in detail.splitlines():
                raise RuntimeError(f"输入监听未就绪：{detail}")
            print("请在右侧触控条从上往下滑到底并松手，再短按和松开电源键。两项顺序不限。", flush=True)
            deadline = time.monotonic() + 620
            while time.monotonic() < deadline:
                rc, detail = session.command("inputs-status")
                if rc:
                    raise RuntimeError(detail)
                lines = detail.splitlines()
                for line in lines:
                    if re.fullmatch(r"slide PASS press\+release X min=\d+ max=\d+ span=\d+", line):
                        key, status = "slide", "PASS"
                    elif line == "press PASS KEY_0 down+up":
                        key, status = "press", "PASS"
                    elif re.match(r"^(slide|press) TIMEOUT ", line):
                        key, status = line.split()[0], "INCOMPLETE"
                    else:
                        continue
                    if key not in results:
                        record(key, status, line)
                if "PAGE exit" in lines:
                    _, snapshot = session.command("ui-status")
                    record_exit(snapshot.splitlines())
                    break
                if "INPUTS DONE" in lines and "EXIT-REQUESTED" not in lines:
                    break
                time.sleep(.5)
            else:
                raise TimeoutError("等待输入复测超时")
            if all(results.get(k, {}).get("status") == "PASS" for k in ("slide", "press")):
                state["verdict"] = "PASS"
            state["completed"] = "INPUTS DONE" in lines and not state.get("exited")
            summary = f'输入复测 {state["verdict"]}  {report}'
            print(red(summary) if state["verdict"] == "FAIL" else summary, flush=True)
            return 0 if state["verdict"] == "PASS" else 2
        if args.verify_installed:
            verified = 0
            with ProgressBar() as bar:
                bar.update(0, 3, label="核对已安装固件", unit="项")
                def on_installed_line(line):
                    nonlocal verified
                    if not line or line.startswith("QC-END "):
                        return
                    verified = min(3, verified + 1)
                    bar.update(verified, 3, label="核对已安装固件", unit="项", note=line.split()[0])
                rc, detail = session.command("installed", timeout=90, on_line=on_installed_line)
            record("installed", "FAIL" if rc else "PASS", detail)
        for name in (*RAM_CHECKS, "ble", *CHECKS):
            if name in results:
                continue
            rc, detail = session.command(name)
            record(name, result_status(name, rc), detail)
        manual(session, results, record, args.auto)
        _, state["kernel_log"] = session.command("logs")
        state["verdict"] = verdict(results, results.keys())
        state["completed"] = True
    except BoardExited:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            _, snapshot = session.command("ui-status")
            if "PAGE exit" in snapshot.splitlines():
                record_exit(snapshot.splitlines())
                break
            time.sleep(.1)
        else:
            state["error"] = "已请求退出，未收到板端结束确认"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, EOFError, KeyboardInterrupt) as error:
        state["error"] = str(error) or type(error).__name__
        state["verdict"] = "FAIL" if any(r["status"] == "FAIL" for r in results.values()) else "INCOMPLETE"
        print(red(state["error"], sys.stderr), file=sys.stderr)
    finally:
        if session and not state.get("exited"):
            try:
                session.command("panel-stop", timeout=3)
            except (OSError, BoardExited):
                pass
        if session:
            os.close(session.fd)
        save()
    summary = f'{state["verdict"]}  {report}'
    print(red(summary) if state["verdict"] == "FAIL" else summary)
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[state["verdict"]]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(red(str(error), sys.stderr))
