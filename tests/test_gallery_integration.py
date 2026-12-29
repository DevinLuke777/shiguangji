import json
import os
import shutil
import struct
import sys
import tempfile
import types
import unittest
import zlib
from unittest import mock

import download_worker as we


_MISSING = object()
_TARGET_NID = "0123456789abcdef01234567"
_WRONG_NID = "fedcba9876543210fedcba98"

# Genuine 1x1 GIF89a (43 bytes), decodable by both Pillow and pure-Python parser.
_VALID_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
    b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00"
    b"\x02\x02D\x01\x00;"
)

# Minimal ISO BMFF / MP4 header (not a still image).
_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 64)

# Large HTML page (> 2 KB) that used to fool naive len(data) >= 1000 checks.
_HTML_FAKE_IMAGE = (
    b"<!DOCTYPE html><html><head><title>Login</title></head><body>"
    + (b"<p>access denied</p>" * 150)
    + b"</body></html>"
)


def _make_valid_png(r=12, g=34, b=56):
    def _chunk(ctype, payload):
        return (
            struct.pack(">I", len(payload))
            + ctype
            + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    scanline = bytes([0, r & 0xFF, g & 0xFF, b & 0xFF])
    idat = zlib.compress(scanline)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_image_list(count, *, live_indices=()):
    live_set = set(live_indices)
    items = []
    for idx in range(1, count + 1):
        entry = {
            "fileId": f"fid_{idx}",
            "urlDefault": f"https://sns-webpic-qc.xhscdn.com/default_{idx}.jpg",
            "infoList": [
                {
                    "imageScene": "WB_DFT",
                    "url": f"https://sns-webpic-qc.xhscdn.com/dft_{idx}.jpg",
                }
            ],
        }
        if idx in live_set:
            entry["livePhoto"] = True
            entry["stream"] = {
                "h264": [{"masterUrl": f"https://sns-video-bd.xhscdn.com/live_{idx}.mp4"}]
            }
        items.append(entry)
    return items


def _make_note_html(nid, image_list, *, note_id=None, title="测试图集", note_type="normal", extra_html=""):
    note = {
        "noteId": nid if note_id is None else note_id,
        "type": note_type,
        "title": title,
        "user": {"nickname": "测试作者", "avatar": "https://sns-avatar.xhscdn.com/a.jpg"},
        "imageList": image_list,
    }
    state = {"note": {"noteDetailMap": {nid: {"note": note}}}}
    payload = json.dumps(state, ensure_ascii=False)
    return (
        f"<html><head><script>window.__INITIAL_STATE__={payload}</script></head>"
        f"<body>{extra_html}</body></html>"
    )


class _FakeLog:
    def __init__(self):
        self.warnings = []

    def warning(self, msg):
        self.warnings.append(str(msg))


class _FakeXhsFatal(RuntimeError):
    pass


class TestGalleryIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="xhs_integ_")
        self.media_dir = os.path.join(self.tmp_dir, "media")
        os.makedirs(self.media_dir, exist_ok=True)
        self.fake_log = _FakeLog()
        self.thumb_calls = []
        self.live_calls = []
        self.video_calls = []

        self._saved_attrs = {}
        self._orig_utils = sys.modules.get("utils", _MISSING)

        fake_utils = types.ModuleType("utils")
        fake_utils.make_live_photo = self._fake_make_live_photo
        sys.modules["utils"] = fake_utils

        def _unexpected_fetch(url, **kwargs):
            raise AssertionError(f"unexpected fetch call: {url}")

        self._set_we_attr("MEDIA", self.media_dir)
        self._set_we_attr("SRC_TAG", "")
        self._set_we_attr("WARN", [])
        self._set_we_attr("XHS_VENV", "")
        self._set_we_attr("XHS_DIR", "")
        self._set_we_attr("XHS_COOKIE_FILE", "")
        self._set_we_attr("log", self.fake_log)
        self._set_we_attr("XhsFatal", _FakeXhsFatal)
        self._set_we_attr("today", lambda: "2026-12-26")
        self._set_we_attr("_xhs_rel", lambda d: os.path.relpath(d, self.media_dir))
        self._set_we_attr(
            "_unesc",
            lambda s: (s or "").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/"),
        )
        self._set_we_attr("clean_title", lambda s: (s or "").strip())
        self._set_we_attr("gen_thumb", lambda d, title, is_video=False: self.thumb_calls.append((d, title, is_video)))
        self._set_we_attr("fetch", _unexpected_fetch)
        self._set_we_attr("parse_xhs_meta", lambda html: {"title": "", "has_video": False})
        self._set_we_attr("xhs_stream_urls", lambda html, nid: [])
        self._set_we_attr(
            "xhs_download_video",
            lambda *a, **kw: self.video_calls.append((a, kw)) or "video_rel",
        )

    def tearDown(self):
        for name, orig in self._saved_attrs.items():
            if orig is _MISSING:
                if hasattr(we, name):
                    delattr(we, name)
            else:
                setattr(we, name, orig)
        if self._orig_utils is _MISSING:
            sys.modules.pop("utils", None)
        else:
            sys.modules["utils"] = self._orig_utils
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _set_we_attr(self, name, value):
        if name not in self._saved_attrs:
            self._saved_attrs[name] = getattr(we, name, _MISSING)
        setattr(we, name, value)

    def _fake_make_live_photo(self, img_path, mp4_path):
        self.live_calls.append((img_path, mp4_path))
        mov_path = os.path.splitext(img_path)[0] + ".mov"
        with open(mov_path, "wb") as f:
            f.write(b"fake-mov")

    def _target_dir(self, title):
        return os.path.join(self.media_dir, "小红书", "2026-12-26", title)

    def _wire_download_entry(self, html, nid=_TARGET_NID, typ="normal"):
        real_url = f"https://www.xiaohongshu.com/discovery/item/{nid}?xsec_token=tok123"
        self._set_we_attr("xhs_expand", lambda url: (real_url, nid, "tok123", typ))
        self._set_we_attr("xhs_get_page", lambda real, n, tok: (html, real))
        return real_url

    def test_51_images_direct_imageList_orig_priority_success(self):
        title = "五十一张原图"
        image_list = _make_image_list(51)
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)

        orig_payloads = {
            f"https://ci.xiaohongshu.com/fid_{i}?imageView2/format/png": _make_valid_png(i, 10, 20)
            for i in range(1, 52)
        }
        fetched_urls = []

        def fake_fetch(url, **kwargs):
            fetched_urls.append(url)
            if url in orig_payloads:
                return orig_payloads[url]
            raise AssertionError(f"should prefer orig URL before fallback: {url}")

        self._set_we_attr("fetch", fake_fetch)

        rel, got_title, platform, avatar, author = we.download_xiaohongshu(
            "https://xhslink.com/demo", include_author=True
        )

        target_dir = self._target_dir(title)
        self.assertEqual(rel, os.path.relpath(target_dir, self.media_dir))
        self.assertEqual(got_title, title)
        self.assertEqual(platform, "小红书")
        self.assertEqual(author, "测试作者")
        self.assertEqual(avatar, "https://sns-avatar.xhscdn.com/a.jpg")
        self.assertEqual(self.thumb_calls, [(target_dir, title, False)])
        self.assertEqual(len(fetched_urls), 51)

        for i in range(1, 52):
            path = os.path.join(target_dir, f"{title}_{i}.png")
            self.assertTrue(os.path.isfile(path), f"missing image #{i}")
            with open(path, "rb") as f:
                self.assertEqual(f.read(), orig_payloads[f"https://ci.xiaohongshu.com/fid_{i}?imageView2/format/png"])

    def test_orig_returns_html_falls_back_to_same_entry_urlDefault_with_real_ext(self):
        title = "原图降级单张"
        image_list = _make_image_list(3)
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)

        url_map = {
            "https://ci.xiaohongshu.com/fid_1?imageView2/format/png": _make_valid_png(1, 2, 3),
            "https://ci.xiaohongshu.com/fid_2?imageView2/format/png": _HTML_FAKE_IMAGE,
            "https://sns-webpic-qc.xhscdn.com/default_2.jpg": _VALID_GIF,
            "https://ci.xiaohongshu.com/fid_3?imageView2/format/png": _make_valid_png(3, 4, 5),
        }
        self._set_we_attr("fetch", lambda url, **kw: url_map[url])

        rel, _, _, _ = we.download_xiaohongshu("https://xhslink.com/demo")
        target_dir = self._target_dir(title)
        self.assertEqual(rel, os.path.relpath(target_dir, self.media_dir))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, f"{title}_1.png")))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, f"{title}_2.gif")))
        self.assertFalse(os.path.exists(os.path.join(target_dir, f"{title}_2.jpg")))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, f"{title}_3.png")))

    def test_51_images_partial_failure_fails_without_done_or_dir(self):
        title = "五十一张缺一张"
        image_list = _make_image_list(51)
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)

        def fake_fetch(url, **kwargs):
            if "fid_37" in url or "default_37" in url or "dft_37" in url:
                raise OSError("simulated network timeout on #37")
            return _make_valid_png(1, 2, 3)

        self._set_we_attr("fetch", fake_fetch)

        with self.assertRaises(RuntimeError):
            we.download_xiaohongshu("https://xhslink.com/demo")

        self.assertEqual(self.thumb_calls, [])
        self.assertFalse(os.path.exists(self._target_dir(title)))

    def test_html_corrupt_empty_and_mp4_fake_images_are_rejected(self):
        bad_payloads = [
            ("html", _HTML_FAKE_IMAGE),
            ("corrupt_png_header", b"\x89PNG\r\n\x1a\n" + (b"X" * 2048)),
            ("truncated_png", _make_valid_png(9, 8, 7)[:-10]),
            ("empty", b""),
            ("mp4_disguised", _VALID_MP4),
        ]
        for label, bad_bytes in bad_payloads:
            with self.subTest(label=label):
                title = f"伪图_{label}"
                image_list = _make_image_list(3)
                html = _make_note_html(_TARGET_NID, image_list, title=title)
                self._wire_download_entry(html)
                self.thumb_calls.clear()

                def fake_fetch(url, bad=bad_bytes, **kwargs):
                    if "fid_2" in url or "default_2" in url or "dft_2" in url:
                        return bad
                    return _make_valid_png(1, 1, 1)

                self._set_we_attr("fetch", fake_fetch)

                with self.assertRaises(RuntimeError):
                    we.download_xiaohongshu("https://xhslink.com/demo")

                self.assertEqual(self.thumb_calls, [])
                self.assertFalse(os.path.exists(self._target_dir(title)))

    def test_wrong_target_nid_rejected_in_entry_and_direct_download(self):
        image_list = _make_image_list(3)
        cases = [
            ("different_map_key", _make_note_html(_WRONG_NID, image_list, title="错笔记A")),
            (
                "mismatched_inner_noteId",
                _make_note_html(_TARGET_NID, image_list, note_id=_WRONG_NID, title="错笔记B"),
            ),
            ("missing_state", "<html><body>no state here</body></html>"),
        ]
        for label, html in cases:
            with self.subTest(label=label):
                self.thumb_calls.clear()
                real_url = self._wire_download_entry(html, nid=_TARGET_NID)

                with self.assertRaises(RuntimeError):
                    we.download_xiaohongshu("https://xhslink.com/demo")
                with self.assertRaises(RuntimeError):
                    we.xhs_download_images(html, _TARGET_NID, f"直调_{label}", "作者", real_url)

                self.assertEqual(self.thumb_calls, [])
                self.assertFalse(os.path.exists(self._target_dir(f"直调_{label}")))

    def test_empty_and_illegal_imageList_rejected_without_silently_ignoring(self):
        bad_lists = [
            ("empty_list", []),
            ("none_entry_middle", [_make_image_list(1)[0], None, _make_image_list(1)[0]]),
            ("empty_dict_entry", [_make_image_list(1)[0], {}]),
            (
                "live_only_without_image",
                [
                    _make_image_list(1)[0],
                    {
                        "livePhoto": True,
                        "stream": {"h264": [{"masterUrl": "https://sns-video.xhscdn.com/a.mp4"}]},
                    },
                ],
            ),
        ]
        for label, bad_list in bad_lists:
            with self.subTest(label=label):
                title = f"非法来源_{label}"
                html = _make_note_html(_TARGET_NID, bad_list, title=title)
                self._wire_download_entry(html)
                self.thumb_calls.clear()

                with self.assertRaises(RuntimeError):
                    we.download_xiaohongshu("https://xhslink.com/demo")

                self.assertEqual(self.thumb_calls, [])
                self.assertFalse(os.path.exists(self._target_dir(title)))

    def test_xhs_api_channel_verified_manifest_51_images_and_live_success(self):
        title = "签名接口五十一张"
        image_list = _make_image_list(51, live_indices=(2, 45))
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)

        fake_venv = os.path.join(self.tmp_dir, "fake_python")
        with open(fake_venv, "wb") as f:
            f.write(b"")
        self._set_we_attr("XHS_VENV", fake_venv)

        expected_pngs = {i: _make_valid_png(i, 77, 88) for i in range(1, 52)}

        def fake_run(cmd, **kwargs):
            tmp_out = cmd[3]
            items = []
            for i in range(1, 52):
                fname = f"api_{i}.png"
                with open(os.path.join(tmp_out, fname), "wb") as f:
                    f.write(expected_pngs[i])
                items.append(
                    {
                        "index": i,
                        "file": fname,
                        "fileId": f"fid_{i}",
                        "source_url": f"https://ci.xiaohongshu.com/fid_{i}?imageView2/format/png",
                    }
                )
            live_items = []
            for li in (2, 45):
                lname = f"api_live_{li}.mp4"
                with open(os.path.join(tmp_out, lname), "wb") as f:
                    f.write(_VALID_MP4)
                live_items.append(
                    {
                        "index": li,
                        "file": lname,
                        "source_url": f"https://sns-video-bd.xhscdn.com/live_{li}.mp4",
                    }
                )
            payload = {"ok": True, "nid": _TARGET_NID, "items": items, "live_items": live_items}
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

        orig_isfile = os.path.isfile
        with mock.patch("os.path.isfile", side_effect=lambda p: True if p.endswith("xhs_api.py") else orig_isfile(p)):
            with mock.patch("subprocess.run", side_effect=fake_run):
                rel, _, _, _ = we.download_xiaohongshu("https://xhslink.com/demo")

        target_dir = self._target_dir(title)
        self.assertEqual(rel, os.path.relpath(target_dir, self.media_dir))
        self.assertEqual(we.SRC_TAG, "orig")
        self.assertEqual(self.thumb_calls, [(target_dir, title, False)])
        for i in range(1, 52):
            p = os.path.join(target_dir, f"{title}_{i}.png")
            self.assertTrue(os.path.isfile(p))
            with open(p, "rb") as f:
                self.assertEqual(f.read(), expected_pngs[i])
        self.assertEqual(
            self.live_calls,
            [
                (os.path.join(target_dir, f"{title}_2.png"), os.path.join(target_dir, f"{title}_live2.mp4")),
                (os.path.join(target_dir, f"{title}_45.png"), os.path.join(target_dir, f"{title}_live45.mp4")),
            ],
        )

    def test_xhs_api_unverified_or_invalid_outputs_rejected_and_falls_back_cleanly(self):
        image_list = _make_image_list(2, live_indices=(1,))
        fake_venv = os.path.join(self.tmp_dir, "fake_python")
        with open(fake_venv, "wb") as f:
            f.write(b"")
        self._set_we_attr("XHS_VENV", fake_venv)

        def _write_default_files(tmp_out):
            for idx in (1, 2):
                with open(os.path.join(tmp_out, f"f_{idx}.png"), "wb") as f:
                    f.write(_make_valid_png(idx, 1, 1))
            with open(os.path.join(tmp_out, "f_1.mp4"), "wb") as f:
                f.write(_VALID_MP4)

        def _build_bad_case(kind, tmp_out):
            _write_default_files(tmp_out)
            if kind == "legacy_no_manifest":
                return {"ok": True, "files": ["f_1.png", "f_2.png"], "live": ["f_1.mp4"]}
            if kind == "wrong_nid":
                return {
                    "ok": True,
                    "nid": _WRONG_NID,
                    "items": [
                        {"index": 1, "file": "f_1.png", "fileId": "fid_1"},
                        {"index": 2, "file": "f_2.png", "fileId": "fid_2"},
                    ],
                }
            if kind == "live_counted_as_image":
                return {
                    "ok": True,
                    "nid": _TARGET_NID,
                    "items": [
                        {"index": 1, "file": "f_1.png", "fileId": "fid_1"},
                        {"index": 2, "file": "f_1.mp4", "fileId": "fid_2"},
                    ],
                }
            if kind == "html_in_png":
                with open(os.path.join(tmp_out, "f_2.png"), "wb") as f:
                    f.write(_HTML_FAKE_IMAGE)
                return {
                    "ok": True,
                    "nid": _TARGET_NID,
                    "items": [
                        {"index": 1, "file": "f_1.png", "fileId": "fid_1"},
                        {"index": 2, "file": "f_2.png", "fileId": "fid_2"},
                    ],
                }
            if kind == "duplicate_index":
                return {
                    "ok": True,
                    "nid": _TARGET_NID,
                    "items": [
                        {"index": 1, "file": "f_1.png", "fileId": "fid_1"},
                        {"index": 1, "file": "f_2.png", "fileId": "fid_1"},
                    ],
                }
            if kind == "swapped_source_mapping":
                return {
                    "ok": True,
                    "nid": _TARGET_NID,
                    "items": [
                        {"index": 1, "file": "f_1.png", "fileId": "fid_2"},
                        {"index": 2, "file": "f_2.png", "fileId": "fid_1"},
                    ],
                }
            raise AssertionError(kind)

        orig_isfile = os.path.isfile
        for kind in (
            "legacy_no_manifest",
            "wrong_nid",
            "live_counted_as_image",
            "html_in_png",
            "duplicate_index",
            "swapped_source_mapping",
        ):
            with self.subTest(kind=kind):
                out_dir = os.path.join(self.tmp_dir, f"api_out_{kind}")
                os.makedirs(out_dir, exist_ok=True)

                def fake_run(cmd, k=kind, **kwargs):
                    payload = _build_bad_case(k, cmd[3])
                    return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

                with mock.patch("os.path.isfile", side_effect=lambda p: True if p.endswith("xhs_api.py") else orig_isfile(p)):
                    with mock.patch("subprocess.run", side_effect=fake_run):
                        ok = we.xhs_api_download(
                            _TARGET_NID,
                            "https://www.xiaohongshu.com/discovery/item/" + _TARGET_NID,
                            "测试",
                            out_dir,
                            image_list=image_list,
                        )
                self.assertFalse(ok)
                self.assertEqual(os.listdir(out_dir), [])

        # End-to-end: when xhs_api returns legacy unverified JSON, download_xiaohongshu falls back to Channel 2.
        title = "签名旧格式降级直下"
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)
        self._set_we_attr(
            "fetch",
            lambda url, **kw: _VALID_MP4 if url.endswith(".mp4") else _make_valid_png(8, 8, 8),
        )

        def fake_legacy_run(cmd, **kwargs):
            payload = _build_bad_case("legacy_no_manifest", cmd[3])
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

        with mock.patch("os.path.isfile", side_effect=lambda p: True if p.endswith("xhs_api.py") else orig_isfile(p)):
            with mock.patch("subprocess.run", side_effect=fake_legacy_run):
                rel, _, _, _ = we.download_xiaohongshu("https://xhslink.com/demo")

        target_dir = self._target_dir(title)
        self.assertEqual(rel, os.path.relpath(target_dir, self.media_dir))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, f"{title}_1.png")))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, f"{title}_2.png")))

    def test_xhs_downloader_and_sns_webpic_fallbacks_never_report_complete(self):
        title = "兜底分支不得冒充完整"
        image_list = _make_image_list(3)
        extra_html = " ".join(
            f"https://sns-webpic-qc.xhscdn.com/fallback_{i}!nd_dft_h5_1080" for i in range(1, 4)
        )
        html = _make_note_html(_TARGET_NID, image_list, title=title, extra_html=extra_html)
        self._wire_download_entry(html)

        # Disable the signed API so only XHS-Downloader uses the subprocess stub.
        self._set_we_attr('xhs_api_download', mock.Mock(return_value=False))
        fake_venv = os.path.join(self.tmp_dir, "fake_py")
        fake_cookie = os.path.join(self.tmp_dir, "cookie.txt")
        fake_xhs_dir = os.path.join(self.tmp_dir, "xhs_dl")
        os.makedirs(fake_xhs_dir, exist_ok=True)
        with open(fake_venv, "wb") as f:
            f.write(b"")
        with open(fake_cookie, "w", encoding="utf-8") as f:
            f.write("a1=testcookie")
        self._set_we_attr("XHS_VENV", fake_venv)
        self._set_we_attr("XHS_COOKIE_FILE", fake_cookie)
        self._set_we_attr("XHS_DIR", fake_xhs_dir)

        # Channel 2 fails on image #2 (HTML fake image).
        def fake_fetch(url, **kwargs):
            if "fid_2" in url or "default_2" in url or "dft_2" in url:
                return _HTML_FAKE_IMAGE
            return _make_valid_png(1, 2, 3)

        self._set_we_attr("fetch", fake_fetch)

        created_work_dirs = []

        def fake_subprocess(cmd, **kwargs):
            work_idx = cmd.index("--work_path") + 1
            work = cmd[work_idx]
            created_work_dirs.append(work)
            dl_dir = os.path.join(work, "Download", "note")
            os.makedirs(dl_dir, exist_ok=True)
            for i in range(1, 4):
                with open(os.path.join(dl_dir, f"img_{i}.png"), "wb") as f:
                    f.write(_make_valid_png(i, 9, 9))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch("subprocess.run", side_effect=fake_subprocess) as mock_run:
            with self.assertRaises(RuntimeError):
                we.download_xiaohongshu("https://xhslink.com/demo")

        self.assertEqual(self.thumb_calls, [])
        self.assertFalse(os.path.exists(self._target_dir(title)))
        mock_run.assert_not_called()
        self.assertEqual(created_work_dirs, [])

    def test_live_photos_beyond_20_paired_and_unindexed_or_html_live_rejected(self):
        title = "二十五张含实况"
        image_list = _make_image_list(25, live_indices=(3, 24))
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)

        def fake_fetch(url, **kwargs):
            if url.endswith("live_3.mp4") or url.endswith("live_24.mp4"):
                return _VALID_MP4
            return _make_valid_png(5, 6, 7)

        self._set_we_attr("fetch", fake_fetch)

        rel, _, _, _ = we.download_xiaohongshu("https://xhslink.com/demo")
        target_dir = self._target_dir(title)
        self.assertEqual(rel, os.path.relpath(target_dir, self.media_dir))
        self.assertEqual(
            self.live_calls,
            [
                (os.path.join(target_dir, f"{title}_3.png"), os.path.join(target_dir, f"{title}_live3.mp4")),
                (os.path.join(target_dir, f"{title}_24.png"), os.path.join(target_dir, f"{title}_live24.mp4")),
            ],
        )

        # Unindexed live URL list must never guess index 1.
        self.live_calls.clear()
        we.WARN.clear()
        we._download_xhs_live_photos(["https://sns-video-bd.xhscdn.com/unknown.mp4"], target_dir, title)
        self.assertEqual(self.live_calls, [])
        self.assertTrue(any("实况" in w for w in we.WARN))

        # HTML returned for live MP4 must not be saved or passed to make_live_photo.
        live_dir = os.path.join(self.tmp_dir, "live_html_check")
        os.makedirs(live_dir, exist_ok=True)
        with open(os.path.join(live_dir, "note_1.png"), "wb") as f:
            f.write(_make_valid_png(1, 1, 1))
        self._set_we_attr("fetch", lambda url, **kw: _HTML_FAKE_IMAGE)
        we.WARN.clear()
        we._download_xhs_live_photos([(1, "https://sns-video-bd.xhscdn.com/live_1.mp4")], live_dir, "note")
        self.assertEqual(self.live_calls, [])
        self.assertFalse(os.path.exists(os.path.join(live_dir, "note_live1.mp4")))

        # Ambiguous live files (_live1.mp4 and _1.mp4) in _finalize_live_pairs must warn and not guess.
        amb_dir = os.path.join(self.tmp_dir, "live_ambiguous")
        os.makedirs(amb_dir, exist_ok=True)
        with open(os.path.join(amb_dir, "t_1.png"), "wb") as f:
            f.write(_make_valid_png(1, 1, 1))
        with open(os.path.join(amb_dir, "t_live1.mp4"), "wb") as f:
            f.write(_VALID_MP4)
        with open(os.path.join(amb_dir, "t_1.mp4"), "wb") as f:
            f.write(_VALID_MP4)
        we.WARN.clear()
        conv = we._finalize_live_pairs(amb_dir, "t")
        self.assertEqual(conv, 0)
        self.assertEqual(self.live_calls, [])
        self.assertTrue(any("冲突" in w or "无法确认" in w for w in we.WARN))

    def test_existing_media_never_overwritten_moved_or_deleted(self):
        title = "已有同名目录"
        target_dir = self._target_dir(title)
        os.makedirs(target_dir, exist_ok=True)
        existing_file = os.path.join(target_dir, f"{title}_1.png")
        with open(existing_file, "wb") as f:
            f.write(b"precious-existing-media")

        image_list = _make_image_list(2)
        html = _make_note_html(_TARGET_NID, image_list, title=title)
        self._wire_download_entry(html)
        self._set_we_attr("fetch", lambda url, **kw: _make_valid_png(1, 2, 3))

        rel, _, _, _ = we.download_xiaohongshu("https://xhslink.com/demo")

        alt_dir = self._target_dir(f"{title}_2")
        self.assertEqual(rel, os.path.relpath(alt_dir, self.media_dir))
        self.assertEqual(self.thumb_calls, [(alt_dir, title, False)])
        self.assertTrue(os.path.isfile(os.path.join(alt_dir, f"{title}_1.png")))
        self.assertTrue(os.path.isfile(os.path.join(alt_dir, f"{title}_2.png")))
        self.assertEqual(os.listdir(target_dir), [f"{title}_1.png"])
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"precious-existing-media")

        # Direct _commit_staged_gallery onto an existing directory must still refuse to overwrite.
        stage_direct = tempfile.mkdtemp(prefix="xhs_direct_commit_")
        try:
            for idx in (1, 2):
                with open(os.path.join(stage_direct, f"{title}_{idx}.png"), "wb") as f:
                    f.write(_make_valid_png(idx, 2, 3))
            with self.assertRaises(FileExistsError):
                we._commit_staged_gallery(stage_direct, target_dir, title, image_list)
        finally:
            shutil.rmtree(stage_direct, ignore_errors=True)
        self.assertEqual(os.listdir(target_dir), [f"{title}_1.png"])
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"precious-existing-media")

        # Direct xhs_api_download collision on an existing file inside target dir must also raise and preserve it.
        fake_venv = os.path.join(self.tmp_dir, "fake_py_collision")
        with open(fake_venv, "wb") as f:
            f.write(b"")
        self._set_we_attr("XHS_VENV", fake_venv)

        def fake_run(cmd, **kwargs):
            tmp_out = cmd[3]
            items = []
            for idx in (1, 2):
                fname = f"x_{idx}.png"
                with open(os.path.join(tmp_out, fname), "wb") as f:
                    f.write(_make_valid_png(idx, 2, 3))
                items.append({"index": idx, "file": fname, "fileId": f"fid_{idx}"})
            return types.SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"ok": True, "nid": _TARGET_NID, "items": items}),
                stderr="",
            )

        orig_isfile = os.path.isfile
        with mock.patch("os.path.isfile", side_effect=lambda p: True if p.endswith("xhs_api.py") else orig_isfile(p)):
            with mock.patch("subprocess.run", side_effect=fake_run):
                with self.assertRaises(FileExistsError):
                    we.xhs_api_download(
                        _TARGET_NID,
                        "https://www.xiaohongshu.com/discovery/item/" + _TARGET_NID,
                        title,
                        target_dir,
                        image_list=image_list,
                    )

        self.assertEqual(os.listdir(target_dir), [f"{title}_1.png"])
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"precious-existing-media")

    def test_pure_python_decoder_fallback_without_pillow(self):
        with mock.patch.object(we, "_import_pil_image", return_value=None):
            self.assertEqual(we._validate_image_bytes(_make_valid_png(1, 2, 3)), ".png")
            self.assertEqual(we._validate_image_bytes(_VALID_GIF), ".gif")
            self.assertIsNone(we._validate_image_bytes(_HTML_FAKE_IMAGE))
            self.assertIsNone(we._validate_image_bytes(_make_valid_png(1, 2, 3)[:-12]))
            self.assertIsNone(we._validate_image_bytes(_VALID_MP4))
            self.assertIsNone(we._validate_image_bytes(b""))


if __name__ == "__main__":
    unittest.main()
