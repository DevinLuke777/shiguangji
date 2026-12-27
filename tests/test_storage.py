#!/usr/bin/env python3
"""
拾光集 · 存储统计模块单元测试
覆盖 storage.compute_storage（总字节/条目数/媒体类型/平台分布/按月分布/TopN 排序/缺失与权限跳过/缓存目录）
以及 /storage 路由 200、/stats 入口、600s 内存缓存命中与 ?fresh=1 强制重算。
"""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as sgj_app
import config
import db
import storage
import utils


def _create_items_db(db_path: str) -> None:
    """在临时目录初始化 items 表"""
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                title TEXT,
                content TEXT DEFAULT '',
                author_name TEXT DEFAULT '',
                author_avatar TEXT DEFAULT '',
                post_date TEXT DEFAULT '',
                original_url TEXT,
                local_path TEXT DEFAULT '',
                cover_path TEXT DEFAULT '',
                media_type TEXT DEFAULT 'image',
                created_at TEXT DEFAULT ''
            )
            """
        )
        con.commit()
    finally:
        con.close()


def _insert_item(
    db_path: str,
    platform: str = "douyin",
    title: str = "测试条目",
    local_path: str = "",
    cover_path: str = "",
    media_type: str = "image",
    created_at: str = "2026-01-15 12:00:00",
    original_url: str = "",
) -> int:
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            """
            INSERT INTO items
            (platform, title, local_path, cover_path, media_type, created_at, original_url)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                platform,
                title,
                local_path,
                cover_path,
                media_type,
                created_at,
                original_url or None,
            ),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _make_sized_dir(base_root: str, rel_dir: str, file_sizes: dict) -> str:
    """在 base_root/rel_dir 下按指定字节大小创建测试文件"""
    full_dir = os.path.join(base_root, rel_dir) if rel_dir else base_root
    os.makedirs(full_dir, exist_ok=True)
    for rel_name, size in file_sizes.items():
        fpath = os.path.join(full_dir, rel_name)
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        with open(fpath, "wb") as fh:
            fh.write(b"x" * int(size))
    return full_dir


class TestComputeStorage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "library.db")
        self.media_root = os.path.join(self._tmp.name, "media")
        os.makedirs(self.media_root, exist_ok=True)
        _create_items_db(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_totals_media_types_platforms_and_months(self):
        # 1) douyin 视频，local_path 含 2026-01（优先于 created_at 的 2026-05）
        _make_sized_dir(
            self.media_root,
            "douyin/2026-01-10/v_one",
            {"video.mp4": 5000, "_thumb.jpg": 500},
        )
        _insert_item(
            self.db_path,
            platform="douyin",
            title="抖音一月视频",
            local_path="douyin/2026-01-10/v_one",
            media_type="video",
            created_at="2026-05-01 10:00:00",
        )

        # 2) xhs 图文，local_path 含 2026-01
        _make_sized_dir(
            self.media_root,
            "xhs/2026-01-22/img_note",
            {"01.jpg": 1200, "02.jpg": 800},
        )
        _insert_item(
            self.db_path,
            platform="xhs",
            title="小红书一月图文",
            local_path="xhs/2026-01-22/img_note",
            media_type="image",
            created_at="2026-01-22 18:00:00",
        )

        # 3) xhs 视频，local_path 不含日期，回退 created_at 解析出 2026-02
        _make_sized_dir(
            self.media_root,
            "xhs/custom_slug_vid",
            {"clip.mp4": 6000},
        )
        _insert_item(
            self.db_path,
            platform="xhs",
            title="小红书二月视频",
            local_path="xhs/custom_slug_vid",
            media_type="video",
            created_at="2026-02-14 09:30:00",
        )

        # 4) weibo 图文，local_path 与 created_at 均无有效月份 -> 按月分布中跳过，但计入总数与平台
        _make_sized_dir(
            self.media_root,
            "weibo/no_date_item",
            {"pic.webp": 1500},
        )
        _insert_item(
            self.db_path,
            platform="weibo",
            title="无月份微博图",
            local_path="weibo/no_date_item",
            media_type="image",
            created_at="",
        )

        res = storage.compute_storage(self.db_path, self.media_root)

        self.assertEqual(res["total_bytes"], 15000)
        self.assertEqual(res["item_count"], 4)
        self.assertEqual(res["cache_bytes"], 0)
        self.assertRegex(res["computed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        mt_map = {m["key"]: m for m in res["media_types"]}
        self.assertEqual(set(mt_map.keys()), {"video", "image"})
        self.assertEqual(mt_map["video"], {"key": "video", "count": 2, "bytes": 11500})
        self.assertEqual(mt_map["image"], {"key": "image", "count": 2, "bytes": 3500})

        # 平台按 bytes 降序：xhs(8000) > douyin(5500) > weibo(1500)
        self.assertEqual(
            res["platforms"],
            [
                {"platform": "xhs", "count": 2, "bytes": 8000},
                {"platform": "douyin", "count": 1, "bytes": 5500},
                {"platform": "weibo", "count": 1, "bytes": 1500},
            ],
        )

        # 按月：空月份已跳过，其余按 YYYY-MM 排序
        self.assertEqual(
            res["months"],
            [
                {"month": "2026-01", "count": 2, "bytes": 7500},
                {"month": "2026-02", "count": 1, "bytes": 6000},
            ],
        )

    def test_top_n_sorting_and_truncation(self):
        sizes = [300, 9000, 1200, 4500, 800]
        inserted_ids = []
        for idx, sz in enumerate(sizes):
            rel = f"douyin/2026-03-01/item_{idx}"
            _make_sized_dir(self.media_root, rel, {"file.mp4": sz})
            iid = _insert_item(
                self.db_path,
                platform="douyin",
                title=f"作品_{sz}",
                local_path=rel,
                media_type="video",
            )
            inserted_ids.append(iid)

        res = storage.compute_storage(self.db_path, self.media_root, top_n=3)
        self.assertEqual(len(res["top_items"]), 3)
        self.assertEqual([x["size_bytes"] for x in res["top_items"]], [9000, 4500, 1200])
        self.assertEqual(
            [x["id"] for x in res["top_items"]],
            [inserted_ids[1], inserted_ids[3], inserted_ids[2]],
        )
        for item in res["top_items"]:
            self.assertEqual(
                set(item.keys()),
                {"id", "title", "platform", "size_bytes", "local_path"},
            )

    def test_missing_invalid_and_permission_error_dirs_skipped(self):
        # 正常条目
        _make_sized_dir(self.media_root, "douyin/2026-04-01/good", {"ok.jpg": 2048})
        good_id = _insert_item(
            self.db_path,
            platform="douyin",
            title="正常条目",
            local_path="douyin/2026-04-01/good",
            media_type="image",
        )

        # 缺失目录与空路径
        _insert_item(
            self.db_path,
            platform="xhs",
            title="缺失目录条目",
            local_path="xhs/2026-04-01/not_exists",
            media_type="image",
        )
        _insert_item(
            self.db_path,
            platform="weibo",
            title="空路径条目",
            local_path="   ",
            media_type="image",
        )

        # 媒体根外真实存在的越界目录，必须被路径安全检查拦截跳过
        outside_dir = _make_sized_dir(self._tmp.name, "outside_secret", {"secret.bin": 9999})
        _insert_item(
            self.db_path,
            platform="X",
            title="相对越界条目",
            local_path="../outside_secret",
            media_type="image",
        )
        _insert_item(
            self.db_path,
            platform="X",
            title="绝对越界条目",
            local_path=outside_dir,
            media_type="image",
        )
        _insert_item(
            self.db_path,
            platform="douyin",
            title="指向媒体根本身",
            local_path=".",
            media_type="image",
        )

        # 模拟权限错误的目录（不依赖是否 root 运行）
        locked_dir = _make_sized_dir(self.media_root, "xhs/2026-04-01/locked", {"v.mp4": 4096})
        locked_real = os.path.realpath(locked_dir)
        _insert_item(
            self.db_path,
            platform="xhs",
            title="无权限目录条目",
            local_path="xhs/2026-04-01/locked",
            media_type="video",
        )

        real_scandir = os.scandir

        def _guarded_scandir(path):
            if os.path.realpath(path) == locked_real:
                raise PermissionError(13, "Permission denied", path)
            return real_scandir(path)

        with patch("storage.os.scandir", side_effect=_guarded_scandir):
            res = storage.compute_storage(self.db_path, self.media_root)

        self.assertEqual(res["item_count"], 1)
        self.assertEqual(res["total_bytes"], 2048)
        self.assertEqual([x["id"] for x in res["top_items"]], [good_id])
        self.assertEqual(res["platforms"], [{"platform": "douyin", "count": 1, "bytes": 2048}])

    def test_cache_dirs_counted_and_missing_cache_dir_zero(self):
        _make_sized_dir(self.media_root, "douyin/2026-01-01/one", {"a.jpg": 1000})
        _insert_item(
            self.db_path,
            platform="douyin",
            title="单图",
            local_path="douyin/2026-01-01/one",
            media_type="image",
        )

        compat_dir = _make_sized_dir(
            self._tmp.name,
            "compat_cache",
            {"c1.mp4": 3000, "nested/c2.mp4": 500},
        )
        avatars_dir = _make_sized_dir(self._tmp.name, "avatars", {"1.jpg": 400})
        missing_cache = os.path.join(self._tmp.name, "no_such_cache")

        # 显式传入多个缓存目录（含不存在目录）
        res = storage.compute_storage(
            self.db_path,
            self.media_root,
            cache_dirs=[compat_dir, avatars_dir, missing_cache],
        )
        self.assertEqual(res["total_bytes"], 1000)
        self.assertEqual(res["cache_bytes"], 3900)

        # 重复或父子包含的缓存目录不重复累计
        res_dedup = storage.compute_storage(
            self.db_path,
            self.media_root,
            cache_dirs=[compat_dir, os.path.join(compat_dir, "nested"), compat_dir],
        )
        self.assertEqual(res_dedup["cache_bytes"], 3500)

        # 仅不存在的缓存目录计为 0
        res_zero = storage.compute_storage(
            self.db_path,
            self.media_root,
            cache_dirs=[missing_cache],
        )
        self.assertEqual(res_zero["cache_bytes"], 0)

        # cache_dirs=None 默认扫描 DB 同目录 compat_cache
        res_default = storage.compute_storage(self.db_path, self.media_root)
        self.assertEqual(res_default["cache_bytes"], 3500)

    def test_readonly_and_absent_db_not_created(self):
        absent_db = os.path.join(self._tmp.name, "absent.db")
        res = storage.compute_storage(absent_db, self.media_root)
        self.assertEqual(res["total_bytes"], 0)
        self.assertEqual(res["item_count"], 0)
        self.assertFalse(os.path.exists(absent_db))


class TestStorageRoute(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "web_storage.db")
        self.media_root = os.path.join(self._tmp.name, "media")
        os.makedirs(self.media_root, exist_ok=True)

        patches = [
            patch.object(config, "DB_PATH", self.db_path),
            patch.object(config, "MEDIA_ROOT", self.media_root),
            patch.object(db, "DB_PATH", self.db_path),
            patch.object(utils, "MEDIA_ROOT", self.media_root),
            patch.object(sgj_app, "DB_PATH", self.db_path),
            patch.object(sgj_app, "MEDIA_ROOT", self.media_root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self._reset_cache()
        self.addCleanup(self._reset_cache)
        self.addCleanup(self._tmp.cleanup)

        db.init_db()
        db.migrate_db()
        self.client = sgj_app.app.test_client()

    def _reset_cache(self):
        with sgj_app._storage_cache_lock:
            sgj_app._storage_cache["key"] = None
            sgj_app._storage_cache["ts"] = 0.0
            sgj_app._storage_cache["data"] = None

    def test_storage_route_200_renders_data_and_stats_entry(self):
        # 空库状态 200
        r0 = self.client.get("/storage")
        self.assertEqual(r0.status_code, 200)
        html0 = r0.get_data(as_text=True)
        self.assertIn("存储统计", html0)
        self.assertIn("/storage?fresh=1", html0)
        self.assertIn("重新统计", html0)

        # 写入两条媒体 + compat_cache 文件后强制刷新
        _make_sized_dir(
            self.media_root,
            "douyin/2026-01-10/big_vid",
            {"v.mp4": 2 * 1024 * 1024},
        )
        id_vid = _insert_item(
            self.db_path,
            platform="douyin",
            title="高清抖音视频",
            local_path="douyin/2026-01-10/big_vid",
            media_type="video",
        )
        _make_sized_dir(
            self.media_root,
            "X/2026-02-05/tweet_pic",
            {"p.jpg": 512 * 1024},
        )
        id_img = _insert_item(
            self.db_path,
            platform="X",
            title="推文高清配图",
            local_path="X/2026-02-05/tweet_pic",
            media_type="image",
        )
        _make_sized_dir(
            self._tmp.name,
            "compat_cache",
            {"cached_h264.mp4": 1024 * 1024},
        )

        r1 = self.client.get("/storage?fresh=1")
        self.assertEqual(r1.status_code, 200)
        html1 = r1.get_data(as_text=True)
        self.assertIn("2.5 MB", html1)
        self.assertIn("1.0 MB", html1)
        self.assertIn("高清抖音视频", html1)
        self.assertIn("推文高清配图", html1)
        self.assertIn("推特", html1)
        self.assertIn("2026-01", html1)
        self.assertIn("2026-02", html1)
        self.assertIn(f'href="/item/{id_vid}"', html1)
        self.assertIn(f'href="/item/{id_img}"', html1)

        # /stats 页包含明显入口链接「存储统计 →」-> /storage
        r_stats = self.client.get("/stats")
        self.assertEqual(r_stats.status_code, 200)
        stats_html = r_stats.get_data(as_text=True)
        self.assertIn('href="/storage"', stats_html)
        self.assertIn('<a href="/storage">存储统计 →</a>', stats_html)

    def test_cache_hit_twice_no_recompute_and_fresh_recomputes(self):
        with patch.object(sgj_app, "compute_storage", wraps=storage.compute_storage) as spy:
            # 第 1 次访问：执行计算并写入缓存
            r1 = self.client.get("/storage")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(spy.call_count, 1)

            # 第 2 次访问：命中 600s 内存缓存，不重算
            r2 = self.client.get("/storage")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(spy.call_count, 1)

            # 新增条目后普通访问仍命中缓存
            _make_sized_dir(
                self.media_root,
                "xhs/2026-03-12/new_heavy",
                {"v.mp4": 3 * 1024 * 1024},
            )
            new_id = _insert_item(
                self.db_path,
                platform="xhs",
                title="新增大体积作品",
                local_path="xhs/2026-03-12/new_heavy",
                media_type="video",
            )
            r3 = self.client.get("/storage")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(spy.call_count, 1)
            self.assertNotIn("新增大体积作品", r3.get_data(as_text=True))

            # ?fresh=1 强制重算并刷新缓存
            r4 = self.client.get("/storage?fresh=1")
            self.assertEqual(r4.status_code, 200)
            self.assertEqual(spy.call_count, 2)
            html4 = r4.get_data(as_text=True)
            self.assertIn("新增大体积作品", html4)
            self.assertIn(f'href="/item/{new_id}"', html4)

            # 刷新后再次访问直接命中更新后的缓存
            r5 = self.client.get("/storage")
            self.assertEqual(r5.status_code, 200)
            self.assertEqual(spy.call_count, 2)
            self.assertIn("新增大体积作品", r5.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
