import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import download_worker as dw
from utils import split_item_media


_FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 32)
_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 24)
_FAKE_GIF = b"GIF89a" + (b"\x00" * 16)
_FAKE_JPG = b"\xff\xd8\xff\xe0" + (b"\x00" * 16)

_DY_URL = "https://www.iesdouyin.com/share/video/7400000000000000001/"
_DATE = "2026-12-29"


class _FakeResp:
    def __init__(self, data: bytes, headers=None, length=None):
        self._data = data
        self._pos = 0
        self.headers = headers
        self.length = length
        self.read_sizes = []
        self.closed = False

    def read(self, amt=-1):
        self.read_sizes.append(amt)
        if self._pos >= len(self._data):
            return b""
        if amt is None or amt < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class TestDouyinDirectDownload(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="dy_direct_")
        self.media_dir = os.path.join(self.tmp_dir, "media")
        self.staging_dir = os.path.join(self.tmp_dir, "staging")
        os.makedirs(self.media_dir, exist_ok=True)
        os.makedirs(self.staging_dir, exist_ok=True)
        self.thumb_calls = []

        self._patch(mock.patch.object(dw, "MEDIA", self.media_dir))
        self._patch(mock.patch.object(dw, "today", return_value=_DATE))
        self._patch(
            mock.patch.object(
                dw,
                "gen_thumb",
                side_effect=lambda d, title, is_video=False: self.thumb_calls.append(
                    (d, title, is_video)
                ),
            )
        )
        self._patch(
            mock.patch.dict(os.environ, {"LITE_STAGING_DIR": self.staging_dir})
        )
        self._patch(mock.patch.object(dw, "WARN", []))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def test_video_direct_download_success(self):
        parse_payload = (
            {
                "title": "测试抖音视频",
                "author": {"name": "抖音作者甲"},
                "video_url": "https://cdn.douyin.example/v1080.mp4",
                "images": [],
            }
        )
        seen_requests = []

        def fake_open(req, timeout=None):
            seen_requests.append((req.full_url, dict(req.header_items())))
            return _FakeResp(_FAKE_MP4)

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            rel, title, platform, author = dw.download_douyin(_DY_URL)

        expected_dir = os.path.join(self.media_dir, "抖音", _DATE, "测试抖音视频")
        expected_mp4 = os.path.join(expected_dir, "测试抖音视频.mp4")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "测试抖音视频"))
        self.assertEqual(title, "测试抖音视频")
        self.assertEqual(platform, "抖音")
        self.assertEqual(author, "抖音作者甲")
        self.assertTrue(os.path.isdir(expected_dir))
        self.assertTrue(os.path.isfile(expected_mp4))
        with open(expected_mp4, "rb") as f:
            self.assertEqual(f.read(), _FAKE_MP4)
        self.assertFalse(any("_audio" in name for name in os.listdir(expected_dir)))
        self.assertEqual(self.thumb_calls, [(expected_dir, "测试抖音视频", True)])
        mock_sleep.assert_not_called()
        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(seen_requests[0][0], "https://cdn.douyin.example/v1080.mp4")
        self.assertIn("User-agent", seen_requests[0][1])
        self.assertEqual(seen_requests[0][1].get("Referer"), "https://www.douyin.com/")

    def test_video_direct_download_avoids_existing_dir_collision(self):
        existing_dir = os.path.join(self.media_dir, "抖音", _DATE, "重名视频")
        os.makedirs(existing_dir, exist_ok=True)
        existing_file = os.path.join(existing_dir, "重名视频.mp4")
        with open(existing_file, "wb") as f:
            f.write(b"old-content")

        parse_payload = (
            {
                "title": "重名视频",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/new.mp4",
                "images": [],
            }
        )
        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", return_value=_FakeResp(_FAKE_MP4)),
        ):
            rel, _, _, _ = dw.download_douyin(_DY_URL)

        alt_dir = os.path.join(self.media_dir, "抖音", _DATE, "重名视频_2")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "重名视频_2"))
        self.assertTrue(os.path.isfile(os.path.join(alt_dir, "重名视频_2.mp4")))
        self.assertEqual(self.thumb_calls, [(alt_dir, "重名视频_2", True)])
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"old-content")

    def test_images_direct_download_dict_fallback_str_and_live(self):
        parse_payload = (
            {
                "title": "测试抖音图文",
                "author": {"name": "图文作者"},
                "video_url": "",
                "images": [
                    {
                        "url": "https://cdn.douyin.example/1.bin",
                        "live_photo_url": "https://cdn.douyin.example/live1.mp4",
                    },
                    {
                        "url": "https://cdn.douyin.example/2_bad.jpg",
                        "fallback_urls": ["https://cdn.douyin.example/2_ok.gif"],
                    },
                    "https://cdn.douyin.example/3.jpg",
                ],
            }
        )
        attempts = {}

        def fake_open(req, timeout=None):
            u = req.full_url
            attempts[u] = attempts.get(u, 0) + 1
            if u.endswith("1.bin"):
                return _FakeResp(_FAKE_PNG)
            if u.endswith("live1.mp4"):
                return _FakeResp(_FAKE_MP4)
            if u.endswith("2_bad.jpg"):
                raise OSError("primary failed")
            if u.endswith("2_ok.gif"):
                return _FakeResp(_FAKE_GIF)
            if u.endswith("3.jpg"):
                # 首次失败，重试 1 次后成功
                if attempts[u] == 1:
                    raise TimeoutError("transient")
                return _FakeResp(_FAKE_JPG)
            raise AssertionError(f"unexpected url: {u}")

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            rel, title, platform, author = dw.download_douyin(_DY_URL)

        target_dir = os.path.join(self.media_dir, "抖音", _DATE, "测试抖音图文")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "测试抖音图文"))
        self.assertEqual(title, "测试抖音图文")
        self.assertEqual(platform, "抖音")
        self.assertEqual(author, "图文作者")
        self.assertEqual(self.thumb_calls, [(target_dir, "测试抖音图文", False)])
        mock_sleep.assert_not_called()

        names = sorted(os.listdir(target_dir))
        self.assertEqual(
            names,
            [
                "测试抖音图文_1.png",
                "测试抖音图文_2.gif",
                "测试抖音图文_3.jpg",
                "测试抖音图文_live1.mp4",
            ],
        )
        self.assertEqual(attempts["https://cdn.douyin.example/2_bad.jpg"], 2)
        self.assertEqual(attempts["https://cdn.douyin.example/3.jpg"], 2)

        images, videos, lives = split_item_media(names)
        self.assertEqual(
            images, ["测试抖音图文_1.png", "测试抖音图文_2.gif", "测试抖音图文_3.jpg"]
        )
        self.assertEqual(videos, [])
        self.assertEqual(lives, {"测试抖音图文_live1.mp4": "测试抖音图文_1.png"})

    def test_images_live_photo_failure_does_not_block(self):
        parse_payload = (
            {
                "title": "实况失败不阻塞",
                "author": {"name": "作者"},
                "video_url": "",
                "images": [
                    {
                        "url": "https://cdn.douyin.example/1.jpg",
                        "live_photo_url": "https://cdn.douyin.example/live_fail.mp4",
                    }
                ],
            }
        )

        def fake_open(req, timeout=None):
            if "live_fail" in req.full_url:
                raise OSError("live down")
            return _FakeResp(_FAKE_JPG)

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            rel, _, _, _ = dw.download_douyin(_DY_URL)

        target_dir = os.path.join(self.media_dir, "抖音", _DATE, "实况失败不阻塞")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "实况失败不阻塞"))
        self.assertEqual(os.listdir(target_dir), ["实况失败不阻塞_1.jpg"])
        self.assertEqual(self.thumb_calls, [(target_dir, "实况失败不阻塞", False)])
        mock_sleep.assert_not_called()

    def test_direct_video_failure_cleans_dir_without_wait(self):
        parse_payload = (
            {
                "title": "直链失败视频",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/fail.mp4",
                "images": [],
            }
        )
        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=OSError("net err")) as mock_open,
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        self.assertEqual(mock_open.call_count, 2)
        mock_sleep.assert_not_called()
        self.assertEqual(os.listdir(os.path.join(self.media_dir, "抖音", _DATE)), [])
        self.assertEqual(self.thumb_calls, [])

    def test_direct_video_zero_bytes_raises(self):
        parse_payload = (
            {
                "title": "零字节视频",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/empty.mp4",
                "images": [],
            }
        )
        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", return_value=_FakeResp(b"")) as mock_open,
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        self.assertEqual(mock_open.call_count, 2)
        mock_sleep.assert_not_called()
        self.assertEqual(os.listdir(os.path.join(self.media_dir, "抖音", _DATE)), [])

    def test_direct_images_all_failed_raises_and_cleans_dir(self):
        parse_payload = (
            {
                "title": "全图失败图文",
                "author": {"name": "作者"},
                "video_url": "",
                "images": [{"url": "https://cdn.douyin.example/bad.jpg"}],
            }
        )
        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=OSError("403")),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        mock_sleep.assert_not_called()
        self.assertEqual(os.listdir(os.path.join(self.media_dir, "抖音", _DATE)), [])

    def test_no_media_does_not_wait_or_touch_staging(self):
        existing = []
        for base in (self.staging_dir, self.media_dir, os.path.join(self.media_dir, '抖音')):
            folder = os.path.join(base, _DATE, 'untitled')
            os.makedirs(folder)
            existing.append(os.path.join(folder, 'video.mp4'))
            with open(existing[-1], 'wb') as f:
                f.write(_FAKE_MP4)
        with (
            mock.patch.object(dw.douyin_parse, 'get_detail', return_value={'title': 'untitled'}),
            mock.patch.object(dw, 'fetch') as legacy,
            mock.patch.object(dw.subprocess, 'run') as command,
            mock.patch.object(dw.time, 'sleep') as wait,
        ):
            with self.assertRaisesRegex(RuntimeError, '缺少媒体直链'):
                dw.download_douyin(_DY_URL)
        wait.assert_not_called()
        command.assert_not_called()
        legacy.assert_not_called()
        self.assertTrue(all(os.path.isfile(p) for p in existing))

    def test_direct_html_error_page_rejected_for_video_and_images(self):
        html_err = b"<html><body>403 forbidden</body></html>"
        json_err = b'{"code": 403, "msg": "denied"}'

        # A) 视频直链返回 HTTP 200 HTML -> 判定失败、清理 .part 与目录并立即报错
        video_payload = (
            {
                "title": "HTML错误视频",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/html.mp4",
                "images": [],
            }
        )
        video_attempts = []

        def fake_video_open(req, timeout=None):
            video_attempts.append(req.full_url)
            return _FakeResp(html_err)

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=video_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_video_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        self.assertEqual(len(video_attempts), 2)
        mock_sleep.assert_not_called()
        self.assertEqual(os.listdir(os.path.join(self.media_dir, "抖音", _DATE)), [])
        self.assertEqual(self.thumb_calls, [])

        # B) 图文全部候选返回 HTTP 200 HTML -> 尝试 fallback 后判定全图失败并立即报错
        all_html_payload = (
            {
                "title": "全HTML错误图文",
                "author": {"name": "作者"},
                "video_url": "",
                "images": [
                    {
                        "url": "https://cdn.douyin.example/all_html_1.jpg",
                        "fallback_urls": ["https://cdn.douyin.example/all_html_fb.jpg"],
                    }
                ],
            }
        )
        all_html_attempts = {}

        def fake_all_html_open(req, timeout=None):
            u = req.full_url
            all_html_attempts[u] = all_html_attempts.get(u, 0) + 1
            return _FakeResp(html_err)

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=all_html_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_all_html_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        self.assertEqual(all_html_attempts["https://cdn.douyin.example/all_html_1.jpg"], 1)
        self.assertEqual(all_html_attempts["https://cdn.douyin.example/all_html_fb.jpg"], 1)
        mock_sleep.assert_not_called()
        self.assertEqual(os.listdir(os.path.join(self.media_dir, "抖音", _DATE)), [])
        self.assertEqual(self.thumb_calls, [])

        # C) 图文主链返回 HTML 转 fallback 成功 + 实况返回 HTML 被丢弃 + 第二张返回 JSON 失败并写入 WARN 缺图提示
        dw.WARN.clear()
        partial_payload = (
            {
                "title": "html图文测试",
                "author": {"name": "作者"},
                "video_url": "",
                "images": [
                    {
                        "url": "https://cdn.douyin.example/1_html.jpg",
                        "fallback_urls": ["https://cdn.douyin.example/1_ok.jpg"],
                        "live_photo_url": "https://cdn.douyin.example/live_html.mp4",
                    },
                    {
                        "url": "https://cdn.douyin.example/2_json.jpg",
                    },
                ],
            }
        )
        partial_attempts = {}

        def fake_partial_open(req, timeout=None):
            u = req.full_url
            partial_attempts[u] = partial_attempts.get(u, 0) + 1
            if u.endswith("1_html.jpg"):
                return _FakeResp(html_err)
            if u.endswith("1_ok.jpg"):
                return _FakeResp(_FAKE_JPG)
            if u.endswith("live_html.mp4"):
                return _FakeResp(html_err)
            if u.endswith("2_json.jpg"):
                return _FakeResp(json_err)
            raise AssertionError(f"unexpected url: {u}")

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=partial_payload),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_partial_open),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            rel, _, _, _ = dw.download_douyin(_DY_URL)

        target_dir = os.path.join(self.media_dir, "抖音", _DATE, "html图文测试")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "html图文测试"))
        self.assertEqual(os.listdir(target_dir), ["html图文测试_1.jpg"])
        self.assertEqual(partial_attempts["https://cdn.douyin.example/1_html.jpg"], 1)
        self.assertEqual(partial_attempts["https://cdn.douyin.example/1_ok.jpg"], 1)
        self.assertEqual(partial_attempts["https://cdn.douyin.example/live_html.mp4"], 2)
        self.assertEqual(partial_attempts["https://cdn.douyin.example/2_json.jpg"], 1)
        self.assertEqual(self.thumb_calls, [(target_dir, "html图文测试", False)])
        mock_sleep.assert_not_called()
        self.assertEqual(len(dw.WARN), 1)
        self.assertIn("1/2", dw.WARN[0])

    def test_video_direct_truncated_eof_raises(self):
        truncated_mp4 = (_FAKE_MP4 + (b"\x00" * 200))[:200]
        date_dir = os.path.join(self.media_dir, "抖音", _DATE)

        # A) 声明 Content-Length 很大，但只收到带 ftyp 的前 200 字节就 EOF
        payload_cl = (
            {
                "title": "截断视频CL",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/truncated_cl.mp4",
                "images": [],
            }
        )
        resps_cl = []

        def fake_open_cl(req, timeout=None):
            r = _FakeResp(truncated_mp4, headers={"Content-Length": str(1024 * 1024)})
            resps_cl.append(r)
            return r

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=payload_cl),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_open_cl),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        target_cl = os.path.join(date_dir, "截断视频CL")
        self.assertEqual(len(resps_cl), 2)
        self.assertTrue(all(r.closed for r in resps_cl))
        mock_sleep.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(target_cl, "截断视频CL.mp4")))
        self.assertFalse(os.path.exists(os.path.join(target_cl, "截断视频CL.mp4.part")))
        self.assertEqual(os.listdir(date_dir), [])
        self.assertEqual(self.thumb_calls, [])

        # B) 响应对象 resp.length > 0（提前 EOF 仍有剩余字节）
        payload_len = (
            {
                "title": "截断视频LEN",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/truncated_len.mp4",
                "images": [],
            }
        )
        resps_len = []

        def fake_open_len(req, timeout=None):
            r = _FakeResp(truncated_mp4, length=1000)
            resps_len.append(r)
            return r

        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=payload_len),
            mock.patch.object(dw._OPENER, "open", side_effect=fake_open_len),
            mock.patch.object(dw.time, "sleep") as mock_sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "抖音(视频直链下载|图文直链全部)失败"):
                dw.download_douyin(_DY_URL)

        target_len = os.path.join(date_dir, "截断视频LEN")
        self.assertEqual(len(resps_len), 2)
        self.assertTrue(all(r.closed for r in resps_len))
        mock_sleep.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(target_len, "截断视频LEN.mp4")))
        self.assertFalse(os.path.exists(os.path.join(target_len, "截断视频LEN.mp4.part")))
        self.assertEqual(os.listdir(date_dir), [])
        self.assertEqual(self.thumb_calls, [])

    def test_video_direct_streams_1mb_chunks(self):
        big_mp4 = _FAKE_MP4 + (b"\x01" * (1024 * 1024 + 5))
        fake_resp = _FakeResp(big_mp4)
        parse_payload = (
            {
                "title": "流式下载视频",
                "author": {"name": "作者"},
                "video_url": "https://cdn.douyin.example/big.mp4",
                "images": [],
            }
        )
        with (
            mock.patch.object(dw.douyin_parse, "get_detail", return_value=parse_payload),
            mock.patch.object(dw._OPENER, "open", return_value=fake_resp),
        ):
            rel, _, _, _ = dw.download_douyin(_DY_URL)

        target_dir = os.path.join(self.media_dir, "抖音", _DATE, "流式下载视频")
        dst = os.path.join(target_dir, "流式下载视频.mp4")
        self.assertEqual(rel, os.path.join("抖音", _DATE, "流式下载视频"))
        self.assertEqual(os.listdir(target_dir), ["流式下载视频.mp4"])
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), big_mp4)
        self.assertTrue(fake_resp.closed)
        self.assertEqual(fake_resp.read_sizes, [1024 * 1024, 1024 * 1024, 1024 * 1024])

    def test_missing_url_preserves_index_and_warns(self):
        data = {'title': '缺图', 'images': [{'url': ''}, {'url': 'https://cdn.example/2'}]}
        with (
            mock.patch.object(dw.douyin_parse, 'get_detail', return_value=data),
            mock.patch.object(dw._OPENER, 'open', return_value=_FakeResp(_FAKE_JPG)),
        ):
            rel, *_ = dw.download_douyin(_DY_URL)
        self.assertEqual(os.listdir(os.path.join(self.media_dir, rel)), ['缺图_2.jpg'])
        self.assertIn('1/2', dw.WARN[0])


if __name__ == "__main__":
    unittest.main()
