import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool
from epntool_pack import package_record
import epntool_packages as packages


class RetiredTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("busybox"), "requires BusyBox ash")
    def test_export_checks_both_commands_and_download(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(packages, "UsbSession") as session:
            overlay = Path(tmp)
            retired = overlay / "system/retired"
            output = overlay / "saved.tar.gz"

            def command(cmd):
                script = cmd.replace("/overlay", tmp)
                if fault in ("tar", "gzip"):
                    script = f"{fault}() {{ return 1; }}\n" + script
                try:
                    return subprocess.check_output(["busybox", "ash", "-c", script], text=True)
                except subprocess.CalledProcessError as exc:
                    raise RuntimeError(cmd) from exc

            def download(path, target):
                if fault == "usb":
                    raise OSError("disconnected")
                if fault == "digest":
                    target.write_bytes(b"partial")
                else:
                    shutil.copyfile(overlay / Path(path).name, target)

            session.command.side_effect = command
            session.client.file_get.side_effect = download
            for name in ("legacy", "pending.aB012z", "a" * 64 + ".123456"):
                source = retired / name / ".hidden"
                source.parent.mkdir(parents=True)
                source.write_bytes(b"keep")
                args = epntool.parser().parse_args(["package", "export-retired", name, "--output", str(output)])
                for fault in ("tar", "gzip", "usb", "digest", None):
                    with self.subTest(name=name, fault=fault):
                        if fault:
                            with self.assertRaises((RuntimeError, OSError)):
                                packages.retired(session, args)
                            self.assertFalse(output.exists())
                        else:
                            packages.retired(session, args)
                            with tarfile.open(output, "r:gz") as archive:
                                self.assertEqual(archive.extractfile(name + "/.hidden").read(), b"keep")
                            output.unlink()
                        self.assertEqual(source.read_bytes(), b"keep")
                        self.assertFalse(list(overlay.glob(".export-*")))

    def test_interrupted_layer(self):
        with patch.object(packages, "UsbSession") as session:
            for item in ("pending", "pending.xyz", "pending.123456/..", "pending.12345;"):
                args = epntool.parser().parse_args(["package", "remove-retired", item, "--confirm"])
                with self.assertRaises(ValueError):
                    packages.retired(session, args)
            session.command.assert_not_called()
            item = "pending.aB012z"
            args = epntool.parser().parse_args(["package", "remove-retired", item])
            with self.assertRaisesRegex(ValueError, "--confirm"):
                packages.retired(session, args)
            args.confirm = True
            packages.retired(session, args)
            session.command.assert_called_with("rm -r /overlay/system/retired/" + item + " && sync")


class StandaloneAppTest(unittest.TestCase):
    def test_usb_mode_is_optional_and_validated_on_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "usb_demo"
            app.mkdir()
            (app / "run").touch(mode=0o755)
            config = dict(version=2, executable={"file": "run"}, app_ver=1,
                          uuid="aa35c554-b7b5-47e5-b5ed-bd24f4ecdf46", type="fg")
            mode = dict(id="demo_2", name="示例", description="测试模式", exclusive=True,
                        requires_host=True, remember=False)

            def record(**updates):
                (app / "appconfig.json").write_text(json.dumps({**config, **updates}))
                return package_record(app, "app", 0)

            # Registry data lives only in the selected manifest. No feed format change.
            self.assertEqual(record(), record(usb_mode=mode))
            self.assertFalse(record(type="bg", usb_mode=dict(mode, hide_from_apps=True,
                                                              requires_bmc_hci=True))["sd"])
            for field, bad in (("id", "epass"), ("id", "x" * 32), ("id", "1demo"), ("id", "a/b"),
                               ("name", "蓝" * 14), ("name", "x\ny"), ("description", ""),
                               ("exclusive", 1), ("requires_host", False), ("remember", True),
                               ("hide_from_apps", "yes"), ("requires_bmc_hci", 0)):
                with self.subTest(field=field, value=bad), self.assertRaisesRegex(ValueError, "usb_mode"):
                    record(usb_mode={**mode, field: bad})
            for invalid in (None, [], {}, {k: v for k, v in mode.items() if k != "remember"}):
                with self.assertRaisesRegex(ValueError, "usb_mode"):
                    record(usb_mode=invalid)
            with self.assertRaisesRegex(ValueError, "usb_mode"):
                record(type="fg_ext", usb_mode=mode)

    def test_install_file_and_feed_outside_buildroot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(epntool, "buildroot", side_effect=AssertionError):
            feed = Path(tmp)
            package = feed / "epass-demo-1-r0.eppk"
            package.write_bytes(b"demo")
            row = dict(id="demo", package="epass-demo", file=package.name,
                       sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
                       compatibility=dict(platforms=["srgncity"], arch=["riscv64"], abi=[1]))
            (feed / "packages.json").write_text(json.dumps(dict(schema=3, platform="srgncity", arch="riscv64", abi=1, items=[row])))
            for argv in ([str(package)], ["demo", "--feed", tmp]):
                with self.subTest(argv=argv), patch.object(packages, "UsbSession") as usb, patch.object(packages, "catalog"):
                    client = usb.return_value.__enter__.return_value.client
                    job = "a"*32
                    stage = f"/overlay/persist/packages/jobs/{job}/image.eppk"
                    client.package_command.side_effect = [json.dumps(dict(stage=stage)), b'{}', b'{"pending":false}']
                    with patch.object(packages.secrets, "token_hex", return_value=job):
                        epntool.main(["package", "install", *argv, "--scope", "app"])
                    client.file_put.assert_called_once_with(package, stage, desire_storage="nand")
                    calls = [json.loads(call.args[0]) for call in client.package_command.call_args_list]
                    self.assertEqual([c["action"] for c in calls], ["prepare", "install", "poll"])
                    self.assertEqual(calls[1]["scope"], "app")
                    self.assertEqual(len({c["job"] for c in calls}), 1)


    def test_sd_stage_matches_job_and_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "app.eppk"
            package.write_bytes(b"demo")
            job = "b"*32
            sd = f"/sd/.epass/packages/.jobs/{job}/image.eppk"
            for mode in ("success", "legacy", "wrong-job", "interrupted", "missing", "full"):
                with self.subTest(mode=mode), patch.object(packages, "UsbSession") as usb, \
                     patch.object(packages.secrets, "token_hex", return_value=job), \
                     patch.object(packages, "catalog", return_value=dict(sdMount=0 if mode=="missing" else 2**32, sdBoot="boot")):
                    client = usb.return_value.__enter__.return_value.client
                    stage = {"legacy": f"/overlay/persist/packages/jobs/{job}/image.eppk",
                             "wrong-job": sd.replace(job, "a"*32)}.get(mode, sd)
                    reply = dict(error=28) if mode=="full" else dict(stage=stage)
                    client.package_command.side_effect = [json.dumps(reply), b'{}', b'{"pending":false}']
                    if mode=="interrupted":
                        client.file_put.side_effect = OSError("upload failed")
                    args = epntool.parser().parse_args(["package", "install", str(package), "--storage", "sd"])
                    if mode=="success":
                        packages.use_feed(args, None, None)
                    else:
                        message = {"full": "SD 卡空间不足", "missing": "无法确认", "interrupted": "upload failed"}
                        with self.assertRaisesRegex((OSError, RuntimeError), message.get(mode, "更新设备固件")):
                            packages.use_feed(args, None, None)
                    calls = [json.loads(c.args[0]) for c in client.package_command.call_args_list]
                    if mode in ("success","interrupted"):
                        client.file_put.assert_called_once_with(package, sd, desire_storage="sd")
                    else:
                        client.file_put.assert_not_called()
                    if mode=="missing":
                        self.assertEqual(calls, [])
                        continue
                    self.assertEqual((calls[0]["bytes"],calls[0]["mount"],calls[0]["boot"]), (4,2**32,"boot"))
                    after = ["install", "poll"] if mode=="success" else [] if mode=="full" else ["discard"]
                    self.assertEqual([c["action"] for c in calls], ["prepare", *after])


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = Path(tmp.name)
        feed = self.images / "packages"
        feed.mkdir()

        def emit(path, data):
            path.write_bytes(data)
            return dict(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))

        def manifest(path, value):
            return emit(path, json.dumps(value).encode())

        def package(name):
            file = f"epass-{name}-1-r0.eppk"
            return dict(id=name, package=f"epass-{name}", file=file, version="1-r0",
                        compatibility=dict(platforms=["srgncity"], arch=["riscv64"], abi=[1]), **emit(feed/file, name.encode()))

        metadata = manifest(feed/"packages.json", dict(schema=3,platform="srgncity", arch="riscv64", abi=1,
                           platform_package=package("platform"), items=[package("player"), package("drm-app")]))
        identity = "a" * 64
        files = {name: dict(emit(self.images / name, name.encode()), ota_target=target, rootfs_id=identity)
                 for name, target in [("boot.itb", "boot"), ("rootfs.ubi", "rootfs")]}
        manifest(self.images/"release-manifest.json",
                 dict(board="epass-next", platform="srgncity", default_ota_targets=["boot", "rootfs"],
                      packages=dict(metadata, abi=1, rootfs_id=identity), artifacts=files))
        (self.images/"ch32-touch.bin").write_bytes(b"component")
        self.archive = self.images/"release.zip"
        packages.bundle(self.images, self.archive)

    def test_only_images_and_catalogs_are_bundled(self):
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(sorted(archive.namelist()), ["boot.itb", "packages/packages.json", "release-manifest.json", "rootfs.ubi"])
            _, versions = packages.release_catalog(archive)
            self.assertEqual([r["package"] for r in versions], ["epass-player", "epass-drm-app"])
            self.assertEqual(archive.read("packages/packages.json"), (self.images/"packages/packages.json").read_bytes())
        for path in (self.images/"packages").glob("*.eppk"):
            path.unlink()
        packages.bundle(self.images, self.images/"without-feed.zip")

    def test_zip_is_read_only(self):
        with patch.object(packages, "UsbSession") as usb:
            for op in ("plan", "install", "upgrade", "repair"):
                args = epntool.parser().parse_args(["package", op, "player", "--feed", str(self.archive)])
                with self.assertRaisesRegex(ValueError, "独立 .eppk"):
                    packages.dispatch(args, self.images)
            usb.assert_not_called()
            args = epntool.parser().parse_args(["package", "check", "--feed", str(self.archive)])
            device = dict(abi=1, firmware={"model":"Arbitrary Name","platform":"srgncity","arch":"riscv64"},
                          items=[dict(scope="system", package="epass-player", version="0-r0", selected=True)])
            with patch.object(packages, "catalog", return_value=device), \
                 patch.object(packages.subprocess, "check_output", return_value=">"), patch("builtins.print") as out:
                packages.dispatch(args, self.images)
            row, = json.loads(out.call_args.args[0])["items"]
            self.assertEqual((row["current"], row["version"]), ("0-r0", "1-r0"))

    def test_damaged_payloads_refused_before_usb(self):
        for name in ("release-manifest.json", "packages/packages.json"):
            with self.subTest(name=name):
                bad = self.images/"bad.zip"
                with zipfile.ZipFile(self.archive) as archive, zipfile.ZipFile(bad, "w") as broken:
                    for item in archive.namelist():
                        broken.writestr(item, b"broken" if item == name else archive.read(item))
                args = epntool.parser().parse_args(["package","check","--feed",str(bad)])
                with patch.object(packages,"UsbSession") as usb, self.assertRaises(ValueError):
                    packages.dispatch(args,self.images)
                usb.assert_not_called()

    def test_do_not_overwrite_or_export_unverified_images(self):
        with self.assertRaises(ValueError):
            packages.bundle(self.images, self.archive)
        (self.images/"boot.itb").write_bytes(b"changed")
        output = self.images/"second.zip"
        with self.assertRaises(ValueError):
            packages.bundle(self.images,output)
        self.assertFalse(output.exists())
