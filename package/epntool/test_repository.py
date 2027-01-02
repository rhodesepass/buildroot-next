import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool_repository as repo
from epntool_compat import compatibility, dependencies, matches
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "flasher/tests"))
from firmware_fixtures import esp_firmware, large_partition_table


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.feed = self.root / "feed"
        self.feed.mkdir()
        self.output = self.root / "site"
        self.args = types.SimpleNamespace(output=self.output, channel="stable", feed=self.feed,
                                          scope="system", release=None)

    def add(self, version, data):
        f = self.feed / f"epass-display-{version}.eppk"
        f.write_bytes(data)
        item = dict(id="display", package="epass-display", kind="component",
                    compatibility=dict(platforms=["srgncity"],arch=["riscv64"],abi=[1]),
                    version=version, name="远程显示服务", file=f.name,
                    bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        (self.feed/"packages.json").write_text(json.dumps({"schema":3,"platform":"srgncity","arch":"riscv64","abi":1,"items":[item]}))
        with patch.object(repo, "verify_package"):
            repo.export(self.args, self.root)
        return json.loads((self.output/"manifest.json").read_bytes())

    def test_history_is_numeric_immutable_and_channel_specific(self):
        self.add("1-r2", b"test2")
        self.add("1-r10", b"test10")
        manifest = self.add("1-r2", b"test2")
        entries = manifest["packages"][0]["releases"]
        self.assertEqual([x["version"] for x in entries], ["1-r10","1-r2"])
        self.assertEqual((self.output/entries[0]["artifact"]["path"]).read_bytes(),b"test10")
        with self.assertRaises(ValueError):
            self.add("1-r2", b"different")
        self.args.channel = "nightly"
        with self.assertRaises(ValueError):
            self.add("1-r3", b"test3")
        self.assertEqual(manifest,json.loads((self.output/"manifest.json").read_bytes()))

    def test_changelog_is_scoped_and_preserved(self):
        path = self.root / "changes.md"
        path.write_text("第一行\n- 第二行\n")
        self.args.changelog = [f"epass-display={path}"]
        doc = self.add("1-r1", b"first")
        self.assertEqual(doc["packages"][0]["releases"][0]["changelog"], "第一行\n- 第二行")
        self.args.changelog = None
        self.assertEqual(self.add("1-r1", b"first"), doc)
        for key, text in [("firmware", "错配"), ("epass-display", " "), ("epass-display", "长"*4097)]:
            path.write_text(text)
            self.args.changelog = [f"{key}={path}"]
            with self.assertRaises(ValueError):
                self.add("1-r2", b"next")
        self.assertEqual(json.loads((self.output/"manifest.json").read_bytes()), doc)

    def test_invalid_scope(self):
        self.args.scope = "app"
        with self.assertRaises(ValueError):
            self.add("1-r2", b"test2")
        self.assertFalse((self.output/"manifest.json").exists())

    def test_variants_and_abi_gaps(self):
        def spec(platforms, abis):
            return compatibility(dict(platforms=platforms, arch=["riscv64"], abi=abis))
        first = spec(["srgncity", "testcity"], [3,1])
        self.assertEqual(dependencies(first), ["epass-abi>=1","epass-abi<=3","!epass-abi=2"])
        self.assertTrue(matches(first, "testcity", "riscv64", 3))
        for args in [("thirdcity","riscv64",1), ("srgncity","riscv64",2),
                     ("srgncity","armhf",1)]:
            self.assertFalse(matches(first, *args))
        versions = []
        def add(target):
            repo.add_version(versions, dict(version="1-r0", compatibility=target), repo.apk_order)
        add(first)
        add(first)
        add(spec(["thirdcity"], [1]))
        add(spec(["srgncity"], [2]))
        self.assertEqual(len(versions), 3)
        with self.assertRaises(ValueError):
            add(spec(["testcity"], [1]))
        for values in ([], [0], [1,1], [True], [1,9999]):
            with self.assertRaises(ValueError):
                spec(["srgncity"], values)

    def test_old_schema_and_screen_constraints_rejected(self):
        self.output.mkdir()
        (self.output / "manifest.json").write_text('{"schema":2,"channel":"stable"}')
        with self.assertRaises(ValueError):
            self.add("1-r1", b"old")
        with self.assertRaises(ValueError):
            compatibility(dict(boards=["n0.5"], arch=["riscv64"], abi=[1], screens=["720x1280"]))

    def test_firmware_history(self):
        archive = self.root/"system.zip"
        self.args.feed, self.args.scope = archive,None
        def emit(version, bad=False, extra=False, marker=b"", declared=None):
            app = esp_firmware(marker=marker)
            catalog = b'{"schema":3,"platform":"srgncity","arch":"riscv64","abi":1,"platform_package":{},"items":[]}'
            header = {"board":"epass-next","platform":"srgncity", "packages":{"sha256":hashlib.sha256(catalog).hexdigest(),
                       "abi":1,"rootfs":"x","rootfs_id":"a"*64},"artifacts":{"esp/epass_bmc.bin":{
                       "ota_target":"bmc","bytes":len(app),"sha256":hashlib.sha256(app).hexdigest()}}}
            header["default_ota_targets"] = ["boot", "rootfs"]
            with zipfile.ZipFile(archive,"w") as z:
                for name, target in (("boot.itb", "boot"), ("rootfs.ubi", "rootfs")):
                    content = name.encode()
                    header["artifacts"][name] = dict(
                        ota_target=target, bytes=len(content), rootfs_id="a" * 64,
                        sha256=hashlib.sha256(content).hexdigest())
                    z.writestr(name, content)
                if declared is not None:
                    table=large_partition_table()
                    header["esp_firmware"]=declared
                    header["artifacts"]["esp/partition-table.bin"]=dict(bytes=len(table),sha256=hashlib.sha256(table).hexdigest())
                    z.writestr("esp/partition-table.bin",table)
                z.writestr("release-manifest.json",json.dumps(header))
                z.writestr("packages/packages.json",catalog)
                z.writestr("esp/epass_bmc.bin",b"bad" if bad else app)
                if extra:
                    z.writestr("packages/epass-display-1-r0.eppk", b"duplicate")
            self.args.release = version
            repo.export(self.args,self.root)
        emit("1.9")
        notes = self.root / "firmware.md"
        notes.write_text("升级 BMC 分区")
        self.args.changelog = [f"firmware={notes}"]
        emit("1.10")
        self.args.changelog = None
        with self.assertRaises(ValueError):
            emit("2",True)
        with self.assertRaisesRegex(ValueError, "eppk"):
            emit("2", extra=True)
        history=json.loads((self.output/"manifest.json").read_bytes())["firmware"]
        self.assertEqual([r["version"] for r in history],["1.10","1.9"])
        self.assertEqual(history[0]["changelog"], "升级 BMC 分区")
        self.assertNotIn("changelog", history[1])
        self.assertTrue(all(set(r["targets"])=={"boot","rootfs","bmc"} for r in history))
        self.assertTrue(all("bmc_layout" not in r and "bmc_bytes" not in r for r in history))
        fields = dict(bmc_layout=2,bmc_bytes=len(esp_firmware(marker=b"EPN-LAY2")))
        for marker, declaration in ((b"EPN-MIG2",fields), (b"",fields), (b"EPN-LAY2",{}),
                                    (b"EPN-LAY2",dict(fields,bmc_bytes=1)),(b"EPN-LAY2",None)):
            with self.assertRaises(ValueError):
                emit("2",marker=marker,declared=declaration)
        emit("2",marker=b"EPN-LAY2",declared=fields)
        last=json.loads((self.output/"manifest.json").read_bytes())["firmware"][0]
        self.assertEqual({k:last[k] for k in fields},fields)
