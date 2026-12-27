"""Check managed display requests at the EFS command boundary."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[2] / "board/rhodesisland/epass-next/src"


class ManagedDisplay(unittest.TestCase):
    def test_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "display"
            subprocess.run([*shlex.split(os.environ.get("CC", "cc")), "-Wall", "-Wextra", "-Werror",
                            "-I", SOURCE, HERE / "epnfiles_display.c", "-o", probe], check=True)
            subprocess.run([probe], cwd=folder, check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
