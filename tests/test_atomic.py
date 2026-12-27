import ctypes
import errno
import os
import shutil
import struct
import tempfile
import types
import unittest
import zlib
from unittest import mock

import download_worker as we


_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 32)


def _make_valid_png(r=10, g=20, b=30):
    def _chunk(ctype, payload):
        return (
            struct.pack(">I", len(payload))
            + ctype
            + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes([0, r & 0xFF, g & 0xFF, b & 0xFF]))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_image_list(count):
    return [
        {"urlDefault": f"https://sns-webpic-qc.xhscdn.com/img_{i}.jpg"}
        for i in range(1, count + 1)
    ]


class TestAtomicCommitStagedGallery(unittest.TestCase):
    def setUp(self):
        self.tmp_root = tempfile.mkdtemp(prefix="xhs_atomic_test_")
        self.stage_dir = os.path.join(self.tmp_root, "stage")
        self.parent_dir = os.path.join(self.tmp_root, "parent")
        os.makedirs(self.stage_dir, exist_ok=True)
        os.makedirs(self.parent_dir, exist_ok=True)
        self.title = "原子发布图集"
        self.target_dir = os.path.join(self.parent_dir, self.title)

    def tearDown(self):
        shutil.rmtree(self.tmp_root, ignore_errors=True)

    def _populate_stage(self, count=3, *, with_live=False):
        payloads = {}
        for i in range(1, count + 1):
            raw = _make_valid_png(i, 50, 100)
            fname = f"{self.title}_{i}.png"
            with open(os.path.join(self.stage_dir, fname), "wb") as f:
                f.write(raw)
            payloads[fname] = raw
        if with_live:
            lname = f"{self.title}_live1.mp4"
            with open(os.path.join(self.stage_dir, lname), "wb") as f:
                f.write(_VALID_MP4)
            payloads[lname] = _VALID_MP4
        return payloads

    def test_atomic_publish_success_via_hidden_dir_in_parent(self):
        image_list = _make_image_list(3)
        expected = self._populate_stage(3, with_live=True)

        # Unrelated sibling in parent must remain completely untouched.
        sibling = os.path.join(self.parent_dir, "keep_sibling.txt")
        with open(sibling, "wb") as f:
            f.write(b"untouched")

        seen_write_dirs = []
        orig_write = we._write_exclusive

        def spy_write(dst, raw):
            seen_write_dirs.append(os.path.dirname(dst))
            return orig_write(dst, raw)

        with mock.patch.object(we, "_write_exclusive", side_effect=spy_write):
            we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)

        # Writes must happen inside a single exclusive hidden temp dir under parent_dir, never directly in target_dir.
        self.assertEqual(len(seen_write_dirs), len(expected))
        unique_dirs = set(seen_write_dirs)
        self.assertEqual(len(unique_dirs), 1)
        publish_tmp = next(iter(unique_dirs))
        self.assertEqual(os.path.dirname(publish_tmp), os.path.abspath(self.parent_dir))
        self.assertTrue(os.path.basename(publish_tmp).startswith("."))
        self.assertNotEqual(publish_tmp, self.target_dir)
        self.assertFalse(os.path.lexists(publish_tmp))

        # Target published atomically with exact files; no leftover hidden temp dir.
        self.assertTrue(os.path.isdir(self.target_dir))
        self.assertEqual(sorted(os.listdir(self.parent_dir)), sorted([self.title, "keep_sibling.txt"]))
        self.assertEqual(sorted(os.listdir(self.target_dir)), sorted(expected.keys()))
        for fname, raw in expected.items():
            with open(os.path.join(self.target_dir, fname), "rb") as f:
                self.assertEqual(f.read(), raw)
        with open(sibling, "rb") as f:
            self.assertEqual(f.read(), b"untouched")

    def test_second_write_failure_leaves_no_target_and_cleans_own_temp_dir(self):
        image_list = _make_image_list(3)
        self._populate_stage(3)

        orig_write = we._write_exclusive
        calls = []

        def fail_on_second(dst, raw):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError(errno.ENOSPC, "simulated disk full on 2nd write")
            return orig_write(dst, raw)

        with mock.patch.object(we, "_write_exclusive", side_effect=fail_on_second):
            with self.assertRaises(OSError):
                we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)

        self.assertEqual(len(calls), 2)
        self.assertFalse(os.path.lexists(self.target_dir))
        self.assertEqual(os.listdir(self.parent_dir), [])
        # Caller's stage_dir must not be modified or deleted.
        self.assertEqual(len(os.listdir(self.stage_dir)), 3)

    def test_target_appears_before_publish_never_overwrites_empty_dir_nonempty_dir_file_or_symlink(self):
        cases = (
            "empty_dir",
            "nonempty_dir",
            "regular_file",
            "valid_symlink",
            "dangling_symlink",
        )
        for kind in cases:
            with self.subTest(kind=kind):
                case_parent = os.path.join(self.tmp_root, f"race_{kind}")
                os.makedirs(case_parent, exist_ok=True)
                case_target = os.path.join(case_parent, self.title)
                symlink_real_dir = os.path.join(self.tmp_root, f"sym_real_{kind}")
                if kind == "valid_symlink":
                    os.makedirs(symlink_real_dir, exist_ok=True)
                    with open(os.path.join(symlink_real_dir, "keep.txt"), "wb") as f:
                        f.write(b"sym-target-intact")

                # Reset stage dir for each case.
                shutil.rmtree(self.stage_dir)
                os.makedirs(self.stage_dir, exist_ok=True)
                image_list = _make_image_list(2)
                self._populate_stage(2)

                orig_write = we._write_exclusive
                written = []
                race_state = {}

                def write_then_inject_target(dst, raw, k=kind, t=case_target, sr=symlink_real_dir):
                    orig_write(dst, raw)
                    written.append(dst)
                    if len(written) == 2:
                        # Inject target right before renameat2 executes.
                        if k == "empty_dir":
                            os.mkdir(t)
                            race_state["ino"] = os.lstat(t).st_ino
                        elif k == "nonempty_dir":
                            os.mkdir(t)
                            with open(os.path.join(t, "existing.txt"), "wb") as f:
                                f.write(b"precious")
                            race_state["ino"] = os.lstat(t).st_ino
                        elif k == "regular_file":
                            with open(t, "wb") as f:
                                f.write(b"existing-file")
                            race_state["ino"] = os.lstat(t).st_ino
                        elif k == "valid_symlink":
                            os.symlink(sr, t)
                            race_state["link"] = sr
                        elif k == "dangling_symlink":
                            dangling_dest = os.path.join(case_parent, "nonexistent_target")
                            os.symlink(dangling_dest, t)
                            race_state["link"] = dangling_dest

                with mock.patch.object(we, "_write_exclusive", side_effect=write_then_inject_target):
                    with self.assertRaises(FileExistsError):
                        we._commit_staged_gallery(self.stage_dir, case_target, self.title, image_list)

                # Only our own hidden temp dir was cleaned up; target stays completely untouched.
                self.assertEqual(os.listdir(case_parent), [self.title])
                if kind == "empty_dir":
                    self.assertTrue(os.path.isdir(case_target))
                    self.assertEqual(os.lstat(case_target).st_ino, race_state["ino"])
                    self.assertEqual(os.listdir(case_target), [])
                elif kind == "nonempty_dir":
                    self.assertEqual(os.lstat(case_target).st_ino, race_state["ino"])
                    self.assertEqual(os.listdir(case_target), ["existing.txt"])
                    with open(os.path.join(case_target, "existing.txt"), "rb") as f:
                        self.assertEqual(f.read(), b"precious")
                elif kind == "regular_file":
                    self.assertTrue(os.path.isfile(case_target))
                    self.assertEqual(os.lstat(case_target).st_ino, race_state["ino"])
                    with open(case_target, "rb") as f:
                        self.assertEqual(f.read(), b"existing-file")
                elif kind in ("valid_symlink", "dangling_symlink"):
                    self.assertTrue(os.path.islink(case_target))
                    self.assertEqual(os.readlink(case_target), race_state["link"])
                    if kind == "valid_symlink":
                        self.assertEqual(os.listdir(symlink_real_dir), ["keep.txt"])

    def test_preexisting_dangling_symlink_rejected_immediately(self):
        image_list = _make_image_list(2)
        self._populate_stage(2)
        dangling_dest = os.path.join(self.parent_dir, "missing_dest")
        os.symlink(dangling_dest, self.target_dir)

        with self.assertRaises(FileExistsError):
            we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)

        self.assertTrue(os.path.islink(self.target_dir))
        self.assertEqual(os.readlink(self.target_dir), dangling_dest)
        self.assertEqual(os.listdir(self.parent_dir), [self.title])

    def test_unsupported_renameat2_fails_safely_and_cleans_temp_dir(self):
        image_list = _make_image_list(2)
        self._populate_stage(2)

        # Case 1: libc returns ENOSYS / EINVAL / EOPNOTSUPP.
        for err_no in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            with self.subTest(err_no=err_no):
                def fake_renameat2(olddirfd, oldpath, newdirfd, newpath, flags, code=err_no):
                    self.assertEqual(flags, 1)
                    ctypes.set_errno(code)
                    return -1

                fake_libc = types.SimpleNamespace(renameat2=fake_renameat2)
                with mock.patch("ctypes.CDLL", return_value=fake_libc):
                    with self.assertRaises(OSError) as ctx:
                        we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)
                self.assertEqual(ctx.exception.errno, err_no)
                self.assertFalse(os.path.lexists(self.target_dir))
                self.assertEqual(os.listdir(self.parent_dir), [])

        # Case 2: libc lacks renameat2 symbol entirely.
        empty_libc = types.SimpleNamespace()
        with mock.patch("ctypes.CDLL", return_value=empty_libc):
            with mock.patch("ctypes.util.find_library", return_value=None):
                with self.assertRaises(OSError) as ctx:
                    we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)
        self.assertEqual(ctx.exception.errno, errno.ENOSYS)
        self.assertFalse(os.path.lexists(self.target_dir))
        self.assertEqual(os.listdir(self.parent_dir), [])

    def test_validation_still_rejects_incomplete_or_fake_image_without_touching_parent(self):
        image_list = _make_image_list(2)
        # Only 1 valid image out of 2.
        with open(os.path.join(self.stage_dir, f"{self.title}_1.png"), "wb") as f:
            f.write(_make_valid_png(1, 2, 3))

        with self.assertRaises(RuntimeError):
            we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)
        self.assertFalse(os.path.lexists(self.target_dir))
        self.assertEqual(os.listdir(self.parent_dir), [])

        # Add an HTML fake as image #2.
        with open(os.path.join(self.stage_dir, f"{self.title}_2.png"), "wb") as f:
            f.write(b"<!DOCTYPE html><html>not an image</html>")
        with self.assertRaises(RuntimeError):
            we._commit_staged_gallery(self.stage_dir, self.target_dir, self.title, image_list)
        self.assertFalse(os.path.lexists(self.target_dir))
        self.assertEqual(os.listdir(self.parent_dir), [])


if __name__ == "__main__":
    unittest.main()
