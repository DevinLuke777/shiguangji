#!/usr/bin/env python3
"""
拾光集 · 收藏健康检查中心单元测试
覆盖 health.compute_health 6 类异常/样例限流/健康库/只读保证，以及 /health 路由、缓存与 ?fresh=1。
"""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as sgj_app
import config
import db
import health
import utils


def _create_items_db(db_path: str, with_dedup_cols: bool = True) -> None:
    """在临时目录初始化 items 表"""
    con = sqlite3.connect(db_path)
    try:
        extra = ", content_key TEXT DEFAULT '', fingerprint TEXT DEFAULT ''" if with_dedup_cols else ""
        con.execute(
            f"""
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
                created_at TEXT DEFAULT (datetime('now','localtime'))
                {extra}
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
    content_key: str = "",
    fingerprint: str = "",
    original_url: str = "",
    with_dedup_cols: bool = True,
) -> int:
    con = sqlite3.connect(db_path)
    try:
        if with_dedup_cols:
            cur = con.execute(
                """
                INSERT INTO items
                (platform, title, local_path, cover_path, media_type, content_key, fingerprint, original_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    title,
                    local_path,
                    cover_path,
                    media_type,
                    content_key,
                    fingerprint,
                    original_url or None,
                ),
            )
        else:
            cur = con.execute(
                """
                INSERT INTO items
                (platform, title, local_path, cover_path, media_type, original_url)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (platform, title, local_path, cover_path, media_type, original_url or None),
            )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _make_media_dir(media_root: str, rel_path: str, filenames=()) -> str:
    full_dir = os.path.join(media_root, rel_path)
    os.makedirs(full_dir, exist_ok=True)
    for name in filenames:
        with open(os.path.join(full_dir, name), "wb") as fh:
            fh.write(b"fake-media-bytes")
    return full_dir


class TestComputeHealth(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "library.db")
        self.media_root = os.path.join(self._tmp.name, "media")
        os.makedirs(self.media_root, exist_ok=True)
        _create_items_db(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_healthy_library_has_no_issues(self):
        _make_media_dir(self.media_root, "douyin/2026-01-01/ok_img", ("01.jpg", "_thumb.jpg"))
        _make_media_dir(self.media_root, "xhs/2026-01-01/ok_vid", ("video.mp4", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="正常图文",
            local_path="douyin/2026-01-01/ok_img",
            cover_path="douyin/2026-01-01/ok_img/_thumb.jpg",
            content_key="dy:1001",
            fingerprint="v2:1:aaa111",
        )
        _insert_item(
            self.db_path,
            platform="xhs",
            title="正常视频",
            local_path="xhs/2026-01-01/ok_vid",
            cover_path="xhs/2026-01-01/ok_vid/_thumb.jpg",
            media_type="video",
            content_key="xhs:2002",
            fingerprint="v2:1:bbb222",
        )

        res = health.compute_health(self.db_path, self.media_root)
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["issue_total"], 0)
        self.assertRegex(res["computed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(len(res["categories"]), 6)
        for cat in res["categories"]:
            self.assertEqual(cat["count"], 0)
            self.assertEqual(cat["items"], [])

    def test_detects_all_six_issue_categories_and_samples(self):
        # 1) 完全正常条目
        _make_media_dir(self.media_root, "douyin/2026-01-01/good", ("01.jpg", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="正常条目",
            local_path="douyin/2026-01-01/good",
            cover_path="douyin/2026-01-01/good/_thumb.jpg",
            content_key="dy:good",
            fingerprint="v2:1:good",
        )

        # 2) 目录不存在 + 封面路径为空
        id_missing = _insert_item(
            self.db_path,
            platform="douyin",
            title="丢失目录条目",
            local_path="douyin/2026-01-01/missing_dir",
            cover_path="",
        )

        # 3) 目录无媒体（仅剩 _thumb.jpg，但封面文件存在）
        _make_media_dir(self.media_root, "xhs/2026-01-01/only_thumb", ("_thumb.jpg",))
        id_only_thumb = _insert_item(
            self.db_path,
            platform="xhs",
            title="仅缩略图条目",
            local_path="xhs/2026-01-01/only_thumb",
            cover_path="xhs/2026-01-01/only_thumb/_thumb.jpg",
        )

        # 4) 目录无媒体（空目录）+ 封面文件不存在
        _make_media_dir(self.media_root, "weibo/2026-01-01/empty_dir", ())
        id_empty_dir = _insert_item(
            self.db_path,
            platform="weibo",
            title="空目录且封面文件丢失",
            local_path="weibo/2026-01-01/empty_dir",
            cover_path="weibo/2026-01-01/empty_dir/missing_cover.jpg",
        )

        # 5) 媒体完好，仅 cover_path 为空
        _make_media_dir(self.media_root, "X/2026-01-01/no_cover", ("img.png",))
        id_no_cover = _insert_item(
            self.db_path,
            platform="X",
            title="无封面推特图",
            local_path="X/2026-01-01/no_cover",
            cover_path="",
        )

        # 6 & 7) 重复 content_key
        _make_media_dir(self.media_root, "xhs/2026-01-01/ck_a", ("a.jpg", "_thumb.jpg"))
        _make_media_dir(self.media_root, "xhs/2026-01-01/ck_b", ("b.jpg", "_thumb.jpg"))
        id_ck1 = _insert_item(
            self.db_path,
            platform="xhs",
            title="重复Key甲",
            local_path="xhs/2026-01-01/ck_a",
            cover_path="xhs/2026-01-01/ck_a/_thumb.jpg",
            content_key="xhs:dupkey123456",
            fingerprint="v2:1:ck1",
        )
        id_ck2 = _insert_item(
            self.db_path,
            platform="xhs",
            title="重复Key乙",
            local_path="xhs/2026-01-01/ck_b",
            cover_path="xhs/2026-01-01/ck_b/_thumb.jpg",
            content_key="xhs:dupkey123456",
            fingerprint="v2:1:ck2",
        )

        # 8 & 9) 重复 fingerprint
        _make_media_dir(self.media_root, "douyin/2026-01-01/fp_a", ("a.mp4", "_thumb.jpg"))
        _make_media_dir(self.media_root, "douyin/2026-01-01/fp_b", ("b.mp4", "_thumb.jpg"))
        id_fp1 = _insert_item(
            self.db_path,
            platform="douyin",
            title="重复指纹甲",
            local_path="douyin/2026-01-01/fp_a",
            cover_path="douyin/2026-01-01/fp_a/_thumb.jpg",
            media_type="video",
            content_key="dy:fp1",
            fingerprint="v2:1:samefingerprint999",
        )
        id_fp2 = _insert_item(
            self.db_path,
            platform="douyin",
            title="重复指纹乙",
            local_path="douyin/2026-01-01/fp_b",
            cover_path="douyin/2026-01-01/fp_b/_thumb.jpg",
            media_type="video",
            content_key="dy:fp2",
            fingerprint="v2:1:samefingerprint999",
        )

        # 10 & 11) 同目录多条目
        _make_media_dir(self.media_root, "douyin/2026-01-01/shared_dir", ("v.mp4", "_thumb.jpg"))
        id_sp1 = _insert_item(
            self.db_path,
            platform="douyin",
            title="同目录条目一",
            local_path="douyin/2026-01-01/shared_dir",
            cover_path="douyin/2026-01-01/shared_dir/_thumb.jpg",
            media_type="video",
            content_key="dy:sp1",
            fingerprint="v2:1:sp1",
        )
        id_sp2 = _insert_item(
            self.db_path,
            platform="douyin",
            title="同目录条目二",
            local_path="douyin/2026-01-01/shared_dir/",
            cover_path="douyin/2026-01-01/shared_dir/_thumb.jpg",
            media_type="video",
            content_key="dy:sp2",
            fingerprint="v2:1:sp2",
        )

        res = health.compute_health(self.db_path, self.media_root, limit=50)
        by_key = {c["key"]: c for c in res["categories"]}

        self.assertEqual(res["total"], 11)
        self.assertEqual(by_key["missing_dir"]["count"], 1)
        self.assertEqual([x["id"] for x in by_key["missing_dir"]["items"]], [id_missing])

        self.assertEqual(by_key["no_media"]["count"], 2)
        self.assertEqual([x["id"] for x in by_key["no_media"]["items"]], [id_only_thumb, id_empty_dir])

        self.assertEqual(by_key["missing_cover"]["count"], 3)
        self.assertEqual(
            [x["id"] for x in by_key["missing_cover"]["items"]],
            [id_missing, id_empty_dir, id_no_cover],
        )

        self.assertEqual(by_key["dup_content_key"]["count"], 2)
        self.assertEqual([x["id"] for x in by_key["dup_content_key"]["items"]], [id_ck1, id_ck2])

        self.assertEqual(by_key["dup_fingerprint"]["count"], 2)
        self.assertEqual([x["id"] for x in by_key["dup_fingerprint"]["items"]], [id_fp1, id_fp2])

        self.assertEqual(by_key["dup_local_path"]["count"], 2)
        self.assertEqual([x["id"] for x in by_key["dup_local_path"]["items"]], [id_sp1, id_sp2])

        self.assertEqual(res["issue_total"], 12)

        # 验证每条样例包含 id/title/platform/reason
        for cat in res["categories"]:
            for it in cat["items"]:
                self.assertIn("id", it)
                self.assertIn("title", it)
                self.assertIn("platform", it)
                self.assertTrue(it.get("reason"))

    def test_limit_caps_sample_list_only(self):
        for i in range(5):
            _insert_item(
                self.db_path,
                platform="douyin",
                title=f"缺失条目{i}",
                local_path=f"douyin/2026-01-01/nope_{i}",
                cover_path="",
            )
        res = health.compute_health(self.db_path, self.media_root, limit=2)
        by_key = {c["key"]: c for c in res["categories"]}
        self.assertEqual(by_key["missing_dir"]["count"], 5)
        self.assertEqual(len(by_key["missing_dir"]["items"]), 2)
        self.assertEqual(by_key["missing_cover"]["count"], 5)
        self.assertEqual(len(by_key["missing_cover"]["items"]), 2)
        self.assertEqual(res["issue_total"], 10)

    def test_legacy_schema_and_readonly_behavior(self):
        legacy_db = os.path.join(self._tmp.name, "legacy.db")
        _create_items_db(legacy_db, with_dedup_cols=False)
        _make_media_dir(self.media_root, "weibo/2026-01-01/old", ("p.jpg", "_thumb.jpg"))
        _insert_item(
            legacy_db,
            platform="weibo",
            title="旧库条目",
            local_path="weibo/2026-01-01/old",
            cover_path="weibo/2026-01-01/old/_thumb.jpg",
            with_dedup_cols=False,
        )
        size_before = os.path.getsize(legacy_db)
        res = health.compute_health(legacy_db, self.media_root)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["issue_total"], 0)
        self.assertEqual(os.path.getsize(legacy_db), size_before)

        # 不存在的 DB 不应被创建
        absent_db = os.path.join(self._tmp.name, "not_created.db")
        res_empty = health.compute_health(absent_db, self.media_root)
        self.assertEqual(res_empty["total"], 0)
        self.assertEqual(res_empty["issue_total"], 0)
        self.assertFalse(os.path.exists(absent_db))

    @unittest.skipIf(os.sep == "\\", "仅 POSIX 文件系统支持文件名含字面反斜杠")
    def test_literal_backslash_in_dir_and_cover_not_misreported(self):
        # Linux 文件名允许字面反斜杠（如转义残留 a\u002Fb、165\u002F88），不应误报 missing_dir/missing_cover
        rel_dir_1 = r"douyin/2026-01-01/a\u002Fb"
        cover_name_1 = r"_thumb\u002Fcover.jpg"
        _make_media_dir(self.media_root, rel_dir_1, ("01.jpg", cover_name_1))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="反斜杠目录与封面",
            local_path=rel_dir_1,
            cover_path=f"{rel_dir_1}/{cover_name_1}",
            content_key="dy:bs1",
            fingerprint="v2:1:bs1",
        )

        rel_dir_2 = r"xhs/2026-01-01/165\u002F88"
        cover_name_2 = r"165\u002F88.jpg"
        _make_media_dir(self.media_root, rel_dir_2, (cover_name_2,))
        _insert_item(
            self.db_path,
            platform="xhs",
            title="转义残留目录名",
            local_path=rel_dir_2,
            cover_path=f"{rel_dir_2}/{cover_name_2}",
            content_key="xhs:bs2",
            fingerprint="v2:1:bs2",
        )

        # 含真正斜杠的对应路径应独立归并，不与字面反斜杠目录误判为 dup_local_path
        rel_dir_slash = "douyin/2026-01-01/a/u002Fb"
        _make_media_dir(self.media_root, rel_dir_slash, ("02.jpg", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="普通斜杠子目录",
            local_path=rel_dir_slash,
            cover_path=f"{rel_dir_slash}/_thumb.jpg",
            content_key="dy:slash3",
            fingerprint="v2:1:slash3",
        )

        res = health.compute_health(self.db_path, self.media_root)
        by_key = {c["key"]: c for c in res["categories"]}
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["issue_total"], 0)
        self.assertEqual(by_key["missing_dir"]["count"], 0)
        self.assertEqual(by_key["no_media"]["count"], 0)
        self.assertEqual(by_key["missing_cover"]["count"], 0)
        self.assertEqual(by_key["dup_local_path"]["count"], 0)

        root_real = os.path.realpath(self.media_root)
        self.assertEqual(
            health._resolve_under_root(root_real, rel_dir_1),
            os.path.join(root_real, rel_dir_1),
        )
        self.assertEqual(health._normalize_rel_key(rel_dir_1, root_real), rel_dir_1)
        self.assertEqual(health._normalize_rel_key(f"{rel_dir_1}/", root_real), rel_dir_1)
        self.assertEqual(
            health._normalize_rel_key(os.path.join(root_real, rel_dir_1), root_real),
            rel_dir_1,
        )
        self.assertNotEqual(
            health._normalize_rel_key(rel_dir_1, root_real),
            health._normalize_rel_key(rel_dir_slash, root_real),
        )
        # 反斜杠目录名作为单级组件，随后两级 ../ 应越界被拦截
        self.assertIsNone(health._resolve_under_root(root_real, r"a\u002Fb/../../outside_secret"))

    @unittest.skipIf(os.sep == "\\", "仅 POSIX 文件系统支持目录/文件名末尾含空格")
    def test_trailing_space_in_dir_and_cover_not_misreported(self):
        # 目录名末尾带空格（如 "尾空格 "、"流量 "）及带尾空格封面路径不应误报 missing_dir/missing_cover
        rel_dir_1 = "douyin/2026-01-01/尾空格 "
        _make_media_dir(self.media_root, rel_dir_1, ("01.jpg", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="目录名尾带空格",
            local_path=rel_dir_1,
            cover_path=f"{rel_dir_1}/_thumb.jpg",
            content_key="dy:sp_trail_1",
            fingerprint="v2:1:sp_trail_1",
        )

        rel_dir_2 = "xhs/2026-01-01/流量 "
        cover_name_2 = "cover.jpg "
        cover_rel_2 = f"{rel_dir_2}/{cover_name_2}"
        _make_media_dir(self.media_root, rel_dir_2, ("01.jpg", cover_name_2))
        _insert_item(
            self.db_path,
            platform="xhs",
            title="目录与封面路径均带尾空格",
            local_path=rel_dir_2,
            cover_path=cover_rel_2,
            content_key="xhs:sp_trail_2",
            fingerprint="v2:1:sp_trail_2",
        )

        # 同名但无尾空格目录应独立归并，不与带尾空格目录误判为 dup_local_path
        rel_dir_no_space = "douyin/2026-01-01/尾空格"
        _make_media_dir(self.media_root, rel_dir_no_space, ("02.jpg", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="同名无尾空格目录",
            local_path=rel_dir_no_space,
            cover_path=f"{rel_dir_no_space}/_thumb.jpg",
            content_key="dy:sp_no_trail_3",
            fingerprint="v2:1:sp_no_trail_3",
        )

        res = health.compute_health(self.db_path, self.media_root)
        by_key = {c["key"]: c for c in res["categories"]}
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["issue_total"], 0)
        self.assertEqual(by_key["missing_dir"]["count"], 0)
        self.assertEqual(by_key["no_media"]["count"], 0)
        self.assertEqual(by_key["missing_cover"]["count"], 0)
        self.assertEqual(by_key["dup_local_path"]["count"], 0)

        root_real = os.path.realpath(self.media_root)
        self.assertEqual(
            health._resolve_under_root(root_real, rel_dir_1),
            os.path.join(root_real, rel_dir_1),
        )
        self.assertEqual(
            health._resolve_under_root(root_real, cover_rel_2),
            os.path.join(root_real, rel_dir_2, cover_name_2),
        )
        self.assertEqual(health._normalize_rel_key(rel_dir_1, root_real), rel_dir_1)
        self.assertEqual(health._normalize_rel_key(f"{rel_dir_1}/", root_real), rel_dir_1)
        self.assertEqual(
            health._normalize_rel_key(os.path.join(root_real, rel_dir_1), root_real),
            rel_dir_1,
        )
        self.assertNotEqual(
            health._normalize_rel_key(rel_dir_1, root_real),
            health._normalize_rel_key(rel_dir_no_space, root_real),
        )
        self.assertIsNone(health._resolve_under_root(root_real, "   "))
        self.assertEqual(health._normalize_rel_key("   ", root_real), "")

        # 含尾空格的越界路径与根外绝对路径仍须被拦截，纯空白路径仍判空，缺失展示去首尾空白
        outside_space_dir = os.path.join(self._tmp.name, "outside_space ")
        os.makedirs(outside_space_dir, exist_ok=True)
        for name in ("01.jpg", "cover.jpg "):
            with open(os.path.join(outside_space_dir, name), "wb") as fh:
                fh.write(b"outside-space-bytes")

        for bad_path in (
            "../outside_space ",
            "尾空格 /../../outside_space ",
            "douyin/尾空格 /../../../outside_space ",
            outside_space_dir,
            os.path.join(outside_space_dir, "cover.jpg "),
        ):
            self.assertIsNone(health._resolve_under_root(root_real, bad_path))

        id_trav_rel = _insert_item(
            self.db_path,
            platform="douyin",
            title="尾空格相对路径越界",
            local_path="尾空格 /../../outside_space ",
            cover_path="尾空格 /../../outside_space /cover.jpg ",
        )
        id_trav_abs = _insert_item(
            self.db_path,
            platform="xhs",
            title="尾空格根外绝对路径越界",
            local_path=outside_space_dir,
            cover_path=os.path.join(outside_space_dir, "cover.jpg "),
        )
        id_blank = _insert_item(
            self.db_path,
            platform="weibo",
            title="纯空白路径",
            local_path="   ",
            cover_path="   ",
        )
        id_absent_space = _insert_item(
            self.db_path,
            platform="X",
            title="确实不存在的尾空格路径",
            local_path="douyin/2026-01-01/缺失尾空格 ",
            cover_path="douyin/2026-01-01/缺失尾空格 /missing.jpg ",
        )

        res2 = health.compute_health(self.db_path, self.media_root)
        by_key2 = {c["key"]: c for c in res2["categories"]}
        expected_ids = [id_trav_rel, id_trav_abs, id_blank, id_absent_space]

        self.assertEqual(res2["total"], 7)
        self.assertEqual(by_key2["no_media"]["count"], 0)
        self.assertEqual(by_key2["dup_local_path"]["count"], 0)

        self.assertEqual(by_key2["missing_dir"]["count"], 4)
        self.assertEqual([x["id"] for x in by_key2["missing_dir"]["items"]], expected_ids)
        self.assertEqual(
            [x["reason"] for x in by_key2["missing_dir"]["items"]],
            [
                "目录路径非法或越界",
                "目录路径非法或越界",
                "本地路径为空",
                "不存在: douyin/2026-01-01/缺失尾空格",
            ],
        )

        self.assertEqual(by_key2["missing_cover"]["count"], 4)
        self.assertEqual([x["id"] for x in by_key2["missing_cover"]["items"]], expected_ids)
        self.assertEqual(
            [x["reason"] for x in by_key2["missing_cover"]["items"]],
            [
                "封面路径非法或越界",
                "封面路径非法或越界",
                "封面路径为空",
                "文件不存在: missing.jpg",
            ],
        )

    def test_parent_traversal_and_out_of_root_paths_blocked(self):
        # 即使 media_root 外部真实存在目标目录与封面文件，../ 及越界路径也必须拦截
        outside_dir = os.path.join(self._tmp.name, "outside_secret")
        os.makedirs(outside_dir, exist_ok=True)
        for name in ("01.jpg", "cover.jpg"):
            with open(os.path.join(outside_dir, name), "wb") as fh:
                fh.write(b"outside-bytes")

        sibling_dir = os.path.join(self._tmp.name, "media_outside")
        os.makedirs(sibling_dir, exist_ok=True)
        for name in ("01.jpg", "cover.jpg"):
            with open(os.path.join(sibling_dir, name), "wb") as fh:
                fh.write(b"sibling-bytes")

        id_dotdot = _insert_item(
            self.db_path,
            platform="douyin",
            title="上级目录越界",
            local_path="../outside_secret",
            cover_path="../outside_secret/cover.jpg",
        )
        id_nested = _insert_item(
            self.db_path,
            platform="xhs",
            title="嵌套回退越界",
            local_path="douyin/../../outside_secret",
            cover_path="douyin/../../outside_secret/cover.jpg",
        )
        id_sibling = _insert_item(
            self.db_path,
            platform="weibo",
            title="同前缀兄弟目录越界",
            local_path="../media_outside",
            cover_path="../media_outside/cover.jpg",
        )
        id_abs = _insert_item(
            self.db_path,
            platform="X",
            title="绝对路径越界",
            local_path=outside_dir,
            cover_path=os.path.join(outside_dir, "cover.jpg"),
        )
        id_root_self = _insert_item(
            self.db_path,
            platform="douyin",
            title="指向根目录本身",
            local_path=".",
            cover_path="..",
        )

        res = health.compute_health(self.db_path, self.media_root)
        by_key = {c["key"]: c for c in res["categories"]}
        expected_ids = [id_dotdot, id_nested, id_sibling, id_abs, id_root_self]

        self.assertEqual(res["total"], 5)
        self.assertEqual(by_key["no_media"]["count"], 0)
        self.assertEqual(by_key["missing_dir"]["count"], 5)
        self.assertEqual([x["id"] for x in by_key["missing_dir"]["items"]], expected_ids)
        for item in by_key["missing_dir"]["items"]:
            self.assertEqual(item["reason"], "目录路径非法或越界")

        self.assertEqual(by_key["missing_cover"]["count"], 5)
        self.assertEqual([x["id"] for x in by_key["missing_cover"]["items"]], expected_ids)
        for item in by_key["missing_cover"]["items"]:
            self.assertEqual(item["reason"], "封面路径非法或越界")

        root_real = os.path.realpath(self.media_root)
        for bad_path in (
            "../outside_secret",
            "douyin/../../outside_secret",
            "../media_outside",
            outside_dir,
            root_real,
            ".",
            "..",
        ):
            self.assertIsNone(health._resolve_under_root(root_real, bad_path))


class TestHealthRoute(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "web_health.db")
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
        with sgj_app._health_cache_lock:
            sgj_app._health_cache["key"] = None
            sgj_app._health_cache["ts"] = 0.0
            sgj_app._health_cache["data"] = None

    def test_health_route_200_and_empty_healthy_state(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('class="no-result">还没有收藏', html)
        self.assertIn("/health?fresh=1", html)
        self.assertIn("重新检查", html)

        # 入库一条完全健康的条目后，?fresh=1 仍显示健康
        _make_media_dir(self.media_root, "douyin/2026-01-01/ok", ("1.jpg", "_thumb.jpg"))
        _insert_item(
            self.db_path,
            platform="douyin",
            title="完全健康条目",
            local_path="douyin/2026-01-01/ok",
            cover_path="douyin/2026-01-01/ok/_thumb.jpg",
        )
        resp2 = self.client.get("/health?fresh=1")
        self.assertEqual(resp2.status_code, 200)
        html2 = resp2.get_data(as_text=True)
        self.assertIn("已检查 1 条收藏，未发现问题", html2)
        self.assertNotIn("完全健康条目", html2)

    def test_health_route_renders_issue_items_and_links(self):
        id1 = _insert_item(
            self.db_path,
            platform="xhs",
            title="目录缺失笔记",
            local_path="xhs/2026-01-01/gone",
            cover_path="",
        )
        _make_media_dir(self.media_root, "X/2026-01-01/pic_only", ("a.jpg",))
        id2 = _insert_item(
            self.db_path,
            platform="X",
            title="缺封面推文",
            local_path="X/2026-01-01/pic_only",
            cover_path="",
        )

        resp = self.client.get("/health?fresh=1")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn("未发现问题", html)
        self.assertIn("目录缺失笔记", html)
        self.assertIn("缺封面推文", html)
        self.assertIn("推特", html)
        self.assertIn(f'href="/item/{id1}"', html)
        self.assertIn(f'href="/item/{id2}"', html)
        self.assertIn("/health?fresh=1", html)

    def test_cache_hit_and_fresh_recompute(self):
        with patch.object(sgj_app, "compute_health", wraps=health.compute_health) as spy:
            # 首次请求：触发计算
            r1 = self.client.get("/health")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(spy.call_count, 1)
            self.assertIn('class="no-result">还没有收藏', r1.get_data(as_text=True))

            # 立即第二次请求：命中 120 秒内存缓存，不重算
            r2 = self.client.get("/health")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(spy.call_count, 1)

            # 新增一条异常记录，普通 GET /health 仍命中缓存
            bad_id = _insert_item(
                self.db_path,
                platform="douyin",
                title="新出现的异常条目",
                local_path="douyin/2026-01-01/absent",
                cover_path="",
            )
            r3 = self.client.get("/health")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(spy.call_count, 1)
            self.assertIn('class="no-result">还没有收藏', r3.get_data(as_text=True))

            # 带 ?fresh=1 强制重算，立刻看到新异常
            r4 = self.client.get("/health?fresh=1")
            self.assertEqual(r4.status_code, 200)
            self.assertEqual(spy.call_count, 2)
            html4 = r4.get_data(as_text=True)
            self.assertIn("新出现的异常条目", html4)
            self.assertIn(f'href="/item/{bad_id}"', html4)

            # fresh 重算后结果写入缓存，再次 GET /health 不再重算
            r5 = self.client.get("/health")
            self.assertEqual(r5.status_code, 200)
            self.assertEqual(spy.call_count, 2)
            self.assertIn("新出现的异常条目", r5.get_data(as_text=True))

    def test_index_and_stats_contain_health_links(self):
        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        idx_html = r_idx.get_data(as_text=True)
        self.assertIn('href="/health"', idx_html)
        self.assertRegex(idx_html, r'<a[^>]*href="/health"[^>]*aria-label="收藏健康检查"[^>]*>\s*'
                                   r'<svg\b[^>]*>\s*<path d="[^"]+"\s*/>\s*</svg>\s*</a>')
        self.assertIn('href="/random"', idx_html)
        self.assertIn("特别收藏", idx_html)

        r_stats = self.client.get("/stats")
        self.assertEqual(r_stats.status_code, 200)
        stats_html = r_stats.get_data(as_text=True)
        self.assertIn('href="/health"', stats_html)
        self.assertIn('<a href="/health">健康检查 →</a>', stats_html)


if __name__ == "__main__":
    unittest.main()
