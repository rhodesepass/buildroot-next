"""Locate source dependencies for both installer integration tests."""
import os
from pathlib import Path


def srgnboot_source(buildroot):
    override = os.environ.get("SRGNBOOT_DIR")
    candidates = ([Path(override)] if override else
                  [buildroot.parent / "packages/srgnboot", buildroot.parent / "srgnboot"])
    for folder in candidates:
        if all((folder / f).is_file() for f in ("sha256.c", "sha256.h")):
            return folder.resolve()
    raise FileNotFoundError("Set SRGNBOOT_DIR to a srgnboot tree containing sha256.c and sha256.h")


if __name__ == "__main__":
    print(srgnboot_source(Path(__file__).resolve().parents[3]))
