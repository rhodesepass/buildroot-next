import hashlib
import errno
import json
import os
from pathlib import Path
import subprocess
import struct
import tempfile
import unittest
import zlib
import time
import uuid

from PIL import Image


PACKAGE = Path(__file__).resolve().parents[1]
SHA = PACKAGE.parents[2] / "packages/srgnboot"
if not SHA.is_dir():
    SHA = PACKAGE.parents[2] / "srgnboot"


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        work = Path(self.temp.name)
        self.nand, self.sd, self.cache, self.dispimg = (work / name for name in ("nand", "sd", "cache", "dispimg"))
        self.mountinfo = work / "mountinfo"
        self.nand.mkdir()
        self.sd.mkdir()
        self.dispimg.mkdir()
        self.mountinfo.write_text("")
        self.exe = work / "epass-operators"
        defines = {"NAND_ASSETS": self.nand, "SD_ASSETS": self.sd, "MOUNTINFO": self.mountinfo,
                   "OPERATOR_CACHE": self.cache, "DISPIMG_DIR": self.dispimg}
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-DLEASE_SECONDS=3", "-I", SHA,
                        *(f'-D{k}="{v}"' for k, v in defines.items()), PACKAGE / "src/catalog.c",
                        PACKAGE / "src/package.c", PACKAGE / "src/thumbnail.c", SHA / "sha256.c", "-ljansson", "-ljpeg", "-lpng",
                        "-o", self.exe], check=True)

    def query(self, op, path):
        result = subprocess.run([self.exe, op, path], check=True, stdout=subprocess.PIPE, timeout=8)
        return Path(result.stdout.decode())

    def manage(self, action, **kwargs):
        result = subprocess.run([self.exe, "manage", json.dumps(dict(action=action, **kwargs))],
                                capture_output=True, text=True, check=True, timeout=10)
        return json.loads(result.stdout)

    def staged(self, batch, uuid, payload=b"test video", storage="nand"):
        paths = self.manage("prepare", batch=batch, uuid=uuid, storage=storage)
        root, prefix = (self.sd, "/sd/assets") if storage == "sd" else (self.nand, "/assets")
        stage = root / Path(paths["stage"]).relative_to(prefix)
        (stage / "media").mkdir()
        contents = {"epconfig.json": json.dumps({"version": 3, "uuid": uuid, "name": uuid,
            "loop": {"file": "media/loop.mp4"}}).encode(), "media/loop.mp4": payload}
        for path, data in contents.items():
            (stage / path).write_bytes(data)
        manifest = {"files": [{"path": k, "size": len(v), "sha256": hashlib.sha256(v).hexdigest()}
                              for k, v in contents.items()]}
        (root / Path(paths["manifest"]).relative_to(prefix)).write_text(json.dumps(manifest))
        return stage

    def wait_job(self, action, job, **args):
        self.assertEqual(self.manage(action, job=job, **args), {"job": job})
        for _ in range(100):
            result = self.manage("poll", job=job)
            if not result["pending"]:
                self.assertEqual(result["error"], 0)
                return result["result"]
            time.sleep(.03)
        self.fail("operator job timed out")

    def test_recover_overwrite(self):
        batch = 'cd' * 16
        name = str(uuid.uuid4())
        dest = self.nand / name
        stage = self.nand / ('.epass-operators-' + batch)
        backup = stage / '.original'
        backup.mkdir(parents=True)
        (backup / 'old').write_bytes(b'only copy')
        target = stage / '.target'
        target.write_text(json.dumps(dict(name=name, uuid=name)))
        dest.mkdir()

        def refused():
            for _ in range(2):
                result = subprocess.run([self.exe, 'init'], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((backup / 'old').read_bytes(), b'only copy')

        refused()
        dest.rmdir()
        dest.symlink_to(backup)
        refused()
        dest.unlink()
        dest.mkdir()
        contents = {'epconfig.json': json.dumps(dict(version=3, uuid=name, loop=dict(file='video'))).encode(),
                    'video': b'new video'}
        (stage / 'manifest.json').write_text(json.dumps(dict(files=[
            dict(path=k, size=len(v), sha256=hashlib.sha256(v).hexdigest())
            for k, v in contents.items()])))
        refused()
        (dest / 'epconfig.json').write_bytes(contents['epconfig.json'])
        (dest / 'video').write_bytes(b'bad video')
        refused()
        (dest / 'video').write_bytes(contents['video'])
        for metadata in ('broken', json.dumps(dict(name=name)),
                         json.dumps(dict(name=name, uuid=str(uuid.uuid4())))):
            target.write_text(metadata)
            refused()
        target.write_text(json.dumps(dict(name=name, uuid=name)))
        subprocess.run([self.exe, 'init'], check=True)
        self.assertFalse(stage.exists())
        self.assertEqual((dest / 'video').read_bytes(), contents['video'])

    def test_restore_missing(self):
        stage = self.nand / ('.epass-operators-' + 'ca' * 16)
        backup = stage / '.original'
        backup.mkdir(parents=True)
        (backup / 'old').write_bytes(b'only copy')
        (stage / '.target').write_text(json.dumps(dict(name='saved')))
        subprocess.run([self.exe, 'init'], check=True)
        self.assertFalse(stage.exists())
        self.assertEqual((self.nand / 'saved/old').read_bytes(), b'only copy')

    def test_whole_packages_and_single_index_publication(self):
        subprocess.run([self.exe, "init"], check=True)
        index = self.cache / "catalog.json"
        inode = index.stat().st_ino
        batch = "12" * 16
        one, two = str(uuid.uuid4()), str(uuid.uuid4())
        self.manage("begin", batch=batch)
        for i, name in enumerate((two, one)):
            self.staged(batch, name)
            job = ("%02x" % (32+i)) * 16
            self.wait_job("commit", job, batch=batch)
            self.assertEqual(self.manage("commit", batch=batch, job=job), {"job": job})
            self.assertEqual(index.stat().st_ino, inode)
            self.assertEqual((self.nand / name / "media/loop.mp4").read_bytes(), b"test video")
        self.manage("end", batch=batch)
        self.assertNotEqual(index.stat().st_ino, inode)
        items = json.loads(index.read_bytes())["items"]
        self.assertEqual([i["uuid"] for i in items], sorted([one,two]))
        self.assertEqual(items[0]["config"]["loop"], {"file": "media/loop.mp4"})
        manifest = Path(self.wait_job("export", "77"*16, storage="nand", dirName=one)["manifest"])
        meta = {f["path"]: f for f in json.loads(manifest.read_bytes())["files"]}
        self.assertEqual(next(i["bytes"] for i in items if i["uuid"] == one),
                         sum(f["size"] for f in meta.values()))
        self.assertEqual(meta["media/loop.mp4"]["sha256"], hashlib.sha256(b"test video").hexdigest())
        with self.assertRaises(subprocess.CalledProcessError) as mismatch:
            self.manage("delete", storage="nand", dirName=two, uuid=one)
        self.assertEqual(mismatch.exception.returncode, errno.ESTALE)
        self.assertTrue((self.nand / two / "media/loop.mp4").is_file())
        self.assertEqual(json.loads(index.read_bytes())["items"], items)
        self.manage("delete", storage="nand", dirName=two, uuid=two.upper())
        self.assertFalse((self.nand / two).exists())
        self.assertEqual([i["uuid"] for i in json.loads(index.read_bytes())["items"]], [one])
        (self.nand / one).rename(self.nand / "folder")
        self.manage("rescan", storage="nand")
        self.manage("begin", batch=batch)
        self.staged(batch, one, b"updated")
        self.manage("commit", batch=batch)
        self.manage("end", batch=batch)
        self.assertEqual((self.nand / "folder/media/loop.mp4").read_bytes(), b"updated")

    def mount_card(self):
        self.mountinfo.write_text("20 1 179:1 / /sd rw - vfat /dev/mmcblk0p1 rw\n")
        subprocess.run([self.exe, "init"], check=True)

    def test_sd_batch_rejects_replacement_between_commits_and_preserves_both_cards(self):
        self.mount_card()
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        batch = "ab" * 16
        self.manage("begin", batch=batch)
        self.staged(batch, first, storage="sd")
        self.manage("commit", batch=batch)
        saved = self.sd.with_name("previous")
        self.sd.rename(saved)
        self.sd.mkdir()
        old = self.sd / second
        old.mkdir()
        (old / "epconfig.json").write_text(json.dumps(dict(uuid=second, version=3, loop=dict(file="clip"))))
        (old / "clip").write_bytes(b"preserve")
        subprocess.run([self.exe, "sdchange"], check=True)
        self.manage("begin", batch=batch)
        with self.assertRaises(subprocess.CalledProcessError) as stale:
            self.staged(batch, second, storage="sd")
        self.assertEqual(stale.exception.returncode, errno.ESTALE)
        self.manage("end", batch=batch)
        self.assertEqual((saved / first / "media/loop.mp4").read_bytes(), b"test video")
        self.assertEqual((old / "clip").read_bytes(), b"preserve")
        self.assertFalse(list(self.sd.glob(".epass-operators-*")))
        # Explicitly selecting the new card in a new batch allows multiple commits.
        batch = "cd" * 16
        self.manage("begin", batch=batch)
        for name in (first, second):
            self.staged(batch, name, b"new", "sd")
            self.manage("commit", batch=batch)
        self.manage("end", batch=batch)
        for name in (first, second):
            self.assertEqual((self.sd / name / "media/loop.mp4").read_bytes(), b"new")

    def test_sd_pin_survives_repeated_begin_and_is_checked_without_hotplug_callback(self):
        self.mount_card()
        batch = "11" * 16
        self.manage("begin", batch=batch)
        self.staged(batch, str(uuid.uuid4()), storage="sd")
        active = self.cache / ".batch.json"
        state = json.loads(active.read_text())
        # Reused device/inode values must not override the mount lifetime ID.
        state["sdRoot"]["mount"] += 1
        active.write_text(json.dumps(state))
        self.manage("begin", batch=batch)
        for action, params in (("commit", {}), ("prepare", {"storage":"sd", "uuid":str(uuid.uuid4())})):
            with self.assertRaises(subprocess.CalledProcessError) as stale:
                self.manage(action, batch=batch, **params)
            self.assertEqual(stale.exception.returncode, errno.ESTALE)
        self.manage("end", batch=batch)
        subprocess.run([self.exe, "sdchange"], check=True)
        self.assertFalse(list(self.sd.iterdir()))

    def test_sdchange_cannot_retarget_unmounted_start_or_interrupt_nand(self):
        subprocess.run([self.exe, "init"], check=True)
        batch, name = "ef" * 16, str(uuid.uuid4())
        self.manage("begin", batch=batch)
        self.staged(batch, name)
        self.mount_card()
        with self.assertRaises(subprocess.CalledProcessError) as stale:
            self.staged(batch, str(uuid.uuid4()), storage="sd")
        self.assertEqual(stale.exception.returncode, errno.ESTALE)
        subprocess.run([self.exe, "sdchange"], check=True)
        self.manage("commit", batch=batch)
        self.manage("end", batch=batch)
        self.assertTrue((self.nand / name / "media/loop.mp4").is_file())
        self.assertFalse(list(self.sd.iterdir()))

    def test_disconnect_publishes_only_accepted_changes(self):
        self.material(self.nand, "old")
        subprocess.run([self.exe, "init"], check=True)
        index=self.cache / "catalog.json"
        batch="ab" * 16
        good,bad=str(uuid.uuid4()),str(uuid.uuid4())
        self.manage("begin", batch=batch)
        with self.assertRaises(subprocess.CalledProcessError):
            self.staged(batch,"not-a-playable-uuid")
        self.staged(batch,good)
        self.manage("commit", batch=batch)
        stage=self.staged(batch,bad)
        (stage / "media/loop.mp4").write_bytes(b"wrong body")
        with self.assertRaises(subprocess.CalledProcessError):
            self.manage("commit", batch=batch)
        (self.nand/"old/epconfig.json").write_text("{}")
        watcher=subprocess.Popen([self.exe,"watch"])
        try:
            for _ in range(90):
                if not (self.cache/".batch.json").exists(): break
                time.sleep(.1)
            self.assertFalse((self.cache/".batch.json").exists())
            self.assertFalse(stage.parent.exists())
            self.assertFalse((self.nand/bad).exists())
            self.assertEqual([i["dirName"] for i in json.loads(index.read_bytes())["items"]], sorted([good,"old"]))
            self.manage("rescan", storage="sd")
            self.assertEqual(len(json.loads(index.read_bytes())["items"]),2)
            self.manage("rescan", storage="nand")
            self.assertEqual([i["uuid"] for i in json.loads(index.read_bytes())["items"]],[good])
        finally:
            watcher.terminate()
            watcher.wait(timeout=5)

    def material(self, root, directory, icon="portrait.png"):
        path = root / directory
        path.mkdir()
        (path / "epconfig.json").write_text(json.dumps({"version": 2, "uuid": "id-" + directory,
            "name": "干员 " + directory, "icon": icon, "description": "描述", "screen": "720p"}))
        os.mkfifo(path / "loop.mp4")
        return path

    def test_catalog_and_versioned_thumbnail(self):
        folder = self.material(self.nand, "A", "img/a.png")
        self.material(self.sd, "B")
        (folder / "img").mkdir()
        icon = folder / "img/a.png"
        Image.new("RGBA", (320, 160), (255, 0, 0, 128)).save(icon)
        original = self.query("catalog", "/")
        self.assertEqual(original.name, "catalog-" + hashlib.sha256(original.read_bytes()).hexdigest() + ".json")
        data = json.loads(original.read_bytes())
        self.assertNotIn("version", data)
        runtime = json.loads((self.cache / "catalog.json").read_bytes())
        self.assertEqual(runtime["items"][0]["config"]["name"], "干员 A")
        self.assertNotIn("config", data["items"][0])
        item, = data["items"]
        digest = hashlib.sha256(icon.read_bytes()).hexdigest()
        self.assertEqual((item["dirName"], item["uuid"], item["name"], item["icon"], item["iconVersion"]),
                         ("A", "id-A", "干员 A", "img/a.png", digest))
        self.assertFalse(list(self.cache.glob("thumb-*.jpg")))
        thumbnail = self.query("thumbnail", "/assets/A")
        self.assertEqual(thumbnail.name, f"thumb-v1-{digest}.jpg")
        with Image.open(thumbnail) as picture:
            self.assertEqual((picture.format, picture.size), ("JPEG", (96, 48)))
            r, g, b = picture.getpixel((15, 15))
            self.assertGreater(r, 249)
            self.assertTrue(121 <= g <= 132 and 121 <= b <= 132)
        modified = icon.stat().st_mtime_ns
        Image.new("RGB", (72, 96), (30, 40, 60)).save(icon, format="JPEG")
        os.utime(icon, ns=(modified, modified))
        self.mountinfo.write_text("20 1 179:1 / /sd rw - vfat /dev/mmcblk0p1 rw\n")
        self.assertEqual(self.query("catalog", "/"), original)
        subprocess.run([self.exe, "rescan", "all"], check=True)
        update = self.query("catalog", "/")
        self.assertNotEqual(original, update)
        self.assertTrue(original.exists())
        a, b = json.loads(update.read_bytes())["items"]
        self.assertEqual((b["storage"], b["dirName"], b["iconVersion"]), ("sd", "B", None))
        self.assertNotEqual(a["iconVersion"], digest)
        with Image.open(self.query("thumbnail", "/assets/A")) as pic:
            self.assertEqual(pic.size, (72, 96))

    def test_confined_paths_and_invalid_icons(self):
        folder = self.material(self.nand, "operator", "nested/pass.png")
        outside = self.temp.name + "/outside"
        Path(outside).mkdir()
        (folder / "nested").symlink_to(outside, target_is_directory=True)
        Image.new("RGB", (10, 10)).save(Path(outside) / "pass.png")
        (self.nand / "alias").symlink_to(folder, target_is_directory=True)
        self.assertEqual([(e["dirName"], e["iconVersion"]) for e in
                          json.loads(self.query("catalog", "/").read_bytes())["items"]], [("operator", None)])
        for path in ("/assets/../", "/sd/assets/operator", "/assets/operator", "/assets/alias",
                     "/dispimg/", "/dispimg/..", "/dispimg/.hidden.jpg", "/dispimg/sub/a.jpg"):
            with self.assertRaises(subprocess.CalledProcessError):
                self.query("thumbnail", path)

    def test_dispimg_thumbnails_and_formats(self):
        jpg = self.dispimg / "card.jpg"
        Image.new("RGB", (720, 1280), (40, 120, 220)).save(jpg, format="JPEG", quality=92)
        digest = hashlib.sha256(jpg.read_bytes()).hexdigest()
        thumb = self.query("thumbnail", "/dispimg/card.jpg")
        self.assertEqual(thumb.name, f"dispimg-v1-{digest}.jpg")
        with Image.open(thumb) as pic:
            self.assertEqual((pic.format, pic.size), ("JPEG", (135, 240)))
            r, g, b = pic.getpixel((60, 120))
            self.assertTrue(30 <= r <= 55 and 110 <= g <= 130 and 205 <= b <= 235)
        bmp = self.dispimg / "card.bmp"
        Image.new("RGB", (180, 320), (210, 60, 30)).save(bmp, format="BMP")
        bmp_thumb = self.query("thumbnail", "/dispimg/card.bmp")
        with Image.open(bmp_thumb) as pic:
            self.assertEqual(pic.size, (135, 240))
            r, g, b = pic.getpixel((60, 120))
            self.assertTrue(r > 195 and 45 <= g <= 75 and b < 50)
        gif = self.dispimg / "anim.gif"
        Image.new("RGB", (64, 64), (10, 20, 30)).save(gif, format="GIF")
        with self.assertRaises(subprocess.CalledProcessError) as unsupported:
            self.query("thumbnail", "/dispimg/anim.gif")
        self.assertEqual(unsupported.exception.returncode, errno.ENOTSUP)
        link = self.dispimg / "link.jpg"
        link.symlink_to(jpg)
        with self.assertRaises(subprocess.CalledProcessError):
            self.query("thumbnail", "/dispimg/link.jpg")

    def test_efs_catalog_and_thumbnail_dispatch(self):
        folder = self.material(self.nand, "A")
        Image.new("RGB", (32, 32), (200, 30, 12)).save(folder / "portrait.png")
        service = Path(self.temp.name) / "epnfiles"
        source = PACKAGE.parents[1] / "board/rhodesisland/epass-next/src/epnfiles.c"
        subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-DEPASS_OPERATOR_CATALOG",
                        f'-DEPASS_OPERATOR_TOOL="{self.exe}"', "-I", PACKAGE / "src",
                        source, "-o", service], check=True)
        header = struct.Struct("<IHHIIQII")
        def request(op, path, offset=0, data=b""):
            envelope = struct.pack("<II", 10, op)
            packet = envelope + header.pack(0x31534645, 1, op, 42, 0, offset, len(data), len(path)) + path + data
            raw = subprocess.check_output([service, "--stdio"], input=struct.pack("<I", len(packet)) + packet)
            self.assertEqual(struct.unpack_from("<I", raw)[0], len(raw) - 4)
            self.assertEqual(raw[4:12], envelope)
            _, _, actual_op, seq, error, _, size, _ = header.unpack_from(raw, 12)
            self.assertEqual((actual_op, seq, size), (op, 42, len(raw) - 12 - header.size))
            return error, raw[12 + header.size:]
        Image.new("RGB", (720, 1280), (10, 90, 180)).save(self.dispimg / "social.png")
        for op, path, command in ((12, b"/", "catalog"), (13, b"/assets/A", "thumbnail"),
                                  (13, b"/dispimg/social.png", "thumbnail")):
            error, stored = request(op, path)
            self.assertEqual(error, 0)
            self.assertEqual(Path(os.fsdecode(stored)), self.query(command, os.fsdecode(path)))
            self.assertNotEqual(request(op, path, 1)[0], 0)
        for action in ("begin","end"):
            error, result = request(15,b"/",data=json.dumps({"action":action,"batch":"22"*16}).encode())
            self.assertEqual((error,json.loads(result)),(0,{}))
        self.assertNotEqual(request(16,b"/poweroff")[0],0)

    def test_usb_catalog_and_thumbnail_dispatch(self):
        checkout = Path(os.environ.get("EPASS_TEST_USB_AIO_DIR", PACKAGE.parents[2] / "usb_aio_handler"))
        usb = checkout / "src/funcs/epass"
        if not usb.is_dir():
            self.skipTest("requires the sibling usb_aio_handler checkout")
        folder = self.material(self.nand, "A")
        Image.new("RGB", (20, 32), (70, 80, 90)).save(folder / "portrait.png")
        responder = Path(self.temp.name) / "responder"
        harness = """
#include "responder.c"
int main(int argc, char **argv) {
    if (argc != 3) return 1;
    responder_runtime_t rt = {.ep_in_fd = STDOUT_FILENO};
    usb_responder_frame_t req = {.header = {.type = atoi(argv[1]), .request_id = 123,
                               .payload_len = strlen(argv[2])}, .payload = (uint8_t *)argv[2]};
    return !handle_frame(&rt, &req);
}
"""
        sources = ["file_ops.c", "protocol.c", "shell_exec.c", "crc32.c", "io_utils.c"]
        subprocess.run(["cc", "-std=gnu11", "-D_GNU_SOURCE", "-ffunction-sections", "-Wl,--gc-sections",
                        "-DEPASS_OPERATOR_CATALOG", f'-DEPASS_OPERATOR_TOOL="{self.exe}"',
                        "-I", PACKAGE / "src", "-I", usb, "-I", usb.parents[1], "-x", "c", "-",
                        *(usb / s for s in sources), usb.parents[1] / "aio_util.c",
                        usb.parent / "fido/third_party/sha256.c", "-pthread",
                        "-o", responder], input=harness, text=True, check=True)
        for kind, path, op in ((31, "/", "catalog"), (32, "/assets/A", "thumbnail")):
            raw = subprocess.check_output([responder, str(kind), path], timeout=10)
            magic, v, reply, flags, seq, size, crc = struct.unpack_from("<IHHIIII", raw)
            result = raw[24:]
            self.assertEqual((magic, v, reply, flags, seq, size, crc),
                             (0x45504153, 1, kind, 0, 123, len(result), zlib.crc32(result)))
            self.assertEqual(Path(os.fsdecode(result)), self.query(op, path))
        for action in ("begin","end"):
            raw = subprocess.check_output([responder,"33",json.dumps({"action":action,"batch":"33"*16})])
            self.assertEqual(struct.unpack_from("<H",raw,6)[0],33)
            self.assertEqual(json.loads(raw[24:]),{})


if __name__ == "__main__":
    unittest.main()
