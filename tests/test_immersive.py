#!/usr/bin/env python3
"""拾光集 · 沉浸式上下滑动浏览页 /immersive 与 /api/immersive/items 单元测试。

使用 Flask test_client + 临时 SQLite DB 与临时媒体目录夹具，不触碰真实生产库。
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in os.sys.path:
    os.sys.path.insert(0, _ROOT)

_IMPORT_TMP = tempfile.mkdtemp(prefix="sgj_immersive_import_")
with mock.patch.dict(os.environ, {
    "DB_PATH": os.path.join(_IMPORT_TMP, "import.db"),
    "MEDIA_ROOT": os.path.join(_IMPORT_TMP, "media"),
}):
    import config  # noqa: E402
    import db  # noqa: E402
    import utils  # noqa: E402
    import app as app_module  # noqa: E402


def tearDownModule():
    shutil.rmtree(_IMPORT_TMP, ignore_errors=True)


class ImmersiveRoutesTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_immersive_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db_path = os.path.join(self.tmp, "test.db")
        self.media_root = os.path.join(self.tmp, "media")
        self.compat_dir = os.path.join(self.tmp, "compat_cache")
        os.makedirs(self.media_root, exist_ok=True)
        os.makedirs(self.compat_dir, exist_ok=True)

        for p in (
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "MEDIA_ROOT", self.media_root),
            mock.patch.object(config, "COMPAT_CACHE_DIR", self.compat_dir),
            mock.patch.object(db, "DB_PATH", self.db_path),
            mock.patch.object(utils, "DB_PATH", self.db_path),
            mock.patch.object(utils, "MEDIA_ROOT", self.media_root),
            mock.patch.object(utils, "COMPAT_CACHE_DIR", self.compat_dir),
            mock.patch.object(app_module, "DB_PATH", self.db_path),
            mock.patch.object(app_module, "MEDIA_ROOT", self.media_root),
            mock.patch.dict(app_module.app.config, {"TESTING": True}),
        ):
            p.start()
            self.addCleanup(p.stop)

        db.init_db()
        db.migrate_db()
        self.client = app_module.app.test_client()

    def _add_item(
        self,
        item_id=None,
        platform="douyin",
        title="测试标题",
        content="正文内容",
        author_name="测试作者",
        author_avatar="https://example.com/av.jpg",
        post_date="2026-12-20 12:00:00",
        original_url=None,
        local_path="",
        media_type="image",
        files=(),
    ):
        if local_path and files:
            full_dir = os.path.join(self.media_root, local_path)
            os.makedirs(full_dir, exist_ok=True)
            for fname in files:
                with open(os.path.join(full_dir, fname), "wb") as fh:
                    fh.write(b"fake-media-content")

        conn = db.get_conn()
        try:
            url = original_url or f"https://example.com/post/{item_id or os.urandom(4).hex()}"
            if item_id is not None:
                cur = conn.execute(
                    """
                    INSERT INTO items
                    (id, platform, title, content, author_name, author_avatar,
                     post_date, original_url, local_path, media_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (item_id, platform, title, content, author_name, author_avatar,
                     post_date, url, local_path, media_type),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO items
                    (platform, title, content, author_name, author_avatar,
                     post_date, original_url, local_path, media_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (platform, title, content, author_name, author_avatar,
                     post_date, url, local_path, media_type),
                )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    # ─── 1. /immersive 空库与带 start 均返回 200 ──────────────────
    def test_immersive_empty_db_with_and_without_start_returns_200(self):
        r1 = self.client.get("/immersive")
        self.assertEqual(r1.status_code, 200)
        html1 = r1.get_data(as_text=True)
        self.assertIn('/static/css/main.css', html1)
        self.assertNotIn('<nav class="tabbar">', html1)
        self.assertIn('暂无可浏览的收藏', html1)

        r2 = self.client.get("/immersive?start=42")
        self.assertEqual(r2.status_code, 200)
        self.assertNotIn('<nav class="tabbar">', r2.get_data(as_text=True))

    def test_immersive_starts_from_latest_or_requested_start(self):
        self._add_item(item_id=1, platform="xhs", title="第一条旧笔记", author_name="甲")
        self._add_item(item_id=2, platform="X", title="第二条推文", author_name="乙",
                       local_path="X/2026-12-20/p2", media_type="image", files=("01.jpg", "_thumb.jpg"))
        self._add_item(item_id=5, platform="douyin", title="第五条最新视频", author_name="丙",
                       local_path="douyin/2026-12-21/v5", media_type="video", files=("play.mp4", "_thumb.jpg"))

        # 未传 start：从最新一条（id=5）开始
        resp_latest = self.client.get("/immersive")
        self.assertEqual(resp_latest.status_code, 200)
        html_latest = resp_latest.get_data(as_text=True)
        self.assertIn('data-id="5"', html_latest)
        self.assertIn("第五条最新视频", html_latest)
        self.assertIn("/item/5", html_latest)
        self.assertNotIn('<nav class="tabbar">', html_latest)

        # 指定 start=2：从条目 2 开始
        resp_start = self.client.get("/immersive?start=2")
        self.assertEqual(resp_start.status_code, 200)
        html_start = resp_start.get_data(as_text=True)
        self.assertIn('data-id="2"', html_start)
        self.assertIn("第二条推文", html_start)
        self.assertIn("推特", html_start)
        self.assertIn("/item/2", html_start)

        # start 指向不存在条目时安全回退最新一条，仍返回 200
        resp_missing = self.client.get("/immersive?start=999")
        self.assertEqual(resp_missing.status_code, 200)
        self.assertIn('data-id="5"', resp_missing.get_data(as_text=True))

    # ─── 2. /api/immersive/items 的 next/prev 顺序、limit 与字段规则 ─
    def test_api_immersive_items_next_and_prev_order_and_limit(self):
        for i in (1, 2, 3, 4, 5, 6, 7):
            self._add_item(item_id=i, title=f"条目{i}")

        # next：比 anchor 更旧（id 更小）的前几条，按 id 倒序
        r_next = self.client.get("/api/immersive/items?anchor=6&dir=next&limit=3")
        self.assertEqual(r_next.status_code, 200)
        data_next = r_next.get_json()
        self.assertEqual([it["id"] for it in data_next["items"]], [5, 4, 3])

        # 默认 dir=next 且默认 limit=4
        r_def = self.client.get("/api/immersive/items?anchor=7")
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual([it["id"] for it in r_def.get_json()["items"]], [6, 5, 4, 3])

        # next 到底边界
        r_next_edge = self.client.get("/api/immersive/items?anchor=2&dir=next&limit=4")
        self.assertEqual([it["id"] for it in r_next_edge.get_json()["items"]], [1])
        r_next_end = self.client.get("/api/immersive/items?anchor=1&dir=next&limit=4")
        self.assertEqual(r_next_end.get_json()["items"], [])

        # prev：比 anchor 更新（id 更大）紧邻回退的几条（不应跳到全库最新 7,6,5）
        r_prev = self.client.get("/api/immersive/items?anchor=2&dir=prev&limit=3")
        self.assertEqual(r_prev.status_code, 200)
        data_prev = r_prev.get_json()
        self.assertEqual([it["id"] for it in data_prev["items"]], [3, 4, 5])

        # prev 到顶边界
        r_prev_edge = self.client.get("/api/immersive/items?anchor=6&dir=prev&limit=4")
        self.assertEqual([it["id"] for it in r_prev_edge.get_json()["items"]], [7])
        r_prev_top = self.client.get("/api/immersive/items?anchor=7&dir=prev&limit=4")
        self.assertEqual(r_prev_top.get_json()["items"], [])

    def test_api_immersive_items_schema_and_detail_media_rules(self):
        # 条目 1：视频（应输出 /media/... 与 /compat/...，排除 _thumb.jpg）
        self._add_item(
            item_id=1,
            platform="douyin",
            title="视频作品",
            content="视频描述",
            author_name="作者A",
            author_avatar="https://example.com/a.jpg",
            post_date="2026-12-10 08:00:00",
            original_url="https://www.douyin.com/video/1",
            local_path="douyin/2026-12-10/vid1",
            media_type="video",
            files=("clip.mp4", "_thumb.jpg"),
        )
        # 条目 2：含同名 Live 图短片的图文（同 detail.html 规则：同名 .mov 归为 Live 配对，主媒体仅列图片）
        self._add_item(
            item_id=2,
            platform="xhs",
            title="实况图文",
            content="图文正文",
            author_name="作者B",
            author_avatar="https://example.com/b.jpg",
            post_date="2026-12-11 09:30:00",
            original_url="https://www.xiaohongshu.com/explore/2",
            local_path="xhs/2026-12-11/note2",
            media_type="image",
            files=("live_1.jpg", "live_1.mov", "02.png", "_thumb.jpg"),
        )
        self._add_item(item_id=3, title="锚点条目")

        resp = self.client.get("/api/immersive/items?anchor=3&dir=next&limit=4")
        self.assertEqual(resp.status_code, 200)
        items = resp.get_json()["items"]
        self.assertEqual([it["id"] for it in items], [2, 1])

        required_keys = {
            "id", "title", "platform", "author_name", "author_avatar",
            "avatar_url", "post_date", "media_type", "media", "fav",
            "detail_url", "original_url", "content",
        }
        for it in items:
            self.assertTrue(required_keys.issubset(it.keys()))

        it_img, it_vid = items[0], items[1]
        self.assertEqual(it_img["avatar_url"], "/avatar/2")
        self.assertEqual(it_img["detail_url"], "/item/2")
        self.assertEqual(it_img["media"], [
            {"type": "image", "url": "/media/xhs/2026-12-11/note2/02.png"},
            {"type": "image", "url": "/media/xhs/2026-12-11/note2/live_1.jpg"},
        ])

        self.assertEqual(it_vid["avatar_url"], "/avatar/1")
        self.assertEqual(it_vid["detail_url"], "/item/1")
        self.assertEqual(len(it_vid["media"]), 1)
        self.assertEqual(it_vid["media"][0]["type"], "video")
        self.assertEqual(it_vid["media"][0]["url"], "/media/douyin/2026-12-10/vid1/clip.mp4")
        self.assertEqual(it_vid["media"][0]["compat_url"], "/compat/douyin/2026-12-10/vid1/clip.mp4")

    # ─── 3. anchor 不存在返回 404 ────────────────────────────────
    def test_api_immersive_items_anchor_not_found_returns_404(self):
        # 空库时指定不存在的 anchor -> 404
        r_empty = self.client.get("/api/immersive/items?anchor=1&dir=next")
        self.assertEqual(r_empty.status_code, 404)

        # 非空库时指定不存在的 anchor -> 404
        self._add_item(item_id=10, title="存在的条目")
        r_miss_next = self.client.get("/api/immersive/items?anchor=999&dir=next")
        self.assertEqual(r_miss_next.status_code, 404)
        r_miss_prev = self.client.get("/api/immersive/items?anchor=999&dir=prev")
        self.assertEqual(r_miss_prev.status_code, 404)

    # ─── 4. fav 拉取自 favorites 表并随切换实时更新 ───────────────
    def test_api_immersive_items_fav_pulled_from_favorites_table(self):
        for i in (1, 2, 3):
            self._add_item(item_id=i, title=f"收藏测试{i}")
        db.add_favorite(2)

        r1 = self.client.get("/api/immersive/items?anchor=3&dir=next&limit=4")
        self.assertEqual(r1.status_code, 200)
        by_id = {it["id"]: it["fav"] for it in r1.get_json()["items"]}
        self.assertEqual(by_id, {2: True, 1: False})

        # 通过 /api/fav/<id> 切换后再次拉取应同步反映
        self.assertEqual(self.client.post("/api/fav/2").status_code, 200)
        self.assertEqual(self.client.post("/api/fav/1").status_code, 200)

        r2 = self.client.get("/api/immersive/items?anchor=3&dir=next&limit=4")
        by_id2 = {it["id"]: it["fav"] for it in r2.get_json()["items"]}
        self.assertEqual(by_id2, {2: False, 1: True})

    # ─── 5. 非法参数不 500 & 空库安全 ────────────────────────────
    def test_invalid_params_never_500_and_empty_db_safe(self):
        # 空库无 anchor 请求安全返回空列表
        r_empty = self.client.get("/api/immersive/items")
        self.assertLess(r_empty.status_code, 500)
        self.assertEqual(r_empty.get_json()["items"], [])

        self._add_item(item_id=1, title="基准条目")

        bad_api_queries = [
            "anchor=",
            "anchor=abc",
            "anchor=-5",
            "anchor=0",
            "anchor=999999999999999999999999999999",
            "anchor=1&dir=sideways",
            "anchor=1&limit=abc",
            "anchor=1&limit=0",
            "anchor=1&limit=-10",
            "anchor=1&limit=999999999999999999999999999999",
            "anchor=1&dir=next&limit=2.5",
        ]
        for qs in bad_api_queries:
            with self.subTest(endpoint="/api/immersive/items", qs=qs):
                resp = self.client.get(f"/api/immersive/items?{qs}")
                self.assertLess(resp.status_code, 500)
                self.assertIsInstance(resp.get_json(), dict)

        bad_page_queries = [
            "start=",
            "start=abc",
            "start=-1",
            "start=0",
            "start=999999999999999999999999999999",
        ]
        for qs in bad_page_queries:
            with self.subTest(endpoint="/immersive", qs=qs):
                resp = self.client.get(f"/immersive?{qs}")
                self.assertEqual(resp.status_code, 200)


if __name__ == "__main__":
    unittest.main()
