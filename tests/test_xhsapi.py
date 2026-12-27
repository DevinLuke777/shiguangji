#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhs_api.py 单元测试（unittest + mock，纯本地无网络、不访问生产路径）。"""
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from types import SimpleNamespace
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 导入前隔离环境变量，确保单测绝不触达生产 xhs-downloader 目录或 cookie 文件
os.environ["XHS_DIR"] = os.path.join(_HERE, "__nonexistent_xhs_dir__")
os.environ["XHS_COOKIE_FILE"] = ""

import xhs_api  # noqa: E402

try:
    import worker_ref  # noqa: E402
except ImportError:
    worker_ref = None

NID_A = "66a1b2c3000000001e012345"
NID_B = "66a1b2c3000000001e099999"
URL_A = f"https://www.xiaohongshu.com/discovery/item/{NID_A}?xsec_source=app_share&xsec_token=ABcd_1234=="


def _make_png_bytes():
    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _make_mp4_bytes():
    return b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"


class _FakeNamespace:
    """模拟 xhsdl/source/expansion/namespace.py 中的 Namespace 包装类。"""

    def __init__(self, data):
        self.data = data


def _make_namespace(obj):
    """构造与 xhsdl Namespace 结构一致的对象（普通类实例，.data 为嵌套 SimpleNamespace）。"""
    def convert(el):
        if isinstance(el, dict):
            return SimpleNamespace(**{k: convert(v) for k, v in el.items()})
        if isinstance(el, list):
            return [convert(x) for x in el]
        return el

    return _FakeNamespace(convert(obj))


def _assert_worker_image_protocol(tc, payload, outdir, nid, image_list):
    """按 worker_ref.xhs_api_download 图文模式协议逐项校验输出清单。"""
    entry_fn = worker_ref._xhs_entry_sources if worker_ref is not None else xhs_api._xhs_entry_sources
    norm_fn = worker_ref._norm_xhs_url if worker_ref is not None else xhs_api._norm_xhs_url

    tc.assertIs(payload.get("ok"), True)
    api_nid = payload.get("nid") or payload.get("note_id") or payload.get("noteId")
    tc.assertIsInstance(api_nid, str)
    tc.assertEqual(api_nid.strip().lower(), nid.lower())

    manifest = payload.get("items")
    tc.assertIsInstance(manifest, list)
    tc.assertEqual(len(manifest), len(image_list))

    entry_sources = [entry_fn(im) for im in image_list]
    seen_indices = []
    for item in manifest:
        tc.assertIsInstance(item, dict)
        idx = item.get("index")
        tc.assertIsInstance(idx, int)
        tc.assertNotIsInstance(idx, bool)
        tc.assertGreaterEqual(idx, 1)
        tc.assertLessEqual(idx, len(image_list))
        name = item.get("file")
        tc.assertIsInstance(name, str)
        tc.assertEqual(os.path.basename(name), name)
        path = os.path.join(outdir, name)
        tc.assertTrue(os.path.isfile(path))
        _, _, _, cand_urls, _ = entry_sources[idx - 1]
        norm_url = norm_fn(item.get("source_url"))
        tc.assertIn(norm_url, set(cand_urls))
        with open(path, "rb") as f:
            tc.assertTrue(f.read().startswith(b"\x89PNG\r\n\x1a\n"))
        seen_indices.append(idx)
    tc.assertEqual(sorted(seen_indices), list(range(1, len(image_list) + 1)))

    live_items = payload.get("live_items")
    tc.assertIsInstance(live_items, list)
    seen_live = set()
    for litem in live_items:
        tc.assertIsInstance(litem, dict)
        lidx = litem.get("index")
        tc.assertIsInstance(lidx, int)
        tc.assertNotIsInstance(lidx, bool)
        tc.assertGreaterEqual(lidx, 1)
        tc.assertLessEqual(lidx, len(image_list))
        tc.assertNotIn(lidx, seen_live)
        seen_live.add(lidx)
        lname = litem.get("file")
        tc.assertIsInstance(lname, str)
        tc.assertEqual(os.path.basename(lname), lname)
        lpath = os.path.join(outdir, lname)
        tc.assertTrue(os.path.isfile(lpath))
        expected_live_url = entry_sources[lidx - 1][4]
        tc.assertTrue(expected_live_url)
        tc.assertEqual(norm_fn(litem.get("source_url")), expected_live_url)
        with open(lpath, "rb") as f:
            raw = f.read()
        if worker_ref is not None:
            tc.assertTrue(worker_ref._is_valid_live_video_bytes(raw))
        else:
            tc.assertEqual(raw[4:8], b"ftyp")


class TestManifestBuild(unittest.TestCase):
    def test_image_gallery_with_live_items_sorted_1_to_n(self):
        urls = [
            "https://ci.xiaohongshu.com/fid1?imageView2/format/png",
            "https://ci.xiaohongshu.com/fid2?imageView2/format/png",
            "https://ci.xiaohongshu.com/fid3?imageView2/format/png",
        ]
        lives = [
            "https://sns-video-bd.xhscdn.com/stream/1/110/live1.mp4",
            None,
            "https://sns-video-bd.xhscdn.com/stream/1/110/live3.mp4",
        ]
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": urls,
            "动图地址": lives,
        }
        # 刻意打乱文件名顺序，验证按 index 严格 1..N 对齐
        filenames = [
            f"{NID_A}_3.png",
            f"{NID_A}_3.mp4",
            f"{NID_A}_2.webp",
            f"{NID_A}_1.mp4",
            f"{NID_A}_1.png",
        ]
        manifest = xhs_api.build_manifest(
            [record],
            filenames,
            url=URL_A,
            download_meta={"filename": NID_A},
        )
        self.assertIs(manifest["ok"], True)
        self.assertEqual(manifest["nid"], NID_A)
        self.assertEqual(
            manifest["items"],
            [
                {"index": 1, "file": f"{NID_A}_1.png", "source_url": urls[0]},
                {"index": 2, "file": f"{NID_A}_2.webp", "source_url": urls[1]},
                {"index": 3, "file": f"{NID_A}_3.png", "source_url": urls[2]},
            ],
        )
        self.assertEqual(
            manifest["live_items"],
            [
                {"index": 1, "file": f"{NID_A}_1.mp4", "source_url": lives[0]},
                {"index": 3, "file": f"{NID_A}_3.mp4", "source_url": lives[2]},
            ],
        )
        self.assertEqual(manifest["files"], [f"{NID_A}_1.png", f"{NID_A}_2.webp", f"{NID_A}_3.png"])
        self.assertEqual(manifest["live"], [f"{NID_A}_1.mp4", f"{NID_A}_3.mp4"])

    def test_album_type_without_live_items(self):
        urls = [
            "https://ci.xiaohongshu.com/a1?imageView2/format/png",
            "https://ci.xiaohongshu.com/a2?imageView2/format/png",
        ]
        record = {
            "作品ID": NID_A,
            "作品类型": "图集",
            "下载地址": urls,
            "动图地址": [None, None],
        }
        manifest = xhs_api.build_manifest([record], [f"{NID_A}_2.jpeg", f"{NID_A}_1.png"], url=URL_A)
        self.assertEqual(manifest["nid"], NID_A)
        self.assertEqual([it["index"] for it in manifest["items"]], [1, 2])
        self.assertEqual(manifest["live_items"], [])
        self.assertEqual(manifest["live"], [])
        self.assertEqual(manifest["files"], [f"{NID_A}_1.png", f"{NID_A}_2.jpeg"])

    def test_raw_note_live_prefers_master_url_and_aligns_image_sources(self):
        # 模拟 XHS-Downloader：
        # 1) Image.__get_live_link 优先选 backupUrls[0]，而 worker 只校验 masterUrl
        # 2) 第1张 fileId 不带 spectrum/ 而 urlDefault 带 spectrum/
        # 3) 第2张 fileId 为空，worker 仅接受 urlDefault/infoList
        raw_note_dict = {
            "noteId": NID_A,
            "type": "normal",
            "imageList": [
                {
                    "fileId": "1040g0k031aaa",
                    "urlDefault": "http://sns-webpic-qc.xhscdn.com/20261226/h1/spectrum/1040g0k031aaa!nd_dft",
                    "livePhoto": True,
                    "stream": {
                        "h265": [],
                        "h264": [
                            {
                                "masterUrl": "http://sns-video-bd.xhscdn.com/stream/1/110/258/master1.mp4",
                                "backupUrls": ["http://sns-video-al.xhscdn.com/stream/1/110/258/backup1.mp4"],
                            }
                        ],
                    },
                },
                {
                    "fileId": "",
                    "urlDefault": "http://sns-webpic-qc.xhscdn.com/20261226/h2/spectrum/1040g0k031bbb!nd_dft",
                    "livePhoto": False,
                    "stream": {},
                },
            ],
        }
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/spectrum/1040g0k031aaa?imageView2/format/png",
                "https://ci.xiaohongshu.com/spectrum/1040g0k031bbb?imageView2/format/png",
            ],
            "动图地址": [
                "http://sns-video-al.xhscdn.com/stream/1/110/258/backup1.mp4",
                None,
            ],
        }
        manifest = xhs_api.build_manifest(
            [record],
            [f"{NID_A}_1.png", f"{NID_A}_1.mp4", f"{NID_A}_2.png"],
            url=URL_A,
            raw_note=_make_namespace(raw_note_dict),
            download_meta={"filename": NID_A},
        )
        self.assertEqual(
            manifest["items"][0]["source_url"],
            "https://ci.xiaohongshu.com/1040g0k031aaa?imageView2/format/png",
        )
        self.assertEqual(
            manifest["items"][1]["source_url"],
            "http://sns-webpic-qc.xhscdn.com/20261226/h2/spectrum/1040g0k031bbb!nd_dft",
        )
        self.assertEqual(
            manifest["live_items"],
            [
                {
                    "index": 1,
                    "file": f"{NID_A}_1.mp4",
                    "source_url": "http://sns-video-bd.xhscdn.com/stream/1/110/258/master1.mp4",
                }
            ],
        )

    def test_legacy_live_naming_and_title_containing_live_word(self):
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/f1?imageView2/format/png",
                "https://ci.xiaohongshu.com/f2?imageView2/format/png",
            ],
            "动图地址": [
                "https://sns-video-bd.xhscdn.com/live1.mp4",
                "https://sns-video-bd.xhscdn.com/live2.mp4",
            ],
        }
        manifest = xhs_api.build_manifest(
            [record],
            [
                "2026_author_concert_live_1.png",
                "2026_author_concert_live_2.png",
                "2026_author_concert_live_live1.mp4",
                "2026_author_concert_live_2_live.mp4",
            ],
            url=URL_A,
        )
        self.assertEqual([it["index"] for it in manifest["items"]], [1, 2])
        self.assertEqual([lt["index"] for lt in manifest["live_items"]], [1, 2])
        self.assertEqual(
            manifest["files"],
            ["2026_author_concert_live_1.png", "2026_author_concert_live_2.png"],
        )
        self.assertEqual(
            manifest["live"],
            ["2026_author_concert_live_live1.mp4", "2026_author_concert_live_2_live.mp4"],
        )

    def test_video_note_preserves_files_live_compat(self):
        record = {
            "作品ID": NID_A,
            "作品类型": "视频",
            "下载地址": ["https://sns-video-bd.xhscdn.com/main.mp4"],
            "动图地址": [None],
        }
        manifest = xhs_api.build_manifest([record], [f"{NID_A}.mp4"], url=URL_A)
        self.assertEqual(
            manifest,
            {
                "ok": True,
                "nid": NID_A,
                "files": [f"{NID_A}.mp4"],
                "live": [],
            },
        )
        self.assertNotIn("items", manifest)

    def test_video_note_without_nid_still_compatible(self):
        record = {
            "作品类型": "视频",
            "下载地址": ["https://sns-video-bd.xhscdn.com/main.mp4"],
        }
        manifest = xhs_api.build_manifest([record], ["clip.mp4"], url="https://xhslink.com/a/abc")
        self.assertEqual(manifest, {"ok": True, "files": ["clip.mp4"], "live": []})


class TestManifestRejectMissingFields(unittest.TestCase):
    def _base_record(self):
        return {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/fid1?imageView2/format/png",
                "https://ci.xiaohongshu.com/fid2?imageView2/format/png",
            ],
            "动图地址": [None, None],
        }

    def test_reject_missing_or_empty_nid(self):
        rec = self._base_record()
        del rec["作品ID"]
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

        rec2 = self._base_record()
        rec2["作品ID"] = "   "
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec2], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

    def test_reject_nid_mismatch_with_url(self):
        rec = self._base_record()
        rec["作品ID"] = NID_B
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_B}_1.png", f"{NID_B}_2.png"], url=URL_A)

    def test_reject_missing_or_unknown_work_type(self):
        rec = self._base_record()
        del rec["作品类型"]
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

        rec2 = self._base_record()
        rec2["作品类型"] = "未知"
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec2], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

    def test_reject_missing_or_empty_download_urls(self):
        for bad in (None, [], "https://ci.xiaohongshu.com/fid1?imageView2/format/png"):
            rec = self._base_record()
            if bad is None:
                del rec["下载地址"]
            else:
                rec["下载地址"] = bad
            with self.assertRaises(xhs_api.ManifestError):
                xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

    def test_reject_invalid_or_empty_token_source_url(self):
        for bad_url in ("", "not-a-url", "https://ci.xiaohongshu.com/?imageView2/format/png", None):
            rec = self._base_record()
            rec["下载地址"][1] = bad_url
            with self.assertRaises(xhs_api.ManifestError):
                xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

    def test_reject_incomplete_gallery_missing_middle_image(self):
        rec = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/fid1?imageView2/format/png",
                "https://ci.xiaohongshu.com/fid2?imageView2/format/png",
                "https://ci.xiaohongshu.com/fid3?imageView2/format/png",
            ],
            "动图地址": [None, None, None],
        }
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_3.png"], url=URL_A)

    def test_reject_out_of_range_or_duplicate_index(self):
        rec = self._base_record()
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_3.png"], url=URL_A)
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                [f"{NID_A}_1.png", f"{NID_A}_1.jpeg", f"{NID_A}_2.png"],
                url=URL_A,
            )

    def test_reject_unindexed_or_unknown_files(self):
        rec = self._base_record()
        for bad_name in ("photo.png", f"{NID_A}_0.png", f"{NID_A}_01.png", f"{NID_A}_1.txt"):
            with self.assertRaises(xhs_api.ManifestError):
                xhs_api.build_manifest([rec], [bad_name, f"{NID_A}_2.png"], url=URL_A)

    def test_reject_live_file_without_source_url(self):
        rec = self._base_record()
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                [f"{NID_A}_1.png", f"{NID_A}_1.mp4", f"{NID_A}_2.png"],
                url=URL_A,
            )

        rec_no_live_key = self._base_record()
        del rec_no_live_key["动图地址"]
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec_no_live_key],
                [f"{NID_A}_1.png", f"{NID_A}_1.mp4", f"{NID_A}_2.png"],
                url=URL_A,
            )

    def test_reject_live_index_misaligned_out_of_range_or_duplicate(self):
        # 实况来源在 index 1，但落盘实况文件在 index 2（错位）
        rec = self._base_record()
        rec["动图地址"] = ["https://sns-video-bd.xhscdn.com/live1.mp4", None]
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                [f"{NID_A}_1.png", f"{NID_A}_2.png", f"{NID_A}_2.mp4"],
                url=URL_A,
            )
        # 实况序号越界
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                [f"{NID_A}_1.png", f"{NID_A}_2.png", f"{NID_A}_3.mp4"],
                url=URL_A,
            )
        # 实况同序号重复文件
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                [f"{NID_A}_1.png", f"{NID_A}_2.png", f"{NID_A}_1.mp4", f"{NID_A}_1.mov"],
                url=URL_A,
            )

    def test_reject_live_urls_or_imagelist_length_mismatch(self):
        rec = self._base_record()
        rec["动图地址"] = [None]
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest([rec], [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

        rec2 = self._base_record()
        raw_note = {"noteId": NID_A, "imageList": [{"fileId": "fid1"}]}
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec2],
                [f"{NID_A}_1.png", f"{NID_A}_2.png"],
                url=URL_A,
                raw_note=raw_note,
            )

    def test_reject_empty_or_multiple_records(self):
        for bad in ([], [{}], None, [self._base_record(), self._base_record()]):
            with self.assertRaises(xhs_api.ManifestError):
                xhs_api.build_manifest(bad, [f"{NID_A}_1.png", f"{NID_A}_2.png"], url=URL_A)

    def test_reject_prefix_mismatch_with_download_meta(self):
        rec = self._base_record()
        with self.assertRaises(xhs_api.ManifestError):
            xhs_api.build_manifest(
                [rec],
                ["wrong_prefix_1.png", "wrong_prefix_2.png"],
                url=URL_A,
                download_meta={"filename": NID_A},
            )


class TestMainEndToEndMocked(unittest.TestCase):
    def _build_fake_xhs_cls(
        self,
        *,
        raw_note_dict,
        record,
        files_to_write,
        filename_stem=None,
        extract_exc=None,
    ):
        state = {"init_kwargs": None, "instance": None}

        class FakeExplore:
            def run(self, namespace):
                return dict(record)

        class FakeDownloader:
            async def run(self, urls, lives, index, path, filename, type_, mtime, cover=None):
                os.makedirs(path, exist_ok=True)
                for fname, content in files_to_write.items():
                    with open(os.path.join(path, fname), "wb") as f:
                        f.write(content)
                return [True] * len(files_to_write)

        class FakeXHS:
            def __init__(self, **kwargs):
                state["init_kwargs"] = kwargs
                state["instance"] = self
                self.work_path = kwargs["work_path"]
                self.folder_name = kwargs.get("folder_name", "Download")
                self.explore = FakeExplore()
                self.downloader = FakeDownloader()
                self.orig_explore_run = self.explore.run
                self.orig_downloader_run = self.downloader.run

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def extract(self, url, download=True):
                if extract_exc is not None:
                    raise extract_exc
                # 模拟 XHS 控制台日志输出，确保最后一行仍是完整 JSON
                print(f"开始处理作品：{record.get('作品ID', '')}")
                ns = _make_namespace(raw_note_dict)
                data = self.explore.run(ns)
                dl_path = os.path.join(self.work_path, self.folder_name)
                if download:
                    await self.downloader.run(
                        data.get("下载地址") or [],
                        data.get("动图地址") or [],
                        None,
                        dl_path,
                        filename_stem if filename_stem is not None else (data.get("作品ID") or "note"),
                        data.get("作品类型") or "",
                        0,
                        None,
                    )
                return [data]

        return FakeXHS, state

    def _run_main_isolated(self, fake_cls, argv):
        buf = io.StringIO()
        with mock.patch.object(xhs_api, "XHS", fake_cls), \
                mock.patch.object(xhs_api, "COOKIE_FILE", ""), \
                mock.patch.dict(os.environ, {"XHS_COOKIE_FILE": ""}, clear=False):
            with contextlib.redirect_stdout(buf):
                rc = xhs_api.main(argv)
        lines = buf.getvalue().strip().splitlines()
        payload = json.loads(lines[-1])
        return rc, payload, lines

    def test_main_image_and_live_e2e_matches_worker_protocol(self):
        png_bytes = _make_png_bytes()
        mp4_bytes = _make_mp4_bytes()
        image_list = [
            {
                "fileId": "1040g00831aaa",
                "urlDefault": "http://sns-webpic-qc.xhscdn.com/20261226/h1/1040g00831aaa!nd_dft",
                "livePhoto": True,
                "stream": {
                    "h264": [
                        {
                            "masterUrl": "http://sns-video-bd.xhscdn.com/stream/1/110/258/live1_master.mp4",
                            "backupUrls": ["http://sns-video-al.xhscdn.com/stream/1/110/258/live1_backup.mp4"],
                        }
                    ]
                },
            },
            {
                "fileId": "1040g00831bbb",
                "urlDefault": "http://sns-webpic-qc.xhscdn.com/20261226/h2/1040g00831bbb!nd_dft",
                "livePhoto": False,
                "stream": {},
            },
        ]
        raw_note_dict = {"noteId": NID_A, "type": "normal", "imageList": image_list}
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/1040g00831aaa?imageView2/format/png",
                "https://ci.xiaohongshu.com/1040g00831bbb?imageView2/format/png",
            ],
            "动图地址": [
                "http://sns-video-al.xhscdn.com/stream/1/110/258/live1_backup.mp4",
                None,
            ],
        }
        files_to_write = {
            f"{NID_A}_1.png": png_bytes,
            f"{NID_A}_1.mp4": mp4_bytes,
            f"{NID_A}_2.png": png_bytes,
        }
        fake_cls, state = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write=files_to_write,
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 0)
            self.assertEqual(state["init_kwargs"]["image_format"], "PNG")
            self.assertEqual(state["init_kwargs"]["name_format"], "作品ID")
            self.assertIs(state["init_kwargs"]["live_download"], True)
            self.assertIs(state["init_kwargs"]["download_record"], False)
            self.assertIs(state["init_kwargs"]["record_data"], False)
            # 确认 hook 在退出后恢复原方法
            inst = state["instance"]
            self.assertEqual(inst.explore.run, inst.orig_explore_run)
            self.assertEqual(inst.downloader.run, inst.orig_downloader_run)

            _assert_worker_image_protocol(self, payload, outdir, NID_A, image_list)
            self.assertEqual(payload["files"], [f"{NID_A}_1.png", f"{NID_A}_2.png"])
            self.assertEqual(payload["live"], [f"{NID_A}_1.mp4"])

    def test_main_video_note_e2e_preserves_original_protocol(self):
        mp4_bytes = _make_mp4_bytes()
        raw_note_dict = {"noteId": NID_A, "type": "video", "imageList": [{"fileId": "cover1"}]}
        record = {
            "作品ID": NID_A,
            "作品类型": "视频",
            "下载地址": ["https://sns-video-bd.xhscdn.com/main_video.mp4"],
            "动图地址": [None],
        }
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write={f"{NID_A}.mp4": mp4_bytes},
        )

        with tempfile.TemporaryDirectory() as outdir:
            buf = io.StringIO()
            with mock.patch.object(xhs_api, "XHS", fake_cls), \
                    mock.patch.object(xhs_api, "COOKIE_FILE", ""), \
                    mock.patch.dict(os.environ, {"XHS_COOKIE_FILE": ""}, clear=False), \
                    mock.patch.object(sys, "argv", ["xhs_api.py", URL_A, outdir]):
                with contextlib.redirect_stdout(buf):
                    rc = xhs_api.main()

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue().strip().splitlines()[-1])
            self.assertIs(payload["ok"], True)
            self.assertEqual(payload["nid"], NID_A)
            self.assertEqual(payload["files"], [f"{NID_A}.mp4"])
            self.assertEqual(payload["live"], [])
            # 验证符合 worker 视频模式筛选条件
            vid_name = payload["files"][0]
            self.assertTrue(vid_name.endswith(".mp4") and "_live" not in vid_name.lower())
            self.assertTrue(os.path.isfile(os.path.join(outdir, vid_name)))

    def test_main_rejects_missing_nid_and_leaves_outdir_empty(self):
        png_bytes = _make_png_bytes()
        raw_note_dict = {"type": "normal", "imageList": [{"fileId": "fid1"}]}
        record = {
            "作品类型": "图文",
            "下载地址": ["https://ci.xiaohongshu.com/fid1?imageView2/format/png"],
            "动图地址": [None],
        }
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write={"note_1.png": png_bytes},
            filename_stem="note",
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 3)
            self.assertIs(payload["ok"], False)
            self.assertIn("msg", payload)
            # 校验失败不应把半成品文件移入 outdir
            self.assertEqual(os.listdir(outdir), [])

    def test_main_rejects_missing_source_url_and_leaves_outdir_empty(self):
        png_bytes = _make_png_bytes()
        raw_note_dict = {
            "noteId": NID_A,
            "type": "normal",
            "imageList": [{"fileId": "fid1"}, {"fileId": ""}],
        }
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/fid1?imageView2/format/png",
                "https://ci.xiaohongshu.com/?imageView2/format/png",
            ],
            "动图地址": [None, None],
        }
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write={f"{NID_A}_1.png": png_bytes, f"{NID_A}_2.png": png_bytes},
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 3)
            self.assertIs(payload["ok"], False)
            self.assertIn("msg", payload)
            self.assertEqual(os.listdir(outdir), [])

    def test_main_rejects_partial_download_and_leaves_outdir_empty(self):
        png_bytes = _make_png_bytes()
        raw_note_dict = {
            "noteId": NID_A,
            "type": "normal",
            "imageList": [{"fileId": "fid1"}, {"fileId": "fid2"}],
        }
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": [
                "https://ci.xiaohongshu.com/fid1?imageView2/format/png",
                "https://ci.xiaohongshu.com/fid2?imageView2/format/png",
            ],
            "动图地址": [None, None],
        }
        # 只写入第 1 张，缺失第 2 张
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write={f"{NID_A}_1.png": png_bytes},
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 3)
            self.assertIs(payload["ok"], False)
            self.assertEqual(os.listdir(outdir), [])

    def test_main_no_files_downloaded_outputs_not_ok(self):
        raw_note_dict = {"noteId": NID_A, "type": "normal", "imageList": [{"fileId": "fid1"}]}
        record = {
            "作品ID": NID_A,
            "作品类型": "图文",
            "下载地址": ["https://ci.xiaohongshu.com/fid1?imageView2/format/png"],
            "动图地址": [None],
        }
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict=raw_note_dict,
            record=record,
            files_to_write={},
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 3)
            self.assertIs(payload["ok"], False)
            self.assertIn("msg", payload)
            self.assertEqual(os.listdir(outdir), [])

    def test_main_unexpected_exception_outputs_not_ok(self):
        fake_cls, _ = self._build_fake_xhs_cls(
            raw_note_dict={},
            record={},
            files_to_write={},
            extract_exc=RuntimeError("mock boom"),
        )

        with tempfile.TemporaryDirectory() as outdir:
            rc, payload, _ = self._run_main_isolated(fake_cls, [URL_A, outdir])

            self.assertEqual(rc, 4)
            self.assertIs(payload["ok"], False)
            self.assertIn("RuntimeError", payload["msg"])
            self.assertEqual(os.listdir(outdir), [])

    def test_main_bad_cli_args_returns_2(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = xhs_api.main([URL_A])
        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertIs(payload["ok"], False)


if __name__ == "__main__":
    unittest.main()
