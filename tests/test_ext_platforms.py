#!/usr/bin/env python3
"""
纯函数单元测试（不联网、不启真实子进程）：
- YouTube 单视频 URL 规范化（watch?v= / youtu.be / shorts / entries id）
- YouTube 频道 URL 规范化（strip query/hash + 无 tab 补 /videos）
- YouTube / TikTok flat-playlist entries 解析
- _build_ytdlp_argv / _build_ytdlp_env / _run_ytdlp（注入 run_fn）
- _platform_label / detect_profile_platform / PROFILE_PARSERS
"""
import logging
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def _install_fallback_stubs_if_missing():
    """仅当精简目录缺失同级依赖模块时注入轻量桩，完整仓库下原样导入真实模块。"""
    try:
        import logger  # noqa: F401
    except ModuleNotFoundError:
        mod = types.ModuleType("logger")
        mod.log = logging.getLogger("test_ext_platforms")
        sys.modules["logger"] = mod

    try:
        import queue_manager  # noqa: F401
    except ModuleNotFoundError:
        mod = types.ModuleType("queue_manager")
        mod.load_queue = lambda: []
        mod.save_queue = lambda q: None
        sys.modules["queue_manager"] = mod

    try:
        import gallery_check  # noqa: F401
    except ModuleNotFoundError:
        mod = types.ModuleType("gallery_check")
        mod.STATUS_COMPLETE = "complete"
        mod.check_gallery_completeness = lambda image_list, indices: types.SimpleNamespace(
            is_complete=False, expected_count=0, reason="stub"
        )
        sys.modules["gallery_check"] = mod


_install_fallback_stubs_if_missing()

import download_worker  # noqa: E402


class TestYoutubeUrlNormalization(unittest.TestCase):
    @unittest.skip('YouTube 已下线，已移除视频 ID 校验规则')
    def test_watch_urls_normalized(self):
        cases = [
            (
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "http://youtube.com/watch?list=PL123&v=dQw4w9WgXcQ&t=42s#top",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://m.youtube.com/watch?v=abc_123-XYZ&si=foo",
                "https://www.youtube.com/watch?v=abc_123-XYZ",
            ),
            (
                "https://music.youtube.com/watch?v=abc_123-XYZ",
                "https://www.youtube.com/watch?v=abc_123-XYZ",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(download_worker.normalize_youtube_url(raw), expected)

    @unittest.skip('YouTube 已下线，已移除视频 ID 校验规则')
    def test_youtu_be_and_shorts_normalized(self):
        cases = [
            (
                "https://youtu.be/dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://youtu.be/dQw4w9WgXcQ?si=abcdef&t=15",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://www.youtube.com/shorts/dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://www.youtube.com/shorts/dQw4w9WgXcQ/?feature=share",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "watch?v=dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(download_worker.normalize_youtube_url(raw), expected)

    def test_invalid_youtube_video_urls_rejected(self):
        bad_inputs = [
            "",
            "   ",
            "https://www.youtube.com/@MrBeast",
            "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA",
            "https://www.youtube.com/watch?list=PL12345",
            "https://youtu.be/",
            "https://example.com/watch?v=dQw4w9WgXcQ",
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    download_worker.normalize_youtube_url(bad)


class TestYoutubeProfileUrlNormalization(unittest.TestCase):
    def test_channel_urls_append_videos_and_strip_query_hash(self):
        cases = [
            (
                "https://www.youtube.com/@handle",
                "https://www.youtube.com/@handle/videos",
            ),
            (
                "https://www.youtube.com/@handle/",
                "https://www.youtube.com/@handle/videos",
            ),
            (
                "https://www.youtube.com/@handle?si=123#about",
                "https://www.youtube.com/@handle/videos",
            ),
            (
                "https://www.youtube.com/@handle/videos",
                "https://www.youtube.com/@handle/videos",
            ),
            (
                "https://www.youtube.com/@handle/videos?view=0&sort=dd#top",
                "https://www.youtube.com/@handle/videos",
            ),
            (
                "https://www.youtube.com/@handle/shorts?si=1",
                "https://www.youtube.com/@handle/shorts",
            ),
            (
                "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA?foo=1#bar",
                "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA/videos",
            ),
            (
                "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA/videos",
                "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA/videos",
            ),
            (
                "https://www.youtube.com/c/CustomChan?sub_confirmation=1",
                "https://www.youtube.com/c/CustomChan/videos",
            ),
            (
                "https://www.youtube.com/user/LegacyUser#section",
                "https://www.youtube.com/user/LegacyUser/videos",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    download_worker.normalize_youtube_profile_url(raw), expected
                )

    def test_invalid_profile_urls_rejected(self):
        bad_inputs = [
            "",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/@",
            "https://www.youtube.com/channel/",
            "https://example.com/@handle",
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    download_worker.normalize_youtube_profile_url(bad)


class TestFlatPlaylistEntriesParsing(unittest.TestCase):
    @unittest.skip('YouTube 已下线，播放列表解析依赖已移除的视频 ID 校验规则')
    def test_parse_youtube_entries_handles_pure_id_and_watch_query(self):
        entries = [
            {"id": "dQw4w9WgXcQ", "title": "v1"},
            {"id": "watch?v=abc_123-XYZ", "title": "v2"},
            {"id": "dQw4w9WgXcQ", "title": "dup"},
            {"_type": "playlist", "id": "UCX6OQ3DkcsbYNE6H8uQQuVA"},
            {"id": "", "url": "https://www.youtube.com/shorts/shortId_99"},
            None,
        ]
        got = download_worker._parse_youtube_entries(entries)
        self.assertEqual(
            got,
            [
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=abc_123-XYZ",
                "https://www.youtube.com/watch?v=shortId_99",
            ],
        )

    def test_parse_tiktok_entries_prefers_url_and_falls_back_to_id(self):
        entries = [
            {"url": "https://www.tiktok.com/@alice/video/7300001", "id": "7300001"},
            {"id": "7300002"},
            {"url": "", "id": "7300001"},
            None,
        ]
        got = download_worker._parse_tiktok_entries(entries, "alice")
        self.assertEqual(
            got,
            [
                "https://www.tiktok.com/@alice/video/7300001",
                "https://www.tiktok.com/@alice/video/7300002",
            ],
        )


class TestYtdlpCommandAndRunner(unittest.TestCase):
    def test_build_ytdlp_argv_with_proxy(self):
        with mock.patch.object(
            download_worker, "PROXY_URL", "http://172.17.0.1:2080"
        ):
            argv = download_worker._build_ytdlp_argv(
                ["-J", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
            )
        self.assertEqual(
            argv,
            [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "--no-playlist",
                "--proxy",
                "http://172.17.0.1:2080",
                "-J",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ],
        )

    def test_build_ytdlp_env_prepends_vendor_to_pythonpath(self):
        expected_vendor = os.path.join(os.path.dirname(_HERE), 'vendor')
        self.assertEqual(download_worker.YTDLP_VENDOR_DIR, expected_vendor)
        env_empty = download_worker._build_ytdlp_env({"PATH": "/usr/bin"})
        self.assertEqual(env_empty["PYTHONPATH"], download_worker.YTDLP_VENDOR_DIR)

        env_existing = download_worker._build_ytdlp_env(
            {"PYTHONPATH": "/custom/pkg", "PATH": "/usr/bin"}
        )
        self.assertEqual(
            env_existing["PYTHONPATH"],
            f"{download_worker.YTDLP_VENDOR_DIR}{os.pathsep}/custom/pkg",
        )

    def test_run_ytdlp_injected_runner_success_and_failure_tail_200(self):
        calls = []

        def fake_ok(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b'{"title":"ok"}', stderr=b""
            )

        with mock.patch.object(
            download_worker, "PROXY_URL", "http://172.17.0.1:2080"
        ):
            res = download_worker._run_ytdlp(
                ["-J", "https://www.tiktok.com/@u/video/1"],
                timeout=123,
                run_fn=fake_ok,
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(
            cmd[:7],
            [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "--no-playlist",
                "--proxy",
                "http://172.17.0.1:2080",
            ],
        )
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["timeout"], 123)
        self.assertTrue(
            kwargs["env"]["PYTHONPATH"] == download_worker.YTDLP_VENDOR_DIR
            or kwargs["env"]["PYTHONPATH"].startswith(download_worker.YTDLP_VENDOR_DIR + os.pathsep)
        )

        long_stderr = ("HEAD_" * 30 + "TAIL_MARKER_" + ("Z" * 195)).encode("utf-8")

        def fake_fail(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout=b"", stderr=long_stderr
            )

        with self.assertRaises(RuntimeError) as ctx:
            download_worker._run_ytdlp(["-J", "https://youtu.be/dQw4w9WgXcQ"], run_fn=fake_fail)
        err_msg = str(ctx.exception)
        self.assertEqual(len(err_msg), 200)
        self.assertEqual(err_msg, long_stderr.decode("utf-8")[-200:])


class TestPlatformLabelsAndProfileDetection(unittest.TestCase):
    def test_platform_label_and_profile_detection(self):
        self.assertEqual(download_worker._platform_label("https://www.tiktok.com/@a/video/1"), "TikTok")
        self.assertEqual(download_worker.detect_profile_platform("https://www.tiktok.com/@katya.kamiron"), "tiktok")
        self.assertIn("tiktok", download_worker.PROFILE_PARSERS)

    def test_youtube_not_wired(self):
        self.assertNotIn("youtube", download_worker.PROFILE_PARSERS)
        self.assertEqual(download_worker._platform_label("https://youtu.be/dQw4w9WgXcQ"), "未知平台")
        self.assertEqual(download_worker.detect_profile_platform("https://www.youtube.com/@nicoyen_233"), "")
