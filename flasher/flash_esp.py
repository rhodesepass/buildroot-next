#!/usr/bin/env python3
"""Program the selected ESP32-C3 application and/or the srgncity boot-logo bank."""

import argparse
import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import zlib


TABLE_ADDRESS = 0x8000
SECTOR_SIZE = 0x1000
FLASH_SIZE = 4 << 20
LOGO_BASE = 0x320000
LOGO_SPAN = 0x80000
LOGO_META = 0x2F000
LEGACY_SLOTS = {0: (0x20000, 0x180000), 1: (0x1A0000, 0x180000)}
LARGE_SLOTS = {0: (0x220000, 0x1E0000), 1: (0x40000, 0x1E0000)}
COMMON_DATA = {
    b"nvs": (2, 0x9000, 0x6000),
    b"otadata": (0, 0xF000, 0x2000),
    b"phy_init": (1, 0x11000, 0x1000),
}
LEGACY_DATA = {**COMMON_DATA, b"storage": (0x82, 0x3A0000, 0x60000)}
LARGE_DATA = {
    **COMMON_DATA,
    b"storage": (0x82, 0x12000, 0x1D000),
    b"logo_meta": (0x42, LOGO_META, SECTOR_SIZE),
    b"boot_logo": (0x41, 0x30000, 0x10000),
}
# Prefix of boot_logo.c's logo_record_t. Its CRC follows this packed prefix.
LOGO_RECORD = struct.Struct("<9I32s")
LOGO_MAGIC = 0x314C3843
LOGO_MAX = 65536
U32 = 0xFFFFFFFF
LAYOUT_MARKER = b"EPN-LAY2"
MIGRATION_MARKER = b"EPN-MIG2"
LEGACY_LIMIT = LEGACY_SLOTS[0][1]
LARGE_LIMIT = LARGE_SLOTS[0][1]


def validate_app_target(data, layout):
    if data[288:296] == MIGRATION_MARKER:
        raise ValueError("过渡固件不能通过常规刷写或 OTA 安装")
    if layout == 2:
        if data[288:296] != LAYOUT_MARKER:
            raise ValueError("新版分区表不支持旧版 BMC 固件")
    elif layout != 1:
        raise ValueError("无法识别 BMC 分区布局")
    if len(data) > (LARGE_LIMIT if layout == 2 else LEGACY_LIMIT):
        raise ValueError("BMC application exceeds an OTA slot")


def validate_reported_target(data, info):
    if not isinstance(info, dict) or info.get("bmc_migration", 0) != 0:
        raise ValueError("BMC 状态无效或处于迁移中，停止更新")
    # Earlier devices predate both fields. A partial reply is not a layout.
    if "bmc_layout" not in info and "bmc_slot_size" not in info:
        layout = 1
    else:
        layout, size = info.get("bmc_layout"), info.get("bmc_slot_size")
        if (type(layout) is not int or type(size) is not int or
                (layout, size) not in ((1, LEGACY_LIMIT), (2, LARGE_LIMIT))):
            raise ValueError("BMC 分区布局与槽容量不匹配，停止更新")
    validate_app_target(data, layout)


def release_bmc_fields(table, app):
    if not 32 <= len(table) <= SECTOR_SIZE or len(table) % 32:
        raise ValueError("Invalid ESP partition table size")
    slots, _ = parse_layout(table.ljust(SECTOR_SIZE, b"\xff"))
    layout = 2 if slots == LARGE_SLOTS else 1
    validate_app_target(app, layout)
    if layout == 1:
        if app[288:296] == LAYOUT_MARKER:
            raise ValueError("新版 BMC 发布包必须包含新版分区表")
        return {}
    return {"bmc_layout": 2, "bmc_bytes": len(app)}


def validate_firmware(path, *, role=None, data=None):
    if data is None:
        data = Path(path).read_bytes()
    if len(data) < 24 or data[0] != 0xE9:
        raise ValueError(f"{path}: missing or truncated ESP image header")
    if struct.unpack_from("<H", data, 12)[0] != 5:
        raise ValueError(f"{path}: firmware is not for ESP32-C3 (chip ID 5)")
    count = data[1]
    if not 1 <= count <= 16 or data[23] not in (0, 1):
        raise ValueError(f"{path}: invalid ESP image segment count or hash flag")
    position = 24
    checksum = 0xEF
    for _ in range(count):
        if position + 8 > len(data):
            raise ValueError(f"{path}: truncated ESP segment header")
        _, length = struct.unpack_from("<II", data, position)
        position += 8
        if length % 4 or position + length > len(data):
            raise ValueError(f"{path}: invalid or truncated ESP segment data")
        for value in data[position:position + length]:
            checksum ^= value
        position += length
    checksum_position = position + (15 - position % 16)
    if checksum_position >= len(data):
        raise ValueError(f"{path}: missing ESP image checksum")
    if data[checksum_position] != checksum:
        raise ValueError(f"{path}: ESP image checksum mismatch")
    if data[23]:
        hash_start = checksum_position + 1
        if len(data) < hash_start + 32:
            raise ValueError(f"{path}: truncated ESP image SHA256")
        if hashlib.sha256(data[:hash_start]).digest() != data[hash_start:hash_start + 32]:
            raise ValueError(f"{path}: ESP image SHA256 mismatch")
    ram, length = struct.unpack_from("<II", data, 24)
    if role == "app":
        if data[288:296] == MIGRATION_MARKER:
            raise ValueError("过渡固件不能通过常规刷写或 OTA 安装")
        if len(data) > LARGE_LIMIT:
            raise ValueError("BMC application exceeds an OTA slot")
        if (not 0x3C000000 <= ram < 0x3C800000 or not 256 <= length <= 0x3C800000 - ram or
                struct.unpack_from("<I", data, 32)[0] != 0xABCD5432 or
                data[80:112] != b"epass_bmc".ljust(32, b"\0")):
            raise ValueError(f"{path}: 需要 epass_bmc 应用描述，不能写入其他项目或引导程序")
    elif role == "bootloader":
        if not 0x3FC80000 <= ram < 0x3FD00000 or length < 1 or data[32] != 0x50:
            raise ValueError(f"{path}: 需要 ESP32-C3 bootloader 描述")
    elif role is not None:
        raise ValueError(f"未知 ESP 镜像类型 {role}")
    return data


def validate_model(value):
    if not (1 <= len(value) <= 48 and value.isascii() and value.isprintable() and value == value.strip()):
        raise ValueError("型号须为 1 至 48 个可打印 ASCII 字符，首尾不能有空格")
    return value


def parse_layout(table, *, check_logo=False, capacity=FLASH_SIZE, with_nvs=False):
    """Validate the whole map even when writing only an app or an NVS word."""
    if len(table) != SECTOR_SIZE:
        raise ValueError("Incomplete ESP partition table")
    partitions = []
    slots = {}
    data = {}
    for pos in range(0, len(table), 32):
        record = table[pos:pos + 32]
        if record == b"\xff" * 32:
            if table[pos:] != b"\xff" * (len(table) - pos):
                raise ValueError("Unexpected records after ESP partition table end")
            break
        magic = struct.unpack_from("<H", record)[0]
        if magic == 0xEBEB:
            if record[16:] != hashlib.md5(table[:pos]).digest():
                raise ValueError("ESP partition table MD5 mismatch")
            if table[pos + 32:] != b"\xff" * (len(table) - pos - 32):
                raise ValueError("Unexpected records after partition table checksum")
            break
        if magic != 0x50AA:
            raise ValueError("Invalid ESP partition table entry")
        _, kind, subtype, address, size, label, flags = struct.unpack("<HBBII16sI", record)
        if not size or address < TABLE_ADDRESS + SECTOR_SIZE or address % SECTOR_SIZE or size % SECTOR_SIZE:
            raise ValueError("Invalid ESP partition alignment or size")
        if address + size > min(capacity, FLASH_SIZE):
            raise ValueError("ESP partition exceeds flash capacity")
        for start, length in partitions:
            if address < start + length and start < address + size:
                raise ValueError("Overlapping ESP partitions")
        partitions.append((address, size))
        label = label.rstrip(b"\x00")
        if flags:
            raise ValueError("ESP partition flags conflict with the supported layout")
        if kind == 0:
            # OTA1 precedes OTA0 in the large-slot table. IDF selects by subtype.
            slot = subtype - 0x10
            if slot not in (0, 1) or slot in slots or label != f"ota_{slot}".encode():
                raise ValueError("Invalid ESP OTA app partition")
            slots[slot] = (address, size)
        elif kind == 1 and label not in data:
            data[label] = (subtype, address, size)
        else:
            raise ValueError("Unknown or duplicate ESP partition")
    if slots == LEGACY_SLOTS:
        valid = data in (LEGACY_DATA, {**LEGACY_DATA, b"boot_logo": (0x41, LOGO_BASE, LOGO_SPAN)},
                         {**LEGACY_DATA, b"d1s_spl": (0x40, LOGO_BASE, LOGO_SPAN)})
    else:
        valid = slots == LARGE_SLOTS and data == LARGE_DATA
    if not valid:
        raise ValueError("ESP partition map conflicts with the supported OTA and boot-logo layouts")
    ota = data[b"otadata"][1:]
    if with_nvs:
        return slots, ota, data[b"nvs"][1:]
    return slots, ota


def initial_model_image(table, model, bootloader):
    validate_model(model)
    _, _, (address, size) = parse_layout(table, with_nvs=True, capacity=4 << 20)
    python = Path(bootloader).resolve().parent.parent.parent / "host/opt/esp-idf/venv/bin/python"
    if not python.is_file():
        python = sys.executable
    with tempfile.TemporaryDirectory(prefix="epass-nvs-") as tmp:
        directory = Path(tmp)
        with (directory / "identity.csv").open("w", newline="", encoding="ascii") as file:
            csv.writer(file).writerows([("key", "type", "encoding", "value"),
                                        ("bootinfo", "namespace", "", ""),
                                        ("model", "data", "string", model)])
        command = [str(python), "-m", "esp_idf_nvs_partition_gen", "generate",
                   "identity.csv", "identity.bin", str(size)]
        result = subprocess.run(command, cwd=directory, capture_output=True, text=True)
        if result.returncode:
            raise ValueError("生成型号 NVS 失败，请检查 host-esp-idf：" + (result.stderr or result.stdout).strip())
        image = (directory / "identity.bin").read_bytes()
    if len(image) != size or model.encode("ascii") + b"\0" not in image:
        raise ValueError("生成的 NVS 长度或型号内容不匹配")
    return address, Path("identity.bin"), image


def active_slot(metadata):
    if len(metadata) != 2 * SECTOR_SIZE:
        raise ValueError("Incomplete ESP OTA metadata")
    if metadata == b"\xff" * len(metadata):
        # IDF boots ota_0 with erased otadata and no factory app partition.
        return 0
    sequences = []
    for pos in (0, SECTOR_SIZE):
        sequence = struct.unpack_from("<I", metadata, pos)[0]
        state, crc = struct.unpack_from("<II", metadata, pos + 24)
        if (sequence not in (0, 0xFFFFFFFF) and state in (0, 1, 2, 0xFFFFFFFF)
                and crc == zlib.crc32(metadata[pos:pos + 4], 0xFFFFFFFF)):
            sequences.append(sequence)
    if not sequences:
        raise ValueError("No valid OTA selection; refusing to guess active slot")
    return (max(sequences) - 1) % 2


def prepare_images(slots, slot, app, bootloader=None, validated=None):
    address, capacity = slots[slot]
    data = validated[0] if validated is not None else validate_firmware(app, role="app")
    if not 0 < len(data) <= capacity:
        raise ValueError("ESP application is empty or exceeds active partition capacity")
    validate_app_target(data, 2 if slots == LARGE_SLOTS else 1)
    images = [(address, Path(app), data)]
    if bootloader is not None:
        data = validated[1] if validated is not None else validate_firmware(bootloader, role="bootloader")
        if not 0 < len(data) <= TABLE_ADDRESS:
            raise ValueError("ESP bootloader is empty or would overwrite the partition table")
        images.insert(0, (0, Path(bootloader), data))
    return images


def initial_layout(bootloader):
    directory = Path(bootloader).parent
    table = (directory / "partition-table.bin").read_bytes()
    if not 32 <= len(table) <= SECTOR_SIZE or len(table) % 32:
        raise ValueError("工厂分区表大小无效")
    metadata_path = directory / "ota_data_initial.bin"
    return table.ljust(SECTOR_SIZE, b"\xff"), metadata_path, metadata_path.read_bytes()


def factory_layout(bootloader, *, check_logo):
    table, metadata_path, metadata = initial_layout(bootloader)
    slots, ota = parse_layout(table, check_logo=check_logo)
    if active_slot(metadata) != 0:
        raise ValueError("工厂 OTA 数据必须选择 ota_0")
    return table, slots, ota, metadata_path, metadata


def startup_layout(bootloader, *, check_logo, required=False):
    """An existing device can supply its own layout, a blank one cannot."""
    if not bootloader:
        return None
    for name in ("partition-table.bin", "ota_data_initial.bin"):
        if not Path(bootloader).with_name(name).is_file():
            if required:
                raise FileNotFoundError(f"ESP 首刷缺少 {name}")
            return None
    return factory_layout(bootloader, check_logo=check_logo)


def logo_for_app(app, logo):
    firmware, base = active_boot_info(lambda pos, n: app[pos:pos + n], len(app))
    logo_record(0, logo, firmware, base)
    return firmware, base


def verify_image(esp, read_flash, address, expected):
    for start in range(0, len(expected), 65536):
        chunk = expected[start:start + 65536]
        actual = read_flash(esp, address + start, len(chunk), no_progress=True)
        if actual != chunk:
            raise ValueError(f"ESP readback mismatch at {address + start:#x}")


def word_sum(data):
    padded = data + bytes(-len(data) % 4)
    return sum(value for (value,) in struct.iter_unpack("<I", padded)) & U32


class BootInfo(NamedTuple):
    length: int
    checksum: int
    limit: int
    spi_logo: bool = False


def recovery_bridge(data):
    magic, offset, size, unpacked = struct.unpack_from("<4sIII", data, 0x40)
    if (magic != b"RVB1" or offset < 0x380 or size < 18 or offset + size > len(data)
            or not 36 <= unpacked <= 32768):
        raise ValueError("Invalid srgnboot recovery bridge bounds")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        bridge = decoder.decompress(data[offset:offset + size], unpacked + 1)
    except zlib.error as exc:
        raise ValueError("Invalid srgnboot recovery bridge gzip") from exc
    if (not decoder.eof or decoder.unused_data or len(bridge) != unpacked
            or bridge[12:20] != b"EPBRG001" or bridge[24:28] != b"WEB1"
            or bridge[32:36] != b"RSC1" or bridge[28] != 0x6f):
        raise ValueError("Invalid srgnboot recovery bridge")
    return bridge


def base_info(data):
    if len(data) < 96 or data[4:12] != b"eGON.BT0":
        raise ValueError("Missing srgnboot eGON header")
    checksum, length = struct.unpack_from("<II", data, 12)
    signature, append, limit, attached = struct.unpack_from("<4sIII", data, 48)
    if (signature not in (b"SC8L", b"SC8S") or length != len(data) or append != length or attached or
            length % 1024 or limit % 1024 or not 2048 <= length <= limit <= 0x1E000):
        raise ValueError("Invalid srgnboot image layout")
    if (word_sum(data) - checksum + 0x5F0A6C39) & U32 != checksum:
        raise ValueError("Invalid srgnboot eGON checksum")
    if signature == b"SC8S":
        if limit != 0x1e000 or data[0x78:0x80] != struct.pack("<4sI", b"BI01", 768) or any(data[0x80:0x380]):
            raise ValueError("Invalid srgnboot BootInfo")
        recovery_bridge(data)
    return BootInfo(length, checksum, limit, signature == b"SC8S")


def validate_logo(path, srgnboot_path):
    here = Path(__file__).resolve().parent
    codec = here / "srgnlogo.py"
    if not codec.is_file():
        codec = here.parent / "board/rhodesisland/epass-next/scripts/srgnlogo.py"
    spec = importlib.util.spec_from_file_location("srgnlogo", codec)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = module.read_asset(path)
    if srgnboot_path is None:
        raise ValueError("--boot-logo requires --srgnboot")
    base = base_info(Path(srgnboot_path).read_bytes())
    if not base.spi_logo and base.length + len(data) > base.limit:
        raise ValueError("Logo exceeds release srgnboot SRAM capacity")
    return data


def active_boot_info(read, capacity):
    header = read(0, 32)
    if (len(header) != 32 or header[0] != 0xE9 or not 1 <= header[1] <= 16 or
            struct.unpack_from("<H", header, 12)[0] != 5):
        raise ValueError("Active OTA slot has no ESP32-C3 app")
    ram, size = struct.unpack_from("<II", header, 24)
    if not 0x3C000000 <= ram < 0x3C800000 or not 256 <= size <= min(capacity - 32, 0x3C800000 - ram):
        raise ValueError("Invalid active ESP app DROM segment")
    drom = read(32, size)
    if len(drom) != size or struct.unpack_from("<I", drom)[0] != 0xABCD5432:
        raise ValueError("Missing active ESP app descriptor")
    # ESP-IDF places esp_app_desc_t at the start of DROM; embedded blobs may be unaligned.
    firmware = drom[144:176]
    start = 0
    while True:
        magic = drom.find(b"eGON.BT0", start)
        if magic < 0:
            raise ValueError("Active BMC does not contain a compatible srgnboot; update it with --bmc")
        start = magic + 8
        pos = magic - 4
        if pos < 0 or pos + 96 > size or drom[pos + 48:pos + 52] not in (b"SC8L", b"SC8S"):
            continue
        length = struct.unpack_from("<I", drom, pos + 16)[0]
        if 2048 <= length <= 0x1E000 and pos + length <= size:
            return firmware, base_info(drom[pos:pos + length])


def logo_record(generation, data, firmware, base):
    length, checksum, limit, spi_logo = BootInfo(*base)
    total = length if spi_logo else (length + len(data) + 1023) & ~1023
    if not 0 < len(data) <= LOGO_MAX or total > limit:
        raise ValueError("Logo exceeds active srgnboot SRAM capacity")
    addend = word_sum(data)
    combined = checksum if spi_logo else (checksum + total - length + len(data) + addend) & U32
    body = LOGO_RECORD.pack(LOGO_MAGIC, generation, len(data), zlib.crc32(data),
                            addend, length, checksum, total, combined, firmware)
    receipt = {"gzip_len": len(data), "egon_len": total, "egon_checksum": combined}
    if spi_logo:
        receipt["spi_logo_crc32"] = zlib.crc32(data)
    return body + struct.pack("<I", zlib.crc32(body)), receipt


def newest_logo(records):
    active = None
    generation = 0
    for bank, record in enumerate(records):
        if len(record) != LOGO_RECORD.size + 4:
            raise ValueError("Incomplete ESP Logo bank header")
        magic, seq, length = struct.unpack_from("<III", record)
        stored_crc = struct.unpack_from("<I", record, LOGO_RECORD.size)[0]
        if magic != LOGO_MAGIC or length > LOGO_MAX or stored_crc != zlib.crc32(record[:-4]):
            continue
        if active is None or 0 < ((seq - generation) & U32) < 0x80000000:
            active, generation = bank, seq
    return active, generation


def program_word(esp, address, value, label):
    # write_flash erases the containing sector. Only program 1 -> 0 transitions.
    esp.run_spiflash_command(0x06)  # Write Enable
    if not (esp.read_status(1) & 2):
        raise ValueError(f"ESP NOR refused write enable for {label}")
    esp.run_spiflash_command(0x02, struct.pack("<I", value), addr=address, addr_len=24)
    deadline = time.monotonic() + 2
    while esp.read_status(1) & 1:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"ESP NOR {label} timed out")
        time.sleep(0.005)


def commit_logo_magic(esp, address):
    if address not in (LOGO_BASE, LOGO_BASE + LOGO_SPAN // 2, LOGO_META):
        raise ValueError("Invalid ESP Logo bank address")
    program_word(esp, address, LOGO_MAGIC, "Logo commit")


def nvs_entries(data):
    """Yield live IDF NVS item headers and their two-bit state positions."""
    for base in range(0, len(data), SECTOR_SIZE):
        page = data[base:base + SECTOR_SIZE]
        if page == b"\xff" * SECTOR_SIZE:
            continue
        state, = struct.unpack_from("<I", page)
        crc, = struct.unpack_from("<I", page, 28)
        if (state not in (0xfffffffe, 0xfffffffc) or page[8] not in (0xff, 0xfe)
                or crc != zlib.crc32(page[4:28], U32)):
            raise ValueError("NVS 页状态、版本或校验无效，停止清除 ota_pending")
        bitmap = int.from_bytes(page[32:64], "little")
        index = 0
        while index < 126:
            state = (bitmap >> (2 * index)) & 3
            if state in (0, 3):  # erased or unused
                index += 1
                continue
            item = page[64 + index * 32:96 + index * 32]
            span = item[2]
            crc, = struct.unpack_from("<I", item, 4)
            if (state != 2 or not 1 <= span <= 126 - index
                    or crc != zlib.crc32(item[:4] + item[8:], U32)
                    or any((bitmap >> (2 * i)) & 3 != 2 for i in range(index + 1, index + span))):
                raise ValueError("NVS 条目或校验无效，停止清除 ota_pending")
            yield item, base + 32 + index // 16 * 4, 2 * (index % 16)
            index += span  # skip string/blob payload, even if it looks like an item


def pending_word(data):
    namespaces = {}
    candidates = []
    for item, offset, shift in nvs_entries(data):
        key = item[8:24].partition(b"\0")[0]
        if item[0] == 0:
            if (item[1:3] != b"\x01\x01" or item[24] in (0, 255)
                    or item[24] in namespaces or key in namespaces.values()):
                raise ValueError("NVS 命名空间不明确，停止清除 ota_pending")
            namespaces[item[24]] = key
        elif key == b"pending":
            candidates.append((item, offset, shift))
    if any(item[0] not in namespaces for item, _, _ in candidates):
        raise ValueError("NVS pending 缺少命名空间，停止清除 ota_pending")
    matches = [entry for entry in candidates if namespaces[entry[0][0]] == b"app_ota"]
    if not matches:
        return None
    item, offset, shift = matches[0]
    if len(matches) != 1 or item[1:3] != b"\x01\x01" or (item[24] not in (0, 1) and not 0x80 <= item[24] <= 0x87):
        raise ValueError("app_ota/pending 不是唯一且受支持的 U8 条目")
    if not item[24]:
        return None
    # IDF Page::alterEntryState: WRITTEN (10) -> ERASED (00). app_ota_init
    # treats a missing pending key as false. No NVS sector needs erasing.
    word, = struct.unpack_from("<I", data, offset)
    return offset, word & ~(2 << shift)


def clear_ota_pending(esp, read_flash, table):
    if esp.get_flash_encryption_enabled():
        raise ValueError("ESP Flash 已加密，停止清除 ota_pending")
    _, _, (address, size) = parse_layout(table, with_nvs=True, capacity=4 << 20)
    data = read_flash(esp, address, size, no_progress=True)
    if len(data) != size:
        raise ValueError("NVS 回读不完整")
    change = pending_word(data)
    if change is None:
        print("ota_pending 未置位，保留 NVS", flush=True)
        return
    offset, word = change
    expected = bytearray(data)
    struct.pack_into("<I", expected, offset, word)
    program_word(esp, address + offset, word, "ota_pending")
    if read_flash(esp, address, size, no_progress=True) != expected:
        raise ValueError("清除 ota_pending 后 NVS 回读不一致")
    print("已清除 ota_pending，NVS 回读校验通过", flush=True)


def write_logo(esp, read_flash, write_flash, data, firmware, base, *, slots):
    if slots == LEGACY_SLOTS:
        banks = (LOGO_BASE, LOGO_BASE + LOGO_SPAN // 2)
    elif slots == LARGE_SLOTS:
        banks = (LOGO_META,)
    else:
        raise ValueError("Unknown ESP Logo layout")
    records = [read_flash(esp, addr, LOGO_RECORD.size + 4, no_progress=True) for addr in banks]
    active, seq = newest_logo(records)
    record, result = logo_record(seq, data, firmware, base)
    if active is not None and records[active] == record:
        previous = read_flash(esp, banks[active] + SECTOR_SIZE, len(data), no_progress=True)
        if previous == data:
            print(f"LOGO_VERIFIED bank={active} generation={seq} unchanged", flush=True)
            return result
    bank = 0 if active is None or len(banks) == 1 else active ^ 1
    seq = (seq + 1) & U32
    record, result = logo_record(seq, data, firmware, base)
    pending = b"\xff" * 4 + record[4:]
    addr = banks[bank]
    options = dict(flash_mode="keep", flash_freq="keep", flash_size="keep", compress=True)
    if len(banks) == 1:
        # A torn payload must never appear under a committed single-bank header.
        if records[0][:4] == struct.pack("<I", LOGO_MAGIC):
            program_word(esp, addr, 0, "Logo invalidation")
            verify_image(esp, read_flash, addr, bytes(4))
        write_flash(esp, [(addr + SECTOR_SIZE, data)], **options)
        verify_image(esp, read_flash, addr + SECTOR_SIZE, data)
        write_flash(esp, [(addr, pending)], **options)
    else:
        write_flash(esp, [(addr, pending), (addr + SECTOR_SIZE, data)], **options)
        verify_image(esp, read_flash, addr + SECTOR_SIZE, data)
    verify_image(esp, read_flash, addr, pending)
    commit_logo_magic(esp, addr)
    verify_image(esp, read_flash, addr, record)
    print(f"LOGO_VERIFIED bank={bank} generation={seq} {len(data)} B SHA256={hashlib.sha256(data).hexdigest()}", flush=True)
    return result


def flash(args):
    factory_port = getattr(args, "factory_port", None)
    usb_bridge = getattr(args, "usb_bridge", False)
    clear_pending = getattr(args, "clear_ota_pending", False)
    location = getattr(args, "usb_location", None)
    if clear_pending and not usb_bridge:
        raise ValueError("清除 ota_pending 仅适用于普通 USB 桥刷写")
    if clear_pending and not args.app and not getattr(args, "boot_logo", None) and not location:
        raise ValueError("NAND 刷写恢复需要指定原 USB 端口")
    model = getattr(args, "initial_model", None)
    if model is not None:
        validate_model(model)
        if not args.bootloader:
            raise ValueError("首刷型号须同时提供 bootloader 和初始分区表")
    if usb_bridge and (factory_port or args.connect_mode != "no-reset" or args.after != "no-reset"):
        raise ValueError("普通 USB 桥更新禁止串口复位和出厂擦写")
    logo_path = getattr(args, "boot_logo", None)
    if not args.app and not logo_path and not clear_pending:
        raise ValueError("Select --app and/or --boot-logo")
    if args.bootloader and not args.app:
        raise ValueError("--bootloader requires --app")
    if not logo_path and (getattr(args, "srgnboot", None) or getattr(args, "logo_result", None)):
        raise ValueError("--srgnboot and --logo-result require --boot-logo")
    logo = validate_logo(logo_path, args.srgnboot) if logo_path else None
    validated = (validate_firmware(args.app, role="app") if args.app else None,
                 validate_firmware(args.bootloader, role="bootloader") if args.bootloader is not None else None)
    if validated[1] is not None and len(validated[1]) > TABLE_ADDRESS:
        raise ValueError("ESP bootloader would overwrite the partition table")
    startup = startup_layout(args.bootloader, check_logo=logo is not None,
                             required=bool(factory_port or model is not None))
    if factory_port:
        if not (args.app and args.bootloader and logo_path):
            raise ValueError("ESP 全片擦写需要应用、bootloader 和发布 Logo")
        if args.connect_mode != "no-reset" or args.after != "no-reset":
            raise ValueError("ESP 全片擦写须使用 USB 桥控制复位")
        table, slots, (ota_address, _), metadata_path, metadata = startup
        images = prepare_images(slots, 0, args.app, args.bootloader, validated)
        firmware, base = logo_for_app(validated[0], logo)
        if model is not None:
            images.append(initial_model_image(table, model, args.bootloader))
    from esptool import attach_flash, read_flash, write_flash
    from esptool.targets.esp32c3 import ESP32C3ROM

    esp = ESP32C3ROM(args.port, 115200)
    entered = False
    write_stage = None
    generation = None
    try:
        if factory_port or usb_bridge:
            from flash import bridge_control, bridge_device, bridge_serial_device

            port = bridge_device()
            if (port is None or (factory_port and port.name != factory_port)
                    or (location and port.name != location) or bridge_serial_device(args.port) != port.resolve()):
                raise ValueError("ESP 烧录串口与选定的 USB 桥不匹配")
            if usb_bridge:
                generation = (port / "devnum").read_text().strip()
            bridge_control(port, 0x53, 0x4550, 3)
            entered = True
            time.sleep(0.2)
        esp.connect(mode=args.connect_mode)
        esp = esp.run_stub()
        attach_flash(esp)
        if args.baud != 115200:
            esp.change_baud(args.baud)
        if factory_port:
            from esptool import erase_flash
            from esptool.cmds import detect_flash_size
            from esptool.util import flash_size_bytes

            size = detect_flash_size(esp)
            capacity = flash_size_bytes(size) if size else 0
            if capacity < FLASH_SIZE or esp.secure_download_mode:
                raise ValueError("ESP NOR 容量不足或 ROM 下载模式受限")
            _, (_, ota_size) = parse_layout(table, check_logo=True, capacity=capacity)
            print("ESP NOR 全片擦除", flush=True)
            write_stage = "NOR 擦除"
            erase_flash(esp)
            slot, app_addr = 0, slots[0][0]
            initialize = True
        else:
            table = read_flash(esp, TABLE_ADDRESS, SECTOR_SIZE, no_progress=True)
            initialize = table == b"\xff" * SECTOR_SIZE
            if initialize:
                if not args.app or not args.bootloader:
                    raise ValueError("空白 ESP 需要 --bmc 和 bootloader 才能首刷")
                if startup is None:
                    raise ValueError("空白 ESP 需要已校验的 partition-table.bin 和 ota_data_initial.bin")
                table, _, _, metadata_path, metadata = startup
                print("ESP 分区表为空，按工厂布局初始化", flush=True)
            slots, (ota_address, ota_size) = parse_layout(table, check_logo=logo is not None)
            if not initialize:
                metadata = read_flash(esp, ota_address, ota_size, no_progress=True)
            slot = active_slot(metadata)
            app_addr, capacity = slots[slot]
            images = prepare_images(slots, slot, args.app, args.bootloader, validated) if args.app else []
            if initialize and model is not None:
                nvs = initial_model_image(table, model, args.bootloader)
                previous = read_flash(esp, nvs[0], len(nvs[2]), no_progress=True)
                if previous not in (b"\xff" * len(nvs[2]), nvs[2]):
                    raise ValueError("分区表为空但已有 NVS 内容，停止写入以保护配置")
                images.append(nvs)
        if initialize:
            images.append((ota_address, metadata_path, metadata))
        if logo is not None and not factory_port:
            from esptool.cmds import detect_flash_size
            from esptool.util import flash_size_bytes
            size = detect_flash_size(esp)
            if not size or flash_size_bytes(size) < FLASH_SIZE or esp.get_flash_encryption_enabled():
                raise ValueError("Logo requires an unencrypted ESP NOR of at least 4 MiB")
            if args.app:
                firmware, base = active_boot_info(lambda pos, n: validated[0][pos:pos + n], len(validated[0]))
            else:
                firmware, base = active_boot_info(
                    lambda pos, n: read_flash(esp, app_addr + pos, n, no_progress=True), capacity)
            logo_record(0, logo, firmware, base)
        print(f"ESP active ota_{slot} @ {app_addr:#x}", flush=True)
        # Pass the captured bytes so verification cannot race a rebuilt image file.
        if images:
            write_stage = "固件写入"
            write_flash(esp, [(address, data) for address, _, data in images],
                        flash_mode="keep", flash_freq="keep", flash_size="keep", compress=True)
        for address, path, expected in images:
            write_stage = f"{path.name} 回读"
            verify_image(esp, read_flash, address, expected)
            print(f"READBACK_OK {address:#x} {path.name} {len(expected)} SHA256={hashlib.sha256(expected).hexdigest()}", flush=True)
        if initialize:
            # An interrupted first install can retry while the table is still erased.
            write_stage = "首刷分区表写入"
            write_flash(esp, [(TABLE_ADDRESS, table)], flash_mode="keep", flash_freq="keep",
                        flash_size="keep", compress=True)
            write_stage = "首刷分区表回读"
            verify_image(esp, read_flash, TABLE_ADDRESS, table)
        if logo is not None:
            write_stage = "开机图写入或回读"
            result = write_logo(esp, read_flash, write_flash, logo, firmware, base, slots=slots)
        if write_stage:
            write_stage = "OTA 数据和分区表回读"
        if read_flash(esp, ota_address, ota_size, no_progress=True) != metadata:
            raise ValueError("ESP OTA metadata changed during flashing")
        if read_flash(esp, TABLE_ADDRESS, SECTOR_SIZE, no_progress=True) != table:
            raise ValueError("ESP partition table changed during flashing")
        if usb_bridge:
            if (bridge_device() != port or bridge_serial_device(args.port) != port.resolve() or
                    (port / "devnum").read_text().strip() != generation):
                raise ValueError("USB 桥设备位置已变化，停止 ESP 复位")
            if clear_pending and not initialize:
                write_stage = "升级保护检查或回读"
                clear_ota_pending(esp, read_flash, table)
            write_stage = "复位请求"
            bridge_control(port, 0x53, 0x4550, 2)
            entered = False
        elif args.after == "hard-reset":
            esp.hard_reset()
        if getattr(args, "logo_result", None):
            args.logo_result.write_text(json.dumps(result) + "\n")
        if initialize and model is not None:
            print(f"首刷 NVS 型号已写入并回读：{model}")
            if getattr(args, "model_result", None):
                args.model_result.write_text(model, encoding="ascii")
        print(f"ESP VERIFIED; after={args.after}", flush=True)
    except BaseException:
        if usb_bridge and entered:
            if write_stage is None:
                # A failed connect or baud change still leaves the C3 in ROM.
                # Only the original, continuously present bridge may reset it.
                try:
                    if (bridge_device() != port or bridge_serial_device(args.port) != port.resolve() or
                            (port / "devnum").read_text().strip() != generation):
                        raise ValueError("原 USB 桥已变化")
                    bridge_control(port, 0x53, 0x4550, 2)
                    print("ESP 尚未写入，已请求原桥恢复正常启动，待确认重新枚举", file=sys.stderr)
                except Exception as error:
                    print(f"ESP 尚未写入，无法确认恢复启动（{error}），请检查原 USB 桥", file=sys.stderr)
            elif write_stage == "复位请求":
                print("ESP 已回读，复位未确认，请检查原端口和运行版本", file=sys.stderr)
            else:
                print(f"ESP 在{write_stage}阶段失败，内容未确认，保留维护状态，请通过原桥修复", file=sys.stderr)
        raise
    finally:
        esp._port.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--app", type=Path)
    parser.add_argument("--boot-logo", type=Path)
    parser.add_argument("--srgnboot", type=Path)
    parser.add_argument("--logo-result", type=Path)
    parser.add_argument("--bootloader", type=Path)
    parser.add_argument("--initial-model", help="仅在空片或工厂初始化时写入的 BMC 型号")
    parser.add_argument("--model-result", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--factory-port", help="选定 USB 桥的物理端口，启用 ESP NOR 整片擦写")
    parser.add_argument("--usb-bridge", action="store_true", help="通过 USB 控制请求切换 ESP 下载与正常启动")
    parser.add_argument("--clear-ota-pending", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--usb-location", help=argparse.SUPPRESS)
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--connect-mode", choices=("default-reset", "no-reset"), default="no-reset")
    parser.add_argument("--after", choices=("hard-reset", "no-reset"), default="no-reset")
    args = parser.parse_args()
    if args.baud <= 0:
        parser.error("--baud must be positive")
    try:
        flash(args)
    except (ImportError, OSError, ValueError) as error:
        parser.exit(1, f"ESP flashing failed: {error}\n")


if __name__ == "__main__":
    main()
