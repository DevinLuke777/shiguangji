#!/usr/bin/env python3
"""拾光集 · 沉浸式上下滑动浏览页 /immersive 与 /api/immersive/items 单元测试。

使用 Flask test_client + 临时 SQLite DB 与临时媒体目录夹具，不触碰真实生产库。
"""
import json
import os
import re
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
        created_at=None,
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
            if item_id is not None and created_at is not None:
                cur = conn.execute(
                    """
                    INSERT INTO items
                    (id, platform, title, content, author_name, author_avatar,
                     post_date, original_url, local_path, media_type, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (item_id, platform, title, content, author_name, author_avatar,
                     post_date, url, local_path, media_type, created_at),
                )
            elif item_id is not None:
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
            elif created_at is not None:
                cur = conn.execute(
                    """
                    INSERT INTO items
                    (platform, title, content, author_name, author_avatar,
                     post_date, original_url, local_path, media_type, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (platform, title, content, author_name, author_avatar,
                     post_date, url, local_path, media_type, created_at),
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

    def test_codec_gates_detail_live_and_immersive_playback(self):
        from compat_transcode import save_state

        self._add_item(item_id=1, local_path="mixed", media_type="video",
                       files=("main.mp4", "pic_1.jpg", "pic_live1.mp4", "pic_2.jpg", "pic_2.mov"))
        self._add_item(item_id=2, local_path="movie", media_type="video", files=("main.mp4",))
        probes = {}
        keys = {}
        for rel, codec in (("mixed/main.mp4", "h264"), ("mixed/pic_live1.mp4", "hevc"),
                           ("mixed/pic_2.mov", "h264"), ("movie/main.mp4", "hevc")):
            st = os.stat(os.path.join(self.media_root, rel))
            keys[rel] = utils.compat_cache_key(rel, st.st_size, st.st_mtime_ns)
            probes[keys[rel]] = {"video_codec": codec, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        save_state(self.compat_dir, {"probes": probes, "failures": {}})
        with mock.patch.dict(os.environ, {"COMPAT_CACHE_DIR": self.compat_dir}):
            detail = self.client.get("/item/1").get_data(as_text=True)
            self.assertIn('src="/media/mixed/main.mp4"', detail)
            self.assertNotIn('/compat/mixed/main.mp4', detail)
            self.assertNotIn('/compat/mixed/pic_2.mov', detail)
            self.assertEqual(detail.count('data-compat="/compat/mixed/pic_live1.mp4"'), 2)
            self.assertIn('data-compat="/compat/movie/main.mp4"', self.client.get("/item/2").get_data(as_text=True))

            direct = self.client.get("/immersive?start=1").get_data(as_text=True)
            self.assertNotIn('data-compat="/compat/mixed/main.mp4"', direct)
            compat = self.client.get("/immersive?start=2").get_data(as_text=True)
            self.assertIn('data-compat="/compat/movie/main.mp4"', compat)
            rows = self.client.get("/api/immersive/items").get_json()["items"]
            self.assertEqual([m["is_hevc"] for row in rows for m in row["media"] if m["type"] == "video"],
                             [True, False])

            # 状态被替换后应重新读取。没有探测记录时仍能认出同 key 的兼容文件。
            movie = "movie/main.mp4"
            save_state(self.compat_dir, {"probes": {}, "failures": {}})
            self.assertFalse(app_module._is_hevc_source(movie))
            with open(os.path.join(self.compat_dir, keys[movie] + ".mp4"), "wb") as f:
                f.write(b"compat")
            self.assertTrue(app_module._is_hevc_source(movie))
            # 同名替换后，旧 probe 与旧缓存都不能影响新原片。
            save_state(self.compat_dir, {"probes": probes, "failures": {}})
            with open(os.path.join(self.media_root, movie), "ab") as f:
                f.write(b"new")
            self.assertFalse(app_module._is_hevc_source(movie))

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

    # ─── 6. 沉浸式跟着首页筛选流 + sort=posted / sort=created ────
    def test_immersive_follows_filters_and_posted_sort(self):
        # 构造不同平台/媒体/作者/关键词/发布时间（含相等值、空串、NULL）
        self._add_item(
            item_id=1, platform="xhs", title="猫视频A", author_name="甲",
            media_type="video", post_date="2026-12-20", created_at="2026-12-01 10:00:00",
        )
        self._add_item(
            item_id=2, platform="xhs", title="猫图文B", author_name="甲",
            media_type="image", post_date="2026-12-15", created_at="2026-12-02 10:00:00",
        )
        self._add_item(
            item_id=3, platform="douyin", title="猫视频C", author_name="乙",
            media_type="video", post_date="2026-12-10", created_at="2026-12-03 10:00:00",
        )
        self._add_item(
            item_id=4, platform="xhs", title="猫视频D", author_name="甲",
            media_type="video", post_date="", created_at="2026-12-04 10:00:00",
        )
        self._add_item(
            item_id=5, platform="xhs", title="猫视频E", author_name="甲",
            media_type="video", post_date=None, created_at="2026-12-05 10:00:00",
        )
        self._add_item(
            item_id=6, platform="xhs", title="猫视频F", author_name="甲",
            media_type="video", post_date="2026-12-12", created_at="2026-12-06 10:00:00",
        )
        self._add_item(
            item_id=7, platform="xhs", title="猫视频G", author_name="甲",
            media_type="video", post_date="2026-12-12", created_at="2026-12-06 10:00:00",
        )
        self._add_item(
            item_id=8, platform="douyin", title="狗视频H", author_name="乙",
            media_type="video", post_date="2026-12-25", created_at="2026-12-07 10:00:00",
        )
        for fid in (1, 6, 8):
            db.add_favorite(fid)

        # /immersive 带筛选不传 start：命中筛选排序流首条（xhs + video + sort=posted -> id=1）
        r_page = self.client.get("/immersive?platform=xhs&media=video&sort=posted&evil=1&mode=manage")
        self.assertEqual(r_page.status_code, 200)
        html = r_page.get_data(as_text=True)
        self.assertIn('data-id="1"', html)
        m_filter = re.search(r'<script id="immFilterData"[^>]*>(.*?)</script>', html, flags=re.S)
        self.assertIsNotNone(m_filter)
        self.assertEqual(
            json.loads(m_filter.group(1)),
            {"platform": "xhs", "media": "video", "sort": "posted"},
        )
        self.assertNotIn("evil", m_filter.group(1))
        self.assertNotIn("mode", m_filter.group(1))

        # start 指向不符合当前筛选的条目（id=8 是 douyin）时回退到筛选流首条（id=1）
        r_mismatch = self.client.get("/immersive?start=8&platform=xhs&media=video&sort=posted")
        self.assertEqual(r_mismatch.status_code, 200)
        self.assertIn('data-id="1"', r_mismatch.get_data(as_text=True))

        # 筛选无结果时安全空态 200
        r_none = self.client.get("/immersive?platform=nonexistent")
        self.assertEqual(r_none.status_code, 200)
        self.assertIn("暂无可浏览的收藏", r_none.get_data(as_text=True))

        # sort=posted 全流顺序应与 db.query_items(sort="posted") 严格一致
        expected_all, _ = db.query_items(
            platform="xhs", media="video", sort="posted", page=1, per_page=50
        )
        expected_ids = [it["id"] for it in expected_all]
        self.assertEqual(expected_ids, [1, 7, 6, 5, 4])

        # 无 anchor 拉取首段
        r_head = self.client.get("/api/immersive/items?platform=xhs&media=video&sort=posted&limit=10")
        self.assertEqual(r_head.status_code, 200)
        self.assertEqual([it["id"] for it in r_head.get_json()["items"]], expected_ids)

        # 逐条向后（dir=next）走完整条 sort=posted 流（含相等 post_date、NULL、空串边界）
        walked_next = [expected_ids[0]]
        cur = expected_ids[0]
        while True:
            resp = self.client.get(
                f"/api/immersive/items?anchor={cur}&dir=next&limit=1&platform=xhs&media=video&sort=posted"
            )
            self.assertEqual(resp.status_code, 200)
            chunk = resp.get_json()["items"]
            if not chunk:
                break
            cur = chunk[0]["id"]
            walked_next.append(cur)
        self.assertEqual(walked_next, expected_ids)

        # 逐条向前（dir=prev）从最末空串 post_date 条目倒走回首条
        walked_prev = [expected_ids[-1]]
        cur = expected_ids[-1]
        while True:
            resp = self.client.get(
                f"/api/immersive/items?anchor={cur}&dir=prev&limit=1&platform=xhs&media=video&sort=post"
            )
            self.assertEqual(resp.status_code, 200)
            chunk = resp.get_json()["items"]
            if not chunk:
                break
            cur = chunk[0]["id"]
            walked_prev.append(cur)
        self.assertEqual(walked_prev, list(reversed(expected_ids)))

        # q + author + fav 联合筛选
        r_fav = self.client.get("/api/immersive/items?q=猫&author=甲&fav=1&limit=10")
        self.assertEqual(r_fav.status_code, 200)
        self.assertEqual([it["id"] for it in r_fav.get_json()["items"]], [6, 1])

        # fav=1 流中取消收藏当前 anchor 后，仍可按该 anchor 顺利拉取下一条收藏（不 404）
        db.remove_favorite(6)
        r_fav_after = self.client.get("/api/immersive/items?anchor=6&dir=next&fav=1&limit=4")
        self.assertEqual(r_fav_after.status_code, 200)
        self.assertEqual([it["id"] for it in r_fav_after.get_json()["items"]], [1])

    def test_immersive_sort_created_follows_created_at_then_id(self):
        self._add_item(item_id=1, title="旧ID新入库", created_at="2026-12-10 10:00:00")
        self._add_item(item_id=2, title="中入库A", created_at="2026-12-05 10:00:00")
        self._add_item(item_id=3, title="中入库B", created_at="2026-12-05 10:00:00")
        self._add_item(item_id=4, title="最旧入库", created_at="2026-12-01 10:00:00")

        # 显式 sort=created 按 created_at DESC, id DESC -> [1, 3, 2, 4]
        r_all = self.client.get("/api/immersive/items?sort=created&limit=10")
        self.assertEqual([it["id"] for it in r_all.get_json()["items"]], [1, 3, 2, 4])

        r_next = self.client.get("/api/immersive/items?anchor=3&dir=next&sort=created&limit=4")
        self.assertEqual([it["id"] for it in r_next.get_json()["items"]], [2, 4])

        r_prev = self.client.get("/api/immersive/items?anchor=2&dir=prev&sort=created&limit=4")
        self.assertEqual([it["id"] for it in r_prev.get_json()["items"]], [3, 1])

        # 不传 sort 时保持原行为：全库按 id 倒序 -> [4, 3, 2, 1]
        r_default = self.client.get("/api/immersive/items?limit=10")
        self.assertEqual([it["id"] for it in r_default.get_json()["items"]], [4, 3, 2, 1])

    # ─── 7. POST /api/view/<id> 浏览历史接口 ─────────────────────
    def test_api_view_records_history_post_only_and_404(self):
        self._add_item(item_id=10, title="历史测试条目")

        # 禁止 GET（防止浏览器预取误记）
        r_get = self.client.get("/api/view/10")
        self.assertEqual(r_get.status_code, 405)
        self.assertEqual(db.get_history(), [])

        # 不存在的 id 返回 404 且不写入 history
        r_404 = self.client.post("/api/view/999999")
        self.assertEqual(r_404.status_code, 404)
        self.assertFalse(r_404.get_json()["ok"])
        self.assertEqual(db.get_history(), [])

        # 正常 POST 写入历史；重复调用幂等不重复行
        r_ok1 = self.client.post("/api/view/10")
        self.assertEqual(r_ok1.status_code, 200)
        self.assertEqual(r_ok1.get_json(), {"ok": True})
        r_ok2 = self.client.post("/api/view/10")
        self.assertEqual(r_ok2.status_code, 200)

        hist = db.get_history()
        self.assertEqual([h["id"] for h in hist], [10])

    # ─── 8. 沉浸页样式版本号、轻点暂停、进度条与历史记录前端契约 ──
    def test_immersive_page_css_version_pause_progress_and_view_contract(self):
        self._add_item(
            item_id=1, title="视频体验测试", local_path="douyin/2026-12-20/v1",
            media_type="video", files=("v.mp4",),
        )
        resp = self.client.get("/immersive")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertRegex(html, r'/static/css/main\.css\?v=[^"\']+')
        self.assertIn('id="immSoundPill"', html)
        self.assertNotIn("静音 · 点视频开声", html)
        self.assertIn('id="immPauseIc"', html)
        self.assertIn('id="immProgress"', html)
        self.assertIn('id="immProgressBar"', html)
        self.assertIn("toggleActiveVideoPlay", html)
        self.assertIn("/api/view/", html)


if __name__ == "__main__":
    unittest.main()
