"""Check EFS1 transaction replay through the actual epnfiles --stdio loop."""
import errno
import os
from pathlib import Path
import shlex
import struct
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[3] / "board/rhodesisland/epass-next/src"
HEADER = struct.Struct("<IHHIIQII")
MAGIC = 0x31534645
READ, MKDIR = 2, 5
SEED = b"original-payload"
ENVELOPE = (42 << 32) | 7


def frame(tx, body):
    return struct.pack("<IQ", 8 + len(body), tx) + body


def request(path, tx=ENVELOPE, seq=17, op=MKDIR, offset=0, count=0):
    return frame(tx, HEADER.pack(MAGIC, 1, op, seq, 0, offset, count, len(path)) + path)


def receipt(tx=ENVELOPE, seq=17, op=MKDIR, error=0, offset=0, data=b""):
    return frame(tx, HEADER.pack(MAGIC, 1, op, seq, error, offset, len(data), 0) + data)


def cases():
    first, ok = request(b"first"), receipt()
    fresh, next_ok = request(b"next", ENVELOPE + 1), receipt(ENVELOPE + 1)
    yield "control", first * 2 + fresh, ok * 2 + next_ok
    # Only the pathname changes in the first clash. Also vary the length,
    # inner sequence and offset, and exercise a missing inner header.
    for name, conflict, rejected in (
        ("same", request(b"other"), receipt(error=errno.EPROTO)),
        ("long", request(b"longer", seq=31, offset=123),
         receipt(seq=31, error=errno.EPROTO, offset=123)),
        ("short", frame(ENVELOPE, b""), receipt(seq=0, op=0, error=errno.EPROTO)),
    ):
        yield name, first * 2 + conflict + first + fresh, ok * 2 + rejected + ok + next_ok

    # Keep a variable-length cached reply across a conflicting operation.
    read = request(b"seed", op=READ, count=len(SEED))
    data = receipt(op=READ, offset=len(SEED), data=SEED)
    epoch = ENVELOPE + (1 << 32)
    yield ("payload", read * 2 + first + read + request(b"next", epoch),
           data * 2 + receipt(error=errno.EPROTO) + data + receipt(epoch))


class ReplayTest(unittest.TestCase):
    def test_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "epnfiles"
            subprocess.run([*shlex.split(os.environ.get("CC", "cc")),
                            "-Wall", "-Wextra", "-Werror", SOURCE / "epnfiles.c",
                            "-o", binary], check=True)
            for name, wire, expected in cases():
                with self.subTest(case=name):
                    root = Path(tmp) / name
                    root.mkdir()
                    (root / "seed").write_bytes(SEED)
                    result = subprocess.run([*shlex.split(os.environ.get("RUNNER", "")),
                                             binary, "--stdio"], cwd=root, input=wire,
                                            capture_output=True, timeout=10, check=True)
                    self.assertEqual(result.stdout, expected)
                    self.assertEqual(result.stderr, b"")
                    self.assertEqual((root / "seed").read_bytes(), SEED)
                    self.assertTrue((root / "next").is_dir())
                    self.assertEqual((root / "first").is_dir(), name != "payload")
                    self.assertFalse((root / "other").exists())
                    self.assertFalse((root / "longer").exists())


if __name__ == "__main__":
    unittest.main()
