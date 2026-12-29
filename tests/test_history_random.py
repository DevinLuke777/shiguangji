#!/usr/bin/env python3
"""
拾光集 · 随机播放与浏览历史单元测试
使用 unittest + Flask test_client + 临时 SQLite 数据库，不接触真实库。
"""
import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlparse

import config
import db
import utils
import app as app_mod


class HistoryRandomTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_media.db")
        self.media_root = os.path.join(self._tmpdir.name, "media")
        os.makedirs(self.media_root, exist_ok=True)

        self._orig_config_db = config.DB_PATH
        self._orig_db_path = db.DB_PATH
        self._orig_app_db = app_mod.DB_PATH
        self._orig_config_media = config.MEDIA_ROOT
        self._orig_utils_media = utils.MEDIA_ROOT
        self._orig_app_media = app_mod.MEDIA_ROOT

        config.DB_PATH = self.db_path
        db.DB_PATH = self.db_path
        app_mod.DB_PATH = self.db_path
        config.MEDIA_ROOT = self.media_root
        utils.MEDIA_ROOT = self.media_root
        app_mod.MEDIA_ROOT = self.media_root

        db.init_db()
        app_mod.app.config["TESTING"] = True
        self.client = app_mod.app.test_client()

    def tearDown(self):
        config.DB_PATH = self._orig_config_db
        db.DB_PATH = self._orig_db_path
        app_mod.DB_PATH = self._orig_app_db
        config.MEDIA_ROOT = self._orig_config_media
        utils.MEDIA_ROOT = self._orig_utils_media
        app_mod.MEDIA_ROOT = self._orig_app_media
        self._tmpdir.cleanup()

    def _insert_item(
        self,
        title,
        platform="xhs",
        author="tester",
        post_date="2026-01-01 10:00:00",
        created_at="2026-01-01 12:00:00",
        media_type="image",
        cover_path="",
        local_path="",
        url=None,
    ):
        url = url or f"https://example.com/{title}"
        conn = db.get_conn()
        try:
            cur = conn.execute(
                """
                INSERT INTO items
                (platform, title, content, author_name, author_avatar, post_date,
                 original_url, local_path, cover_path, media_type, created_at)
                VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    title,
                    f"body-{title}",
                    author,
                    post_date,
                    url,
                    local_path,
                    cover_path,
                    media_type,
                    created_at,
                ),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    # ─── 1. 延迟建表与不改动现有 items 表 ────────────────────
    def test_lazy_history_table_creation_preserves_items(self):
        legacy_db = os.path.join(self._tmpdir.name, "legacy_history.db")
        conn = sqlite3.connect(legacy_db)
        try:
            conn.execute(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    title TEXT,
                    content TEXT,
                    author_name TEXT,
                    author_avatar TEXT,
                    post_date TEXT,
                    original_url TEXT,
                    local_path TEXT,
                    cover_path TEXT DEFAULT '',
                    media_type TEXT DEFAULT 'image',
                    created_at TEXT DEFAULT (datetime('now','localtime')),
                    UNIQUE(original_url)
                )
                """
            )
            cur = conn.execute(
                "INSERT INTO items (platform, title, original_url) VALUES ('xhs', '旧条目', 'https://example.com/old-h')"
            )
            item_id = cur.lastrowid
            conn.commit()
            before_cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history'"
                ).fetchone()
            )
        finally:
            conn.close()

        config.DB_PATH = legacy_db
        db.DB_PATH = legacy_db
        app_mod.DB_PATH = legacy_db

        # 未调用 init_db 时延迟建表并正常工作
        self.assertEqual(db.get_history(), [])
        db.record_view(item_id)
        rows = db.get_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], item_id)
        self.assertEqual(rows[0]["title"], "旧条目")

        conn = sqlite3.connect(legacy_db)
        try:
            after_cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
            self.assertEqual(before_cols, after_cols)
            hist_cols = [r[1] for r in conn.execute("PRAGMA table_info(history)").fetchall()]
            self.assertEqual(hist_cols, ["item_id", "viewed_at"])
        finally:
            conn.close()

    # ─── 2. upsert 更新时间且不重复 ──────────────────────────
    def test_record_view_upsert_updates_time_without_duplicates(self):
        id1 = self._insert_item("upsert-item")
        db.record_view(id1)

        old_ts = "2020-01-01 00:00:00"
        conn = db.get_conn()
        try:
            conn.execute("UPDATE history SET viewed_at=? WHERE item_id=?", (old_ts, id1))
            conn.commit()
        finally:
            conn.close()

        # 再次浏览同一条目：更新 viewed_at，不产生重复行
        db.record_view(id1)
        conn = db.get_conn()
        try:
            rows = conn.execute("SELECT item_id, viewed_at FROM history").fetchall()
        finally:
            conn.close()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], id1)
        self.assertGreater(rows[0]["viewed_at"], old_ts)
        self.assertRegex(rows[0]["viewed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    # ─── 3. 500 条裁剪逻辑 ───────────────────────────────────
    def test_record_view_trims_to_latest_500(self):
        conn = db.get_conn()
        try:
            db.ensure_history_table(conn)
            item_ids = []
            for i in range(1, 506):
                cur = conn.execute(
                    """
                    INSERT INTO items
                    (platform, title, content, author_name, author_avatar, post_date,
                     original_url, local_path, cover_path, media_type, created_at)
                    VALUES ('xhs', ?, '', 'tester', '', '2026-01-01 10:00:00',
                            ?, '', '', 'image', '2026-01-01 12:00:00')
                    """,
                    (f"trim-item-{i}", f"https://example.com/trim-{i}"),
                )
                item_ids.append(cur.lastrowid)

            # 预置 504 条时间递增记录（item_ids[0] 最旧，item_ids[503] 最新）
            for idx, iid in enumerate(item_ids[:504]):
                mm, ss = divmod(idx, 60)
                hh, mm = divmod(mm, 60)
                ts = f"2025-01-01 {hh:02d}:{mm:02d}:{ss:02d}"
                conn.execute(
                    "INSERT INTO history (item_id, viewed_at) VALUES (?, ?)",
                    (iid, ts),
                )
            conn.commit()
        finally:
            conn.close()

        # 记录第 505 条触发裁剪：保留最近 500 条，淘汰最旧 5 条
        db.record_view(item_ids[504])
        conn = db.get_conn()
        try:
            kept = [
                r[0]
                for r in conn.execute(
                    "SELECT item_id FROM history ORDER BY viewed_at DESC, item_id DESC"
                ).fetchall()
            ]
        finally:
            conn.close()

        self.assertEqual(len(kept), 500)
        self.assertEqual(kept[0], item_ids[504])
        self.assertEqual(set(kept), set(item_ids[5:]))
        for evicted in item_ids[:5]:
            self.assertNotIn(evicted, kept)

        # 再浏览一条被淘汰的旧条目：仍保持 500 条且淘汰新的最旧一条 item_ids[5]
        db.record_view(item_ids[0])
        conn = db.get_conn()
        try:
            kept2 = [r[0] for r in conn.execute("SELECT item_id FROM history").fetchall()]
        finally:
            conn.close()

        self.assertEqual(len(kept2), 500)
        self.assertIn(item_ids[0], kept2)
        self.assertIn(item_ids[504], kept2)
        self.assertNotIn(item_ids[5], kept2)

    # ─── 4. get_history 倒序且含全部字段 ─────────────────────
    def test_get_history_descending_order_and_fields(self):
        id_a = self._insert_item(
            "历史A",
            platform="xhs",
            author="作者A",
            media_type="image",
            cover_path="xhs/a/_thumb.jpg",
            local_path="xhs/a",
            created_at="2026-01-01 10:00:00",
        )
        id_b = self._insert_item(
            "历史B",
            platform="douyin",
            author="作者B",
            media_type="video",
            cover_path="",
            local_path="douyin/b",
            created_at="2026-01-02 10:00:00",
        )
        id_c = self._insert_item(
            "历史C",
            platform="X",
            author="作者C",
            media_type="image",
            cover_path="X/c/1.jpg",
            local_path="X/c",
            created_at="2026-01-03 10:00:00",
        )

        conn = db.get_conn()
        try:
            db.ensure_history_table(conn)
            conn.executemany(
                "INSERT INTO history (item_id, viewed_at) VALUES (?, ?)",
                [
                    (id_a, "2026-02-01 08:00:00"),
                    (id_c, "2026-02-01 09:00:00"),
                    (id_b, "2026-02-01 10:00:00"),
                    # 模拟已删除条目的孤立历史，不应出现在联表结果中
                    (999999, "2026-02-01 11:00:00"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        rows = db.get_history(limit=100)
        self.assertEqual([r["id"] for r in rows], [id_b, id_c, id_a])

        expected_keys = {
            "id",
            "title",
            "platform",
            "media_type",
            "author_name",
            "cover_path",
            "local_path",
            "created_at",
            "viewed_at",
        }
        for row in rows:
            self.assertEqual(set(row.keys()), expected_keys)

        self.assertEqual(rows[0]["title"], "历史B")
        self.assertEqual(rows[0]["platform"], "douyin")
        self.assertEqual(rows[0]["media_type"], "video")
        self.assertEqual(rows[0]["author_name"], "作者B")
        self.assertEqual(rows[0]["cover_path"], "")
        self.assertEqual(rows[0]["local_path"], "douyin/b")
        self.assertEqual(rows[0]["created_at"], "2026-01-02 10:00:00")
        self.assertEqual(rows[0]["viewed_at"], "2026-02-01 10:00:00")

        # limit 截断
        top2 = db.get_history(limit=2)
        self.assertEqual([r["id"] for r in top2], [id_b, id_c])

    # ─── 5. /history 页面 200、空态、tabbar 与缩略图兜底 ─────
    def test_history_page_200_empty_and_populated_with_thumbs(self):
        # 空态
        resp_empty = self.client.get("/history")
        self.assertEqual(resp_empty.status_code, 200)
        empty_html = resp_empty.get_data(as_text=True)
        self.assertIn("还没有浏览记录", empty_html)

        # tabbar 保持原 4 项顺序并追加历史且高亮
        tabs = re.findall(
            r'<a href="([^"]+)" class="titem\s*([^"]*)"><span class="tic">\s*<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*</span>([^<]+)</a>',
            empty_html,
        )
        self.assertEqual(
            [(href, label) for href, _, label in tabs],
            [
                ("/", "浏览"),
                ("/queue", "队列"),
                ("/follows", "关注"),
                ("/stats", "统计"),
                ("/?mode=manage", "管理"),
                ("/history", "历史"),
            ],
        )
        self.assertIn("on", tabs[5][1].split())
        for idx in range(5):
            self.assertNotIn("on", tabs[idx][1].split())

        # 构造封面、首图、空占位三种缩略图场景
        first_img_rel_dir = "xhs/2026-01-01/p2"
        os.makedirs(os.path.join(self.media_root, first_img_rel_dir), exist_ok=True)
        with open(os.path.join(self.media_root, first_img_rel_dir, "01.jpg"), "wb") as fh:
            fh.write(b"\xff\xd8\xff\xd9")

        id_cover = self._insert_item(
            "封面条目",
            platform="xhs",
            author="封面作者",
            cover_path="xhs/2026-01-01/p1/_thumb.jpg",
            local_path="xhs/2026-01-01/p1",
        )
        id_first = self._insert_item(
            "首图条目",
            platform="X",
            author="首图作者",
            cover_path="",
            local_path=first_img_rel_dir,
        )
        id_empty = self._insert_item(
            "空占位条目",
            platform="douyin",
            author="视频作者",
            media_type="video",
            cover_path="",
            local_path="",
        )

        conn = db.get_conn()
        try:
            conn.executemany(
                "INSERT INTO history (item_id, viewed_at) VALUES (?, ?)",
                [
                    (id_cover, "2026-03-01 08:00:00"),
                    (id_first, "2026-03-01 09:00:00"),
                    (id_empty, "2026-03-01 10:00:00"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        resp = self.client.get("/history")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)

        self.assertNotIn("还没有浏览记录", body)
        self.assertLess(body.index("空占位条目"), body.index("首图条目"))
        self.assertLess(body.index("首图条目"), body.index("封面条目"))

        for iid in (id_cover, id_first, id_empty):
            self.assertIn(f'href="/item/{iid}"', body)
        self.assertIn("封面作者", body)
        self.assertIn("首图作者", body)
        self.assertIn("视频作者", body)
        self.assertIn("推特", body)
        self.assertIn("2026-03-01 10:00:00", body)
        self.assertIn("/media/xhs/2026-01-01/p1/_thumb.jpg", body)
        self.assertIn("/media/xhs/2026-01-01/p2/01.jpg", body)
        self.assertIn('class="history-empty-thumb"', body)

    # ─── 6. 访问详情页记录浏览 & 异常吞掉不影响打开 ──────────
    def test_detail_records_view_and_swallows_record_view_error(self):
        id1 = self._insert_item("详情记录测试", author="测试作者")
        self.assertEqual(db.get_history(), [])

        resp = self.client.get(f"/item/{id1}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("详情记录测试", body)
        self.assertIn('href="/random"', body)
        self.assertRegex(body, r'<a class="rand-next-btn" href="/random"[^>]*>\s*'
                               r'<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*换一条</a>')

        hist = db.get_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], id1)

        # 404 不记录历史
        resp_404 = self.client.get("/item/999999")
        self.assertEqual(resp_404.status_code, 404)
        conn = db.get_conn()
        try:
            cnt_404 = conn.execute(
                "SELECT COUNT(*) FROM history WHERE item_id=999999"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cnt_404, 0)

        # record_view 抛异常时吞掉，详情页仍正常 200 渲染
        with mock.patch.object(app_mod, "record_view", side_effect=RuntimeError("db locked")):
            resp_err = self.client.get(f"/item/{id1}")
        self.assertEqual(resp_err.status_code, 200)
        self.assertIn("详情记录测试", resp_err.get_data(as_text=True))

    # ─── 7. /random 302 到合法 /item/id 且空库回首页 ─────────
    def test_random_redirects_to_valid_item_and_empty_db_to_index(self):
        # 空库重定向回首页
        resp_empty = self.client.get("/random")
        self.assertEqual(resp_empty.status_code, 302)
        self.assertEqual(urlparse(resp_empty.headers["Location"]).path, "/")

        # 首页 topbar 含随机 SVG 按钮指向 /random 且 title 为 随机看一条
        resp_home = self.client.get("/")
        self.assertEqual(resp_home.status_code, 200)
        home_html = resp_home.get_data(as_text=True)
        m_rand = re.search(r'<a[^>]*href="/random"[^>]*>\s*'
                           r'<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*</a>', home_html)
        self.assertIsNotNone(m_rand)
        self.assertIn('title="随机看一条"', m_rand.group(0))
        self.assertIn('aria-label="随机看一条"', m_rand.group(0))

        # 非空库 302 到合法 /item/<id>
        ids = {self._insert_item(f"rand-item-{i}") for i in range(5)}
        last_path = ""
        last_id = None
        for _ in range(15):
            resp = self.client.get("/random")
            self.assertEqual(resp.status_code, 302)
            path = urlparse(resp.headers["Location"]).path
            m = re.fullmatch(r"/item/(\d+)", path)
            self.assertIsNotNone(m, f"非法重定向目标: {path}")
            target_id = int(m.group(1))
            self.assertIn(target_id, ids)
            last_path = path
            last_id = target_id

        # 跟随跳转到详情页可正常 200 并写入历史
        resp_det = self.client.get(last_path)
        self.assertEqual(resp_det.status_code, 200)
        self.assertIn(last_id, [h["id"] for h in db.get_history()])


if __name__ == "__main__":
    unittest.main()
