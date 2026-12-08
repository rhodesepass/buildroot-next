#!/usr/bin/env python3
"""Rasterize the recovery gear and package the D1s boot image."""

import argparse
import math
from pathlib import Path
import struct


def gear() -> bytes:
    tooth_pitch = math.tau / 8
    rows = []
    for y in range(80):
        row = 0
        for x in range(64):
            dx, dy = x - 31.5, y - 39.5
            angle = abs((math.atan2(dy, dx) + tooth_pitch / 2) % tooth_pitch - tooth_pitch / 2)
            radius = 30 if angle <= tooth_pitch * 0.24 else 24
            if 10 ** 2 <= dx * dx + dy * dy <= radius ** 2:
                row |= 1 << (63 - x)
        rows.append(row.to_bytes(8, "big"))
    return b"".join(rows)


def pack_spl(program: bytes) -> bytes:
    header_size = 0x60
    length = (len(program) + header_size + 1023) & ~1023
    if not program or length > 128 * 1024:
        raise ValueError("recovery SPL must fit in 128 KiB")
    image = bytearray(length)
    struct.pack_into("<I8sII", image, 0, 0x0600006F, b"eGON.BT0", 0x5F0A6C39, length)
    image[header_size:header_size + len(program)] = program
    struct.pack_into("<I", image, 12, sum(struct.unpack(f"<{length // 4}I", image)) & 0xffffffff)
    return bytes(image)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    icon = commands.add_parser("icon")
    icon.add_argument("output", type=Path)
    spl = commands.add_parser("spl")
    spl.add_argument("program", type=Path)
    spl.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_bytes(gear() if args.command == "icon" else pack_spl(args.program.read_bytes()))


if __name__ == "__main__":
    main()
