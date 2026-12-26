"""Run the directory test against the production EFS1 request handler."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[3] / "board/rhodesisland/epass-next/src"


class DirectoryTest(unittest.TestCase):
    def test_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "pages"
            subprocess.run([*shlex.split(os.environ.get("CC", "cc")),
                            "-Wall", "-Wextra", "-Werror", "-UNDEBUG", "-I", SOURCE,
                            Path(__file__).with_name("epnfiles_pages.c"), "-o", binary],
                           check=True)
            subprocess.run([*shlex.split(os.environ.get("RUNNER", "")), binary],
                           cwd=tmp, timeout=20, check=True)


if __name__ == "__main__":
    unittest.main()
