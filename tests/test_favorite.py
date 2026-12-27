#!/usr/bin/env python3
"""
拾光集 · 特别收藏（星标）单元测试
使用 unittest + Flask test_client + 临时 SQLite 数据库，不接触真实库。
"""
import html
import os
import re
import sqlite3
import tempfile
import unittest
from urllib.parse import urlparse, parse_qs

import config
import db
import app as app_mod


class FavoriteTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_media.db")

        self._orig_config_db = config.DB_PATH
        self._orig_db_path = db.DB_PATH
        self._orig_app_db = app_mod.DB_PATH
        self._orig_per_page = app_mod.ITEMS_PER_PAGE

        config.DB_PATH = self.db_path
        db.DB_PATH = self.db_path
        app_mod.DB_PATH = self.db_path

        db.init_db()
        app_mod.app.config["TESTING"] = True
        self.client = app_mod.app.test_client()

    def tearDown(self):
        config.DB_PATH = self._orig_config_db
        db.DB_PATH = self._orig_db_path
        app_mod.DB_PATH = self._orig_app_db
        app_mod.ITEMS_PER_PAGE = self._orig_per_page
        self._tmpdir.cleanup()

    def _insert_item(
        self,
        title,
        platform="xhs",
        author="tester",
        post_date="2026-01-01 10:00:00",
        created_at="2026-01-01 12:00:00",
        media_type="image",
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
                VALUES (?, ?, ?, ?, '', ?, ?, '', '', ?, ?)
                """,
                (platform, title, f"body-{title}", author, post_date, url, media_type, created_at),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def _parse_qs(self, raw_url):
        return parse_qs(urlparse(html.unescape(raw_url)).query)

    # ─── 1. 延迟建表与不改动现有 items 表 ────────────────────
    def test_lazy_table_creation_preserves_existing_items(self):
        legacy_db = os.path.join(self._tmpdir.name, "legacy.db")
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
            conn.execute(
                "INSERT INTO items (platform, title, original_url) VALUES ('xhs', '旧数据', 'https://example.com/old')"
            )
            conn.commit()
            before_cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='favorites'"
                ).fetchone()
            )
        finally:
            conn.close()

        config.DB_PATH = legacy_db
        db.DB_PATH = legacy_db
        app_mod.DB_PATH = legacy_db

        # 入口自保：未调用 init_db 也可直接查询/读写收藏
        items, total = db.query_items()
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["title"], "旧数据")
        self.assertIs(items[0]["fav"], False)

        conn = sqlite3.connect(legacy_db)
        try:
            after_cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
            self.assertEqual(before_cols, after_cols)
            fav_cols = [r[1] for r in conn.execute("PRAGMA table_info(favorites)").fetchall()]
            self.assertEqual(fav_cols, ["item_id", "created_at"])
        finally:
            conn.close()

    # ─── 2. DB 帮助函数：toggle / add / remove 幂等 ──────────
    def test_db_helpers_toggle_and_idempotency(self):
        id1 = self._insert_item("item-1")
        id2 = self._insert_item("item-2")

        self.assertFalse(db.is_favorite(id1))
        self.assertEqual(db.favorite_ids(), set())
        self.assertEqual(db.favorite_ids([]), set())

        # add 幂等（重复调用不报错且保持单条记录与原 created_at）
        self.assertTrue(db.add_favorite(id1))
        self.assertTrue(db.add_favorite(id1))
        self.assertTrue(db.is_favorite(id1))
        self.assertEqual(db.favorite_ids(), {id1})
        self.assertEqual(db.favorite_ids([id1, id2]), {id1})
        conn = db.get_conn()
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM favorites WHERE item_id=?", (id1,)
            ).fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

        # remove 幂等（重复调用不报错）
        self.assertTrue(db.remove_favorite(id1))
        self.assertTrue(db.remove_favorite(id1))
        self.assertFalse(db.is_favorite(id1))
        self.assertEqual(db.favorite_ids(), set())

        # toggle 连续切换
        self.assertTrue(db.toggle_favorite(id2))
        self.assertTrue(db.is_favorite(id2))
        self.assertFalse(db.toggle_favorite(id2))
        self.assertFalse(db.is_favorite(id2))
        self.assertTrue(db.toggle_favorite(id2))
        self.assertTrue(db.is_favorite(id2))

    # ─── 3. API toggle 与 404 ────────────────────────────────
    def test_api_fav_toggle_and_404(self):
        id1 = self._insert_item("api-item")

        resp1 = self.client.post(f"/api/fav/{id1}")
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.get_json(), {"ok": True, "fav": True})
        self.assertTrue(db.is_favorite(id1))

        resp2 = self.client.post(f"/api/fav/{id1}")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.get_json(), {"ok": True, "fav": False})
        self.assertFalse(db.is_favorite(id1))

        resp3 = self.client.post(f"/api/fav/{id1}")
        self.assertEqual(resp3.status_code, 200)
        self.assertEqual(resp3.get_json(), {"ok": True, "fav": True})

        # 不存在的条目返回 404
        resp_404 = self.client.post("/api/fav/999999")
        self.assertEqual(resp_404.status_code, 404)
        data_404 = resp_404.get_json()
        self.assertFalse(data_404["ok"])

    # ─── 4. fav 过滤、总数与列表项 fav 布尔 ──────────────────
    def test_query_items_fav_filter_and_total(self):
        id1 = self._insert_item("xhs-1", platform="xhs", created_at="2026-01-01 10:00:00")
        id2 = self._insert_item("xhs-2", platform="xhs", created_at="2026-01-02 10:00:00")
        id3 = self._insert_item("dy-1", platform="douyin", created_at="2026-01-03 10:00:00")
        id4 = self._insert_item("dy-2", platform="douyin", created_at="2026-01-04 10:00:00")
        id5 = self._insert_item("xhs-3", platform="xhs", created_at="2026-01-05 10:00:00")

        db.add_favorite(id1)
        db.add_favorite(id3)
        db.add_favorite(id5)
        # 制造一条孤立收藏记录，确认不会被计入 total
        db.add_favorite(999999)

        all_items, all_total = db.query_items()
        self.assertEqual(all_total, 5)
        fav_map = {it["id"]: it["fav"] for it in all_items}
        for v in fav_map.values():
            self.assertIsInstance(v, bool)
        self.assertEqual(fav_map, {id1: True, id2: False, id3: True, id4: False, id5: True})

        fav_items, fav_total = db.query_items(fav_only=True)
        self.assertEqual(fav_total, 3)
        self.assertEqual([it["id"] for it in fav_items], [id5, id3, id1])
        self.assertTrue(all(it["fav"] is True for it in fav_items))

        # 组合条件（平台 + 收藏）与分页总数
        xhs_fav_items, xhs_fav_total = db.query_items(platform="xhs", fav_only=True)
        self.assertEqual(xhs_fav_total, 2)
        self.assertEqual([it["id"] for it in xhs_fav_items], [id5, id1])

        page2_items, page2_total = db.query_items(fav_only=True, page=2, per_page=2)
        self.assertEqual(page2_total, 3)
        self.assertEqual([it["id"] for it in page2_items], [id1])

    # ─── 5. fav 参数随翻页 / 排序 / 平台 / 搜索保留 ──────────
    def test_index_preserves_fav_across_pagination_sort_platform_search(self):
        app_mod.ITEMS_PER_PAGE = 2
        id1 = self._insert_item(
            "fav-alpha", platform="xhs",
            post_date="2026-01-05 00:00:00", created_at="2026-01-01 00:00:00",
        )
        id2 = self._insert_item(
            "normal-beta", platform="xhs",
            post_date="2026-01-04 00:00:00", created_at="2026-01-02 00:00:00",
        )
        id3 = self._insert_item(
            "fav-gamma", platform="douyin",
            post_date="2026-01-03 00:00:00", created_at="2026-01-03 00:00:00",
        )
        id4 = self._insert_item(
            "fav-delta", platform="xhs",
            post_date="2026-01-02 00:00:00", created_at="2026-01-04 00:00:00",
        )
        self.assertIsNotNone(id2)
        for fid in (id1, id3, id4):
            db.add_favorite(fid)

        # 第一页（fav=1）
        resp = self.client.get("/?fav=1")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)

        self.assertIn("共 3 条收藏", body)
        self.assertIn("fav-delta", body)
        self.assertIn("fav-gamma", body)
        self.assertNotIn("normal-beta", body)
        self.assertIn('class="fav-badge"', body)

        # 翻页链接保留 fav=1
        m_next = re.search(r'<a href="([^"]+)" data-role="next">', body)
        self.assertIsNotNone(m_next)
        next_href = html.unescape(m_next.group(1))
        next_qs = self._parse_qs(next_href)
        self.assertEqual(next_qs.get("fav"), ["1"])
        self.assertEqual(next_qs.get("page"), ["2"])

        # 访问第二页并确认上一页保留 fav=1
        resp_p2 = self.client.get(next_href)
        self.assertEqual(resp_p2.status_code, 200)
        body_p2 = resp_p2.get_data(as_text=True)
        self.assertIn("fav-alpha", body_p2)
        self.assertNotIn("normal-beta", body_p2)
        m_prev = re.search(r'<a href="([^"]+)" data-role="prev">', body_p2)
        self.assertIsNotNone(m_prev)
        self.assertEqual(self._parse_qs(m_prev.group(1)).get("fav"), ["1"])

        # 排序切换链接保留 fav=1
        m_created = re.search(r'<a class="seg-btn[^"]*" href="([^"]+)">最新采集</a>', body)
        m_posted = re.search(r'<a class="seg-btn[^"]*" href="([^"]+)">最新发布</a>', body)
        self.assertIsNotNone(m_created)
        self.assertIsNotNone(m_posted)
        self.assertEqual(self._parse_qs(m_created.group(1)).get("fav"), ["1"])
        self.assertEqual(self._parse_qs(m_posted.group(1)).get("fav"), ["1"])

        # 切到按发布时间排序后，仅返回 fav 项且按 post_date 排序
        resp_posted = self.client.get(html.unescape(m_posted.group(1)))
        self.assertEqual(resp_posted.status_code, 200)
        body_posted = resp_posted.get_data(as_text=True)
        self.assertIn("共 3 条收藏", body_posted)
        self.assertIn("fav-alpha", body_posted)
        self.assertNotIn("normal-beta", body_posted)

        # 平台筛选芯片与取消搜索链接保留 fav=1，搜索隐藏域含 fav=1
        m_all_plat = re.search(r'<button\b[^>]*data-href="([^"]+)"[^>]*>全部</button>', body)
        m_xhs = re.search(r'<button\b[^>]*data-href="([^"]+)"[^>]*>xhs</button>', body)
        m_cancel = re.search(r'<a class="scancel" href="([^"]+)">取消</a>', body)
        self.assertIsNotNone(m_all_plat)
        self.assertIsNotNone(m_xhs)
        self.assertIsNotNone(m_cancel)
        self.assertEqual(self._parse_qs(m_all_plat.group(1)).get("fav"), ["1"])
        self.assertEqual(self._parse_qs(m_xhs.group(1)).get("fav"), ["1"])
        self.assertEqual(self._parse_qs(m_cancel.group(1)).get("fav"), ["1"])
        self.assertIn('<input type="hidden" name="fav" value="1">', body)

        # 特别收藏 chip 在激活态点击去掉 fav，在未激活态点击加上 fav=1
        m_fav_off = re.search(r'<a class="chip fav-chip active" href="([^"]+)">\s*<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*特别收藏</a>', body)
        self.assertIsNotNone(m_fav_off)
        self.assertNotIn("fav", self._parse_qs(m_fav_off.group(1)))

        # masonry 无限加载 data-next-url 也保留 fav=1
        m_data_next = re.search(r'data-next-url="([^"]+)"', body)
        self.assertIsNotNone(m_data_next)
        self.assertEqual(self._parse_qs(m_data_next.group(1)).get("fav"), ["1"])

        # 管理模式退出链接保留 fav=1
        resp_mg = self.client.get("/?mode=manage&fav=1")
        self.assertEqual(resp_mg.status_code, 200)
        m_exit_mg = re.search(r'<a href="([^"]+)"[^>]*>退出</a>', resp_mg.get_data(as_text=True))
        self.assertIsNotNone(m_exit_mg)
        self.assertEqual(self._parse_qs(m_exit_mg.group(1)).get("fav"), ["1"])

        resp_plain = self.client.get("/")
        body_plain = resp_plain.get_data(as_text=True)
        m_fav_on = re.search(r'<a class="chip fav-chip" href="([^"]+)">\s*<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*特别收藏</a>', body_plain)
        self.assertIsNotNone(m_fav_on)
        self.assertEqual(self._parse_qs(m_fav_on.group(1)).get("fav"), ["1"])

        # 非白名单 fav 值不开启收藏过滤
        resp_bad = self.client.get("/?fav=yes")
        self.assertEqual(resp_bad.status_code, 200)
        self.assertIn("共 4 条收藏", resp_bad.get_data(as_text=True))

    # ─── 6. 空结果提示与详情页 fav 状态 ──────────────────────
    def test_empty_fav_state_and_detail_fav_button(self):
        id1 = self._insert_item("detail-item")

        # 空收藏列表显示原 no-result 并提示去收藏
        resp_empty = self.client.get("/?fav=1")
        self.assertEqual(resp_empty.status_code, 200)
        empty_html = resp_empty.get_data(as_text=True)
        self.assertIn("共 0 条收藏", empty_html)
        self.assertIn('class="no-result"', empty_html)
        self.assertIn("收藏", empty_html)

        # 首页未收藏时不渲染 fav-badge，详情页按钮显示 加入特别收藏
        resp_idx0 = self.client.get("/")
        self.assertNotIn('class="fav-badge"', resp_idx0.get_data(as_text=True))

        resp_det0 = self.client.get(f"/item/{id1}")
        self.assertEqual(resp_det0.status_code, 200)
        det0 = resp_det0.get_data(as_text=True)
        m_btn0 = re.search(r'<button[^>]*id="favBtn"[^>]*>([^<]+)</button>', det0)
        self.assertIsNotNone(m_btn0)
        self.assertEqual(m_btn0.group(1), "加入特别收藏")
        self.assertNotIn("is-fav", m_btn0.group(0))
        self.assertIn('aria-pressed="false"', m_btn0.group(0))

        # 切换为已收藏后，首页出现 fav-badge，详情页按钮显示 已特别收藏
        self.client.post(f"/api/fav/{id1}")

        resp_idx1 = self.client.get("/")
        self.assertIn('class="fav-badge"', resp_idx1.get_data(as_text=True))

        resp_det1 = self.client.get(f"/item/{id1}")
        self.assertEqual(resp_det1.status_code, 200)
        det1 = resp_det1.get_data(as_text=True)
        m_btn1 = re.search(r'<button[^>]*id="favBtn"[^>]*>([^<]+)</button>', det1)
        self.assertIsNotNone(m_btn1)
        self.assertEqual(m_btn1.group(1), "已特别收藏")
        self.assertIn("is-fav", m_btn1.group(0))
        self.assertIn('aria-pressed="true"', m_btn1.group(0))


if __name__ == "__main__":
    unittest.main()
