"""Host integration with a production feed and a throwaway NAND installation."""
import json
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
BR = PACKAGE.parents[1]
OUT = BR / "output"
HOST = OUT / "host"
APK_HOST = Path(os.getenv("APK_HOST", HOST / "bin/apk"))
PACK = BR / "board/rhodesisland/epass-next/scripts/package-root.py"


def exercise():
    def rpc(**kw):
        return json.loads(subprocess.check_output(["/test/manager", "manage", json.dumps(kw)]))

    def videos():
        items = json.loads(Path("/run/epass-packages/catalog.json").read_text())["items"]
        return [r for r in items if r["id"]=="video_player"]

    def active():
        return [(r["version"],r["source"]) for r in videos() if r["selected"]]

    def action(verb, corrupt=False, scope="app", error=False, file="epass-video-player-1-r9.eppk", app_id="video_player", **options):
        job = secrets.token_hex(16)
        args = dict(storage="nand", job=job, scope=scope, **options)
        reply = rpc(action="prepare", **args)
        if verb != "remove":
            stage = Path(reply["stage"])
            shutil.copyfile(Path("/repo") / file, stage)
            if corrupt:
                with stage.open("r+b") as f:
                    f.truncate(128)
        assert rpc(action=verb, id=app_id, **args)["pending"]
        for _ in range(150):
            result = rpc(action="poll",job=job)
            if not result.get("pending"):
                assert bool(result["error"]) == (corrupt or error), result
                assert rpc(action=verb,id=app_id,**args) == result
                return result
            time.sleep(.1)
        raise TimeoutError(job)

    subprocess.run(["/test/manager","boot"],check=True)
    assert rpc(action="prepare",job=secrets.token_hex(16),storage="sd")["error"] == 19
    before = active()
    assert before == []
    catalog = json.loads(Path("/run/epass-packages/catalog.json").read_text())
    assert catalog["schema"] == 3 and catalog["firmware"]["platform"] == "srgncity"
    assert catalog["firmware"]["model"] and not {"device_rev","hw_rev","screen"} & catalog["firmware"].keys()
    items = catalog["items"]
    assert all(row["scope"]=="system" for row in items)
    assert {r["id"] for r in items if r["kind"]=="app"}=={"quick_start","wifi_display"}
    assert any(r["package"]=="epass-drm-app" for r in items)
    action("plan", scope="system", error=True)
    action("plan", file="bad-version.eppk", error=True)
    for name in ("unsupported-abi", "unsupported-platform", "old-tag"):
        assert action("install", file=name+".eppk", error=True)["error"] == 93
        assert not active()
    planned = action("plan")
    assert planned["app_ver"]=="1" and planned["version"]=="1-r9"
    assert active() == before
    assert not Path("/overlay/packages/lib/apk/db/installed").exists()
    action("install", file="multi.eppk")
    assert active() == [("1-r7","nand")]
    assert videos()[0]["compatibility"]["abi"] == [1,3]
    action("remove")
    action("install",corrupt=True)
    assert active() == before
    action("install")
    assert active() == [("1-r9","nand")]
    app = Path("/overlay/packages/app/video_player")
    cfg = json.loads((app/"appconfig.json").read_text())
    row, = videos()
    assert not Path("/overlay/packages/meta").exists()
    assert row["scope"] == "app" and row["app_ver"] == str(cfg["app_ver"])
    assert "screens" not in row and "screens" not in cfg
    for key in ("uuid", "name", "description", "type", "icon", "extensions"):
        assert row[key] == cfg[key], (key, row)
    assert row["entry"] == cfg["executable"]["file"]
    thumb = Path("/run/epass-packages/icons") / row["iconVersion"]
    assert hashlib.sha256(thumb.read_bytes()).hexdigest() == row["iconVersion"]
    older = "epass-video-player-1-r1.eppk"
    assert action("plan", file=older)["downgrade"]
    assert action("install", file=older, error=True)["error"] == 114
    assert active()==[("1-r9","nand")]
    action("install", file=older, allowDowngrade=True, fromVersion="1-r8", error=True)
    assert active()==[("1-r9","nand")]
    action("install", file=older, allowDowngrade=True, fromVersion="1-r9", targetVersion="1-r1")
    assert active()==[("1-r1","nand")]
    action("install")
    (app/"icon.png").unlink()
    subprocess.run(["/test/manager","refresh"],check=True)
    assert active() == before
    action("repair")
    assert active() == [("1-r9","nand")]
    (app/"appconfig.json").unlink()
    subprocess.run(["/test/manager","refresh"],check=True)
    assert videos()[0]["state"] == "repair" and not active()
    action("repair")
    assert active() == [("1-r9","nand")]
    (app/"appconfig.json").unlink()
    action("remove")
    assert videos() == []
    system = dict(scope="system", app_id="wifi_display", file="epass-wifi-display-1-r0.eppk")
    assert action("plan", **system)["downgrade"]
    assert action("install", **system, error=True)["error"] == 114
    action("install", **system, allowDowngrade=True, fromVersion="1-r4", targetVersion="1-r0")
    def display_source():
        rows = json.loads(Path("/run/epass-packages/catalog.json").read_text())["items"]
        return [r["source"] for r in rows if r["id"]=="wifi_display" and r["selected"]]
    subprocess.run(["/test/manager","boot"],check=True)
    assert display_source()==["nand"]
    action("remove", **system)
    assert display_source()==["rom"]


@unittest.skipUnless(shutil.which("bwrap") and (HOST/"bin/apk").exists(), "build the host SDK first")
class PackageTest(unittest.TestCase):
    def test_generated_catalog_matches_payloads(self):
        images = OUT/"images"
        with tarfile.open(images/"rootfs.tar") as archive:
            rom = json.load(archive.extractfile("./usr/share/epass/packages.json"))["items"]
        for group in ("apps","packages"):
            directory = images/group
            rows = json.loads((directory/"packages.json").read_bytes())["items"]
            for row in rows:
                with self.subTest(package=row["package"]):
                    path = directory/row["file"]
                    header = json.loads(subprocess.check_output([
                        HOST/"bin/apk","--no-network","--allow-untrusted","adbdump","--format","json",path]))
                    info = header["info"]
                    self.assertEqual(info["name"],row["package"])
                    self.assertEqual(info["version"],row["version"])
                    self.assertEqual(info["description"],row["description"])
                    self.assertEqual(info["tags"], ["epass-platform-srgncity"])
                    self.assertEqual(row["compatibility"], dict(platforms=["srgncity"], arch=["riscv64"], abi=[1]))
                    sub = "app" if row["kind"]=="app" else "components"
                    prefix = sub + "/" + row["id"]
                    paths = {p.get("name","") for p in header["paths"]}
                    self.assertIn(prefix,paths)
                    self.assertTrue(all(d in ("",sub,prefix) or d.startswith(prefix+"/") for d in paths))
                    if group=="packages":
                        self.assertIn({k:v for k,v in row.items() if k not in ("file","sha256","bytes")},rom)
                    if row["kind"]=="app":
                        cfg = json.loads((OUT/"target/app"/row["id"]/"appconfig.json").read_bytes())
                        self.assertEqual(row["name"],cfg["name"])
                        self.assertEqual(row["description"],cfg.get("description") or "(无描述)")
                        self.assertEqual(row["app_ver"],str(cfg["app_ver"]))
                        self.assertTrue(row["version"].startswith(row["app_ver"]+"-r"))

    def test_feed(self):
        srgnboot = Path(subprocess.check_output(
            [sys.executable, PACKAGE / "tests/installer_sources.py"], text=True).strip())
        with tempfile.TemporaryDirectory(dir="/var/tmp") as work:
            work = Path(work)
            for d in ("data","run","test","rom"):
                (work/d).mkdir()
            subprocess.run(["cc","-Wall","-Wextra","-Werror","-Os",
                            "-I",srgnboot,"-I",BR/"package/epass-operators/src",
                            srgnboot/"sha256.c",BR/"package/epass-operators/src/thumbnail.c",
                            *sorted((PACKAGE/"src").glob("*.c")),"-ljansson","-lpng","-ljpeg","-o",work/"test/manager"],check=True)
            with tarfile.open(OUT/"images/rootfs.tar") as t:
                t.extractall(work/"rom",members=[m for m in t if m.name.startswith(
                    ("./usr/lib/epass/", "./usr/share/epass/", "./usr/bin/apk"))],filter="data")
            env = dict(os.environ,BINARIES_DIR=str(OUT/"images"),PATH=str(HOST/"bin")+":"+os.environ["PATH"])
            subprocess.run([HOST/"bin/epntool", "package", "pack", OUT/"target/app/video_player",
                            "--feed", "repo", "--revision", "9"], cwd=work, env=env, check=True)
            subprocess.run(["fakeroot","--",PACK,OUT/"target/app/video_player","--app-feed",work/"repo",
                            "--revision","1"],env=env,check=True)
            rom_file = work/"rom/usr/share/epass/packages.json"
            rom = json.loads(rom_file.read_bytes())
            next(r for r in rom["items"] if r["id"]=="wifi_display")["version"]="1-r4"
            rom_file.write_text(json.dumps(rom))
            subprocess.run(["fakeroot","--",PACK,OUT/"target/app/wifi_display","--app-feed",work/"repo",
                            "--revision","0"],env=env,check=True)
            app = work/"custom/video_player"
            shutil.copytree(OUT/"target/app/video_player", app)
            source = json.loads((app/"appconfig.json").read_bytes())
            for name, abis, platforms in [
                ("unsupported-abi", [2,3], ["srgncity"]),
                ("unsupported-platform", [1], ["testcity"]),
                ("multi", [1,3], ["srgncity","testcity"]),
            ]:
                config = dict(source, compatibility=dict(abi=abis, platforms=platforms))
                (app/"appconfig.json").write_text(json.dumps(config))
                subprocess.run(["fakeroot","--",PACK,app,"--app-feed",work/"repo","--revision","7"],env=env,check=True)
                (work/"repo/epass-video-player-1-r7.eppk").rename(work/"repo"/(name+".eppk"))
            for abi in (1, 2, 3, 4):
                root = work/f"abi-{abi}"
                root.mkdir()
                platform = work/f"epass-platform-{abi}-r0.eppk"
                subprocess.run([HOST/"bin/apk", "mkpkg", "-I", "arch:riscv64", "-I", "name:epass-platform",
                                "-I", f"version:{abi}-r0", "-I", f"provides:epass-abi={abi}", "-o", platform], check=True)
                result = subprocess.run([HOST/"bin/apk", "--usermode", "--root", root, "--arch", "riscv64",
                                         "--no-network", "--repositories-file", "/dev/null", "--allow-untrusted",
                                         "add", "--initdb", "--no-scripts", platform, work/"repo/multi.eppk"],
                                         capture_output=True)
                self.assertEqual(result.returncode==0, abi in (1,3), result.stderr)
            bad = work/"bad/app/video_player"
            shutil.copytree(OUT/"target/app/video_player",bad)
            subprocess.run(["fakeroot","--","apk","mkpkg","-I","arch:riscv64","-I","name:epass-video-player",
                            "-I","version:9-r0","-I","depends:epass-abi=1","-F",work/"bad",
                            "-o",work/"repo/bad-version.eppk"],env=env,check=True)
            subprocess.run(["fakeroot","--","apk","mkpkg","-I","arch:riscv64","-I","name:epass-video-player",
                            "-I","version:1-r1","-I","depends:epass-abi=1","-I","tags:epass-board-n0.5",
                            "-F",work/"bad","-o",work/"repo/old-tag.eppk"],env=env,check=True)
            cmd = ["bwrap","--unshare-user","--uid","0","--gid","0","--unshare-pid","--unshare-net",
                   "--dev","/dev","--proc","/proc","--ro-bind","/usr","/usr","--ro-bind","/etc","/etc",
                   "--symlink","usr/bin","/bin","--symlink","usr/lib","/lib","--symlink","usr/lib64","/lib64",
                   "--ro-bind",HOST,HOST,"--ro-bind",work/"rom","/rom","--ro-bind",APK_HOST,"/rom/usr/bin/apk",
                   "--ro-bind",work/"repo","/repo","--ro-bind",work/"test","/test","--bind",work/"data","/overlay",
                   "--bind",work/"run","/run","--symlink","/run","/var/run","--tmpfs","/tmp",
                   "--ro-bind",Path(__file__).resolve(),"/integration/package/tests/host/check.py","/usr/bin/python3","-B","/integration/package/tests/host/check.py","guest"]
            result = subprocess.run(cmd,timeout=90)
            log = work/"run/epass-packages/jobs.log"
            self.assertEqual(result.returncode,0,log.read_text() if log.exists() else "no jobs")


if __name__ == "__main__":
    if sys.argv[1:]==["guest"]:
        exercise()
    else:
        unittest.main()
