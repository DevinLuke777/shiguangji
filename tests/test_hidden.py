#!/usr/bin/env python3
"""
unittest for utils.list_item_files handling dot-prefixed item directories.
"""
import os
import tempfile
import unittest
from unittest import mock

import utils


class TestListItemFilesHidden(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.media_root = tmpdir.name
        patcher = mock.patch.object(utils, "MEDIA_ROOT", self.media_root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_dir(self, rel_path: str) -> str:
        full = os.path.join(self.media_root, rel_path)
        os.makedirs(full, exist_ok=True)
        return full

    def _make_file(self, rel_path: str, name: str, content: bytes = b"fake-mp4-data") -> str:
        d = self._make_dir(rel_path)
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(content)
        return p

    def test_dot_dir_exact_matching_mp4_allowed_and_untouched(self):
        rel = "抖音/2026-04/.日常vlog"
        video_path = self._make_file(rel, ".日常vlog.mp4", b"video-bytes")
        self._make_file(rel, "_thumb.jpg", b"thumb-bytes")
        before_entries = sorted(os.listdir(os.path.dirname(video_path)))

        result = utils.list_item_files(rel)

        self.assertEqual(result, [f"{rel}/.日常vlog.mp4"])
        self.assertTrue(os.path.isfile(video_path))
        self.assertFalse(os.path.islink(video_path))
        with open(video_path, "rb") as f:
            self.assertEqual(f.read(), b"video-bytes")
        self.assertEqual(sorted(os.listdir(os.path.dirname(video_path))), before_entries)

    def test_dot_dir_mp4_extension_case_insensitive(self):
        rel_upper = "平台/.clip_upper"
        self._make_file(rel_upper, ".clip_upper.MP4")
        self.assertEqual(utils.list_item_files(rel_upper), [f"{rel_upper}/.clip_upper.MP4"])

        rel_mixed = "平台/.clip_mixed"
        self._make_file(rel_mixed, ".clip_mixed.Mp4")
        self.assertEqual(utils.list_item_files(rel_mixed), [f"{rel_mixed}/.clip_mixed.Mp4"])

    def test_dot_dir_stem_case_must_match_exactly(self):
        rel_mismatch = "平台/.MyVideo"
        self._make_file(rel_mismatch, ".myvideo.mp4")
        self.assertEqual(utils.list_item_files(rel_mismatch), [])

        rel_exact = "平台/.ExactCase"
        self._make_file(rel_exact, ".ExactCase.MP4")
        self.assertEqual(utils.list_item_files(rel_exact), [f"{rel_exact}/.ExactCase.MP4"])

    def test_dot_dir_trailing_slash_and_internal_dots(self):
        rel = "平台/2026-04/.v1.2..."
        self._make_file(rel, ".v1.2....mp4")
        self.assertEqual(utils.list_item_files(rel), [f"{rel}/.v1.2....mp4"])
        self.assertEqual(utils.list_item_files(f"{rel}/"), [f"{rel}/.v1.2....mp4"])

    def test_dot_dir_filters_other_hidden_files_and_non_mp4(self):
        rel = "平台/.demo"
        self._make_file(rel, ".demo.mp4")
        self._make_file(rel, ".other.mp4")
        self._make_file(rel, ".demo_1.mp4")
        self._make_file(rel, ".demo.mov")
        self._make_file(rel, ".demo.jpg")
        self._make_file(rel, ".demo.mp4.bak")
        self._make_file(rel, ".demo")
        self._make_file(rel, ".DS_Store")
        self._make_file(rel, "._.demo.mp4")
        self._make_file(rel, "_thumb.jpg")

        self.assertEqual(utils.list_item_files(rel), [f"{rel}/.demo.mp4"])

    def test_double_dot_and_dot_underscore_prefix_rejected(self):
        rel_dd = "平台/..double"
        self._make_file(rel_dd, "..double.mp4")
        self.assertEqual(utils.list_item_files(rel_dd), [])

        rel_td = "平台/...triple"
        self._make_file(rel_td, "...triple.mp4")
        self.assertEqual(utils.list_item_files(rel_td), [])

        rel_ad = "平台/._appledouble"
        self._make_file(rel_ad, "._appledouble.mp4")
        self.assertEqual(utils.list_item_files(rel_ad), [])

    def test_empty_file_rejected(self):
        rel = "平台/.empty"
        self._make_file(rel, ".empty.mp4", b"")
        self.assertEqual(utils.list_item_files(rel), [])

    def test_symlink_and_broken_symlink_rejected(self):
        target = self._make_file("平台/real", "source.mp4", b"real-video")

        sym_rel = "平台/.sym"
        sym_dir = self._make_dir(sym_rel)
        sym_path = os.path.join(sym_dir, ".sym.mp4")
        try:
            os.symlink(target, sym_path)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建符号链接")

        broken_rel = "平台/.brokensym"
        broken_dir = self._make_dir(broken_rel)
        broken_path = os.path.join(broken_dir, ".brokensym.mp4")
        os.symlink(os.path.join(self.media_root, "does_not_exist.mp4"), broken_path)

        self.assertEqual(utils.list_item_files(sym_rel), [])
        self.assertEqual(utils.list_item_files(broken_rel), [])

    def test_directory_with_matching_mp4_name_rejected(self):
        rel = "平台/.dirfake"
        fake_dir = os.path.join(self._make_dir(rel), ".dirfake.mp4")
        os.makedirs(fake_dir, exist_ok=True)
        with open(os.path.join(fake_dir, "inner.mp4"), "wb") as f:
            f.write(b"inner")

        self.assertEqual(utils.list_item_files(rel), [])

    def test_fifo_non_regular_file_rejected(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("当前平台不支持 mkfifo")
        rel = "平台/.pipe"
        d = self._make_dir(rel)
        os.mkfifo(os.path.join(d, ".pipe.mp4"))

        self.assertEqual(utils.list_item_files(rel), [])

    def test_normal_dir_dot_files_still_filtered(self):
        rel = "平台/normal"
        self._make_file(rel, ".normal.mp4")
        self._make_file(rel, ".hidden.mp4")
        self._make_file(rel, "_thumb.jpg")
        self._make_file(rel, "normal.mp4")
        self.assertEqual(utils.list_item_files(rel), [f"{rel}/normal.mp4"])

        rel_parent_dot = ".parent/normal"
        self._make_file(rel_parent_dot, ".normal.mp4")
        self._make_file(rel_parent_dot, ".parent.mp4")
        self._make_file(rel_parent_dot, "video.mp4")
        self.assertEqual(utils.list_item_files(rel_parent_dot), [f"{rel_parent_dot}/video.mp4"])

    def test_preserves_natural_sort_and_normal_files(self):
        rel = "平台/.mix"
        for name in (
            ".mix.mp4",
            "10.jpg",
            "2.jpg",
            "1.jpg",
            "a.jpg",
            "video_10.mp4",
            "video_2.mp4",
            "_thumb.jpg",
            ".DS_Store",
            ".other.mp4",
        ):
            self._make_file(rel, name)

        self.assertEqual(
            utils.list_item_files(rel),
            [
                f"{rel}/1.jpg",
                f"{rel}/2.jpg",
                f"{rel}/10.jpg",
                f"{rel}/.mix.mp4",
                f"{rel}/a.jpg",
                f"{rel}/video_2.mp4",
                f"{rel}/video_10.mp4",
            ],
        )

    def test_invalid_paths_behavior_preserved(self):
        self._make_file("平台", "plain.mp4")
        self.assertEqual(utils.list_item_files(""), [])
        self.assertEqual(utils.list_item_files("../escape"), [])
        self.assertEqual(utils.list_item_files("nonexistent/.ghost"), [])
        self.assertEqual(utils.list_item_files("平台/plain.mp4"), [])

    def test_root_dot_rel_path_does_not_leak_media_root_name(self):
        dot_root = os.path.join(self.media_root, ".hidden_root")
        os.makedirs(dot_root, exist_ok=True)
        with open(os.path.join(dot_root, ".hidden_root.mp4"), "wb") as f:
            f.write(b"video-bytes")
        with mock.patch.object(utils, "MEDIA_ROOT", dot_root):
            self.assertEqual(utils.list_item_files("."), [])


if __name__ == "__main__":
    unittest.main()
