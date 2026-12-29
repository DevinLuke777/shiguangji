#!/usr/bin/env python3
"""
拾光集 · 视频兼容转码与播放回退单元测试（TDD）
仅使用标准库 unittest / mock 与临时目录，不依赖外部命令或真实媒体库。
"""
import importlib.util
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def _ensure_stub_module(name, attrs):
    """仅当仓库精简环境下缺少非本功能依赖模块时注入最小桩，真实仓库不生效。"""
    if name in sys.modules or importlib.util.find_spec(name) is not None:
        return
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod


_ensure_stub_module("logger", {"log": logging.getLogger("shiguangji.test")})
_ensure_stub_module(
    "db",
    {
        "init_db": lambda: None,
        "migrate_db": lambda: None,
        "ensure_indexes": lambda: None,
        "query_items": lambda **kw: ([], 0),
        "get_item": lambda item_id: None,
        "get_item_by_url": lambda url: None,
        "delete_items_tx": lambda ids, root: None,
        "get_platforms": lambda: [],
        "get_authors": lambda: [],
        "get_stats": lambda: {},
    },
)
_ensure_stub_module(
    "queue_manager",
    {
        "load_queue": lambda: [],
        "add_to_queue": lambda link: {"ok": False},
        "retry_queue_item": lambda qid: None,
        "clear_queue": lambda: None,
        "clear_failed_items": lambda: None,
        "cleanup_queue": lambda: None,
    },
)

HAS_FLASK = importlib.util.find_spec("flask") is not None

import config  # noqa: E402
import utils  # noqa: E402
import compat_transcode  # noqa: E402

if HAS_FLASK:
    import app as web_app  # noqa: E402


def _make_ffprobe_proc(codec, width=1920, height=1080, has_audio=True, rotation=0):
    streams = [
        {
            "index": 0,
            "codec_name": codec,
            "codec_type": "video",
            "width": width,
            "height": height,
            "disposition": {"attached_pic": 0},
        }
    ]
    if rotation:
        streams[0]["side_data_list"] = [{"rotation": rotation}]
    if has_audio:
        streams.append({"index": 1, "codec_name": "aac", "codec_type": "audio"})
    return subprocess.CompletedProcess(
        args=["ffprobe"],
        returncode=0,
        stdout=json.dumps({"streams": streams}),
        stderr="",
    )


class TestCompatCacheKey(unittest.TestCase):
    def test_key_stable_and_normalized(self):
        k1 = utils.compat_cache_key("小红书/2026-01-01/标题/v.mp4", 123456, 1700000000123456789)
        k2 = utils.compat_cache_key("小红书/2026-01-01/标题/v.mp4", 123456, 1700000000123456789)
        k3 = utils.compat_cache_key("/小红书\\2026-01-01//./标题/v.mp4", 123456, 1700000000123456789)
        self.assertEqual(k1, k2)
        self.assertEqual(k1, k3)
        self.assertEqual(len(k1), 20)
        self.assertRegex(k1, r"^[0-9a-f]{20}$")

    def test_key_changes_when_metadata_changes(self):
        base = utils.compat_cache_key("a/b/c.mp4", 100, 200)
        self.assertNotEqual(base, utils.compat_cache_key("a/b/d.mp4", 100, 200))
        self.assertNotEqual(base, utils.compat_cache_key("a/b/c.mp4", 101, 200))
        self.assertNotEqual(base, utils.compat_cache_key("a/b/c.mp4", 100, 201))

    def test_cache_dir_constant_and_path(self):
        expected = os.environ.get("COMPAT_CACHE_DIR") or os.path.join(
            os.path.dirname(os.path.abspath(config.DB_PATH)),
            "compat_cache",
        )
        self.assertEqual(utils.COMPAT_CACHE_DIR, expected)
        self.assertEqual(
            utils.compat_cache_path("abc123", cache_dir="/tmp/my_cache"),
            os.path.join("/tmp/my_cache", "abc123.mp4"),
        )
        with mock.patch.dict(os.environ, {"COMPAT_CACHE_DIR": "/tmp/env_cache"}):
            self.assertEqual(
                utils.compat_cache_path("abc123"),
                os.path.join("/tmp/env_cache", "abc123.mp4"),
            )


class TestCompatTranscode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.media_root = os.path.join(self.root, "media")
        self.cache_dir = os.path.join(self.root, "compat_cache")
        self.db_path = os.path.join(self.root, "data", "media_library.db")
        os.makedirs(self.media_root, exist_ok=True)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, local_path TEXT, media_type TEXT)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _add_item(self, item_id, local_path, media_type="video"):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO items (id, local_path, media_type) VALUES (?, ?, ?)",
            (item_id, local_path, media_type),
        )
        conn.commit()
        conn.close()
        os.makedirs(os.path.join(self.media_root, local_path), exist_ok=True)

    def _write_media(self, relpath, data=b"raw-video-bytes"):
        full = os.path.join(self.media_root, relpath)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        st = os.stat(full)
        key = utils.compat_cache_key(relpath, st.st_size, st.st_mtime_ns)
        return full, st, key

    def test_live_pairing_ingest_and_automatic_scan(self):
        import ingest

        self._add_item(1, "album", "video")  # 存量误标条目
        for name in ("title_1.JPG", "title_LIVE1.mp4", "title_2.webp", "title_2.MOV",
                     "still.gif", "still.mp4", "_thumb.jpg", ".hidden.mp4"):
            self._write_media("album/" + name)
        with mock.patch.object(ingest, "MEDIA_ROOT", self.media_root):
            self.assertEqual(ingest.detect_media_type("album"), "image")
            self._write_media("album/title_live3.mp4")  # 缺同序号静态图，保留为独立视频
            self.assertEqual(ingest.detect_media_type("album"), "video")
            self._write_media("audio/track.m4a")
            self.assertEqual(ingest.detect_media_type("audio"), "video")
            self._write_media("audio/cover.png")
            self.assertEqual(ingest.detect_media_type("audio"), "image")
            self._write_media("clip/_thumb.jpg")
            self._write_media("clip/film.webm")
            self.assertEqual(ingest.detect_media_type("clip"), "video")

        with mock.patch.object(compat_transcode.subprocess, "run", return_value=_make_ffprobe_proc("hevc")):
            stats = compat_transcode.run_transcode(self.db_path, self.media_root, self.cache_dir, dry_run=True)
        self.assertEqual([c["relpath"] for c in stats["dry_run_candidates"]], ["album/title_live3.mp4"])

    def test_adaptive_rate_for_all_encoders(self):
        for fields, expected in [
            ({"bit_rate": "1500000", "avg_frame_rate": "30/1"}, ("1500000", "2250000", "3000000")),
            ({"bit_rate": "8000000"}, ("4M", "6M", "8M")),
            ({"bit_rate": "N/A", "avg_frame_rate": "0/0", "r_frame_rate": "30/1"},
             ("1935360", "2903040", "3870720")),
            ({"bit_rate": "0", "avg_frame_rate": "0/0"}, ("4M", "6M", "8M")),
        ]:
            with self.subTest(fields=fields):
                proc = _make_ffprobe_proc("hevc", 720, 1280)
                data = json.loads(proc.stdout)
                data["streams"][0].update(fields)
                proc.stdout = json.dumps(data)
                with mock.patch.object(compat_transcode.subprocess, "run", return_value=proc):
                    probe = compat_transcode.probe_video("film.mov")
                for _, cmd in compat_transcode.build_ffmpeg_commands("film.mov", "out.mp4.part", probe):
                    args = tuple(cmd[cmd.index(flag) + 1] for flag in ("-b:v", "-maxrate", "-bufsize"))
                    self.assertEqual(args, expected)

    def test_legacy_hevc_probe_refreshes_rate_once(self):
        self._add_item(1, "clip")
        _, st, key = self._write_media("clip/film.mp4")
        old = {"video_codec": "hevc", "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        compat_transcode.save_state(self.cache_dir, {"probes": {key: old}, "failures": {}})
        proc = _make_ffprobe_proc("hevc")
        data = json.loads(proc.stdout)
        data["streams"][0]["bit_rate"] = "1200000"
        proc.stdout = json.dumps(data)
        with mock.patch.object(compat_transcode.subprocess, "run", return_value=proc) as probe, \
             mock.patch.object(compat_transcode, "transcode_video", return_value=(True, "qsv", "")) as encode:
            # 模拟转码后未保留成片，下一轮应从 state 取码率。
            for _ in range(2):
                compat_transcode.run_transcode(self.db_path, self.media_root, self.cache_dir)
            probe.assert_called_once()
            self.assertEqual([call.args[2]["bit_rate"] for call in encode.call_args_list], [1200000, 1200000])

    def test_prune_uses_whole_library_and_invalidates_state(self):
        from pathlib import Path

        self._add_item(1, "album", "image")
        self._add_item(2, "clip")
        self._write_media("album/1.jpg")
        _, _, live = self._write_media("album/1.mov")
        _, _, old = self._write_media("clip/film.mp4")
        _, _, current = self._write_media("clip/film.mp4", b"replacement")
        _, _, deleted = self._write_media("unreferenced/a.mp4")
        records = {key: {} for key in (live, old, current, deleted)}
        compat_transcode.save_state(self.cache_dir, {"probes": records, "failures": records})
        cache = Path(self.cache_dir)
        keep = [live + ".mp4", current + ".mp4", current + ".mp4.part", "notes.txt", "sub/old.mp4"]
        stale = [old + ".mp4", old + ".mp4.part", deleted + ".mp4", deleted + ".part"]
        (cache / "sub").mkdir()
        (cache / "folder.mp4").mkdir()
        for name in keep + stale:
            (cache / name).write_bytes(b"test")
        (cache / "link.mp4").symlink_to(cache / "notes.txt")
        args = (self.db_path, self.media_root, self.cache_dir)
        compat_transcode.run_transcode(*args, limit=0, dry_run=True)
        self.assertTrue(all((cache / name).exists() for name in stale))
        self.assertEqual(compat_transcode.load_state(self.cache_dir)["probes"], records)
        compat_transcode.run_transcode(*args, item_id=2, limit=0)
        self.assertTrue(all((cache / name).exists() for name in keep))
        self.assertTrue((cache / "link.mp4").is_symlink())
        self.assertTrue((cache / "folder.mp4").is_dir())
        self.assertFalse(any((cache / name).exists() for name in stale))
        state = compat_transcode.load_state(self.cache_dir)
        for field in ("probes", "failures"):
            self.assertEqual(set(state[field]), {current, live})

    def test_prune_unlink_error_is_nonfatal(self):
        os.makedirs(self.cache_dir)
        with open(os.path.join(self.cache_dir, "orphan.mp4"), "wb") as f:
            f.write(b"orphan")
        with mock.patch.object(os, "unlink", side_effect=PermissionError), \
             self.assertLogs(compat_transcode.log, level="WARNING"):
            compat_transcode.run_transcode(self.db_path, self.media_root, self.cache_dir)

    def test_select_hevc_skip_h264_and_non_video(self):
        self._add_item(1, "xhs/2026-01-01/v1", "video")
        self._add_item(2, "xhs/2026-01-01/img1", "image")

        hevc_full, hevc_st, hevc_key = self._write_media("xhs/2026-01-01/v1/a_hevc.mp4", b"hevc-src")
        h264_full, _, h264_key = self._write_media("xhs/2026-01-01/v1/b_h264.mp4", b"h264-src")
        self._write_media("xhs/2026-01-01/v1/cover.jpg", b"jpg-bytes")
        live_full, _, live_key = self._write_media("xhs/2026-01-01/img1/live.mov", b"live-hevc")

        probe_map = {
            os.path.realpath(hevc_full): _make_ffprobe_proc("hevc", 1920, 1080, True),
            os.path.realpath(h264_full): _make_ffprobe_proc("h264", 1920, 1080, True),
            os.path.realpath(live_full): _make_ffprobe_proc("hevc", 1080, 1920, True),
        }

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                return probe_map[os.path.realpath(cmd[-1])]
            out = cmd[-1]
            self.assertTrue(out.endswith(".part"))
            with open(out, "wb") as f:
                f.write(b"transcoded-h264")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            stats = compat_transcode.run_transcode(
                db_path=self.db_path,
                media_root=self.media_root,
                cache_dir=self.cache_dir,
                limit=4,
            )

        self.assertEqual(stats["transcoded"], 1)
        self.assertEqual(stats["skipped_non_hevc"], 1)
        dst = os.path.join(self.cache_dir, f"{hevc_key}.mp4")
        self.assertTrue(os.path.isfile(dst))
        self.assertFalse(os.path.exists(dst + ".part"))
        self.assertFalse(os.path.exists(os.path.join(self.cache_dir, f"{h264_key}.mp4")))
        self.assertFalse(os.path.exists(os.path.join(self.cache_dir, f"{live_key}.mp4")))
        # 原文件未被改动
        self.assertEqual(os.stat(hevc_full).st_size, hevc_st.st_size)
        self.assertEqual(os.stat(hevc_full).st_mtime_ns, hevc_st.st_mtime_ns)

        # 指定 --id 时允许定向处理非 video 类型的条目（如 Live 图）
        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            stats_id = compat_transcode.run_transcode(
                db_path=self.db_path,
                media_root=self.media_root,
                cache_dir=self.cache_dir,
                limit=4,
                item_id=2,
            )
        self.assertEqual(stats_id["transcoded"], 1)
        self.assertTrue(os.path.isfile(os.path.join(self.cache_dir, f"{live_key}.mp4")))

    def test_probe_cache_avoids_repeated_ffprobe(self):
        self._add_item(1, "dy/2026-01-02/p1", "video")
        hevc_full, _, _ = self._write_media("dy/2026-01-02/p1/1.mp4", b"hevc")
        h264_full, _, _ = self._write_media("dy/2026-01-02/p1/2.mp4", b"h264")

        probe_calls = []

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                probe_calls.append(cmd[-1])
                codec = "hevc" if os.path.realpath(cmd[-1]) == os.path.realpath(hevc_full) else "h264"
                return _make_ffprobe_proc(codec)
            with open(cmd[-1], "wb") as f:
                f.write(b"mp4")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            s1 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(len(probe_calls), 2)
            self.assertEqual(s1["transcoded"], 1)

            probe_calls.clear()
            s2 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(len(probe_calls), 0)
            self.assertEqual(s2["skipped_exists"], 1)
            self.assertEqual(s2["probe_cached"], 1)
            self.assertEqual(s2["skipped_non_hevc"], 1)
            self.assertEqual(s2["transcoded"], 0)

    def test_resume_and_skip_existing_with_limit(self):
        keys = []
        for idx in (1, 2, 3):
            self._add_item(idx, f"xhs/2026-01-03/v{idx}", "video")
            _, _, k = self._write_media(f"xhs/2026-01-03/v{idx}/clip.mp4", f"v{idx}".encode())
            keys.append(k)

        # 预先写入第 3 条的缓存，验证已存在跳过且按 limit 续跑其余条目
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache_dir, f"{keys[2]}.mp4"), "wb") as f:
            f.write(b"preexisting")

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                return _make_ffprobe_proc("hevc")
            with open(cmd[-1], "wb") as f:
                f.write(b"new-h264")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            r1 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=1
            )
            self.assertEqual(r1["skipped_exists"], 1)
            self.assertEqual(r1["transcoded"], 1)

            r2 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=1
            )
            self.assertEqual(r2["skipped_exists"], 2)
            self.assertEqual(r2["transcoded"], 1)

            r3 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(r3["skipped_exists"], 3)
            self.assertEqual(r3["transcoded"], 0)

        for k in keys:
            self.assertTrue(os.path.isfile(os.path.join(self.cache_dir, f"{k}.mp4")))

    def test_failure_count_skips_after_two_failures(self):
        self._add_item(1, "xhs/2026-01-04/broken", "video")
        _, _, key = self._write_media("xhs/2026-01-04/broken/bad.mp4", b"bad-hevc")

        ffmpeg_calls = []
        ffprobe_calls = []

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                ffprobe_calls.append(cmd)
                return _make_ffprobe_proc("hevc")
            ffmpeg_calls.append(cmd)
            # 模拟写出残缺 .part 后失败，应被清理
            with open(cmd[-1], "wb") as f:
                f.write(b"partial")
            return subprocess.CompletedProcess(cmd, 1, "", "encoder error")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            r1 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(r1["failed"], 1)
            self.assertEqual(len(ffmpeg_calls), 3)  # qsv -> vaapi -> libx264
            self.assertFalse(os.path.exists(os.path.join(self.cache_dir, f"{key}.mp4.part")))
            self.assertFalse(os.path.exists(os.path.join(self.cache_dir, f"{key}.mp4")))

            ffmpeg_calls.clear()
            r2 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(r2["failed"], 1)
            self.assertEqual(len(ffmpeg_calls), 3)

            state = compat_transcode.load_state(self.cache_dir)
            self.assertEqual(state["failures"][key]["count"], 2)

            # 第 3 轮：已失败两次，直接跳过（既不 ffprobe 也不 ffmpeg）
            ffmpeg_calls.clear()
            ffprobe_calls.clear()
            r3 = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )
            self.assertEqual(r3["skipped_failed"], 1)
            self.assertEqual(r3["failed"], 0)
            self.assertEqual(len(ffmpeg_calls), 0)
            self.assertEqual(len(ffprobe_calls), 0)

    def test_encoder_fallback_order_and_ffmpeg_args(self):
        self._add_item(1, "xhs/2026-01-05/4k", "video")
        _, _, key_4k = self._write_media("xhs/2026-01-05/4k/uhd.mp4", b"4k-hevc")

        cmds = []

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                return _make_ffprobe_proc("hevc", width=3840, height=2160, has_audio=True)
            cmds.append(cmd)
            # QSV 和 VAAPI 失败，libx264 成功
            if "libx264" in cmd:
                with open(cmd[-1], "wb") as f:
                    f.write(b"ok-sw")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "hw fail")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            res = compat_transcode.run_transcode(
                db_path=self.db_path, media_root=self.media_root, cache_dir=self.cache_dir, limit=4
            )

        self.assertEqual(res["transcoded"], 1)
        self.assertEqual(len(cmds), 3)
        # 1. QSV
        self.assertIn("-qsv_device", cmds[0])
        self.assertIn("h264_qsv", cmds[0])
        self.assertIn("scale=-2:1080,format=nv12", cmds[0])
        # 2. VAAPI
        self.assertIn("-vaapi_device", cmds[1])
        self.assertIn("h264_vaapi", cmds[1])
        self.assertIn("scale=-2:1080,format=nv12,hwupload", cmds[1])
        # 3. libx264 veryfast
        self.assertIn("libx264", cmds[2])
        self.assertIn("veryfast", cmds[2])
        self.assertIn("scale=-2:1080", cmds[2])
        # 公共码率 / 音频 / faststart 参数
        for c in cmds:
            self.assertIn("4M", c)
            self.assertIn("6M", c)
            self.assertIn("8M", c)
            self.assertIn("aac", c)
            self.assertIn("128k", c)
            self.assertIn("+faststart", c)
            self.assertIn("-f", c)
            self.assertTrue(c[-1].endswith(f"{key_4k}.mp4.part"))

        # 竖屏 1080p 且无音轨：保持原分辨率 + -an
        c_portrait = compat_transcode.build_ffmpeg_commands(
            "/src.mp4",
            "/dst.mp4.part",
            {"video_codec": "hevc", "video_index": 0, "width": 1080, "height": 1920, "has_audio": False},
        )
        qsv_cmd = c_portrait[0][1]
        self.assertIn("-an", qsv_cmd)
        self.assertNotIn("aac", qsv_cmd)
        self.assertFalse(any("scale=" in str(x) for x in qsv_cmd))

        # 竖屏 4K 无音轨：缩到宽 1080 + -an
        c_portrait_4k = compat_transcode.build_ffmpeg_commands(
            "/src.mp4",
            "/dst.mp4.part",
            {"video_codec": "hevc", "video_index": 0, "width": 2160, "height": 3840, "has_audio": False},
        )
        self.assertIn("scale=1080:-2,format=nv12", c_portrait_4k[0][1])
        self.assertIn("-an", c_portrait_4k[0][1])

    def test_dry_run_makes_no_writes(self):
        self._add_item(1, "xhs/2026-01-06/dry", "video")
        self._write_media("xhs/2026-01-06/dry/v.mp4", b"hevc")

        called_ffmpeg = []

        def fake_run(cmd, **kwargs):
            if "ffprobe" in os.path.basename(cmd[0]):
                return _make_ffprobe_proc("hevc")
            called_ffmpeg.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(compat_transcode.subprocess, "run", side_effect=fake_run):
            stats = compat_transcode.run_transcode(
                db_path=self.db_path,
                media_root=self.media_root,
                cache_dir=self.cache_dir,
                limit=4,
                dry_run=True,
            )

        self.assertEqual(len(called_ffmpeg), 0)
        self.assertEqual(len(stats["dry_run_candidates"]), 1)
        self.assertFalse(os.path.exists(self.cache_dir))


@unittest.skipUnless(HAS_FLASK, "flask not installed")
class TestCompatRoute(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media_root = os.path.join(self.tmp.name, "media")
        self.cache_dir = os.path.join(self.tmp.name, "compat_cache")
        os.makedirs(self.media_root, exist_ok=True)
        os.makedirs(self.cache_dir, exist_ok=True)
        web_app.app.testing = True
        self.client = web_app.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_compat_route_404_hit_range_and_invalidation(self):
        rel = "xhs/2026-01-07/demo/clip.mp4"
        full = os.path.join(self.media_root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"orig-hevc-content")
        st = os.stat(full)
        key = utils.compat_cache_key(rel, st.st_size, st.st_mtime_ns)

        env_clean = {k: v for k, v in os.environ.items() if k != "COMPAT_CACHE_DIR"}
        with mock.patch.dict(os.environ, env_clean, clear=True), \
             mock.patch.object(utils, "MEDIA_ROOT", self.media_root), \
             mock.patch.object(utils, "COMPAT_CACHE_DIR", self.cache_dir):
            # 缓存未命中 -> 404
            with self.client.get(f"/compat/{rel}") as resp:
                self.assertEqual(resp.status_code, 404)

            # 写入兼容缓存 -> 200 命中
            cached = os.path.join(self.cache_dir, f"{key}.mp4")
            with open(cached, "wb") as f:
                f.write(b"0123456789abcdef")

            with self.client.get(f"/compat/{rel}") as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.data, b"0123456789abcdef")

            # Range 请求 -> 206（验证 conditional=True）
            with self.client.get(f"/compat/{rel}", headers={"Range": "bytes=0-3"}) as resp:
                self.assertEqual(resp.status_code, 206)
                self.assertEqual(resp.data, b"0123")

            # 源文件变动后 key 变化 -> 404
            with open(full, "ab") as f:
                f.write(b"-changed")
            with self.client.get(f"/compat/{rel}") as resp:
                self.assertEqual(resp.status_code, 404)

            # 源文件不存在 -> 404
            with self.client.get("/compat/xhs/2026-01-07/demo/not_exist.mp4") as resp:
                self.assertEqual(resp.status_code, 404)

    def test_compat_route_rejects_escape(self):
        outside = os.path.join(self.tmp.name, "outside.mp4")
        with open(outside, "wb") as f:
            f.write(b"secret")
        escape_link = os.path.join(self.media_root, "escape.mp4")
        os.symlink(outside, escape_link)

        with mock.patch.object(utils, "MEDIA_ROOT", self.media_root), \
             mock.patch.object(utils, "COMPAT_CACHE_DIR", self.cache_dir):
            with self.client.get("/compat/escape.mp4") as resp:
                self.assertEqual(resp.status_code, 403)

    def test_detail_template_compat_hooks(self):
        tpl_path = os.path.join(os.path.dirname(BASE_DIR), "templates", "detail.html")
        with open(tpl_path, encoding="utf-8") as f:
            html = f.read()
        self.assertGreaterEqual(html.count("data-compat=\"{{ url_for('compat', relpath=f) }}\""), 2)
        self.assertIn('hvc1.1.6.L120.90', html)
        self.assertIn("此浏览器不支持 H.265，可用 Safari/Edge 或点下载原片", html)


if __name__ == "__main__":
    unittest.main()
