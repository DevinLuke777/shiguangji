#!/usr/bin/env python3
"""拾光集 v1.0.1 回归测试：共享媒体目录的单删 / 批删。

只使用临时 SQLite 库和临时媒体目录；不会碰真实库或真实媒体。
运行：python -m unittest test_shared -v
"""
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock
from urllib.parse import urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 导入期也把库/媒体路径指向临时目录，避免 config 在导入时解析到真实位置
_IMPORT_TMP = tempfile.mkdtemp(prefix="sgj_import_")


def _install_stub(name, **attrs):
    """仅当原项目模块不存在时才放一个最小替身，原模块存在时不干预"""
    if name in sys.modules or importlib.util.find_spec(name) is not None:
        return
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod


class _NullLog:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def _stub_safe_media_path(rel):
    raise ValueError(rel)


class _StubAvatarCache:
    def __init__(self, *a, **k):
        self._d = {}

    def get(self, key):
        return self._d.get(key)

    def set(self, key, value):
        self._d[key] = value


with mock.patch.dict(os.environ, {
    "DB_PATH": os.path.join(_IMPORT_TMP, "import.db"),
    "MEDIA_ROOT": os.path.join(_IMPORT_TMP, "media"),
}):
    _install_stub("config", DB_PATH=os.path.join(_IMPORT_TMP, "import.db"),
                  MEDIA_ROOT=os.path.join(_IMPORT_TMP, "media"),
                  STATIC_DIR=os.path.join(_IMPORT_TMP, "static"), ITEMS_PER_PAGE=40)
    _install_stub("logger", log=_NullLog())
    _install_stub("utils", list_item_files=lambda *a, **k: [],
                  safe_media_path=_stub_safe_media_path,
                  platform_label=lambda p: p, AvatarCache=_StubAvatarCache)
    _install_stub("queue_manager", load_queue=lambda: [], save_queue=lambda q: None,
                  add_to_queue=lambda link: {"ok": True}, retry_queue_item=lambda qid: None,
                  clear_queue=lambda: None, cleanup_queue=lambda *a, **k: None)
    import db  # noqa: E402
    import app as app_module  # noqa: E402


def tearDownModule():
    shutil.rmtree(_IMPORT_TMP, ignore_errors=True)


DATE = "weibo/2026-12-01"


class SharedMediaDeleteTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db_path = os.path.join(self.tmp, "test.db")
        self.media = os.path.join(self.tmp, "media")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.media)
        os.makedirs(self.outside)

        conn = sqlite3.connect(self.db_path)
        conn.execute("""CREATE TABLE items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'weibo',
            title TEXT,
            local_path TEXT)""")
        conn.commit()
        conn.close()

        self.log = mock.Mock()
        for p in (
            mock.patch.object(db, "DB_PATH", self.db_path),
            mock.patch.object(app_module, "MEDIA_ROOT", self.media),
            mock.patch.object(app_module, "log", self.log),
            mock.patch.dict(os.environ, {"DB_PATH": self.db_path, "MEDIA_ROOT": self.media}),
            mock.patch.dict(app_module.app.config, {"TESTING": True}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = app_module.app.test_client()

    # ─── 辅助 ───────────────────────────────────────
    def add_item(self, local_path):
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute("INSERT INTO items(platform, local_path) VALUES ('weibo', ?)",
                               (local_path,))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def make_dir(self, rel, base=None):
        d = os.path.join(base or self.media, *rel.split("/"))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "1.jpg"), "wb") as fh:
            fh.write(b"img")
        return d

    def ids(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {r[0] for r in conn.execute("SELECT id FROM items")}
        finally:
            conn.close()

    def assert_redirect_index(self, resp):
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(urlparse(resp.headers["Location"]).path, "/")

    def delete_one(self, item_id):
        resp = self.client.post(f"/delete/{item_id}")
        self.assert_redirect_index(resp)

    def delete_batch(self, ids):
        resp = self.client.post("/delete-batch", data={"ids": [str(i) for i in ids]})
        self.assert_redirect_index(resp)

    def assert_files(self, d):
        self.assertTrue(os.path.isfile(os.path.join(d, "1.jpg")), f"文件被误删: {d}")

    def assert_no_staging(self):
        for _root, dirs, files in os.walk(self.media):
            for n in dirs + files:
                self.assertNotIn(".deleting-", n)
                self.assertFalse(n.startswith(app_module._STAGE_PREFIX), n)

    def record_staging(self):
        """包一层 _stage_entry_dir，记录每次暂存的 (原路径, 待删路径)"""
        real_stage = app_module._stage_entry_dir
        moves = []

        def wrapper(rel):
            res = real_stage(rel)
            if res:
                moves.append(res)
            return res

        p = mock.patch.object(app_module, "_stage_entry_dir", side_effect=wrapper)
        p.start()
        self.addCleanup(p.stop)
        return moves

    # ─── 共享目录：删部分不删目录 ──────────────────
    def test_single_delete_of_shared_dir_keeps_files(self):
        d = self.make_dir(f"{DATE}/w1")
        a, b = self.add_item(f"{DATE}/w1"), self.add_item(f"{DATE}/w1")
        self.delete_one(a)
        self.assertEqual(self.ids(), {b})
        self.assert_files(d)

    def test_batch_delete_of_part_of_shared_dir_keeps_files(self):
        d = self.make_dir(f"{DATE}/w1")
        a, b, c = (self.add_item(f"{DATE}/w1") for _ in range(3))
        self.delete_batch([a, b])
        self.assertEqual(self.ids(), {c})
        self.assert_files(d)

    def test_equivalent_paths_count_as_same_dir(self):
        d = self.make_dir(f"{DATE}/w1")
        a = self.add_item(f"{DATE}/w1")
        b = self.add_item("weibo\\2026-12-01\\w1\\")
        c = self.add_item("./weibo//2026-12-01/./w1/")
        e = self.add_item(os.path.join(self.media, "weibo", "2026-12-01", "w1"))
        for variant in (f"{DATE}/w1", "weibo\\2026-12-01\\w1\\", "./weibo//2026-12-01/./w1/",
                        os.path.join(self.media, "weibo", "2026-12-01", "w1")):
            self.assertEqual(db.normalize_local_path(variant, self.media), f"{DATE}/w1")

        self.delete_one(a)
        self.assert_files(d)
        self.delete_batch([b, c])
        self.assert_files(d)
        self.delete_one(e)  # 最后一个等价引用
        self.assertFalse(os.path.exists(d))
        self.assert_no_staging()

    def test_remaining_nested_reference_protects_parent_entry(self):
        d = self.make_dir(f"{DATE}/w1")
        sub = self.make_dir(f"{DATE}/w1/sub")
        a = self.add_item(f"{DATE}/w1")
        b = self.add_item(f"{DATE}/w1/sub")
        self.delete_one(a)
        self.assertEqual(self.ids(), {b})
        self.assert_files(d)
        self.assert_files(sub)

    # ─── 删最后一条：正常清理 ──────────────────────
    def test_single_delete_last_reference_removes_dir(self):
        d = self.make_dir(f"{DATE}/w1")
        other = self.make_dir(f"{DATE}/w2")
        a = self.add_item(f"{DATE}/w1")
        keep = self.add_item(f"{DATE}/w2")
        self.delete_one(a)
        self.assertEqual(self.ids(), {keep})
        self.assertFalse(os.path.exists(d))
        self.assert_files(other)
        self.assertTrue(os.path.isdir(os.path.join(self.media, *DATE.split("/"))))
        self.assert_no_staging()

    def test_batch_delete_all_sharers_removes_dir_once(self):
        d = self.make_dir(f"{DATE}/w1")
        other = self.make_dir(f"{DATE}/w2")
        a, b = self.add_item(f"{DATE}/w1"), self.add_item(f"{DATE}/w1/")
        keep = self.add_item(f"{DATE}/w2")
        self.delete_batch([a, b])
        self.assertEqual(self.ids(), {keep})
        self.assertFalse(os.path.exists(d))
        self.assert_files(other)
        self.assert_no_staging()

    # ─── 重复 ID / 不存在 ID / 非法 ID ──────────────
    def test_duplicate_ids_do_not_over_delete(self):
        d = self.make_dir(f"{DATE}/w1")
        a, b = self.add_item(f"{DATE}/w1"), self.add_item(f"{DATE}/w1")
        self.delete_batch([a, a, a])
        self.assertEqual(self.ids(), {b})
        self.assert_files(d)

    def test_nonexistent_ids_change_nothing(self):
        d = self.make_dir(f"{DATE}/w1")
        a = self.add_item(f"{DATE}/w1")
        self.delete_one(9999)
        self.delete_batch([9999, 8888])
        self.assertEqual(self.ids(), {a})
        self.assert_files(d)

    def test_invalid_batch_id_rejects_whole_request(self):
        d = self.make_dir(f"{DATE}/w1")
        a = self.add_item(f"{DATE}/w1")
        resp = self.client.post("/delete-batch", data={"ids": [str(a), "abc"]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.ids(), {a})
        self.assert_files(d)

    # ─── 保护：根目录 / 父目录 / 非条目路径 / 越界 ───
    def test_protected_paths_are_never_removed(self):
        root_file = os.path.join(self.media, "keep.txt")
        with open(root_file, "wb") as fh:
            fh.write(b"x")
        w1 = self.make_dir(f"{DATE}/w1")
        sub = self.make_dir(f"{DATE}/w1/sub")
        out = self.make_dir("d/w", base=self.outside)
        cases = [
            ".", "/", self.media,                       # 媒体根 / 系统根
            "weibo", f"{DATE}",                         # 平台目录、日期目录（父目录）
            f"{DATE}/w1/sub",                           # 比条目更深
            f"{DATE}/../2026-12-01/w1",                 # 含 ..
            "../outside/d/w",                           # 越出媒体根
            os.path.join(self.outside, "d", "w"),       # 媒体根之外的绝对路径
        ]
        for i, lp in enumerate(cases):
            with self.subTest(local_path=lp):
                item = self.add_item(lp)
                if i % 2:
                    self.delete_batch([item])
                else:
                    self.delete_one(item)
                self.assertNotIn(item, self.ids())
                self.assertTrue(os.path.isfile(root_file))
                self.assert_files(w1)
                self.assert_files(sub)
                self.assert_files(out)
        self.assert_no_staging()

    def test_symlinks_are_never_followed_or_removed(self):
        target = self.make_dir("target", base=self.outside)
        date_target = self.make_dir("datedir/w", base=self.outside)
        os.makedirs(os.path.join(self.media, *DATE.split("/")))
        entry_link = os.path.join(self.media, *DATE.split("/"), "link")
        date_link = os.path.join(self.media, "weibo", "linkdate")
        try:
            os.symlink(target, entry_link, target_is_directory=True)
            os.symlink(os.path.join(self.outside, "datedir"), date_link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError) as e:
            self.skipTest(f"当前平台无法创建符号链接: {e}")
        a = self.add_item(f"{DATE}/link")
        b = self.add_item("weibo/linkdate/w")
        self.delete_one(a)
        self.delete_batch([b])
        self.assertEqual(self.ids(), set())
        self.assertTrue(os.path.islink(entry_link))
        self.assertTrue(os.path.islink(date_link))
        self.assert_files(target)
        self.assert_files(date_target)

    # ─── v1.0.1 返修：长目录名 / 首尾空白 / 反斜杠 ──────
    def test_long_dir_name_is_staged_with_short_fixed_name(self):
        name = "甲" * 80
        self.assertEqual(len(name.encode("utf-8")), 240)
        try:
            d = self.make_dir(f"{DATE}/{name}")
        except OSError as e:
            self.skipTest(f"当前文件系统不支持 240 字节目录名: {e}")
        other = self.make_dir(f"{DATE}/w2")
        a, b = self.add_item(f"{DATE}/{name}"), self.add_item(f"{DATE}/{name}")
        keep = self.add_item(f"{DATE}/w2")
        moves = self.record_staging()

        self.delete_one(a)          # 共享：不暂存、不删
        self.assert_files(d)
        self.assertEqual(moves, [])
        self.delete_batch([b])      # 最后一条：正常清理
        self.assertEqual(self.ids(), {keep})
        self.assertFalse(os.path.exists(d))
        self.assert_files(other)
        self.assert_no_staging()

        self.assertEqual(len(moves), 1)
        full, staged = moves[0]
        self.assertEqual(full, os.path.realpath(d))
        self.assertEqual(os.path.dirname(staged), os.path.dirname(full))
        base = os.path.basename(staged)
        self.assertTrue(base.startswith(app_module._STAGE_PREFIX))
        self.assertNotIn("甲", base)
        self.assertLess(len(base.encode("utf-8")), 64)

    @unittest.skipIf(os.name == "nt", "Windows 不允许首尾空白的目录名")
    def test_surrounding_whitespace_is_part_of_the_target(self):
        d_plain = self.make_dir(f"{DATE}/abc")
        d_tail = self.make_dir(f"{DATE}/abc ")
        d_tab = self.make_dir(f"{DATE}/abc\t")
        d_lead = self.make_dir(" weibo/2026-12-01/abc")
        plain = self.add_item(f"{DATE}/abc")
        tail1, tail2 = self.add_item(f"{DATE}/abc "), self.add_item(f"{DATE}/abc ")
        tab = self.add_item(f"{DATE}/abc\t")
        lead = self.add_item(" weibo/2026-12-01/abc")
        self.assertNotEqual(db.normalize_local_path(f"{DATE}/abc ", self.media),
                            db.normalize_local_path(f"{DATE}/abc", self.media))

        self.delete_one(tail1)      # "abc " 仍被 tail2 引用
        for d in (d_plain, d_tail, d_tab, d_lead):
            self.assert_files(d)

        self.delete_batch([tail2])  # 只删 "abc "，不动 "abc"
        self.assertFalse(os.path.exists(d_tail))
        for d in (d_plain, d_tab, d_lead):
            self.assert_files(d)

        self.delete_one(tab)
        self.assertFalse(os.path.exists(d_tab))
        self.delete_one(lead)       # " weibo" 与 "weibo" 是不同平台目录
        self.assertFalse(os.path.exists(d_lead))
        self.assert_files(d_plain)

        self.delete_one(plain)
        self.assertFalse(os.path.exists(d_plain))
        self.assertEqual(self.ids(), set())
        self.assert_no_staging()

    @unittest.skipIf(os.sep == "\\", "仅 POSIX：反斜杠是普通文件名字符")
    def test_backslash_is_not_a_separator_for_posix_targets(self):
        # 反斜杠记录在 POSIX 上不是正斜杠目录，不能被当成它去移动/删除
        w1 = self.make_dir(f"{DATE}/w1")
        bs = self.add_item("weibo\\2026-12-01\\w1")
        self.delete_one(bs)
        self.assertNotIn(bs, self.ids())
        self.assert_files(w1)
        self.assertTrue(self.log.warning.called)

        # 比较保护仍保留：反斜杠记录还在时，不删等价的正斜杠目录
        fwd = self.add_item(f"{DATE}/w1")
        bs2 = self.add_item("weibo\\2026-12-01\\w1")
        self.delete_one(fwd)
        self.assertEqual(self.ids(), {bs2})
        self.assert_files(w1)

        # 名字里真含反斜杠的条目目录：精确删除它，不动 a/b
        literal = self.make_dir(f"{DATE}/a\\b")
        nested = self.make_dir(f"{DATE}/a/b")
        lit = self.add_item(f"{DATE}/a\\b")
        self.delete_batch([lit])
        self.assertFalse(os.path.exists(literal))
        self.assert_files(nested)
        self.assert_files(w1)
        self.assert_no_staging()

    # ─── 异常时保护文件 / 不吞清理错误 / 并发窗口 ───
    def test_db_failure_rolls_back_and_keeps_files(self):
        da = self.make_dir(f"{DATE}/wa")
        dbb = self.make_dir(f"{DATE}/wb")
        a, b = self.add_item(f"{DATE}/wa"), self.add_item(f"{DATE}/wb")
        conn = sqlite3.connect(self.db_path)
        conn.execute(f"CREATE TRIGGER fail_del BEFORE DELETE ON items WHEN old.id = {b} "
                     "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        conn.commit()
        conn.close()
        with self.assertRaises(sqlite3.DatabaseError):
            self.client.post("/delete-batch", data={"ids": [str(a), str(b)]})
        with self.assertRaises(sqlite3.DatabaseError):
            self.client.post(f"/delete/{b}")
        self.assertEqual(self.ids(), {a, b})
        self.assert_files(da)
        self.assert_files(dbb)
        self.assert_no_staging()

    def test_failure_while_moving_dirs_restores_everything(self):
        da = self.make_dir(f"{DATE}/wa")
        dbb = self.make_dir(f"{DATE}/wb")
        a, b = self.add_item(f"{DATE}/wa"), self.add_item(f"{DATE}/wb")
        real_stage = app_module._stage_entry_dir
        calls = []

        def flaky(rel):
            if calls:
                raise OSError("模拟移动目录失败")
            calls.append(rel)
            return real_stage(rel)

        with mock.patch.object(app_module, "_stage_entry_dir", side_effect=flaky):
            with self.assertRaises(OSError):
                self.client.post("/delete-batch", data={"ids": [str(a), str(b)]})
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.ids(), {a, b})
        self.assert_files(da)
        self.assert_files(dbb)
        self.assert_no_staging()

    def test_cleanup_error_is_raised_not_swallowed(self):
        self.make_dir(f"{DATE}/w1")
        a = self.add_item(f"{DATE}/w1")
        with mock.patch.object(app_module.shutil, "rmtree", side_effect=OSError("模拟清理失败")):
            with self.assertRaises(app_module.MediaCleanupError):
                self.client.post(f"/delete/{a}")
        self.assertEqual(self.ids(), set())
        self.assertTrue(self.log.error.called)

    def test_reference_check_holds_write_lock(self):
        d = self.make_dir(f"{DATE}/w1")
        a = self.add_item(f"{DATE}/w1")
        real_stage = app_module._stage_entry_dir
        probed = []

        def probe(rel):
            other = sqlite3.connect(self.db_path, timeout=0)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("INSERT INTO items(platform, local_path) VALUES ('weibo', ?)",
                                  (rel,))
            finally:
                other.close()
            probed.append(rel)
            return real_stage(rel)

        with mock.patch.object(app_module, "_stage_entry_dir", side_effect=probe):
            self.delete_one(a)
        self.assertEqual(probed, [f"{DATE}/w1"])
        self.assertEqual(self.ids(), set())
        self.assertFalse(os.path.exists(d))


if __name__ == "__main__":
    unittest.main()
