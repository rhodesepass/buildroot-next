"""The read-only image must contain the directories used by /preinit."""
import importlib.util
from pathlib import Path
import tempfile
import unittest


BOARD = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("package_root", BOARD / "scripts/package-root.py")
package_root = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(package_root)


class RootMountTest(unittest.TestCase):
    provided = ("dev", "proc", "sys", "root", "app")
    empty = ("overlay", "newroot", "rom", "assets", "dispimg")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in self.provided:
            (self.root / name).mkdir()

    def test_clean_tree_and_repeated_packaging(self):
        before = package_root.image_id(self.root)
        package_root.prepare_mounts(self.root)
        after = package_root.image_id(self.root)
        self.assertNotEqual(before, after)
        for name in self.empty:
            path = self.root / name
            self.assertTrue(path.is_dir())
            self.assertEqual(list(path.iterdir()), [])
        package_root.prepare_mounts(self.root)
        self.assertEqual(after, package_root.image_id(self.root))

    def test_keep_existing_content_and_permissions(self):
        assets = self.root / "assets"
        assets.mkdir(mode=0o700)
        (assets / "fixture").write_text("keep")
        package_root.prepare_mounts(self.root)
        self.assertEqual(assets.stat().st_mode & 0o777, 0o700)
        self.assertEqual((assets / "fixture").read_text(), "keep")

    def test_reject_file_and_links_at_every_mount(self):
        package_root.prepare_mounts(self.root)
        for name in self.provided + self.empty:
            path = self.root / name
            path.rmdir()
            for target in (None, ".", "missing"):
                with self.subTest(name=name, target=target):
                    if target is None:
                        path.write_text("keep")
                    else:
                        path.symlink_to(target)
                    with self.assertRaisesRegex(ValueError, "/" + name + "$"):
                        package_root.prepare_mounts(self.root)
                    if target is None:
                        self.assertEqual(path.read_text(), "keep")
                    else:
                        self.assertEqual(str(path.readlink()), target)
                    path.unlink()
            path.mkdir()

    def test_missing_skeleton_or_application_tree_is_an_error(self):
        for name in self.provided:
            with self.subTest(name=name):
                path = self.root / name
                path.rmdir()
                with self.assertRaisesRegex(ValueError, "/" + name + "$"):
                    package_root.prepare_mounts(self.root)
                self.assertFalse(path.exists())
                path.mkdir()


if __name__ == "__main__":
    unittest.main()
