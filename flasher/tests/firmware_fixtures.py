"""Minimal host fixtures with the project and image roles used on the device."""
import struct


def unified_spl(touch_hash=bytes(32), bridge=None):
    import gzip
    if bridge is None:
        bridge = bytes(12) + b"EPBRG001" + bytes(4) + b"WEB1\x6f\0\0\0RSC1"
    packed = gzip.compress(bridge, mtime=0)
    data = bytearray(74 * 1024)
    struct.pack_into("<I8sII", data, 0, 0x0600006f, b"eGON.BT0", 0x5f0a6c39, len(data))
    struct.pack_into("<4sIII", data, 48, b"SC8S", len(data), 0x1e000, 0)
    struct.pack_into("<4sIII", data, 64, b"RVB1", 2048, len(packed), len(bridge))
    struct.pack_into("<4sI", data, 120, b"BI01", 768)
    data[1024:1056] = touch_hash
    data[2048:2048+len(packed)] = packed
    struct.pack_into("<I", data, 12, sum(struct.unpack(f"<{len(data)//4}I", data)) & 0xffffffff)
    return bytes(data), bridge


def esp_firmware(bootloader=False, project=b"epass_bmc", marker=b""):
    header = bytearray(24)
    header[0:2] = b"\xe9\x01"
    struct.pack_into("<H", header, 12, 5)
    data = bytearray(256)
    if bootloader:
        address = 0x3fcd5830
        data[0] = 0x50
    else:
        address = 0x3c000020
        struct.pack_into("<I", data, 0, 0xabcd5432)
        struct.pack_into("32s", data, 48, project)
        data.extend(marker)
    checksum = 0xef
    for byte in data:
        checksum ^= byte
    return bytes(header + struct.pack("<II", address, len(data)) + data + bytes(15 - len(data) % 16) + bytes([checksum]))


def large_partition_table():
    entries = ((1, 2, 0x9000, 0x6000, b"nvs"), (1, 0, 0xf000, 8192, b"otadata"),
               (1, 1, 0x11000, 0x1000, b"phy_init"), (1, 0x82, 0x12000, 0x1d000, b"storage"),
               (1, 0x42, 0x2f000, 0x1000, b"logo_meta"), (1, 0x41, 0x30000, 0x10000, b"boot_logo"),
               (0, 0x11, 0x40000, 0x1e0000, b"ota_1"), (0, 0x10, 0x220000, 0x1e0000, b"ota_0"))
    return b"".join(struct.pack("<HBBII16sI", 0x50aa, *row, 0) for row in entries).ljust(3072, b"\xff")


def fdt(nodes):
    names = bytearray()
    structure = bytearray()

    def emit(node, tree):
        structure.extend(struct.pack(">I", 1) + node + b"\0")
        structure.extend(bytes(-len(structure) % 4))
        for key, value in tree.items():
            if isinstance(value, dict):
                emit(key, value)
            else:
                structure.extend(struct.pack(">III", 3, len(value), len(names)) + value)
                structure.extend(bytes(-len(structure) % 4))
                names.extend(key + b"\0")
        structure.extend(struct.pack(">I", 2))

    emit(b"", nodes)
    structure.extend(struct.pack(">I", 9))
    start = 56 + len(structure)
    return struct.pack(">10I", 0xd00dfeed, start + len(names), 56, start, 40, 17, 16, 0,
                       len(names), len(structure)) + bytes(16) + structure + names


def boot_fit(platform=b"srgncity", kernel_address=0x40200000):
    import gzip
    import zlib

    def fit(node, data, attributes):
        attributes[b"data"] = data
        attributes[b"hash"] = {b"algo": b"crc32\0", b"value": struct.pack(">I", zlib.crc32(data))}
        return fdt({b"images": {node: attributes}})

    dtb = fdt({b"srgn,platform": platform + b"\0", b"chosen": {b"bootargs": b"ro\0"}})
    dtbs = fit(b"fdt-srgncity", dtb, {b"type": b"flat_dt\0", b"compression": b"none\0"})
    linux = bytearray(64)
    linux[56:60] = b"RSC\x05"
    struct.pack_into("<Q", linux, 16, len(linux))
    address = struct.pack(">I", kernel_address)
    kernel = fit(b"kernel", gzip.compress(linux, mtime=0),
                 {b"type": b"kernel\0", b"arch": b"riscv\0", b"os": b"linux\0",
                  b"compression": b"gzip\0", b"load": address, b"entry": address})
    return dtbs.ljust(1 << 20, b"\0") + kernel
