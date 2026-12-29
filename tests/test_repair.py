#!/usr/bin/env python3
"""
repair_missing.py 纯函数与隔离流程单元测试（不联网、不触碰真实数据库或生产目录）。
"""
import os
import sqlite3
import tempfile
import unittest

import repair_missing as rm


def _create_temp_db(db_path: str, rows) -> None:
    conn = sqlite3.connect(db_path)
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
                created_at TEXT DEFAULT '',
                src_tag TEXT DEFAULT '',
                wm_flag TEXT DEFAULT '',
                fingerprint TEXT DEFAULT '',
                content_key TEXT DEFAULT ''
            )
            """
        )
        for row in rows:
            conn.execute(
                """
                INSERT INTO items
                (id, platform, title, author_name, original_url, local_path, cover_path, fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        conn.commit()
    finally:
        conn.close()


def _read_db_rows(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, platform, title, author_name, original_url, local_path, cover_path, fingerprint "
            "FROM items ORDER BY id"
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}
    finally:
        conn.close()


class TestArchivePermissions(unittest.TestCase):
    def test_no_account_required(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'video.mp4')
            with open(path, 'wb') as f:
                f.write(b'video')
            os.chmod(path, 0o600)
            with (patch('pwd.getpwnam', side_effect=KeyError) as user,
                  patch('grp.getgrnam', side_effect=KeyError) as group,
                  patch.object(os, 'lchown') as chown):
                rm._fix_douyin_permissions(root, owner='', group='')
                rm._fix_single_entry_best_effort(path, is_dir=False, owner='', group='')
            user.assert_not_called()
            group.assert_not_called()
            chown.assert_not_called()
            self.assertEqual(os.stat(path).st_mode & 0o660, 0o660)


class TestBuildStagingEnv(unittest.TestCase):
    def test_overrides_and_preserves_without_mutating_base(self):
        base = {
            "PATH": "/usr/bin",
            "MEDIA_ROOT": "/prod/media",
            "LOG_DIR": "/prod/logs",
            "QUEUE_FILE": "/prod/media/_queue.json",
            "XHS_COOKIE_FILE": "/etc/xhs.cookie",
            "WEIBO_PROXY_URL": "http://127.0.0.1:1234",
            "TMPDIR": "/custom/tmp",
        }
        snapshot = dict(base)
        env = rm._build_staging_env(base, "/stage/item_1/media", "/stage/item_1/logs")

        self.assertEqual(base, snapshot)
        self.assertEqual(env["MEDIA_ROOT"], "/stage/item_1/media")
        self.assertEqual(env["LOG_DIR"], "/stage/item_1/logs")
        self.assertEqual(
            env["QUEUE_FILE"],
            os.path.join("/stage/item_1/media", "_queue.json"),
        )
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["XHS_COOKIE_FILE"], "/etc/xhs.cookie")
        self.assertEqual(env["WEIBO_PROXY_URL"], "http://127.0.0.1:1234")
        self.assertEqual(env["TMPDIR"], "/custom/tmp")
        self.assertEqual(env["PYTHONUNBUFFERED"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_optional_tmp_dir_override(self):
        env = rm._build_staging_env(
            {"PATH": "/bin"},
            "/stage/m",
            "/stage/l",
            tmp_dir="/stage/tmp",
        )
        self.assertEqual(env["TMPDIR"], "/stage/tmp")

    def test_empty_required_args_raise(self):
        with self.assertRaises(ValueError):
            rm._build_staging_env({}, "", "/stage/l")
        with self.assertRaises(ValueError):
            rm._build_staging_env({}, "/stage/m", "")


class TestChooseCover(unittest.TestCase):
    def test_prefers_thumb_over_images(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "a_1.jpg"), "wb") as f:
                f.write(b"img")
            with open(os.path.join(td, "_thumb.jpg"), "wb") as f:
                f.write(b"thumb")
            cov = rm._choose_cover(td, "抖音/2026-12-26/作品A")
            self.assertEqual(cov, "抖音/2026-12-26/作品A/_thumb.jpg")

    def test_falls_back_to_first_sorted_image(self):
        with tempfile.TemporaryDirectory() as td:
            for name in (".hidden.jpg", "_aux.png", "video.mp4", "b.webp", "a.PNG"):
                with open(os.path.join(td, name), "wb") as f:
                    f.write(b"data")
            os.mkdir(os.path.join(td, "00_dir.jpg"))
            cov = rm._choose_cover(td, "小红书\\2026-12-26\\图集/")
            self.assertEqual(cov, "小红书/2026-12-26/图集/a.PNG")

    def test_returns_empty_when_only_video_or_empty_or_missing(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "only.mp4"), "wb") as f:
                f.write(b"mp4")
            self.assertEqual(rm._choose_cover(td, "抖音/2026-12-26/视频"), "")
            empty_dir = os.path.join(td, "empty")
            os.mkdir(empty_dir)
            self.assertEqual(rm._choose_cover(empty_dir, "抖音/2026-12-26/空"), "")
            self.assertEqual(
                rm._choose_cover(os.path.join(td, "missing"), "抖音/2026-12-26/无"),
                "",
            )


class TestUniqueDest(unittest.TestCase):
    def test_no_collision_returns_original_rel(self):
        with tempfile.TemporaryDirectory() as root:
            rel, full = rm._unique_dest(root, "小红书/2026-12-26/笔记A")
            self.assertEqual(rel, "小红书/2026-12-26/笔记A")
            self.assertEqual(
                full,
                os.path.join(os.path.realpath(root), "小红书", "2026-12-26", "笔记A"),
            )

    def test_collision_appends_sibling_repair_suffix(self):
        with tempfile.TemporaryDirectory() as root:
            base = os.path.join(root, "小红书", "2026-12-26")
            os.makedirs(os.path.join(base, "同名笔记"))
            # 模拟已有 _repair1 目录、_repair2 普通文件、_repair3 悬空外部软链
            os.makedirs(os.path.join(base, "同名笔记_repair1"))
            with open(os.path.join(base, "同名笔记_repair2"), "wb") as f:
                f.write(b"x")
            os.symlink("/nonexistent_outside_target", os.path.join(base, "同名笔记_repair3"))

            rel, full = rm._unique_dest(root, "小红书\\2026-12-26\\同名笔记/")
            self.assertEqual(rel, "小红书/2026-12-26/同名笔记_repair4")
            self.assertEqual(os.path.dirname(full), os.path.realpath(base))
            self.assertEqual(os.path.basename(full), "同名笔记_repair4")

    def test_respects_reserved_set(self):
        with tempfile.TemporaryDirectory() as root:
            rel, _ = rm._unique_dest(
                root,
                "小红书/2026-12-26/笔记",
                reserved={"小红书/2026-12-26/笔记", "小红书/2026-12-26/笔记_repair1"},
            )
            self.assertEqual(rel, "小红书/2026-12-26/笔记_repair2")

    def test_rejects_traversal_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as root:
            for bad in ("", "/etc/passwd", "../escape", "a/../b", ".", "C:/temp/a"):
                with self.assertRaises(ValueError):
                    rm._unique_dest(root, bad)


class TestPureHelpers(unittest.TestCase):
    def test_parse_ids(self):
        self.assertEqual(rm._parse_ids("7305,8346,8348"), [7305, 8346, 8348])
        self.assertEqual(rm._parse_ids(" 7261 , 7296 , 7261 "), [7261, 7296])
        for bad in ("", "  ", "1,,2", "1,abc", "0", "-5", "1,"):
            with self.assertRaises(ValueError):
                rm._parse_ids(bad)

    def test_normalize_platform(self):
        self.assertEqual(rm._normalize_platform("抖音"), "douyin")
        self.assertEqual(rm._normalize_platform("douyin"), "douyin")
        self.assertEqual(rm._normalize_platform("小红书"), "xiaohongshu")
        self.assertEqual(rm._normalize_platform("XHS"), "xiaohongshu")
        self.assertEqual(rm._normalize_platform("微博"), "weibo")
        self.assertEqual(rm._normalize_platform("X"), "x")
        self.assertEqual(rm._normalize_platform("Twitter"), "x")
        self.assertEqual(rm._normalize_platform("TikTok"), "tiktok")
        with self.assertRaises(ValueError):
            rm._normalize_platform("未知平台")
        with self.assertRaises(ValueError):
            rm._normalize_platform("")

    def test_find_media_files(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "_thumb.jpg"), "wb") as f:
                f.write(b"thumb")
            with open(os.path.join(td, ".hidden.mp4"), "wb") as f:
                f.write(b"hidden")
            with open(os.path.join(td, "empty.mp4"), "wb") as f:
                pass
            with open(os.path.join(td, "note.txt"), "wb") as f:
                f.write(b"text")
            with open(os.path.join(td, "clip.mp4"), "wb") as f:
                f.write(b"video-bytes")
            with open(os.path.join(td, "pic_1.JPG"), "wb") as f:
                f.write(b"img-bytes")
            self.assertEqual(rm._find_media_files(td), ["clip.mp4", "pic_1.JPG"])

    def test_parse_download_json(self):
        stdout = (
            "[2026-12-26 10:00:00] INFO [shiguangji] 日志行\n"
            '{"ok": true, "rel": "抖音/2026-12-26/测试", "title": "测试", "author": "作者A"}\n'
            "\n"
        )
        parsed = rm._parse_download_json(stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["rel"], "抖音/2026-12-26/测试")
        self.assertEqual(parsed["author"], "作者A")

        fail_data = rm._parse_download_json('{"ok": false, "error": "timeout"}\n')
        self.assertFalse(fail_data["ok"])
        self.assertEqual(fail_data["error"], "timeout")

        for bad in ("", "   \n", "plain text\n", "[1, 2]\n", '{"rel": "a"}\n'):
            with self.assertRaises(ValueError):
                rm._parse_download_json(bad)

    def test_build_update_fields_author_backfill_rules(self):
        # 原 author_name 为空且拿到有效作者 -> 补上
        f1 = rm._build_update_fields(
            existing_author="",
            new_rel="小红书/2026-12-26/笔记",
            cover_path="小红书/2026-12-26/笔记/_thumb.jpg",
            fingerprint="v2:1:abc",
            downloaded_author=" 真实作者 ",
        )
        self.assertEqual(
            f1,
            {
                "local_path": "小红书/2026-12-26/笔记",
                "cover_path": "小红书/2026-12-26/笔记/_thumb.jpg",
                "fingerprint": "v2:1:abc",
                "author_name": "真实作者",
            },
        )

        # 原 author_name 非空 -> 不覆盖
        f2 = rm._build_update_fields(
            existing_author="旧作者",
            new_rel="抖音/2026-12-26/视频",
            cover_path="",
            fingerprint="",
            downloaded_author="新作者",
        )
        self.assertNotIn("author_name", f2)
        self.assertEqual(f2["cover_path"], "")
        self.assertEqual(f2["fingerprint"], "")

        # 占位作者 -> 不回填
        for placeholder in ("", None, "   ", "未知作者", "小红书用户", "微博用户", "TikTok用户"):
            f3 = rm._build_update_fields(
                existing_author=None,
                new_rel="抖音/2026-12-26/视频",
                cover_path="",
                fingerprint="",
                downloaded_author=placeholder,
            )
            self.assertNotIn("author_name", f3)

    def test_validate_staging_vs_media(self):
        with tempfile.TemporaryDirectory() as td:
            prod = os.path.join(td, "prod")
            stage = os.path.join(td, "stage")
            nested = os.path.join(prod, "stage")
            os.makedirs(nested)
            os.makedirs(stage)

            rm._validate_staging_vs_media(stage, prod)
            with self.assertRaises(ValueError):
                rm._validate_staging_vs_media(prod, prod)
            with self.assertRaises(ValueError):
                rm._validate_staging_vs_media(nested, prod)
            with self.assertRaises(ValueError):
                rm._validate_staging_vs_media(td, prod)

    def test_resolve_media_root_priority(self):
        self.assertEqual(
            rm._resolve_media_root("/cli/root", env={"MEDIA_ROOT": "/env/root"}),
            os.path.abspath("/cli/root"),
        )
        self.assertEqual(
            rm._resolve_media_root(None, env={"MEDIA_ROOT": "/env/root"}),
            os.path.abspath("/env/root"),
        )
        self.assertEqual(
            rm._resolve_media_root(None, env={}),
            os.path.abspath(rm.config.MEDIA_ROOT),
        )

    def test_argparse_defaults_and_internal_download_mode(self):
        parser = rm.build_parser()
        args = parser.parse_args(["--ids", "7305,8346"])
        self.assertEqual(args.ids, "7305,8346")
        self.assertFalse(args.apply)
        self.assertEqual(args.sleep, 4.0)
        self.assertIsNone(args._download)

        dl_args = parser.parse_args(["--_download", "抖音", "https://v.douyin.com/abc/"])
        self.assertIsNone(dl_args.ids)
        self.assertEqual(dl_args._download, ["抖音", "https://v.douyin.com/abc/"])


class TestRepairWorkflowIsolated(unittest.TestCase):
    def test_dry_run_does_not_touch_prod_or_db(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "test.db")
            media_root = os.path.join(td, "prod_media")
            staging_root = os.path.join(td, "staging")
            os.makedirs(media_root)
            os.makedirs(staging_root)

            _create_temp_db(
                db_path,
                [
                    (7305, "抖音", "旧标题", "", "https://v.douyin.com/a/", "抖音/2026-01-01/缺失", "", ""),
                ],
            )
            before_db = _read_db_rows(db_path)

            def fake_downloader(platform, url, item_media_root, log_dir):
                rel = "抖音/2026-12-26/新视频"
                out_dir = os.path.join(item_media_root, rel)
                os.makedirs(out_dir, exist_ok=True)
                with open(os.path.join(out_dir, "新视频.mp4"), "wb") as f:
                    f.write(b"fake-mp4-data")
                with open(os.path.join(out_dir, "_thumb.jpg"), "wb") as f:
                    f.write(b"fake-thumb")
                return {
                    "ok": True,
                    "rel": rel,
                    "title": "新视频",
                    "platform": platform,
                    "author": "抖音作者",
                    "warnings": [],
                }

            sleeps = []
            results = rm.repair_items(
                [7305],
                db_path=db_path,
                media_root=media_root,
                staging_root=staging_root,
                apply=False,
                sleep_sec=4,
                downloader_fn=fake_downloader,
                fingerprint_fn=lambda d, _log: "v2:1:deadbeef",
                sleep_fn=sleeps.append,
            )

            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertFalse(results[0].applied)
            self.assertEqual(results[0].new_path, "抖音/2026-12-26/新视频")
            self.assertEqual(results[0].cover_path, "抖音/2026-12-26/新视频/_thumb.jpg")
            self.assertEqual(results[0].author_added, "抖音作者")
            self.assertTrue(os.path.isdir(results[0].staged_dir))
            # 生产目录和数据库均未被修改
            self.assertEqual(os.listdir(media_root), [])
            self.assertEqual(_read_db_rows(db_path), before_db)
            self.assertEqual(sleeps, [])

    def test_apply_handles_shared_collision_preserves_other_rows_and_continues_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "test.db")
            media_root = os.path.join(td, "prod_media")
            staging_root = os.path.join(td, "staging")
            os.makedirs(staging_root)

            # 现有旧共享目录（必须保留，绝不能删除）
            old_shared = os.path.join(media_root, "小红书", "2026-05-01", "共享目录")
            os.makedirs(old_shared)
            with open(os.path.join(old_shared, "old.mp4"), "wb") as f:
                f.write(b"existing-old-file")

            _create_temp_db(
                db_path,
                [
                    (7261, "小红书", "笔记1", "", "https://xhslink.com/1", "小红书/2026-05-01/共享目录", "", ""),
                    (7296, "小红书", "笔记2", "已有作者", "https://xhslink.com/2", "小红书/2026-05-01/共享目录", "", ""),
                    (8346, "抖音", "会失败", "", "https://v.douyin.com/fail/", "抖音/2026-01-01/坏", "", ""),
                    (9999, "抖音", "无关条目", "别动我", "https://v.douyin.com/other/", "抖音/2026-01-01/正常", "old_cov", "old_fp"),
                ],
            )

            def fake_downloader(platform, url, item_media_root, log_dir):
                if "fail" in url:
                    raise RuntimeError("模拟网络超时")
                # 两条小红书故意返回同名 rel，验证 _unique_dest 冲突改名
                rel = "小红书/2026-12-26/同标题"
                out_dir = os.path.join(item_media_root, rel)
                os.makedirs(out_dir, exist_ok=True)
                if url.endswith("/1"):
                    with open(os.path.join(out_dir, "同标题.mp4"), "wb") as f:
                        f.write(b"video-7261")
                    with open(os.path.join(out_dir, "_thumb.jpg"), "wb") as f:
                        f.write(b"thumb-7261")
                    return {"ok": True, "rel": rel, "title": "同标题", "platform": "小红书", "author": "新补作者"}
                with open(os.path.join(out_dir, "同标题_1.png"), "wb") as f:
                    f.write(b"image-7296")
                return {"ok": True, "rel": rel, "title": "同标题", "platform": "小红书", "author": "不应覆盖"}

            def fake_fp(d, _log):
                return f"v2:1:{os.path.basename(d)}"

            sleeps = []
            results = rm.repair_items(
                [7261, 8346, 7296, 40404],
                db_path=db_path,
                media_root=media_root,
                staging_root=staging_root,
                apply=True,
                sleep_sec=2.5,
                downloader_fn=fake_downloader,
                fingerprint_fn=fake_fp,
                sleep_fn=sleeps.append,
            )

            by_id = {r.item_id: r for r in results}
            self.assertTrue(by_id[7261].ok and by_id[7261].applied)
            self.assertFalse(by_id[8346].ok)
            self.assertIn("模拟网络超时", by_id[8346].error)
            self.assertTrue(by_id[7296].ok and by_id[7296].applied)
            self.assertFalse(by_id[40404].ok)
            self.assertIn("不存在", by_id[40404].error)

            # 7261 与 7296 各自获得独立目录且互不覆盖
            self.assertEqual(by_id[7261].new_path, "小红书/2026-12-26/同标题")
            self.assertEqual(by_id[7296].new_path, "小红书/2026-12-26/同标题_repair1")
            self.assertTrue(
                os.path.isfile(os.path.join(media_root, "小红书", "2026-12-26", "同标题", "同标题.mp4"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(media_root, "小红书", "2026-12-26", "同标题_repair1", "同标题_1.png"))
            )

            rows = _read_db_rows(db_path)
            self.assertEqual(rows[7261]["local_path"], "小红书/2026-12-26/同标题")
            self.assertEqual(rows[7261]["cover_path"], "小红书/2026-12-26/同标题/_thumb.jpg")
            self.assertEqual(rows[7261]["fingerprint"], "v2:1:同标题")
            self.assertEqual(rows[7261]["author_name"], "新补作者")

            self.assertEqual(rows[7296]["local_path"], "小红书/2026-12-26/同标题_repair1")
            self.assertEqual(rows[7296]["cover_path"], "小红书/2026-12-26/同标题_repair1/同标题_1.png")
            self.assertEqual(rows[7296]["fingerprint"], "v2:1:同标题_repair1")
            self.assertEqual(rows[7296]["author_name"], "已有作者")

            # 失败条目和无关条目 DB 未被篡改
            self.assertEqual(rows[8346]["local_path"], "抖音/2026-01-01/坏")
            self.assertEqual(rows[9999]["local_path"], "抖音/2026-01-01/正常")
            self.assertEqual(rows[9999]["cover_path"], "old_cov")
            self.assertEqual(rows[9999]["fingerprint"], "old_fp")
            self.assertEqual(rows[9999]["author_name"], "别动我")

            # 原有共享目录与文件绝对未被删除
            self.assertTrue(os.path.isfile(os.path.join(old_shared, "old.mp4")))
            # 只有发起过下载且后续还有条目时才 sleep（7261, 8346, 7296 后各一次，40404 为末条不 sleep）
            self.assertEqual(sleeps, [2.5, 2.5, 2.5])

            # 验证简报表格渲染不抛异常且包含所有 ID
            report = rm._format_result_table(results, True, db_path, media_root, staging_root)
            for iid in ("7261", "8346", "7296", "40404"):
                self.assertIn(iid, report)

    def test_empty_staged_dir_fails_without_modifying_prod(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "test.db")
            media_root = os.path.join(td, "prod_media")
            staging_root = os.path.join(td, "staging")
            os.makedirs(media_root)
            os.makedirs(staging_root)

            _create_temp_db(
                db_path,
                [
                    (8348, "抖音", "空目录", "", "https://v.douyin.com/empty/", "抖音/2026-01-01/旧", "", ""),
                ],
            )

            def empty_downloader(platform, url, item_media_root, log_dir):
                rel = "抖音/2026-12-26/只有缩略图"
                out_dir = os.path.join(item_media_root, rel)
                os.makedirs(out_dir, exist_ok=True)
                # 仅写 _thumb.jpg，没有真实媒体文件
                with open(os.path.join(out_dir, "_thumb.jpg"), "wb") as f:
                    f.write(b"thumb-only")
                return {"ok": True, "rel": rel, "title": "只有缩略图", "platform": "抖音", "author": ""}

            results = rm.repair_items(
                [8348],
                db_path=db_path,
                media_root=media_root,
                staging_root=staging_root,
                apply=True,
                sleep_sec=0,
                downloader_fn=empty_downloader,
                fingerprint_fn=lambda d, _log: "",
            )

            self.assertFalse(results[0].ok)
            self.assertIn("无有效媒体文件", results[0].error)
            self.assertEqual(os.listdir(media_root), [])
            self.assertEqual(_read_db_rows(db_path)[8348]["local_path"], "抖音/2026-01-01/旧")


if __name__ == "__main__":
    unittest.main()
