#!/usr/bin/env python3
"""
拾光集 · A3 修复单元测试（全离线、不触碰生产目录/数据库/网络）
覆盖：
  1) 同名归档目录自动避让（utils 公共 helper + 小红书/微博/X/TikTok）
  2) fix_covers.py 单条模式 + worker 单条调用
  3) 疑似水印自动重下异步非阻塞 + 防重复触发 + 失败标记
  4) 小红书图文不再空跑旧 XHS-Downloader 子进程
  5) wm_worker.py 使用与主队列一致的 _queue.lock 锁名
"""
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import config
import download_worker as dw
import fix_covers as fc
import utils


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestUniqueArchiveDirHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_udir_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_and_sequential_suffixes_preserve_existing(self):
        d1 = utils.make_unique_dir(self.tmp, "同名标题")
        self.assertEqual(d1, os.path.join(self.tmp, "同名标题"))
        marker = os.path.join(d1, "keep.txt")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("original")

        d2 = utils.make_unique_dir(self.tmp, "同名标题")
        d3 = utils.make_unique_dir(self.tmp, "同名标题")
        self.assertEqual(d2, os.path.join(self.tmp, "同名标题_2"))
        self.assertEqual(d3, os.path.join(self.tmp, "同名标题_3"))
        self.assertTrue(os.path.isdir(d2))
        self.assertTrue(os.path.isdir(d3))
        with open(marker, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "original")

    def test_file_collision_and_unsafe_names(self):
        blocker = os.path.join(self.tmp, "已有文件")
        with open(blocker, "wb") as f:
            f.write(b"file-content")

        d = utils.make_unique_dir(self.tmp, "已有文件")
        self.assertEqual(d, os.path.join(self.tmp, "已有文件_2"))
        with open(blocker, "rb") as f:
            self.assertEqual(f.read(), b"file-content")

        d_sep = utils.make_unique_dir(self.tmp, "a/b\\c")
        self.assertEqual(os.path.dirname(d_sep), self.tmp)
        self.assertEqual(os.path.basename(d_sep), "a／b＼c")

        d_dot = utils.make_unique_dir(self.tmp, "..")
        self.assertEqual(os.path.dirname(d_dot), self.tmp)
        self.assertNotIn(os.path.basename(d_dot), ("", ".", ".."))


class TestPlatformArchiveDirAvoidance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_plat_")
        self.media = os.path.join(self.tmp, "media")
        os.makedirs(self.media, exist_ok=True)
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.warn_list = []
        self._stack.enter_context(mock.patch.object(dw, "MEDIA", self.media))
        self._stack.enter_context(mock.patch.object(dw, "today", return_value="2026-12-29"))
        self._stack.enter_context(mock.patch.object(dw, "WARN", self.warn_list))
        self._stack.enter_context(mock.patch.object(dw, "SRC_TAG", ""))
        self._stack.enter_context(mock.patch.object(dw, "gen_thumb", mock.Mock()))
        self._stack.enter_context(mock.patch.object(dw, "gen_thumb_ffmpeg", mock.Mock()))
        self._stack.enter_context(mock.patch.object(dw, "log", mock.MagicMock()))

    def test_xhs_download_video_auto_renames_on_conflict(self):
        title = "同名小红书视频"
        existing_dir = os.path.join(self.media, "小红书", "2026-12-29", title)
        os.makedirs(existing_dir, exist_ok=True)
        existing_file = os.path.join(existing_dir, f"{title}.mp4")
        with open(existing_file, "wb") as f:
            f.write(b"old-xhs-video")

        nid = "0123456789abcdef01234567"
        state = {
            "note": {
                "noteDetailMap": {
                    nid: {
                        "note": {
                            "noteId": nid,
                            "type": "video",
                            "video": {
                                "consumer": {"originVideoKey": "stream/origin_ok.mp4"},
                                "capa": {"duration": 10},
                            },
                        }
                    }
                }
            }
        }
        html = f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"

        def fake_fetch_to(u, dst, timeout=60):
            with open(dst, "wb") as f:
                f.write(b"new-xhs-video")

        with mock.patch.object(dw, "_fetch_to", side_effect=fake_fetch_to), \
             mock.patch.object(dw, "_xhs_video_ok", return_value=""), \
             mock.patch.object(dw, "_wm_hit", return_value=False):
            rel = dw.xhs_download_video(html, nid, title, "作者")

        self.assertEqual(rel, os.path.join("小红书", "2026-12-29", f"{title}_2"))
        new_file = os.path.join(self.media, rel, f"{title}.mp4")
        self.assertTrue(os.path.isfile(new_file))
        with open(new_file, "rb") as f:
            self.assertEqual(f.read(), b"new-xhs-video")
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"old-xhs-video")

    def test_download_weibo_auto_renames_on_conflict(self):
        title = "同名微博"
        existing_dir = os.path.join(self.media, "微博", "2026-12-29", title)
        os.makedirs(existing_dir, exist_ok=True)
        existing_file = os.path.join(existing_dir, f"{title}.mp4")
        with open(existing_file, "wb") as f:
            f.write(b"old-wb")

        api_payload = json.dumps({
            "code": 200,
            "data": {
                "title": title,
                "author": {"name": "微博博主"},
                "video_url": "https://cdn.example/wb.mp4",
                "images": [],
            },
        }).encode("utf-8")

        fake_db = types.ModuleType("db")
        fake_db.get_paths_in_dir = mock.Mock(return_value=set())
        with mock.patch.dict(sys.modules, {"db": fake_db}), \
             mock.patch.object(dw, "fetch", return_value=api_payload), \
             mock.patch.object(dw._OPENER, "open", return_value=_FakeResp(b"new-wb")):
            rel, got_title, plat, author = dw.download_weibo("https://weibo.com/123/AbCdEf")

        self.assertEqual(rel, os.path.join("微博", "2026-12-29", f"{title}_2"))
        self.assertEqual(got_title, title)
        self.assertEqual(plat, "微博")
        self.assertEqual(author, "微博博主")
        with open(os.path.join(self.media, rel, f"{title}.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"new-wb")
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"old-wb")

    def test_download_x_auto_renames_on_conflict(self):
        title = "同名推文"
        existing_dir = os.path.join(self.media, "X", "2026-12-29", title)
        os.makedirs(existing_dir, exist_ok=True)
        existing_file = os.path.join(existing_dir, f"{title}.jpg")
        with open(existing_file, "wb") as f:
            f.write(b"old-x")

        tweet_payload = json.dumps({
            "tweet": {
                "text": title,
                "author": {"name": "Alice"},
                "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/1.jpg"}]},
            }
        }).encode("utf-8")

        fake_proxy_opener = mock.MagicMock()
        fake_proxy_opener.open.return_value = _FakeResp(b"new-x-img")

        with mock.patch.object(dw._OPENER, "open", return_value=_FakeResp(tweet_payload)), \
             mock.patch.object(dw.urllib.request, "build_opener", return_value=fake_proxy_opener):
            rel, got_title, plat, author = dw.download_x("https://x.com/alice/status/1234567890")

        self.assertEqual(rel, os.path.join("X", "2026-12-29", f"{title}_2"))
        self.assertEqual(got_title, title)
        self.assertEqual(plat, "X")
        self.assertEqual(author, "Alice")
        with open(os.path.join(self.media, rel, f"{title}.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"new-x-img")
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"old-x")

    def test_download_tiktok_both_paths_auto_rename_on_conflict(self):
        title = "同名TikTok"
        existing_dir = os.path.join(self.media, "TikTok", "2026-12-29", title)
        os.makedirs(existing_dir, exist_ok=True)
        existing_file = os.path.join(existing_dir, f"{title}.mp4")
        with open(existing_file, "wb") as f:
            f.write(b"old-tt")

        tikwm_api = json.dumps({
            "code": 0,
            "data": {
                "title": title,
                "author": {"nickname": "Bob"},
                "play": "https://cdn.example/tt.mp4",
            },
        }).encode("utf-8")

        def fake_fetch(url, **kw):
            if "tikwm.com" in url:
                return tikwm_api
            return b"new-tt-tikwm"

        with mock.patch.object(dw, "fetch", side_effect=fake_fetch):
            rel1, got_title1, plat1, author1 = dw._download_tiktok_tikwm(
                "https://www.tiktok.com/@bob/video/111"
            )

        self.assertEqual(rel1, os.path.join("TikTok", "2026-12-29", f"{title}_2"))
        self.assertEqual((got_title1, plat1, author1), (title, "TikTok", "Bob"))
        with open(os.path.join(self.media, rel1, f"{title}.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"new-tt-tikwm")

        def fake_run_ytdlp(args, timeout=600, **kw):
            if "-J" in args:
                return types.SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"title": title, "uploader": "Bob", "id": "222"}).encode("utf-8"),
                    stderr=b"",
                )
            out_tmpl = args[args.index("-o") + 1]
            out_path = os.path.join(os.path.dirname(out_tmpl), "222.mp4")
            with open(out_path, "wb") as f:
                f.write(b"new-tt-ytdlp")
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.object(dw, "_run_ytdlp", side_effect=fake_run_ytdlp):
            rel2, got_title2, plat2, author2 = dw._download_tiktok_ytdlp(
                "https://www.tiktok.com/@bob/video/222"
            )

        self.assertEqual(rel2, os.path.join("TikTok", "2026-12-29", f"{title}_3"))
        self.assertEqual((got_title2, plat2, author2), (title, "TikTok", "Bob"))
        with open(os.path.join(self.media, rel2, f"{title}.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"new-tt-ytdlp")
        with open(existing_file, "rb") as f:
            self.assertEqual(f.read(), b"old-tt")


class TestFixCoversSingleItemMode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_fc_")
        self.media = os.path.join(self.tmp, "media")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.makedirs(self.media, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        for rel in ("微博/2026-12-29/条目A", "微博/2026-12-29/条目B"):
            d = os.path.join(self.media, rel)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "_thumb.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff" + (b"\x00" * 2048))

        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, local_path TEXT, cover_path TEXT)"
            )
            con.execute("INSERT INTO items VALUES (1, '微博/2026-12-29/条目A', '')")
            con.execute("INSERT INTO items VALUES (2, '微博/2026-12-29/条目B', '')")
            con.commit()
        finally:
            con.close()

    def _get_covers(self):
        con = sqlite3.connect(self.db_path)
        try:
            return dict(con.execute("SELECT id, cover_path FROM items").fetchall())
        finally:
            con.close()

    def test_single_path_and_id_do_not_scan_other_rows(self):
        matched, fixed = fc.fix_covers(
            db_path=self.db_path,
            media_root=self.media,
            local_path="微博/2026-12-29/条目A",
        )
        self.assertEqual((matched, fixed), (1, 1))
        self.assertEqual(
            self._get_covers(),
            {1: "微博/2026-12-29/条目A/_thumb.jpg", 2: ""},
        )

        # 空 --path 不应退化为全表扫描
        matched_empty, fixed_empty = fc.fix_covers(
            db_path=self.db_path,
            media_root=self.media,
            local_path="",
        )
        self.assertEqual((matched_empty, fixed_empty), (0, 0))
        self.assertEqual(self._get_covers()[2], "")

        # 按 --id 仅补第 2 条
        matched2, fixed2 = fc.fix_covers(
            db_path=self.db_path,
            media_root=self.media,
            item_id=2,
        )
        self.assertEqual((matched2, fixed2), (1, 1))
        self.assertEqual(
            self._get_covers(),
            {
                1: "微博/2026-12-29/条目A/_thumb.jpg",
                2: "微博/2026-12-29/条目B/_thumb.jpg",
            },
        )


class TestWatermarkAutofixAndCoverInvocation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_wmbg_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)

        self._stack.enter_context(mock.patch.dict(os.environ, {"WM_STATE_DIR": self.tmp}))
        dw._WM_AUTOFIX_ATTEMPTED.clear()
        self.addCleanup(dw._WM_AUTOFIX_ATTEMPTED.clear)

        self.fake_log = mock.MagicMock()
        self._stack.enter_context(mock.patch.object(dw, "log", self.fake_log))
        self._stack.enter_context(mock.patch.object(dw, "WARN", []))
        self._stack.enter_context(mock.patch.object(dw, "SRC_TAG", ""))

    def test_process_one_triggers_nonblocking_wm_autofix_and_single_cover(self):
        started = threading.Event()
        gate = threading.Event()
        cover_cmds = []
        wm_cmds = []
        spawned_threads = []

        def fake_dl_xhs(url, include_author=False):
            dw.SRC_TAG = "wm"
            dw.WARN.append("⚠️ 水印形状检测命中，已标疑似水印")
            return ("小红书/2026-12-29/测试视频", "测试视频", "小红书", None, "测试作者")

        def fake_subproc(cmd, **kw):
            script_name = os.path.basename(cmd[1]) if len(cmd) > 1 else ""
            if script_name == "fix_covers.py":
                cover_cmds.append(list(cmd))
                return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            if script_name == "fix_watermark.py":
                wm_cmds.append(list(cmd))
                started.set()
                gate.wait(timeout=5)
                return types.SimpleNamespace(
                    returncode=0, stdout="✅ 已替换".encode("utf-8"), stderr=b""
                )
            raise AssertionError(f"unexpected subprocess: {cmd}")

        orig_schedule = dw._schedule_wm_autofix

        def tracking_schedule(item_id, safe_ref):
            t = orig_schedule(item_id, safe_ref)
            if t is not None:
                spawned_threads.append(t)
            return t

        fake_db = types.ModuleType("db")
        fake_db.get_item_by_content_key = mock.Mock(return_value=None)
        fake_db.get_item_by_url = mock.Mock(return_value={"id": 8888})
        fake_db.get_conn = mock.Mock()

        with mock.patch.dict(sys.modules, {"db": fake_db}), \
             mock.patch.object(dw, "is_short_url", return_value=False), \
             mock.patch.object(dw, "_sec_uid_of", return_value=""), \
             mock.patch.object(dw, "_xhs_uid_of", return_value=""), \
             mock.patch.object(dw, "download_xiaohongshu", side_effect=fake_dl_xhs), \
             mock.patch.object(dw, "ensure_browser_audio", mock.Mock()), \
             mock.patch.object(dw, "ingest", mock.Mock(return_value=True)), \
             mock.patch.object(dw, "bump_scan_counter", mock.Mock()), \
             mock.patch.object(dw, "_schedule_wm_autofix", side_effect=tracking_schedule), \
             mock.patch.object(dw.subprocess, "run", side_effect=fake_subproc):
            item = {
                "id": 1,
                "url": "https://www.xiaohongshu.com/explore/0123456789abcdef01234567",
                "original_url": "https://www.xiaohongshu.com/explore/0123456789abcdef01234567",
                "status": "processing",
                "type": "single",
            }
            t0 = time.monotonic()
            dw.process_one(item)
            elapsed = time.monotonic() - t0

            # 主流程必须在 gate 放行前立刻返回（非阻塞）
            self.assertFalse(gate.is_set())
            self.assertLess(elapsed, 2.0)
            self.assertEqual(item["status"], "done")
            self.assertEqual(item["message"], "完成")

            # fix_covers.py 必须带 --path 单条参数，不扫全表
            self.assertEqual(len(cover_cmds), 1)
            self.assertIn("--path", cover_cmds[0])
            self.assertIn("小红书/2026-12-29/测试视频", cover_cmds[0])

            # 后台线程启动后放行，验证静默替换完成
            self.assertEqual(len(spawned_threads), 1)
            self.assertTrue(spawned_threads[0].daemon)
            self.assertTrue(started.wait(timeout=3))
            gate.set()
            spawned_threads[0].join(timeout=5)
            self.assertFalse(spawned_threads[0].is_alive())

        self.assertEqual(len(wm_cmds), 1)
        self.assertIn("--ids", wm_cmds[0])
        self.assertIn("8888", wm_cmds[0])
        self.assertIn("--apply", wm_cmds[0])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "wm_giveup.json")))

    def test_autofix_failure_marks_giveup_and_prevents_retrigger(self):
        calls = []

        def fake_fail(cmd, **kw):
            calls.append(list(cmd))
            return types.SimpleNamespace(returncode=1, stdout=b"rejected", stderr=b"")

        with mock.patch.object(dw.subprocess, "run", side_effect=fake_fail):
            t1 = dw._schedule_wm_autofix(9991, "小红书任务#1")
            self.assertIsNotNone(t1)
            # 同进程重复触发直接跳过
            self.assertIsNone(dw._schedule_wm_autofix(9991, "小红书任务#1"))
            t1.join(timeout=5)

            # 失败已落盘 wm_giveup.json 且记 warning
            self.assertEqual(len(calls), 1)
            self.assertTrue(self.fake_log.warning.called)
            gp = os.path.join(self.tmp, "wm_giveup.json")
            self.assertTrue(os.path.isfile(gp))
            with open(gp, encoding="utf-8") as f:
                self.assertIn(9991, json.load(f))

            # 模拟重启（清空内存集合），仍因 wm_giveup.json 跳过，不反复触发
            dw._WM_AUTOFIX_ATTEMPTED.clear()
            self.assertIsNone(dw._schedule_wm_autofix(9991, "小红书任务#1"))
            self.assertEqual(len(calls), 1)


@unittest.skipIf(sys.platform == "win32", "fcntl lock test is POSIX-only")
class TestWmWorkerLockName(unittest.TestCase):
    def test_wm_worker_uses_same_underscore_queue_lock_as_config(self):
        import fcntl

        self.assertEqual(os.path.basename(config.QUEUE_LOCK), "_queue.lock")

        # wm_worker 模块顶层会向 sys.path 插入生产目录，导入后立即恢复 sys.path 避免污染同进程其余测试
        orig_sys_path = list(sys.path)
        try:
            import wm_worker
        finally:
            sys.path[:] = orig_sys_path

        tmp = tempfile.mkdtemp(prefix="sgj_wmlock_")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_dir = Path(tmp) / "media"
        state_dir = Path(tmp) / "state"
        media_dir.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True)
        redown = state_dir / "redownload.json"
        redown.write_text(json.dumps({"last_worker": 0}), encoding="utf-8")

        lock_file = media_dir / "_queue.lock"
        with lock_file.open("a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with mock.patch.object(wm_worker, "MEDIA", media_dir), \
                     mock.patch.object(wm_worker, "REDOWN", redown):
                    wm_worker.run_once()
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)

        # 持主队列锁 _queue.lock 期间 wm_worker 必须让出（不修改 redownload.json，也不创建 .queue.lock）
        self.assertEqual(json.loads(redown.read_text(encoding="utf-8"))["last_worker"], 0)
        self.assertFalse((media_dir / ".queue.lock").exists())


if __name__ == "__main__":
    unittest.main()
