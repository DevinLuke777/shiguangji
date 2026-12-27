#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_watermark.py 纯函数单元测试（不联网、不触真库、不依赖外部媒体工具）
运行：python3 -m unittest test_fix_watermark.py
"""
import contextlib
import datetime as _dt
import io
import json
import os
import sqlite3
import unittest
from pathlib import Path

import fix_watermark as fw


class TestParseIds(unittest.TestCase):
    def test_single_and_multiple_ids(self):
        self.assertEqual(fw.parse_ids("8434"), [8434])
        self.assertEqual(fw.parse_ids("8434,8437"), [8434, 8437])
        self.assertEqual(fw.parse_ids(" 8434 , 8437 "), [8434, 8437])

    def test_deduplicate_preserve_order(self):
        self.assertEqual(fw.parse_ids("8437,8434,8437,100"), [8437, 8434, 100])

    def test_invalid_inputs_raise(self):
        for bad in ("", "   ", "8434,,8437", ",8434", "8434,", "abc", "0", "-5", "12.3"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fw.parse_ids(bad)


class TestDefaultBackupDir(unittest.TestCase):
    def test_deterministic_timestamp_and_home(self):
        now = _dt.datetime(2026, 12, 26, 23, 3, 5)
        got = fw.default_backup_dir(now=now, home="/tmp/fakehome")
        self.assertEqual(
            got,
            os.path.join("/tmp/fakehome", ".hermes", "backups", "sgj-wm-20261226-230305"),
        )


class TestIsXhsUrl(unittest.TestCase):
    def test_valid_xhs_urls(self):
        valids = [
            "http://xhslink.com/o/abc123",
            "https://xhslink.cn/abc123",
            "https://www.xiaohongshu.com/explore/65a1b2c3d4e5f60718293a4b?xsec_token=xxx",
            "https://xiaohongshu.com/discovery/item/65a1b2c3d4e5f60718293a4b",
            "  HTTPS://WWW.XIAOHONGSHU.COM/explore/65a1b2c3d4e5f60718293a4b  ",
        ]
        for u in valids:
            with self.subTest(url=u):
                self.assertTrue(fw.is_xhs_url(u))

    def test_invalid_or_other_platform_urls(self):
        invalids = [
            None,
            "",
            "   ",
            "scan://local/123",
            "ftp://xiaohongshu.com/explore/123",
            "https://v.douyin.com/abc/",
            "https://evil.com/xiaohongshu.com/explore/123",
            "https://notxiaohongshu.com/explore/123",
        ]
        for u in invalids:
            with self.subTest(url=u):
                self.assertFalse(fw.is_xhs_url(u))


class TestValidateItemRecord(unittest.TestCase):
    def _base_row(self, **overrides):
        row = {
            "id": 8434,
            "platform": "小红书",
            "title": "测试视频",
            "media_type": "video",
            "local_path": "小红书/2026-12-26/测试视频",
            "original_url": "http://xhslink.com/o/abc123",
        }
        row.update(overrides)
        return row

    def test_valid_video_record(self):
        ok, err = fw.validate_item_record(self._base_row(), 8434)
        self.assertTrue(ok)
        self.assertEqual(err, "")

    def test_empty_media_type_allowed_for_dir_check(self):
        ok, err = fw.validate_item_record(self._base_row(media_type=""), 8434)
        self.assertTrue(ok)
        self.assertEqual(err, "")

    def test_missing_row(self):
        ok, err = fw.validate_item_record(None, 9999)
        self.assertFalse(ok)
        self.assertIn("9999", err)

    def test_non_xhs_platform_rejected(self):
        ok, err = fw.validate_item_record(self._base_row(platform="抖音"), 8434)
        self.assertFalse(ok)
        self.assertIn("小红书", err)

    def test_image_media_type_rejected(self):
        ok, err = fw.validate_item_record(self._base_row(media_type="image"), 8434)
        self.assertFalse(ok)
        self.assertIn("image", err)

    def test_empty_local_path_rejected(self):
        ok, err = fw.validate_item_record(self._base_row(local_path="   "), 8434)
        self.assertFalse(ok)
        self.assertIn("local_path", err)

    def test_non_xhs_url_rejected(self):
        ok, err = fw.validate_item_record(self._base_row(original_url="scan://abc"), 8434)
        self.assertFalse(ok)
        self.assertIn("original_url", err)


class TestResolveSafeSubpath(unittest.TestCase):
    def test_valid_subpath(self):
        root = "/tmp/sgj_media_root"
        got = fw.resolve_safe_subpath(root, "小红书/2026-12-26/某视频/")
        expected = str((Path(root).resolve() / "小红书" / "2026-12-26" / "某视频").resolve())
        self.assertEqual(got, expected)

    def test_backslash_normalized(self):
        root = "/tmp/sgj_media_root"
        got = fw.resolve_safe_subpath(root, r"小红书\2026-12-26\某视频")
        expected = str((Path(root).resolve() / "小红书" / "2026-12-26" / "某视频").resolve())
        self.assertEqual(got, expected)

    def test_rejects_escape_absolute_and_root_itself(self):
        root = "/tmp/sgj_media_root"
        for bad in ("", "  ", ".", "./", "/etc/passwd", r"\etc\passwd", "C:/foo", "../outside", "a/../../outside"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fw.resolve_safe_subpath(root, bad)

    def test_rejects_empty_root(self):
        with self.assertRaises(ValueError):
            fw.resolve_safe_subpath("", "小红书/2026-12-26/x")


class TestSafeDownloadTitle(unittest.TestCase):
    def test_sanitizes_illegal_chars_and_leading_dots(self):
        self.assertEqual(
            fw.safe_download_title("..我的:视频/测试\n标题?", 8434),
            "我的视频测试 标题",
        )

    def test_truncates_long_title(self):
        got = fw.safe_download_title("a" * 100, 8434, max_len=20)
        self.assertEqual(got, "a" * 20)

    def test_fallback_when_empty_or_dots(self):
        for raw in ("", None, "...", "///:::*?", "  \t\n "):
            with self.subTest(raw=raw):
                self.assertEqual(fw.safe_download_title(raw, 8437), "item_8437")


class TestSelectVideoFilename(unittest.TestCase):
    def test_single_mp4_ignores_thumb_and_hidden(self):
        name, err = fw.select_video_filename(
            ["_thumb.jpg", ".hidden.mp4", "_tmp.mp4", "海边日落.mp4"],
            dir_name="海边日落",
            preferred_title="海边日落",
        )
        self.assertEqual(name, "海边日落.mp4")
        self.assertEqual(err, "")

    def test_uppercase_mp4_supported(self):
        name, err = fw.select_video_filename(["VIDEO.MP4", "_thumb.jpg"])
        self.assertEqual(name, "VIDEO.MP4")
        self.assertEqual(err, "")

    def test_dot_prefixed_dir_allows_matching_dot_mp4(self):
        name, err = fw.select_video_filename(
            [".dot作品.mp4", "_thumb.jpg"],
            dir_name=".dot作品",
        )
        self.assertEqual(name, ".dot作品.mp4")
        self.assertEqual(err, "")

    def test_no_mp4_fails(self):
        name, err = fw.select_video_filename(["a_1.jpg", "a_2.jpg", "_thumb.jpg"])
        self.assertIsNone(name)
        self.assertIn("mp4", err)

    def test_live_photo_gallery_rejected(self):
        name, err = fw.select_video_filename(["图集_1.jpg", "图集_live1.mp4", "_thumb.jpg"])
        self.assertIsNone(name)
        self.assertIn("实况", err)

    def test_solo_live_named_video_without_images_allowed(self):
        name, err = fw.select_video_filename(["concert_live1.mp4", "_thumb.jpg"])
        self.assertEqual(name, "concert_live1.mp4")
        self.assertEqual(err, "")

    def test_non_live_preferred_over_live(self):
        name, err = fw.select_video_filename(["主视频.mp4", "主视频_live1.mp4"])
        self.assertEqual(name, "主视频.mp4")
        self.assertEqual(err, "")

    def test_multiple_mp4_disambiguated_by_title_or_dir(self):
        name, err = fw.select_video_filename(
            ["a.mp4", "目标标题.mp4"],
            dir_name="other",
            preferred_title="目标:标题",
        )
        self.assertEqual(name, "目标标题.mp4")
        self.assertEqual(err, "")

        name2, err2 = fw.select_video_filename(
            ["dirA.mp4", "other.mp4"],
            dir_name="dirA",
            preferred_title="unrelated",
        )
        self.assertEqual(name2, "dirA.mp4")
        self.assertEqual(err2, "")

    def test_multiple_ambiguous_mp4_rejected(self):
        name, err = fw.select_video_filename(
            ["a.mp4", "b.mp4"],
            dir_name="c",
            preferred_title="d",
        )
        self.assertIsNone(name)
        self.assertIn("多个 mp4", err)


class TestPickThumbTitle(unittest.TestCase):
    def test_prefers_matching_db_title_else_mp4_stem(self):
        self.assertEqual(fw.pick_thumb_title("标题A.mp4", "标题A"), "标题A")
        self.assertEqual(fw.pick_thumb_title("清洗后标题.mp4", "原始:标题"), "清洗后标题")
        self.assertEqual(fw.pick_thumb_title("VIDEO.MP4", ""), "VIDEO")


class TestParseFfprobeJson(unittest.TestCase):
    def test_standard_output(self):
        raw = json.dumps({
            "streams": [
                {"codec_type": "audio", "duration": "15.20"},
                {"codec_type": "video", "width": 1080, "height": 1920, "duration": "15.18"},
            ],
            "format": {"duration": "15.24"},
        })
        self.assertEqual(fw.parse_ffprobe_json(raw), (1080, 1920, 15.24))

    def test_fallback_to_video_stream_duration(self):
        raw = json.dumps({
            "streams": [
                {"codec_type": "video", "width": 720, "height": 1280, "duration": "12.5"},
            ],
            "format": {"duration": "N/A"},
        })
        self.assertEqual(fw.parse_ffprobe_json(raw), (720, 1280, 12.5))

    def test_invalid_or_empty_outputs(self):
        for raw in ("", "   ", "{broken", "[]", json.dumps({"streams": [], "format": {}})):
            with self.subTest(raw=raw):
                self.assertEqual(fw.parse_ffprobe_json(raw), (0, 0, 0.0))

    def test_rejects_bool_and_non_positive_values(self):
        raw = json.dumps({
            "streams": [{"codec_type": "video", "width": True, "height": -10, "duration": "-3"}],
            "format": {"duration": "NaN"},
        })
        self.assertEqual(fw.parse_ffprobe_json(raw), (0, 0, 0.0))


class TestParseDownloadResult(unittest.TestCase):
    def test_success_payload(self):
        res, err = fw.parse_download_result({
            "ok": True,
            "rel": "小红书/2026-12-26/测试视频",
            "nid": "65a1b2c3d4e5f60718293a4b",
            "real_url": "https://www.xiaohongshu.com/explore/65a1b2c3d4e5f60718293a4b",
            "src_tag": "orig",
            "warnings": ["提示1"],
        })
        self.assertEqual(err, "")
        self.assertIsNotNone(res)
        self.assertEqual(res.rel, "小红书/2026-12-26/测试视频")
        self.assertEqual(res.src_tag, "orig")
        self.assertEqual(res.warnings, ("提示1",))

    def test_error_and_malformed_payloads(self):
        res, err = fw.parse_download_result({"ok": False, "error": "XhsRiskBlocked: 验证码"})
        self.assertIsNone(res)
        self.assertIn("验证码", err)

        res2, err2 = fw.parse_download_result({"ok": True, "rel": ""})
        self.assertIsNone(res2)
        self.assertIn("rel", err2)

        res3, err3 = fw.parse_download_result("not-a-dict")
        self.assertIsNone(res3)
        self.assertTrue(bool(err3))


class TestValidateReplacement(unittest.TestCase):
    def test_passes_for_clean_1080p_even_when_old_wm_false_negative(self):
        # 对应背景实测 item 8437：旧文件 wm_detect 漏检为 False，新文件为 1080p orig 无水印
        old_m = fw.VideoMeta(size_bytes=5_000_000, width=720, height=1280, duration=20.0, wm_detected=False)
        new_m = fw.VideoMeta(size_bytes=12_000_000, width=1080, height=1920, duration=21.49, wm_detected=False)
        ok, err = fw.validate_replacement(old_m, new_m, new_src_tag="orig")
        self.assertTrue(ok)
        self.assertEqual(err, "")

    def test_rejects_watermark_detected(self):
        old_m = fw.VideoMeta(size_bytes=5_000_000, width=720, height=1280, duration=20.0, wm_detected=True)
        new_m = fw.VideoMeta(size_bytes=12_000_000, width=1080, height=1920, duration=20.0, wm_detected=True)
        ok, err = fw.validate_replacement(old_m, new_m, new_src_tag="orig")
        self.assertFalse(ok)
        self.assertIn("水印", err)

    def test_rejects_known_watermark_src_tag(self):
        old_m = fw.VideoMeta(size_bytes=5_000_000, width=720, height=1280, duration=20.0, wm_detected=True)
        new_m = fw.VideoMeta(size_bytes=5_000_000, width=720, height=1280, duration=20.0, wm_detected=False)
        for bad_tag in ("259", "wm", "WM"):
            with self.subTest(tag=bad_tag):
                ok, err = fw.validate_replacement(old_m, new_m, new_src_tag=bad_tag)
                self.assertFalse(ok)
                self.assertIn("水印流", err)

    def test_rejects_duration_diff_ge_1_5(self):
        old_m = fw.VideoMeta(size_bytes=5_000_000, width=720, height=1280, duration=20.0, wm_detected=True)
        new_exact = fw.VideoMeta(size_bytes=10_000_000, width=1080, height=1920, duration=21.5, wm_detected=False)
        ok1, err1 = fw.validate_replacement(old_m, new_exact, new_src_tag="orig")
        self.assertFalse(ok1)
        self.assertIn("时长差过大", err1)

        new_far = fw.VideoMeta(size_bytes=10_000_000, width=1080, height=1920, duration=15.0, wm_detected=False)
        ok2, err2 = fw.validate_replacement(old_m, new_far, new_src_tag="orig")
        self.assertFalse(ok2)
        self.assertIn("时长差过大", err2)

    def test_rejects_zero_duration_or_invalid_video(self):
        valid = fw.VideoMeta(size_bytes=5_000_000, width=1080, height=1920, duration=10.0, wm_detected=False)
        no_dur = fw.VideoMeta(size_bytes=5_000_000, width=1080, height=1920, duration=0.0, wm_detected=False)
        no_res = fw.VideoMeta(size_bytes=5_000_000, width=0, height=1920, duration=10.0, wm_detected=False)

        self.assertFalse(fw.validate_replacement(no_dur, valid)[0])
        self.assertFalse(fw.validate_replacement(valid, no_dur)[0])
        self.assertFalse(fw.validate_replacement(valid, no_res)[0])


class TestPlanBackupPath(unittest.TestCase):
    def test_default_and_collision_suffix(self):
        self.assertEqual(
            fw.plan_backup_path("/backups/sgj-wm-1", 8434, "原视频.mp4"),
            os.path.join("/backups/sgj-wm-1", "8434", "原视频.mp4"),
        )
        self.assertEqual(
            fw.plan_backup_path("/backups/sgj-wm-1", 8434, "原视频.mp4", existing_names=["原视频.mp4"]),
            os.path.join("/backups/sgj-wm-1", "8434", "原视频__2.mp4"),
        )
        self.assertEqual(
            fw.plan_backup_path(
                "/backups/sgj-wm-1",
                8434,
                "原视频.mp4",
                existing_names=["原视频.mp4", "原视频__2.mp4"],
            ),
            os.path.join("/backups/sgj-wm-1", "8434", "原视频__3.mp4"),
        )

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(ValueError):
            fw.plan_backup_path("", 8434, "a.mp4")
        with self.assertRaises(ValueError):
            fw.plan_backup_path("/b", 0, "a.mp4")
        for bad_name in ("", ".", "..", "../a.mp4", "sub/a.mp4", r"sub\a.mp4"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValueError):
                    fw.plan_backup_path("/b", 8434, bad_name)


class TestDbUpdateHelpers(unittest.TestCase):
    def test_compute_cover_path(self):
        self.assertEqual(
            fw.compute_cover_path("小红书/2026-12-26/视频A"),
            "小红书/2026-12-26/视频A/_thumb.jpg",
        )
        self.assertEqual(
            fw.compute_cover_path(r"/小红书\2026-12-26\视频A/"),
            "小红书/2026-12-26/视频A/_thumb.jpg",
        )
        with self.assertRaises(ValueError):
            fw.compute_cover_path("   ")

    def test_build_db_update_fields_fills_missing_cover_only(self):
        f_missing = fw.build_db_update_fields(
            "小红书/2026-12-26/视频A", "", "v2:1:abc", thumb_exists=True
        )
        self.assertEqual(
            f_missing,
            {
                "fingerprint": "v2:1:abc",
                "src_tag": "orig",
                "cover_path": "小红书/2026-12-26/视频A/_thumb.jpg",
            },
        )

        f_none = fw.build_db_update_fields(
            "小红书/2026-12-26/视频A", None, "v2:1:abc", thumb_exists=True
        )
        self.assertIn("cover_path", f_none)

        f_existing = fw.build_db_update_fields(
            "小红书/2026-12-26/视频A",
            "小红书/2026-12-26/视频A/_thumb.jpg",
            "v2:1:abc",
            thumb_exists=True,
        )
        self.assertEqual(f_existing, {"fingerprint": "v2:1:abc", "src_tag": "orig"})

        f_no_thumb = fw.build_db_update_fields(
            "小红书/2026-12-26/视频A", "", "v2:1:abc", thumb_exists=False
        )
        self.assertEqual(f_no_thumb, {"fingerprint": "v2:1:abc", "src_tag": "orig"})

    def test_build_update_sql_whitelist_and_order(self):
        sql, params = fw.build_update_sql(
            {"cover_path": "a/_thumb.jpg", "src_tag": "orig", "fingerprint": "v2:1:xyz"},
            8434,
        )
        self.assertEqual(
            sql,
            "UPDATE items SET fingerprint=?, src_tag=?, cover_path=? WHERE id=?",
        )
        self.assertEqual(params, ["v2:1:xyz", "orig", "a/_thumb.jpg", 8434])

        with self.assertRaises(ValueError):
            fw.build_update_sql({}, 8434)
        with self.assertRaises(ValueError):
            fw.build_update_sql({"local_path": "evil"}, 8434)

    def test_apply_db_update_in_memory_sqlite(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY,
                    platform TEXT,
                    title TEXT,
                    original_url TEXT,
                    local_path TEXT,
                    cover_path TEXT,
                    src_tag TEXT,
                    fingerprint TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO items VALUES (8434, '小红书', '视频A', 'http://xhslink.com/1', "
                "'小红书/2026-12-26/视频A', '', '259', 'v2:1:old')"
            )
            conn.execute(
                "INSERT INTO items VALUES (8437, '小红书', '视频B', 'http://xhslink.com/2', "
                "'小红书/2026-12-26/视频B', '小红书/2026-12-26/视频B/_thumb.jpg', 'orig', 'v2:1:old2')"
            )
            conn.commit()

            fields_a = fw.build_db_update_fields(
                "小红书/2026-12-26/视频A", "", "v2:1:newA", thumb_exists=True
            )
            self.assertEqual(fw.apply_db_update(conn, 8434, fields_a), 1)

            fields_b = fw.build_db_update_fields(
                "小红书/2026-12-26/视频B",
                "小红书/2026-12-26/视频B/_thumb.jpg",
                "v2:1:newB",
                thumb_exists=True,
            )
            self.assertEqual(fw.apply_db_update(conn, 8437, fields_b), 1)

            row_a = conn.execute(
                "SELECT local_path, cover_path, src_tag, fingerprint FROM items WHERE id=8434"
            ).fetchone()
            self.assertEqual(
                row_a,
                ("小红书/2026-12-26/视频A", "小红书/2026-12-26/视频A/_thumb.jpg", "orig", "v2:1:newA"),
            )

            row_b = conn.execute(
                "SELECT local_path, cover_path, src_tag, fingerprint FROM items WHERE id=8437"
            ).fetchone()
            self.assertEqual(
                row_b,
                ("小红书/2026-12-26/视频B", "小红书/2026-12-26/视频B/_thumb.jpg", "orig", "v2:1:newB"),
            )

            with self.assertRaises(RuntimeError):
                fw.apply_db_update(conn, 99999, {"fingerprint": "v2:1:x", "src_tag": "orig"})
        finally:
            conn.close()


class TestFormattingAndCli(unittest.TestCase):
    def test_format_size_and_resolution(self):
        self.assertEqual(fw.format_size(0), "0 B")
        self.assertEqual(fw.format_size(-10), "0 B")
        self.assertEqual(fw.format_size(512), "512 B")
        self.assertEqual(fw.format_size(1024), "1.00 KB")
        self.assertEqual(fw.format_size(1024 * 1024), "1.00 MB")
        self.assertEqual(fw.format_size(1024 * 1024 * 1024), "1.00 GB")
        self.assertEqual(fw.format_resolution(1080, 1920), "1080x1920")
        self.assertEqual(fw.format_resolution(0, 1920), "未知")

    def test_format_item_report_and_summary(self):
        old_m = fw.VideoMeta(size_bytes=4 * 1024 * 1024, width=720, height=1280, duration=15.0, wm_detected=True)
        new_m = fw.VideoMeta(size_bytes=10 * 1024 * 1024, width=1080, height=1920, duration=15.05, wm_detected=False)
        rep = fw.ItemReport(
            item_id=8434,
            status="applied",
            title="海边视频",
            old_src_tag="orig",
            new_src_tag="orig",
            old_meta=old_m,
            new_meta=new_m,
            backup_path="/backups/8434/海边视频.mp4",
            new_fingerprint="v2:1:abcdef",
            cover_updated="小红书/2026-12-26/海边视频/_thumb.jpg",
        )
        text = fw.format_item_report(rep)
        self.assertIn("[id=8434]", text)
        self.assertIn("已替换", text)
        self.assertIn("4.00 MB -> 10.00 MB", text)
        self.assertIn("720x1280 -> 1080x1920", text)
        self.assertIn("True -> False", text)
        self.assertIn("/backups/8434/海边视频.mp4", text)
        self.assertIn("已补全 小红书/2026-12-26/海边视频/_thumb.jpg", text)

        fail_rep = fw.ItemReport(item_id=8437, status="rejected", error="新视频水印检测为 True")
        summary = fw.format_summary([rep, fail_rep], apply=True)
        self.assertIn("共 2 条", summary)
        self.assertIn("成功 1", summary)
        self.assertIn("校验未通过 1", summary)
        self.assertIn("失败 0", summary)

    def test_arg_parser_defaults_and_overrides(self):
        parser = fw.build_arg_parser("/default/media", "/default/db.sqlite", "/default/backup")
        args = parser.parse_args(["--ids", "8434,8437"])
        self.assertEqual(args.ids, "8434,8437")
        self.assertFalse(args.apply)
        self.assertEqual(args.media_root, "/default/media")
        self.assertEqual(args.db, "/default/db.sqlite")
        self.assertEqual(args.backup_dir, "/default/backup")

        args2 = parser.parse_args([
            "--ids", "8434",
            "--apply",
            "--media-root", "/m",
            "--db", "/d.db",
            "--backup-dir", "/bk",
        ])
        self.assertTrue(args2.apply)
        self.assertEqual(args2.media_root, "/m")
        self.assertEqual(args2.db, "/d.db")
        self.assertEqual(args2.backup_dir, "/bk")

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args([])


if __name__ == "__main__":
    unittest.main()
