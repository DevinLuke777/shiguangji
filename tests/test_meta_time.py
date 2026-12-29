import json
import os
import sys
import types
import unittest
from datetime import datetime, timezone, timedelta
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import db as _db  # noqa: F401
except ModuleNotFoundError:
    _fake_db = types.ModuleType("db")
    for _fn in (
        "get_conn",
        "insert_item",
        "get_item_by_url",
        "get_item_by_fingerprint",
        "get_item_by_content_key",
        "item_exists_by_path",
        "is_path_referenced",
    ):
        setattr(_fake_db, _fn, mock.MagicMock())
    sys.modules["db"] = _fake_db

import ingest


TZ_BJ = timezone(timedelta(hours=8))


class TestWeiboMetadata(unittest.TestCase):
    def test_weibo_time_and_limits(self):
        status = {'text': '<b>正文</b>&amp;' + 'x' * 510,
                  'created_at': 'Fri Jun 09 20:17:12 +0800 2023',
                  'user': {'screen_name': '作者', 'avatar_large': 'avatar'}}
        with mock.patch('weibo_parse.get_status', return_value=status) as show:
            data = ingest.get_meta_weibo('https://t.cn/sample')
        show.assert_called_once_with('https://t.cn/sample')
        self.assertEqual(data, {'title': '正文&' + 'x' * 47, 'content': '正文&' + 'x' * 497,
                                'author_name': '作者', 'author_avatar': 'avatar',
                                'post_time': '2023-06-09 20:17:12'})

    def test_weibo_error_returns_empty(self):
        with mock.patch('weibo_parse.get_status', side_effect=TimeoutError):
            self.assertEqual(ingest.get_meta_weibo('https://t.cn/sample'), {})


class TestPureTimeFunctions(unittest.TestCase):
    def test_ts_to_beijing_valid(self):
        self.assertEqual(ingest.ts_to_beijing(1792587591), "2026-10-21 20:59:51")
        self.assertEqual(ingest.ts_to_beijing("1792587591"), "2026-10-21 20:59:51")
        self.assertEqual(ingest.ts_to_beijing(1792587591.9), "2026-10-21 20:59:51")
        self.assertEqual(ingest.ts_to_beijing(0), "1970-01-01 08:00:00")

    def test_ts_to_beijing_invalid(self):
        for bad in (None, True, False, "", "   ", "abc", float("nan"), float("inf"), 10**20, [], {}):
            with self.subTest(bad=bad):
                self.assertIsNone(ingest.ts_to_beijing(bad))

    def test_douyin_time_from_id_valid(self):
        # 实测样本：7699105080172095931 >> 32 == 1792587591 (UTC) -> 2026-10-21 20:59:51 (UTC+8)
        self.assertEqual(ingest.douyin_time_from_id("7699105080172095931"), "2026-10-21 20:59:51")
        self.assertEqual(ingest.douyin_time_from_id(7699105080172095931), "2026-10-21 20:59:51")
        self.assertEqual(ingest.douyin_time_from_id("  7699105080172095931  "), "2026-10-21 20:59:51")

        # 下界：2018-01-01 00:00:00+08:00 (ts = 1514736000)
        min_id = 1514736000 << 32
        self.assertEqual(ingest.douyin_time_from_id(str(min_id)), "2018-01-01 00:00:00")

        # 上界内：当前时间 + 12 小时
        near_future_dt = datetime.now(TZ_BJ).replace(microsecond=0) + timedelta(hours=12)
        near_future_id = int(near_future_dt.timestamp()) << 32
        self.assertEqual(
            ingest.douyin_time_from_id(near_future_id),
            near_future_dt.strftime("%Y-%m-%d %H:%M:%S"),
        )

    def test_douyin_time_from_id_invalid_and_out_of_range(self):
        # 早于 2018-01-01 00:00:00+08:00（仍为 19 位 ID）
        before_2018_id = 1514735999 << 32
        year_2017_id = 1483228800 << 32
        # 超过当前时间 + 1 天（仍为 19 位 ID）
        too_future_dt = datetime.now(TZ_BJ) + timedelta(days=2)
        too_future_id = int(too_future_dt.timestamp()) << 32

        invalid_cases = [
            None,
            "",
            "   ",
            True,
            False,
            -7699105080172095931,
            7699105080172095931.0,
            "not_digits_at_all!!",
            "769910508017209593a",
            "123456789012345",          # 15 位非雪花 ID
            "769910508017209593",       # 18 位
            "76991050801720959310",     # 20 位
            "0000000000000000000",      # 19 位零
            str(before_2018_id),
            year_2017_id,
            str(too_future_id),
            "9999999999999999999",
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                self.assertIsNone(ingest.douyin_time_from_id(bad))

    def test_parse_fxtwitter_time_valid(self):
        # 标准 fxtwitter created_at (+0000 -> +0800)
        self.assertEqual(
            ingest.parse_fxtwitter_time("Mon Dec 07 14:15:31 +0000 2026"),
            "2026-12-07 22:15:31",
        )
        # 跨日/跨年进位（UTC 2025-12-31 18:30:00 -> 北京 2026-01-01 02:30:00）
        self.assertEqual(
            ingest.parse_fxtwitter_time("Wed Dec 31 18:30:00 +0000 2025"),
            "2026-01-01 02:30:00",
        )
        # 非零时区偏移（-0500 == UTC 14:15:31 -> 北京 22:15:31）
        self.assertEqual(
            ingest.parse_fxtwitter_time("Mon Dec 07 09:15:31 -0500 2026"),
            "2026-12-07 22:15:31",
        )
        # ISO-8601 UTC 兼容
        self.assertEqual(
            ingest.parse_fxtwitter_time("2026-12-07T14:15:31Z"),
            "2026-12-07 22:15:31",
        )

    def test_parse_fxtwitter_time_invalid(self):
        invalid_cases = [
            None,
            "",
            "   ",
            1796652931,
            [],
            "invalid date",
            "Mon Foo 07 14:15:31 +0000 2026",
            "Mon Feb 30 14:15:31 +0000 2026",
            "Mon Dec 07 25:00:00 +0000 2026",
            "2026-12-07 14:15:31",  # 无时区信息
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                self.assertIsNone(ingest.parse_fxtwitter_time(bad))

    def test_parse_yt_timestamp_valid(self):
        # 1796652931 == 2026-12-07 14:15:31 UTC -> 2026-12-07 22:15:31 北京时间
        self.assertEqual(ingest.parse_yt_timestamp(1796652931), "2026-12-07 22:15:31")
        self.assertEqual(ingest.parse_yt_timestamp(1796652931.75), "2026-12-07 22:15:31")
        self.assertEqual(ingest.parse_yt_timestamp("1796652931"), "2026-12-07 22:15:31")
        self.assertEqual(
            ingest.parse_yt_timestamp({"timestamp": 1796652931, "title": "demo"}),
            "2026-12-07 22:15:31",
        )

    def test_parse_yt_timestamp_invalid(self):
        invalid_cases = [
            None,
            0,
            -10,
            True,
            False,
            "",
            "not-a-ts",
            float("nan"),
            float("inf"),
            1796652931000,  # 13 位毫秒越界
            {},
            {"timestamp": None},
            {"timestamp": 0},
            {"timestamp": "bad"},
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                self.assertIsNone(ingest.parse_yt_timestamp(bad))

    def test_extract_douyin_id_from_text(self):
        self.assertEqual(
            ingest.extract_douyin_id_from_text("https://www.douyin.com/video/7699105080172095931?modeFrom="),
            "7699105080172095931",
        )
        self.assertEqual(
            ingest.extract_douyin_id_from_text('{"aweme_id":"7699105080172095931"}'),
            "7699105080172095931",
        )
        self.assertEqual(
            ingest.extract_douyin_id_from_text(r'\"aweme_id\":\"7699105080172095931\"'),
            "7699105080172095931",
        )
        self.assertIsNone(ingest.extract_douyin_id_from_text("https://www.douyin.com/"))


class TestPlatformMetaHandlers(unittest.TestCase):
    def test_get_meta_douyin_direct_urls(self):
        detail = {"title": "抖音作品", "author": {"name": "作者A", "avatar": "https://a.example/1.jpg"}}
        urls = [
            "https://www.douyin.com/video/7699105080172095931",
            "https://www.douyin.com/note/7699105080172095931",
            "https://www.iesdouyin.com/share/video/7699105080172095931/?region=CN",
            "https://www.iesdouyin.com/share/note/7699105080172095931/",
        ]
        with mock.patch.object(ingest.douyin_parse, "get_detail", return_value=detail), \
             mock.patch.object(ingest.douyin_parse._PUBLIC, "open") as m_urlopen:
            for u in urls:
                with self.subTest(url=u):
                    meta = ingest.get_meta_douyin(u)
                    self.assertEqual(meta["title"], "抖音作品")
                    self.assertEqual(meta["author_name"], "作者A")
                    self.assertEqual(meta["post_time"], "2026-10-21 20:59:51")
            m_urlopen.assert_not_called()

    def test_get_meta_douyin_short_url_redirect_and_html_fallback(self):
        detail = {"title": "短链作品", "author": {"name": "作者B"}}

        # 1) 重定向最终 URL 含 19 位 ID
        resp_redirect = mock.MagicMock()
        resp_redirect.geturl.return_value = "https://www.iesdouyin.com/share/video/7699105080172095931/"
        resp_redirect.read.return_value = b""
        with mock.patch.object(ingest.douyin_parse, "get_detail", return_value=detail), \
             mock.patch.object(ingest.douyin_parse._PUBLIC, "open", return_value=resp_redirect):
            meta = ingest.get_meta_douyin("https://v.douyin.com/iYabcde/")
            self.assertEqual(meta["title"], "短链作品")
            self.assertEqual(meta["post_time"], "2026-10-21 20:59:51")

        # 2) 重定向 URL 不含 ID，从 HTML 的 aweme_id 提取
        resp_html = mock.MagicMock()
        resp_html.geturl.return_value = "https://www.douyin.com/ page"
        resp_html.read.return_value = b'<script>{"aweme_id":"7699105080172095931"}</script>'
        with mock.patch.object(ingest.douyin_parse, "get_detail", return_value=detail), \
             mock.patch.object(ingest.douyin_parse._PUBLIC, "open", return_value=resp_html):
            meta2 = ingest.get_meta_douyin("https://v.douyin.com/iYfgHij/")
            self.assertEqual(meta2["post_time"], "2026-10-21 20:59:51")

        # 3) 短链展开失败，没有作品 ID 时不请求详情
        with mock.patch.object(ingest.douyin_parse, "get_detail") as fetch_detail, \
             mock.patch.object(ingest.douyin_parse._PUBLIC, "open", side_effect=OSError("timeout")):
            self.assertEqual(ingest.get_meta_douyin("https://v.douyin.com/iYfail/"), {})
            fetch_detail.assert_not_called()

    def test_get_meta_x_fxtwitter(self):
        payload = json.dumps({
            "code": 200,
            "tweet": {
                "created_at": "Mon Dec 07 14:15:31 +0000 2026",
                "text": "A" * 600,
                "author": {"name": "Alice"},
            },
        })
        with mock.patch.object(ingest, "fetch", return_value=payload) as m_fetch:
            meta = ingest.get_meta_x("https://x.com/alice/status/1865400000000000000?s=20")
            m_fetch.assert_called_once_with(
                "https://api.fxtwitter.com/alice/status/1865400000000000000",
                timeout=20,
            )
            self.assertEqual(meta["post_time"], "2026-12-07 22:15:31")
            self.assertEqual(meta["author_name"], "Alice")
            self.assertEqual(len(meta["content"]), 500)

        with mock.patch.object(ingest, "fetch", side_effect=OSError("net err")):
            self.assertEqual(ingest.get_meta_x("https://x.com/alice/status/123"), {})
        self.assertEqual(ingest.get_meta_x("https://x.com/not_a_status"), {})

    def test_get_meta_tiktok_yt_dlp(self):
        yt_json = json.dumps({
            "timestamp": 1796652931,
            "title": "TikTok Clip",
            "uploader": "CreatorX",
        }).encode("utf-8")
        proc_ok = mock.MagicMock(returncode=0, stdout=yt_json)
        with mock.patch.object(ingest.subprocess, "run", return_value=proc_ok) as m_run:
            url = "https://www.tiktok.com/@creatorx/video/7440000000000000000"
            meta = ingest.get_meta_tiktok(url)
            self.assertEqual(meta, {
                "title": "TikTok Clip",
                "author_name": "CreatorX",
                "post_time": "2026-12-07 22:15:31",
            })
            args, kwargs = m_run.call_args
            self.assertEqual(
                args[0],
                [
                    sys.executable, "-m", "yt_dlp",
                    "--no-warnings", "--skip-download", "-J",
                    "--proxy", ingest.PROXY_URL, url,
                ],
            )
            self.assertEqual(kwargs["timeout"], 90)
            self.assertTrue(kwargs["capture_output"])
            expected_vendor = os.path.join(os.path.dirname(os.path.abspath(ingest.__file__)), "vendor")
            self.assertTrue(kwargs["env"]["PYTHONPATH"].startswith(expected_vendor + os.pathsep))

        proc_fail = mock.MagicMock(returncode=1, stdout=b"")
        with mock.patch.object(ingest.subprocess, "run", return_value=proc_fail):
            self.assertEqual(ingest.get_meta_tiktok("https://www.tiktok.com/@a/video/1"), {})


if __name__ == "__main__":
    unittest.main()
