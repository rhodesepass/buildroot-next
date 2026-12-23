"""Exercise actual EFS1 stdio frames and the final rename syscall boundary."""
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

# Inject another process's operation at the exact instant a normal check-then-
# rename would lose a file. The rename itself still goes to the real filesystem.
WRAPPER = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Hold time still while testing late packets, then advance it without
 * waiting for the normal two-minute timeout or restarting the service. */
static int test_clock(clockid_t id, struct timespec *now)
{
    if (id == CLOCK_MONOTONIC && !access("freeze", F_OK)) {
        *now = (struct timespec){.tv_sec = access("tick", F_OK) ? 10 : 12};
        if (!access("expired", F_OK)) now->tv_sec += 120;
        return 0;
    }
    return clock_gettime(id, now);
}

static int test_unlink(int dir, const char *name, int flags)
{
    if (!strncmp(name, "part-", 5) && !access("unlink-error", F_OK)) {
        errno = EIO;
        return -1;
    }
    if (!strncmp(name, "part-", 5) && !access("busy", F_OK)) {
        errno = EBUSY;
        return -1;
    }
    return unlinkat(dir, name, flags);
}

static int test_stat(int dir, const char *name, struct stat *st, int flags)
{
    if (!strncmp(name, "part-", 5) && !access("io-error", F_OK)) {
        errno = EIO;
        return -1;
    }
    return fstatat(dir, name, st, flags);
}

static FILE *test_fopen(const char *path, const char *mode)
{
    const char *prefix = "/proc/self/fdinfo/";
    if (!strncmp(path, prefix, strlen(prefix)) && !access("mount-info", F_OK))
        path = "mount-info";
    return fopen(path, mode);
}

static int race(int src, const char *old, int dst, const char *name, unsigned flags)
{
    const char *mode = getenv("RACE");
    if (mode && !strcmp(mode, "held") && !strncmp(old, "part-", 5)) {
        int fd = openat(src, "save-abcd", O_WRONLY);
        if (fd < 0 || write(fd, "NEW", 3) != 3) abort();
        close(fd);
    }
    if (mode && !strncmp(name, "save-", 5)) {
        if (!strcmp(mode, "replace") || !strcmp(mode, "double"))
            if (renameat(src, "competitor", src, old)) abort();
        if (!strcmp(mode, "rewrite")) {
            int fd = openat(src, old, O_WRONLY);
            if (fd < 0 || write(fd, "NEW", 3) != 3) abort();
            close(fd);
        }
        int result = renameat2(src, old, dst, name, flags);
        if (!result && !strcmp(mode, "stop")) _exit(55);
        if (!result && (!strcmp(mode, "double") || !strcmp(mode, "create")))
            if (renameat(src, "third", src, old)) abort();
        return result;
    }
    return renameat2(src, old, dst, name, flags);
}
#undef _POSIX_C_SOURCE
#define clock_gettime test_clock
#define unlinkat test_unlink
#define fstatat test_stat
#define fopen test_fopen
#define renameat2 race
#include "epnfiles.c"
"""


class GuardedUploadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.binary = Path(cls.build.name) / "epnfiles"
        subprocess.run([*shlex.split(os.environ.get("CC", "cc")), "-Wall", "-Wextra", "-Werror", "-I", str(SOURCE),
                        '-DEPASS_TEST_VOLUME="."', "-x", "c", "-", "-o", str(cls.binary)],
                       input=WRAPPER, text=True, check=True)

    def setUp(self):
        volume = tempfile.TemporaryDirectory()
        self.addCleanup(volume.cleanup)
        self.root = Path(volume.name)
        self.stage = self.root / ".epass-upload"
        self.temp = self.root / ".epass-upload-abcd"
        self.target = self.root / "file.bin"
        self.seq = 0

    def start(self, mode=""):
        command = [*shlex.split(os.environ.get("RUNNER", "")), self.binary, "--stdio"]
        self.proc = subprocess.Popen(command, cwd=self.root,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env={**os.environ, "RACE": mode})
        self.addCleanup(self.proc.__exit__, None, None, None)

    def call(self, op, path=None, data=b"", error=0, offset=0):
        path = bytes(path or self.temp)
        self.seq += 1
        frame = HEADER.pack(0x31534645, 1, op, self.seq, 0, offset, len(data), len(path)) + path + data
        self.proc.stdin.write(struct.pack("<IQ", len(frame) + 8, self.seq) + frame)
        self.proc.stdin.flush()
        prefix = self.proc.stdout.read(4)
        if error is None:
            self.assertEqual(prefix, b"")
            return
        reply = self.proc.stdout.read(struct.unpack("<I", prefix)[0])
        self.assertEqual(struct.unpack_from("<Q", reply)[0], self.seq)
        fields = HEADER.unpack_from(reply, 8)
        self.assertEqual(fields[:5], (0x31534645, 1, op, self.seq, error))
        return reply[40:]

    def prepare(self, mode="", existing=True):
        self.start(mode)
        if existing:
            self.target.write_bytes(b"OLD")
        (self.root / "competitor").write_bytes(b"NEW")
        (self.root / "third").write_bytes(b"3rd")
        result = self.call(20, data=bytes(self.target))
        self.assertEqual(len(result), 20 if existing else 0)
        self.call(3, data=b"PUT")

    def test_normal_and_new(self):
        self.prepare(existing=False)
        self.call(21)
        self.assertEqual(self.target.read_bytes(), b"PUT")
        self.target.write_bytes(b"OLD")
        self.call(20, data=bytes(self.target))
        self.call(3, data=b"PUT")
        self.call(21)
        self.assertEqual(self.target.read_bytes(), b"PUT")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_replacement_after_mobile_recheck(self):
        self.prepare()
        old = self.target.stat()
        replacement = self.root / "competitor"
        os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
        replacement.replace(self.target)
        self.call(21, error=errno.ESTALE)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"NEW")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_existing_fd_and_restored_timestamp(self):
        self.target.write_bytes(b"OLD")
        with self.target.open("r+b") as writer:
            self.start()
            self.call(20, data=bytes(self.target))
            self.call(3, data=b"PUT")
            old = self.target.stat()
            writer.write(b"NEW")
            writer.flush()
            os.utime(self.target, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.call(21, error=errno.ESTALE)
            self.call(22)
        self.assertEqual(self.target.read_bytes(), b"NEW")

    def test_new_name_taken_after_bind(self):
        self.prepare(existing=False)
        self.target.write_bytes(b"NEW")
        self.call(21, error=errno.ESTALE)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"NEW")

    def test_replaced_at_syscall(self):
        self.prepare("replace")
        self.call(21, error=errno.ESTALE)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"NEW")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_in_place_change_at_syscall(self):
        self.prepare("rewrite")
        self.call(21, error=errno.ESTALE)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"NEW")

    def test_third_writer_during_rollback(self):
        self.prepare("double")
        self.call(21, error=errno.EUCLEAN)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"3rd")
        self.assertEqual((self.stage / "save-abcd").read_bytes(), b"NEW")

    def test_new_file_during_publish(self):
        self.prepare("create")
        self.call(21, error=errno.EUCLEAN)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"3rd")
        self.assertEqual((self.stage / "save-abcd").read_bytes(), b"OLD")

    def test_writer_on_displaced_inode_during_publication(self):
        self.prepare("held")
        self.call(21, error=errno.EUCLEAN)
        self.assertEqual(self.target.read_bytes(), b"PUT")
        self.assertEqual((self.stage / "save-abcd").read_bytes(), b"NEW")

    def test_recovery_after_crash_does_not_reap_original(self):
        self.prepare("stop")
        self.call(21, error=None)
        self.assertEqual(self.proc.wait(), 55)
        self.start()
        self.call(21, error=errno.ENOENT)
        self.assertEqual(list(self.stage.iterdir()), [self.stage / "save-abcd"])
        self.assertEqual((self.stage / "save-abcd").read_bytes(), b"OLD")

    def test_no_legacy_commit_or_foreign_cancel(self):
        self.prepare()
        self.call(7, data=bytes(self.target), error=errno.EPERM)
        self.call(6, error=errno.EPERM)
        self.call(21, data=bytes(self.target), error=errno.EINVAL)
        self.call(21, offset=1, error=errno.EINVAL)
        self.call(22)
        self.temp.write_bytes(b"OTHER")
        self.call(22, error=errno.ENOENT)
        self.call(21, error=errno.ENOENT)
        self.assertEqual(self.temp.read_bytes(), b"OTHER")
        self.assertEqual(self.target.read_bytes(), b"OLD")

    def test_retry_legacy_remove_without_reviving_upload(self):
        (self.root / "freeze").touch()
        self.start()
        self.call(11)
        self.call(3, data=b"PUT")
        part, = self.stage.iterdir()
        busy = self.root / "busy"
        busy.touch()
        self.call(6, error=errno.EBUSY)
        self.call(3, data=b"LATE", error=errno.ENOENT)
        self.call(8, offset=12, error=errno.ENOENT)
        self.call(7, data=bytes(self.target), error=errno.ENOENT)
        self.assertEqual(part.read_bytes(), b"PUT")
        self.assertFalse(self.target.exists())
        busy.unlink()
        (self.root / "tick").touch()
        self.call(11)
        self.assertFalse(part.exists())
        self.call(6)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_retry_remove_after_unlink_error(self):
        (self.root / "freeze").touch()
        self.start()
        self.call(11)
        self.call(3, data=b"PUT")
        fault = self.root / "unlink-error"
        fault.touch()
        self.call(6, error=errno.EIO)
        fault.unlink()
        self.call(6)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_retry_expired_after_unlink_error(self):
        (self.root / "freeze").touch()
        self.prepare()
        part, = self.stage.iterdir()
        before = part.read_bytes()
        fault = self.root / "unlink-error"
        fault.touch()
        (self.root / "expired").touch()
        self.call(3, data=b"LATE", error=errno.ENOENT)
        self.assertEqual(part.read_bytes(), before)
        fault.unlink()
        (self.root / "tick").touch()
        self.call(21, error=errno.ENOENT)
        self.assertEqual(self.target.read_bytes(), b"OLD")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_explicit_retry_after_stat_error(self):
        (self.root / "freeze").touch()
        self.prepare()
        fault = self.root / "io-error"
        fault.touch()
        self.call(22, error=errno.EIO)
        fault.unlink()
        self.call(21, error=errno.ENOENT)
        self.call(22)
        self.assertEqual(self.target.read_bytes(), b"OLD")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_cancel_retry_preserves_replacement(self):
        (self.root / "freeze").touch()
        self.prepare()
        part, = self.stage.iterdir()
        busy = self.root / "busy"
        busy.touch()
        self.call(22, error=errno.EBUSY)
        busy.unlink()
        (self.root / "competitor").replace(part)
        (self.root / "tick").touch()
        self.call(21, error=errno.ENOENT)
        self.assertEqual(self.target.read_bytes(), b"OLD")
        self.assertEqual(part.read_bytes(), b"NEW")

    def test_no_directory_or_symlink(self):
        self.start()
        self.target.symlink_to(self.root)
        self.call(20, data=bytes(self.target), error=errno.EPERM)
        self.target.unlink()
        self.target.mkdir()
        self.call(20, data=bytes(self.target), error=errno.EPERM)
        self.call(20, data=bytes(self.target / "out"), error=errno.EINVAL)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_replaced_directory_does_not_redirect_commit(self):
        self.start()
        parent = self.root / "folder"
        parent.mkdir()
        dest = parent / "file.bin"
        temp = parent / self.temp.name
        dest.write_bytes(b"OLD")
        self.call(20, temp, bytes(dest))
        self.call(3, temp, b"PUT")
        parent.rename(self.root / "old")
        parent.mkdir()
        dest.write_bytes(b"NEW")
        self.call(21, temp, error=errno.ESTALE)
        self.call(22, temp)
        self.assertEqual(dest.read_bytes(), b"NEW")
        self.assertEqual((self.root / "old/file.bin").read_bytes(), b"OLD")

    def test_bounded_resources_and_release(self):
        self.start()
        self.target.write_bytes(b"OLD")
        handles = [self.root / f".epass-upload-{i:x}" for i in range(17)]
        self.call(1, self.target)
        fds = Path("/proc") / str(self.proc.pid) / "fd"
        before = len(list(fds.iterdir()))
        for temp in handles[:16]:
            self.call(20, temp, bytes(self.target))
        self.call(20, handles[-1], bytes(self.target), error=errno.ENOSPC)
        self.assertLessEqual(len(list(fds.iterdir())), before + 16 * 5)
        for temp in handles[:16]:
            self.call(22, temp)
        self.assertEqual(len(list(fds.iterdir())), before)

    def test_cancellations_cannot_fill_another_mount(self):
        (self.root / "freeze").touch()
        mount = self.root / "mount-info"
        mount.write_text("mnt_id: 101\n")
        self.start()
        self.target.write_bytes(b"OLD")
        self.call(1, self.target)
        fds = Path("/proc") / str(self.proc.pid) / "fd"
        before = len(list(fds.iterdir()))
        busy = self.root / "busy"
        busy.touch()
        for i in range(16):
            temp = self.root / f".epass-upload-{i:x}"
            self.call(20, temp, bytes(self.target))
            self.call(22, temp, error=errno.EBUSY)
        self.assertEqual(len(list(fds.iterdir())), before + 2 * 16)
        self.call(11, error=errno.EBUSY)

        # Model new requests on a different mount without mount privileges.
        # Prior retries must use the pinned stage and file, never the parent.
        mount.write_text("mnt_id: 102\n")
        live = [self.root / f".epass-upload-{i:x}" for i in range(16, 32)]
        for temp in live:
            self.call(11, temp)
        self.call(11, error=errno.ENOSPC)
        busy.unlink()
        (self.root / "tick").touch()
        self.call(3, live[0], b"LIVE")
        self.assertEqual(len(list(self.stage.iterdir())), 16)
        self.call(11, error=errno.ENOSPC)
        for temp in live:
            self.call(6, temp)
        self.assertEqual(self.target.read_bytes(), b"OLD")
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(len(list(fds.iterdir())), before)


if __name__ == "__main__":
    unittest.main()
