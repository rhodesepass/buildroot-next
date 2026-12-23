"""Exercise actual APKv3 feeds, parallel exports and C publication in a private tree.

Requires apk, fakeroot and Pillow. Set PUBLICATION_BIN to a native test_publication
binary. Set TEST_DIR instead to export fixtures for execution on a target.
"""
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import tempfile
import time
from types import SimpleNamespace

from PIL import Image

from installer_sources import srgnboot_source

TOOLS = Path(__file__).resolve().parents[2] / "epntool"
sys.path.insert(0, str(TOOLS))
import epntool_repository

UUID = "06447adb-9356-477c-958d-aea8516ba38f"


def pack(directory, feed, revision):
    subprocess.run(["fakeroot", "--", sys.executable, TOOLS / "epntool_pack.py",
                    directory, feed, "--revision", str(revision)], check=True, timeout=20)


def export_one(output, feed, scope, wait, result):
    args = SimpleNamespace(output=output, channel="stable", feed=feed, scope=scope, release=None)
    wait.wait(timeout=10)
    try:
        epntool_repository.export(args, None)
    except ValueError as error:
        result.put(str(error))
    else:
        result.put("success")


def parallel(root, names, expected):
    ctx = multiprocessing.get_context("fork")
    wait, result = ctx.Barrier(3), ctx.Queue()
    root.mkdir()
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    workers = [ctx.Process(target=export_one, args=(root, feed, scope, wait, result))
               for feed, scope in names]
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for worker in workers:
            worker.start()
        wait.wait(timeout=10)
        time.sleep(.1)
        assert not (root / "manifest.json").exists()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
    for worker in workers:
        worker.join(15)
        assert worker.exitcode == 0, worker.exitcode
    responses = [result.get(timeout=2) for worker in workers]
    assert responses.count("success") == expected, responses
    if expected == 1:
        assert any("已存在且内容不同" in error for error in responses)
    return json.loads((root / "manifest.json").read_bytes())


def exercise(tmp, out):
    app = tmp / "sample"
    app.mkdir()
    cfg = dict(version=2, type="fg", executable="demo", app_ver=1, uuid=UUID.replace("-", ""))
    config = app / "appconfig.json"
    config.write_text(json.dumps(cfg))
    executable = app / "demo"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    pack(app, tmp / "apps", 1)
    assert json.loads(config.read_bytes()) == cfg
    executable.write_text("#!/bin/sh\nexit 1\n")
    pack(app, tmp / "conflict", 1)
    cfg["uuid"] = UUID
    config.write_text(json.dumps(cfg))
    pack(app, tmp / "normal", 2)

    for feed in ("apps", "normal"):
        row, = json.loads((tmp / feed / "packages.json").read_bytes())["items"]
        dest = tmp / ("unpacked-" + feed)
        dest.mkdir()
        subprocess.run(["apk", "--no-network", "--allow-untrusted", "extract",
                        "--destination", dest, tmp / feed / row["file"]], check=True)
        payload = json.loads((dest / "app/sample/appconfig.json").read_bytes())
        assert payload["uuid"] == UUID == row["uuid"]
        assert payload == cfg
    print("compact and canonical UUIDs match extracted configuration, unchanged inputs", flush=True)

    display = tmp / "display"
    display.mkdir()
    (display / "sample").write_text("display")
    subprocess.run(["fakeroot", "--", sys.executable, "-c", """
from pathlib import Path
from epntool_pack import package_record, create_feed
p = Path("display")
create_feed(Path("system"), [(package_record(p, "component", 1), p)])
"""], cwd=tmp, env=dict(os.environ, PYTHONPATH=str(TOOLS)), timeout=20, check=True)
    site = tmp / "site"
    doc = parallel(site, [(tmp / "apps", "app"), (tmp / "system", "system")], 2)
    assert [item["scope"] for item in doc["packages"]] == ["app", "system"]
    doc = parallel(tmp / "other", [(tmp / "apps", "app"), (tmp / "conflict", "app")], 1)
    assert len(doc["packages"]) == len(doc["packages"][0]["releases"]) == 1
    print("parallel exports preserved both scopes and rejected conflicting release", flush=True)

    for name, color in (("old", "blue"), ("new", "green")):
        (out / name).mkdir()
        Image.new("RGB", (12, 12), color).save(out / name / "icon.png")
    if "TEST_DIR" in os.environ:
        import shutil
        shutil.copytree(site, out / "site")
        doc = json.loads((out / "site/manifest.json").read_bytes())
        rows = [item["releases"][0]["artifact"] for item in doc["packages"]]
        (out / "checksums").write_text("".join(f'{r["sha256"]}  {r["path"]}\n' for r in rows))
        (out / "run-publication.sh").write_text(f'''#!/bin/sh
set -eu
case "$(pwd -P)" in /tmp/epass-publication-*) ;; *) exit 2 ;; esac
(cd site && sha256sum -c ../checksums)
mkdir unpacked
/rom/usr/bin/apk --no-network --allow-untrusted extract --destination unpacked site/{rows[0]["path"]}
./publication unpacked/app/sample {UUID}
for i in 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    mkdir txn-$i
    (cd txn-$i && ../transactions "$i")
done
echo PASS
''')
    else:
        subprocess.run([Path(os.environ["PUBLICATION_BIN"]).resolve(),
                        tmp / "unpacked-apps/app/sample", UUID], cwd=out, check=True, timeout=10)


def check_sources(tmp):
    buildroot = tmp / "buildroot"
    primary = tmp / "packages/srgnboot"
    legacy = tmp / "srgnboot"
    primary.mkdir(parents=True)
    legacy.mkdir()
    for name in ("sha256.h", "sha256.c"):
        (legacy / name).touch()
    (primary / "sha256.c").touch()
    with patch.dict(os.environ, SRGNBOOT_DIR=""):
        assert srgnboot_source(buildroot) == legacy
        (primary / "sha256.h").touch()
        assert srgnboot_source(buildroot) == primary
    with patch.dict(os.environ, SRGNBOOT_DIR=str(legacy)):
        assert srgnboot_source(buildroot) == legacy
    print("complete packages/srgnboot preferred, incomplete tree falls back to sibling")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        check_sources(tmp)
        exercise(tmp, Path(os.environ.get("TEST_DIR", tmp)).resolve())
