#!/usr/bin/env python3
"""
拾光集 · 关注功能单元测试
运行方式：在项目根目录执行
    python3 -m unittest tests.test_follows -v
"""
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import config
import db
import queue_manager
import utils
import follows
import app as sgj_app


def _make_fake_worker(parsers=None, ingested=None, short_map=None):
    """构造无 playwright 依赖的假 download_worker 模块，用于单元测试。"""
    mod = types.ModuleType("download_worker")
    short_map = dict(short_map or {})
    ingested_set = set(ingested or ())

    def is_short_url(url: str) -> bool:
        return any(h in (url or "") for h in ("v.douyin.com", "xhslink.com", "t.cn"))

    def expand_short_url(url: str) -> str:
        return short_map.get(url, url)

    def canonical_profile_url(url: str) -> str:
        u = (url or "").strip()
        m = re.search(r"(?:www\.)?(?:ies)?douyin\.com/(?:share/)?user/([A-Za-z0-9_-]+)", u)
        if m:
            return f"https://www.douyin.com/user/{m.group(1)}"
        m = re.search(r"(?:www\.)?xiaohongshu\.com/user/profile/([A-Za-z0-9]+)", u)
        if m:
            return f"https://www.xiaohongshu.com/user/profile/{m.group(1)}"
        m = re.search(r"(?:www\.)?weibo\.com/u/(\d+)", u)
        if m:
            return f"https://weibo.com/u/{m.group(1)}"
        m = re.search(r"(?:www\.)?tiktok\.com/(@[\w.]+)", u)
        if m:
            return f"https://www.tiktok.com/{m.group(1)}"
        m = re.search(r"(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]+)/?(?:[?#].*)?$", u)
        if m and m.group(1).lower() not in ("home", "explore", "search", "i"):
            return f"https://x.com/{m.group(1)}"
        return u

    def detect_profile_platform(url: str) -> str:
        u = (url or "").strip()
        if re.search(r"douyin\.com/(?:share/)?user/[A-Za-z0-9_-]+", u):
            return "douyin"
        if re.search(r"xiaohongshu\.com/user/profile/[A-Za-z0-9]+", u):
            return "xiaohongshu"
        if re.search(r"weibo\.com/u/\d+", u):
            return "weibo"
        if re.search(r"tiktok\.com/@[\w.]+/?$", u):
            return "tiktok"
        if re.search(r"(?:x|twitter)\.com/[A-Za-z0-9_]+/?$", u):
            return "x"
        return ""

    def is_profile_url(url: str) -> bool:
        return bool(detect_profile_platform(url))

    def _item_id_of(url: str) -> str:
        m = re.search(r"/(?:video|note|explore|status|detail)/([A-Za-z0-9_-]+)", url or "")
        return m.group(1) if m else ""

    def _already_ingested(item_id: str) -> bool:
        return str(item_id) in ingested_set

    mod.is_short_url = is_short_url
    mod.expand_short_url = expand_short_url
    mod.canonical_profile_url = canonical_profile_url
    mod.detect_profile_platform = detect_profile_platform
    mod.is_profile_url = is_profile_url
    mod._item_id_of = _item_id_of
    mod._already_ingested = _already_ingested
    mod.PROFILE_PARSERS = dict(parsers or {})
    return mod


class TestFollows(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.db_path = os.path.join(self.tmpdir.name, "test_media_library.db")
        self.media_root = os.path.join(self.tmpdir.name, "media")
        os.makedirs(self.media_root, exist_ok=True)
        self.queue_file = os.path.join(self.media_root, "_queue.json")
        self.queue_lock = os.path.join(self.media_root, "_queue.lock")

        patches = [
            patch.object(config, "DB_PATH", self.db_path),
            patch.object(db, "DB_PATH", self.db_path),
            patch.object(utils, "DB_PATH", self.db_path),
            patch.object(sgj_app, "DB_PATH", self.db_path),
            patch.object(config, "MEDIA_ROOT", self.media_root),
            patch.object(utils, "MEDIA_ROOT", self.media_root),
            patch.object(sgj_app, "MEDIA_ROOT", self.media_root),
            patch.object(config, "QUEUE_FILE", self.queue_file),
            patch.object(config, "QUEUE_LOCK", self.queue_lock),
            patch.object(queue_manager, "QUEUE_FILE", self.queue_file),
            patch.object(queue_manager, "QUEUE_LOCK", self.queue_lock),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.fake_worker = _make_fake_worker(
            short_map={
                "https://v.douyin.com/shortA/": "https://www.iesdouyin.com/share/user/SEC_AAA?from=share",
                "https://xhslink.com/u/shortX": "https://www.xiaohongshu.com/user/profile/XHS_111?xsec_token=abc",
            }
        )
        worker_patch = patch.dict(sys.modules, {"download_worker": self.fake_worker})
        worker_patch.start()
        self.addCleanup(worker_patch.stop)

        self.sleep_mock = MagicMock()
        sleep_patch = patch("time.sleep", self.sleep_mock)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

        db.init_db()
        sgj_app.app.config["TESTING"] = True
        self.client = sgj_app.app.test_client()

    def _set_raw_follow(self, fid: int, **fields):
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn = db.get_conn()
        try:
            conn.execute(f"UPDATE follows SET {sets} WHERE id = ?", list(fields.values()) + [fid])
            conn.commit()
        finally:
            conn.close()

    def _get_raw_follow(self, fid: int):
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT * FROM follows WHERE id = ?", (fid,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ── 1. 建表 ──────────────────────────────────────
    def test_ensure_follows_table(self):
        follows.ensure_follows_table()
        # 幂等：重复调用不报错
        follows.ensure_follows_table()

        conn = db.get_conn()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(follows)").fetchall()}
        finally:
            conn.close()

        expected = {
            "id", "platform", "profile_url", "name", "mode",
            "enabled", "initial_done", "known_ids",
            "last_check_at", "last_result", "created_at",
        }
        self.assertTrue(expected.issubset(cols))

    # ── 2. 规范化与去重 ──────────────────────────────
    def test_normalize_and_add_follow_dedup(self):
        plat, url = follows.normalize_follow_input(
            "4.82 复制打开抖音看看 https://v.douyin.com/shortA/ 作品"
        )
        self.assertEqual(plat, "douyin")
        self.assertEqual(url, "https://www.douyin.com/user/SEC_AAA")

        f1 = follows.add_follow("https://www.douyin.com/user/SEC_AAA?from=web", mode="recent20")
        self.assertEqual(f1["platform"], "douyin")
        self.assertEqual(f1["profile_url"], "https://www.douyin.com/user/SEC_AAA")
        self.assertEqual(f1["mode"], "recent20")

        # 同一规范主页通过短链再次添加：去重，不报错，更新 mode
        f2 = follows.add_follow("https://v.douyin.com/shortA/", mode="all")
        self.assertEqual(f2["id"], f1["id"])
        self.assertEqual(f2["mode"], "all")
        self.assertEqual(len(follows.list_follows()), 1)

        # 非主页链接 / 空输入抛 ValueError（中文提示）
        with self.assertRaises(ValueError):
            follows.normalize_follow_input("https://www.douyin.com/video/7123456789")
        with self.assertRaises(ValueError):
            follows.normalize_follow_input("   ")
        with self.assertRaises(ValueError):
            follows.add_follow("https://www.douyin.com/user/SEC_AAA", mode="invalid_mode")

    # ── 3. mode='new' 首次仅记基线，第二次只下新作品 ────
    def test_mode_new_initial_and_incremental(self):
        rec = follows.add_follow("https://www.douyin.com/user/SEC_NEW", mode="new")

        # 首次检查：返回 3 条旧作品，不入队，只记录 known_ids 并置 initial_done=1
        self.fake_worker.PROFILE_PARSERS["douyin"] = lambda _u: [
            "https://www.douyin.com/video/103",
            "https://www.douyin.com/video/102",
            "https://www.douyin.com/video/101",
        ]
        t1 = datetime(2026, 6, 1, 10, 0, 0)
        s1 = follows.check_follows(force=False, now=t1)
        self.assertEqual(s1["checked"], 1)
        self.assertEqual(s1["added"], 0)
        self.assertEqual(s1["failed"], 0)
        self.assertEqual(queue_manager.load_queue(), [])

        raw1 = self._get_raw_follow(rec["id"])
        self.assertEqual(raw1["initial_done"], 1)
        self.assertEqual(raw1["last_check_at"], "2026-06-01 10:00:00")
        self.assertNotEqual(raw1["last_result"], "")
        self.assertEqual(json.loads(raw1["known_ids"]), ["103", "102", "101"])

        # 第二次检查（2 小时后）：出现 1 条新作品 104，仅 104 入队
        self.fake_worker.PROFILE_PARSERS["douyin"] = lambda _u: [
            "https://www.douyin.com/video/104",
            "https://www.douyin.com/video/103",
            "https://www.douyin.com/video/102",
        ]
        t2 = datetime(2026, 6, 1, 12, 0, 0)
        s2 = follows.check_follows(force=False, now=t2)
        self.assertEqual(s2["checked"], 1)
        self.assertEqual(s2["added"], 1)

        q = queue_manager.load_queue()
        self.assertEqual([it["url"] for it in q], ["https://www.douyin.com/video/104"])

        raw2 = self._get_raw_follow(rec["id"])
        self.assertEqual(raw2["last_check_at"], "2026-06-01 12:00:00")
        self.assertEqual(raw2["last_result"], "新增 1 条")
        self.assertEqual(json.loads(raw2["known_ids"]), ["104", "103", "102", "101"])

    # ── 4. mode='recent20' 首次最多 20 条；mode='all' 全部入队 ─
    def test_mode_recent20_and_mode_all(self):
        urls_25 = [f"https://www.douyin.com/video/{2000 - i}" for i in range(25)]

        # recent20：首次最多 20 条入队，但 25 个 ID 都记入 known_ids
        rec_20 = follows.add_follow("https://www.douyin.com/user/SEC_R20", mode="recent20")
        self.fake_worker.PROFILE_PARSERS["douyin"] = lambda _u: list(urls_25)
        t1 = datetime(2026, 6, 1, 10, 0, 0)
        s1 = follows.check_follows(force=False, now=t1)
        self.assertEqual(s1["checked"], 1)
        self.assertEqual(s1["added"], 20)
        self.assertEqual(len(queue_manager.load_queue()), 20)

        after_20 = follows.get_follow(rec_20["id"])
        self.assertEqual(after_20["initial_done"], 1)
        self.assertEqual(len(after_20["known_ids"]), 25)
        self.assertEqual(after_20["last_result"], "新增 20 条")

        # 再次检查同样列表：不再新增（其余 5 条已被记为已知）
        s1_again = follows.check_follows(force=True, now=datetime(2026, 6, 1, 10, 5, 0))
        self.assertEqual(s1_again["added"], 0)
        self.assertEqual(follows.get_follow(rec_20["id"])["last_result"], "无新内容")

        # 删掉前一条并清空队列，测试 mode='all' 全部 25 条入队
        follows.delete_follow(rec_20["id"])
        queue_manager.clear_queue()

        rec_all = follows.add_follow("https://www.douyin.com/user/SEC_ALL", mode="all")
        s2 = follows.check_follows(force=False, now=datetime(2026, 6, 1, 14, 0, 0))
        self.assertEqual(s2["checked"], 1)
        self.assertEqual(s2["added"], 25)
        self.assertEqual(len(queue_manager.load_queue()), 25)
        self.assertEqual(follows.get_follow(rec_all["id"])["last_result"], "新增 25 条")

    # ── 5. 已入库作品跳过、队列重复不计入 added、known_ids 上限 200 ─
    def test_already_ingested_and_known_ids_cap(self):
        self.fake_worker._already_ingested = lambda iid: iid in {"301", "302"}
        self.fake_worker.PROFILE_PARSERS["douyin"] = lambda _u: [
            "https://www.douyin.com/video/301",  # 已入库 -> 跳过
            "https://www.douyin.com/video/302",  # 已入库 -> 跳过
            "https://www.douyin.com/video/303",  # 已在队列 -> dup 不计入 added
            "https://www.douyin.com/video/304",  # 新增
            "https://www.douyin.com/video/304",  # 批内重复 -> 去重
            "https://www.douyin.com/invalid",    # 无有效 ID -> 丢弃
        ]
        queue_manager.add_to_queue("https://www.douyin.com/video/303")

        rec = follows.add_follow("https://www.douyin.com/user/SEC_ING", mode="all")
        # 预填 198 条旧 ID，测试合并后上限 200 且保留最新
        old_ids = [f"old_{i}" for i in range(198)]
        self._set_raw_follow(rec["id"], known_ids=json.dumps(old_ids))

        summary = follows.check_follows(force=True, now=datetime(2026, 6, 1, 10, 0, 0))
        self.assertEqual(summary["added"], 1)

        updated = follows.get_follow(rec["id"])
        self.assertEqual(len(updated["known_ids"]), 200)
        # 最新的 4 条（301..304）均被保留在头部
        self.assertEqual(updated["known_ids"][:4], ["301", "302", "303", "304"])
        self.assertEqual(updated["last_result"], "新增 1 条")

    def test_manual_add_allows_deleted_work(self):
        url = "https://www.douyin.com/video/7123456789"
        with db.db_cursor() as cur:
            cur.execute("INSERT INTO deleted_keys (content_key) VALUES ('dy:7123456789')")
        response = self.client.post("/api/add", data={"url": url, "fmt": "json"})
        self.assertEqual(response.get_json()["added"], 1)
        self.assertEqual([it["url"] for it in queue_manager.load_queue()], [url])

    def test_deleted_works_are_known_but_never_queued(self):
        rec = follows.add_follow("https://www.douyin.com/user/SEC_DELETED", mode="all")
        with db.db_cursor() as cur:
            cur.executemany("INSERT INTO deleted_keys (content_key) VALUES (?)",
                            [("dy:7123456789",), ("dy:302",), ("tt:7123456790",)])
        urls = ["https://www.douyin.com/video/7123456789"]
        self.fake_worker.PROFILE_PARSERS["douyin"] = lambda _: urls
        with patch.object(follows.log, "warning") as warning:
            first = follows.check_follows(force=True)
            self.assertEqual((first["added"], first["failed"]), (0, 0))
            self.assertEqual(follows.get_follow(rec["id"])["known_ids"], ["7123456789"])
            # 短 ID 只能按后缀匹配，完整键则要区分平台。
            urls.extend(["https://www.douyin.com/video/302", "https://www.douyin.com/video/7123456790"])
            second = follows.check_follows(force=True)
            self.assertEqual((second["added"], second["failed"]), (1, 0))
            warning.assert_not_called()
        self.assertEqual([it["url"] for it in queue_manager.load_queue()], [urls[-1]])
        self.assertIn("302", follows.get_follow(rec["id"])["known_ids"])

    # ── 6. 时间窗与间隔跳过 ──────────────────────────
    def test_time_window_and_interval_skip(self):
        parser_mock = MagicMock(return_value=["https://www.douyin.com/video/501"])
        xhs_parser_mock = MagicMock(return_value=["https://www.xiaohongshu.com/explore/xhs501"])
        self.fake_worker.PROFILE_PARSERS["douyin"] = parser_mock
        self.fake_worker.PROFILE_PARSERS["xiaohongshu"] = xhs_parser_mock

        f_dy = follows.add_follow("https://www.douyin.com/user/SEC_WIN", mode="new")
        f_xhs = follows.add_follow("https://xhslink.com/u/shortX", mode="new")

        # 03:30 不在 07:00-23:59 窗口 -> 全部跳过，不调用 parser
        s_night = follows.check_follows(force=False, now=datetime(2026, 6, 1, 3, 30, 0))
        self.assertEqual(s_night["checked"], 0)
        self.assertEqual(s_night["skipped"], 2)
        self.assertEqual(s_night.get("reason"), "outside_window")
        parser_mock.assert_not_called()
        xhs_parser_mock.assert_not_called()

        # 06:59 仍不在窗口
        s_early = follows.check_follows(force=False, now=datetime(2026, 6, 1, 6, 59, 59))
        self.assertEqual(s_early["checked"], 0)

        # 10:00 在窗口内 -> 首次均到期，检查 2 条，且 2 条之间休眠 1 次
        with patch.dict(os.environ, {"FOLLOW_CHECK_GAP": "15"}):
            s_morning = follows.check_follows(force=False, now=datetime(2026, 6, 1, 10, 0, 0))
        self.assertEqual(s_morning["checked"], 2)
        self.assertEqual(s_morning["skipped"], 0)
        self.sleep_mock.assert_called_once_with(15.0)

        # 11:00：仅过 1 小时（抖音需 2 小时、小红书需 4 小时）-> 全部跳过
        s_1h = follows.check_follows(force=False, now=datetime(2026, 6, 1, 11, 0, 0))
        self.assertEqual(s_1h["checked"], 0)
        self.assertEqual(s_1h["skipped"], 2)

        # 12:00：满 2 小时 -> 仅抖音到期，小红书仍未满 4 小时跳过
        s_2h = follows.check_follows(force=False, now=datetime(2026, 6, 1, 12, 0, 0))
        self.assertEqual(s_2h["checked"], 1)
        self.assertEqual(s_2h["skipped"], 1)
        self.assertEqual(follows.get_follow(f_dy["id"])["last_check_at"], "2026-06-01 12:00:00")
        self.assertEqual(follows.get_follow(f_xhs["id"])["last_check_at"], "2026-06-01 10:00:00")

        # 13:59:59：抖音距上次差 1 秒满 2 小时、小红书差 1 秒满 4 小时 -> 均跳过
        s_before_4h = follows.check_follows(force=False, now=datetime(2026, 6, 1, 13, 59, 59))
        self.assertEqual(s_before_4h["checked"], 0)
        self.assertEqual(s_before_4h["skipped"], 2)

        # 14:00：抖音再满 2 小时、小红书满 4 小时 -> 两条均到期
        s_4h = follows.check_follows(force=False, now=datetime(2026, 6, 1, 14, 0, 0))
        self.assertEqual(s_4h["checked"], 2)
        self.assertEqual(s_4h["skipped"], 0)
        self.assertEqual(follows.get_follow(f_dy["id"])["last_check_at"], "2026-06-01 14:00:00")
        self.assertEqual(follows.get_follow(f_xhs["id"])["last_check_at"], "2026-06-01 14:00:00")

        # 暂停小红书后，即便 force=True 且在凌晨也只检查启用的抖音
        follows.set_follow_enabled(f_xhs["id"], False)
        s_force = follows.check_follows(force=True, now=datetime(2026, 6, 2, 2, 0, 0))
        self.assertEqual(s_force["checked"], 1)
        self.assertEqual(s_force["skipped"], 1)

    # ── 7. 单个关注解析失败不阻断后续关注 ────────────
    def test_parser_error_captured_and_continues(self):
        def bad_parser(_u):
            raise RuntimeError("页面风控超时")

        self.fake_worker.PROFILE_PARSERS["douyin"] = bad_parser
        self.fake_worker.PROFILE_PARSERS["xiaohongshu"] = lambda _u: [
            "https://www.xiaohongshu.com/explore/ok999"
        ]

        f_ok = follows.add_follow("https://www.xiaohongshu.com/user/profile/XHS_OK", mode="recent20")
        f_bad = follows.add_follow("https://www.douyin.com/user/SEC_BAD", mode="recent20")

        summary = follows.check_follows(force=True, now=datetime(2026, 6, 1, 15, 0, 0))
        self.assertEqual(summary["checked"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["added"], 1)

        bad_row = follows.get_follow(f_bad["id"])
        self.assertTrue(bad_row["last_result"].startswith("失败:"))
        self.assertIn("页面风控超时", bad_row["last_result"])
        self.assertEqual(bad_row["last_check_at"], "2026-06-01 15:00:00")
        self.assertEqual(bad_row["initial_done"], 0)

        ok_row = follows.get_follow(f_ok["id"])
        self.assertEqual(ok_row["last_result"], "新增 1 条")
        self.assertEqual(ok_row["initial_done"], 1)

    # ── 8. Web 路由测试 ──────────────────────────────
    def test_web_routes_crud_and_check_now(self):
        # GET /follows 空列表 200
        resp = self.client.get("/follows")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("关注 - 拾光集", html)
        self.assertIn('href="/follows"', html)

        # POST /follows/add 合法主页 -> 302 且落库
        resp_add = self.client.post(
            "/follows/add",
            data={"url": "https://v.douyin.com/shortA/", "mode": "new"},
        )
        self.assertEqual(resp_add.status_code, 302)
        self.assertTrue(resp_add.headers["Location"].endswith("/follows"))

        items = follows.list_follows()
        self.assertEqual(len(items), 1)
        fid = items[0]["id"]
        self.assertEqual(items[0]["profile_url"], "https://www.douyin.com/user/SEC_AAA")
        self.assertEqual(items[0]["mode"], "new")

        # GET /api/follows 返回 JSON 列表
        resp_api = self.client.get("/api/follows")
        self.assertEqual(resp_api.status_code, 200)
        api_data = resp_api.get_json()
        self.assertEqual(len(api_data), 1)
        self.assertEqual(api_data[0]["profile_url"], "https://www.douyin.com/user/SEC_AAA")

        # POST /follows/add 无效链接 -> 带 ?err= 重定向回 /follows
        resp_err = self.client.post(
            "/follows/add",
            data={"url": "https://www.douyin.com/video/123456", "mode": "recent20"},
        )
        self.assertEqual(resp_err.status_code, 302)
        self.assertIn("/follows?err=", resp_err.headers["Location"])
        resp_err_page = self.client.get(resp_err.headers["Location"])
        self.assertEqual(resp_err_page.status_code, 200)
        self.assertIn("无法识别", resp_err_page.get_data(as_text=True))

        # POST /follows/<id>/toggle 切换启用状态
        resp_t1 = self.client.post(f"/follows/{fid}/toggle")
        self.assertEqual(resp_t1.status_code, 302)
        self.assertEqual(follows.get_follow(fid)["enabled"], 0)

        resp_t2 = self.client.post(f"/follows/{fid}/toggle")
        self.assertEqual(resp_t2.status_code, 302)
        self.assertEqual(follows.get_follow(fid)["enabled"], 1)

        # POST /follows/check-now 写触发文件（宿主机 timer 的 CLI 读到后 force 跑）
        trigger = os.path.join(self.tmpdir.name, ".follow_check_now")
        with patch.object(follows, "TRIGGER_FILE", trigger):
            resp_now = self.client.post("/follows/check-now")
            self.assertEqual(resp_now.status_code, 302)
            self.assertIn("msg=requested", resp_now.headers["Location"])
            self.assertTrue(os.path.exists(trigger))

        # POST /follows/<id>/delete 删除记录
        resp_del = self.client.post(f"/follows/{fid}/delete")
        self.assertEqual(resp_del.status_code, 302)
        self.assertEqual(follows.list_follows(), [])

    def test_follows_page_chips_omit_counts(self):
        follows.add_follow("https://www.douyin.com/user/SEC_CHIP1", mode="recent20")
        follows.add_follow("https://xhslink.com/u/shortX", mode="recent20")

        resp = self.client.get("/follows")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertNotIn("fchip-cnt", html)
        self.assertRegex(html, r'<button[^>]*class="fchip active"[^>]*>全部</button>')
        self.assertRegex(html, r'<button[^>]*class="fchip"[^>]*data-platform="douyin"[^>]*>抖音</button>')
        self.assertRegex(html, r'<button[^>]*class="fchip"[^>]*data-platform="xiaohongshu"[^>]*>小红书</button>')

    def test_check_interval_constants_and_is_due(self):
        self.assertEqual(
            follows.CHECK_INTERVAL_HOURS,
            {
                "douyin": 2,
                "weibo": 2,
                "tiktok": 2,
                "x": 2,
                "xiaohongshu": 4,
            },
        )
        self.assertEqual(follows.DEFAULT_INTERVAL_HOURS, 2)

        base = "2026-06-01 10:00:00"
        for plat in ("douyin", "weibo", "tiktok", "x", "unknown_plat"):
            self.assertFalse(follows._is_due(plat, base, datetime(2026, 6, 1, 11, 59, 59)))
            self.assertTrue(follows._is_due(plat, base, datetime(2026, 6, 1, 12, 0, 0)))

        self.assertFalse(follows._is_due("xiaohongshu", base, datetime(2026, 6, 1, 13, 59, 59)))
        self.assertTrue(follows._is_due("xiaohongshu", base, datetime(2026, 6, 1, 14, 0, 0)))

    def test_follows_page_mode_options_copy(self):
        follows.add_follow("https://www.douyin.com/user/SEC_COPY", mode="all")

        resp = self.client.get("/follows")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertEqual(html.count("全部（最多 20 条）+ 以后的新作品"), 2)
        self.assertNotIn("历史全部 + 以后的新作品", html)
        self.assertEqual(html.count("最近 20 条 + 以后的新作品"), 2)
        self.assertEqual(html.count("只下以后的新作品"), 2)
        self.assertIn("每 2 小时检查（小红书每 4 小时），只在 7:00–23:00 检查", html)
        self.assertNotIn("每小时检查", html)

    def test_follow_avatar_disk_cache_and_url_refresh(self):
        sgj_app._avatar_cache.clear()
        self.addCleanup(sgj_app._avatar_cache.clear)

        rec = follows.add_follow("https://www.douyin.com/user/SEC_AV", mode="recent20")
        fid = rec["id"]
        url1 = "https://p3.douyinpic.com/aweme/100x100/avatar_v1.jpeg"
        url2 = "https://p3.douyinpic.com/aweme/100x100/avatar_v2.jpeg"
        self._set_raw_follow(fid, avatar=url1)

        img_v1 = b"\xff\xd8\xff\xe0fake-jpeg-v1"
        img_v2 = b"\xff\xd8\xff\xe0fake-jpeg-v2"
        avatars_dir = os.path.join(os.path.dirname(self.db_path), "avatars")

        fake_resp = MagicMock()
        fake_resp.read.return_value = img_v1

        with patch.object(sgj_app.urllib.request, "urlopen", return_value=fake_resp) as mock_open:
            # 1) 首次请求：走网络下载并落盘
            with self.client.get(f"/follow-avatar/{fid}") as r1:
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.get_data(), img_v1)
            self.assertEqual(mock_open.call_count, 1)
            req1 = mock_open.call_args_list[0].args[0]
            self.assertEqual(req1.get_header("Referer"), "https://www.douyin.com/")

            cached_files = sorted(
                n for n in os.listdir(avatars_dir) if n.startswith(f"follow_{fid}_")
            )
            self.assertEqual(len(cached_files), 1)
            self.assertFalse(os.path.exists(os.path.join(avatars_dir, f"{fid}.jpg")))
            with open(os.path.join(avatars_dir, cached_files[0]), "rb") as fh:
                self.assertEqual(fh.read(), img_v1)

            # 2) 清空内存缓存模拟重启后再次请求：直接读盘，不再出网
            sgj_app._avatar_cache.clear()
            with self.client.get(f"/follow-avatar/{fid}") as r2:
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.get_data(), img_v1)
            self.assertEqual(mock_open.call_count, 1)

            # 3) 同一 fid 的 avatar URL 变化：重新拉取新图并覆盖清理旧缓存
            self._set_raw_follow(fid, avatar=url2)
            fake_resp.read.return_value = img_v2
            with self.client.get(f"/follow-avatar/{fid}") as r3:
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.get_data(), img_v2)
            self.assertEqual(mock_open.call_count, 2)

            cached_files_after = sorted(
                n for n in os.listdir(avatars_dir) if n.startswith(f"follow_{fid}_")
            )
            self.assertEqual(len(cached_files_after), 1)
            self.assertNotEqual(cached_files_after[0], cached_files[0])
            with open(os.path.join(avatars_dir, cached_files_after[0]), "rb") as fh:
                self.assertEqual(fh.read(), img_v2)

            # 4) URL 变更后的第二次请求直接读盘不出网
            with self.client.get(f"/follow-avatar/{fid}") as r4:
                self.assertEqual(r4.status_code, 200)
                self.assertEqual(r4.get_data(), img_v2)
            self.assertEqual(mock_open.call_count, 2)

    def test_follow_avatar_fallback_and_failure_404(self):
        sgj_app._avatar_cache.clear()
        self.addCleanup(sgj_app._avatar_cache.clear)

        rec_ok = follows.add_follow("https://www.xiaohongshu.com/user/profile/XHSAV1", mode="new")
        self._set_raw_follow(rec_ok["id"], avatar="https://sns-avatar-qc.xhscdn.com/avatar/1.jpg")
        img_fb = b"\xff\xd8\xff\xe0fallback-jpeg"
        ok_resp = MagicMock()
        ok_resp.read.return_value = img_fb

        with patch.object(
            sgj_app.urllib.request,
            "urlopen",
            side_effect=[OSError("first ua blocked"), ok_resp],
        ) as mock_open:
            with self.client.get(f"/follow-avatar/{rec_ok['id']}") as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_data(), img_fb)
            self.assertEqual(mock_open.call_count, 2)
            self.assertEqual(
                mock_open.call_args_list[0].args[0].get_header("Referer"),
                "https://www.xiaohongshu.com/",
            )
            self.assertEqual(
                mock_open.call_args_list[1].args[0].get_header("User-agent"),
                "Mozilla/5.0",
            )

        rec_fail = follows.add_follow("https://www.xiaohongshu.com/user/profile/XHSAV2", mode="new")
        self._set_raw_follow(rec_fail["id"], avatar="https://sns-avatar-qc.xhscdn.com/avatar/404.jpg")
        with patch.object(sgj_app.urllib.request, "urlopen", side_effect=OSError("down")):
            with self.client.get(f"/follow-avatar/{rec_fail['id']}") as resp_fail:
                self.assertEqual(resp_fail.status_code, 404)
        avatars_dir = os.path.join(os.path.dirname(self.db_path), "avatars")
        leftovers = [
            n for n in os.listdir(avatars_dir) if n.startswith(f"follow_{rec_fail['id']}_")
        ]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
