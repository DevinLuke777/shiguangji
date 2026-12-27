#!/usr/bin/env python3
"""拾光集队列 Web 清理与只读锁文件互斥测试，使用真实 Flask 路由和临时队列。"""
import builtins
import contextlib
import errno
import json
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from urllib.parse import urlsplit

if sys.platform != "win32":
    import fcntl

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


class _StubLogger:
    def __init__(self):
        self.records = []

    def _log(self, level, msg):
        self.records.append((level, str(msg)))

    def debug(self, msg):
        self._log("debug", msg)

    def info(self, msg):
        self._log("info", msg)

    def warning(self, msg):
        self._log("warning", msg)

    def error(self, msg):
        self._log("error", msg)


class TestQueueWeb(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_tmpdir)
        self.tmp = self._tmpdir.name
        self.queue_file = os.path.join(self.tmp, "queue.json")
        self.queue_lock = os.path.join(self.tmp, "queue.lock")

        import app
        import queue_manager

        self.app_mod = app
        self.qm = queue_manager
        self.logger = _StubLogger()
        sandbox = mock.patch.multiple(
            queue_manager, QUEUE_FILE=self.queue_file,
            QUEUE_LOCK=self.queue_lock, log=self.logger,
        )
        sandbox.start()
        self.addCleanup(sandbox.stop)

    def _cleanup_tmpdir(self):
        if os.path.exists(self.queue_lock):
            try:
                os.chmod(self.queue_lock, 0o644)
            except OSError:
                pass
        self._tmpdir.cleanup()

    def _write_queue(self, items):
        with open(self.queue_file, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)

    def _read_queue(self):
        with open(self.queue_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_clear_failed_route_and_preserve_non_failed(self):
        self.assertFalse(hasattr(self.app_mod, "save_queue"))
        self._write_queue([
            {"id": 1, "url": "https://example.com/1", "status": "pending"},
            {"id": 2, "url": "https://example.com/2", "status": "processing"},
            {"id": 3, "url": "https://example.com/3", "status": "done", "message": "⚠️ 告警"},
            {"id": 4, "url": "https://example.com/4", "status": "failed"},
            {"id": 5, "url": "https://example.com/5", "status": "failed"},
        ])

        with mock.patch.object(
            self.app_mod, "clear_failed_items", wraps=self.qm.clear_failed_items
        ) as spy:
            resp = self.app_mod.app.test_client().post("/queue-clear-failed")

        spy.assert_called_once_with()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(urlsplit(resp.headers.get("Location", "")).path, "/queue")
        remaining = self._read_queue()
        self.assertEqual([it["id"] for it in remaining], [1, 2, 3])
        self.assertEqual(self.qm.clear_failed_items(), 0)

    def test_clear_failed_corrupted_queue_not_overwritten(self):
        for raw in ("{broken json", '{"not": "a list"}'):
            with self.subTest(raw=raw):
                self.logger.records.clear()
                with open(self.queue_file, "w", encoding="utf-8") as f:
                    f.write(raw)
                self.assertEqual(self.qm.clear_failed_items(), 0)
                with open(self.queue_file, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), raw)

                resp = self.app_mod.app.test_client().post("/queue-clear-failed")
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(urlsplit(resp.headers.get("Location", "")).path, "/queue")
                with open(self.queue_file, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), raw)
                self.assertTrue(any(lv == "error" for lv, _ in self.logger.records))

    def test_clear_failed_concurrent_add_not_lost(self):
        self._write_queue([
            {"id": 1, "url": "https://example.com/fail", "status": "failed"},
            {"id": 2, "url": "https://example.com/keep", "status": "pending"},
        ])
        lock_held = threading.Event()
        errors = []

        def writer_under_lock():
            lock_fd = None
            try:
                lock_fd = self.qm._lock()
                q = self.qm._read_queue_locked()
                lock_held.set()
                time.sleep(0.08)
                q.append({
                    "id": 3,
                    "url": "https://example.com/new-during-clear",
                    "status": "pending",
                })
                self.qm.save_queue(q)
            except BaseException as exc:
                errors.append(exc)
                lock_held.set()
            finally:
                if lock_fd is not None:
                    self.qm._unlock(lock_fd)

        t = threading.Thread(target=writer_under_lock)
        t.start()
        self.assertTrue(lock_held.wait(timeout=2.0))
        resp = self.app_mod.app.test_client().post("/queue-clear-failed")
        t.join(timeout=5.0)

        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(resp.status_code, 302)
        self.assertEqual([it["id"] for it in self._read_queue()], [2, 3])

        # 真实并发 add_to_queue 与 clear_failed_items 交错，不丢新增条目
        self._write_queue([
            {"id": 100 + i, "url": f"https://example.com/f/{i}", "status": "failed"}
            for i in range(5)
        ])
        added_urls = [f"https://example.com/add/{i}" for i in range(10)]
        t_errors = []

        def adder():
            try:
                for u in added_urls:
                    self.assertTrue(self.qm.add_to_queue(u)["ok"])
            except BaseException as exc:
                t_errors.append(exc)

        def clearer():
            try:
                for _ in range(10):
                    self.qm.clear_failed_items()
            except BaseException as exc:
                t_errors.append(exc)

        t1 = threading.Thread(target=adder)
        t2 = threading.Thread(target=clearer)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(t_errors, [])
        final_q = self._read_queue()
        self.assertTrue(set(added_urls).issubset({it["url"] for it in final_q}))
        self.assertFalse(any(it.get("status") == "failed" for it in final_q))

    @unittest.skipIf(sys.platform == "win32", "Linux/POSIX flock only")
    def test_linux_readonly_lock_mutex_without_relaxing_perms(self):
        with open(self.queue_lock, "w", encoding="utf-8"):
            pass
        web_fd = open(self.queue_lock, "a+")
        self.addCleanup(web_fd.close)

        os.chmod(self.queue_lock, 0o444)
        st_before = os.stat(self.queue_lock)
        orig_ino = st_before.st_ino
        self.assertEqual(stat.S_IMODE(st_before.st_mode), 0o444)

        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        if is_root:
            real_open = builtins.open
            lock_abs = os.path.abspath(self.queue_lock)

            def _deny_write(file, mode="r", *args, **kwargs):
                if (
                    isinstance(file, (str, os.PathLike))
                    and os.path.abspath(file) == lock_abs
                    and any(c in mode for c in ("a", "w", "+"))
                ):
                    raise PermissionError(errno.EACCES, "Permission denied", str(file))
                return real_open(file, mode, *args, **kwargs)

            open_ctx = mock.patch("builtins.open", side_effect=_deny_write)
        else:
            open_ctx = contextlib.nullcontext()

        with open_ctx:
            with self.assertRaises(PermissionError):
                open(self.queue_lock, "a+")

            # 1) 网页端持 a+ 排他锁，worker 只读 fd 必须阻塞等待同一排他锁
            fcntl.flock(web_fd.fileno(), fcntl.LOCK_EX)
            acquired = threading.Event()
            release_worker = threading.Event()
            holder = {}
            errors = []

            def worker_lock():
                fd = None
                try:
                    fd = self.qm._lock()
                    holder["mode"] = fd.mode
                    holder["writable"] = fd.writable()
                    acquired.set()
                    release_worker.wait(timeout=5.0)
                except BaseException as exc:
                    errors.append(exc)
                    acquired.set()
                finally:
                    if fd is not None:
                        self.qm._unlock(fd)

            t = threading.Thread(target=worker_lock)
            t.start()
            try:
                self.assertFalse(acquired.wait(timeout=0.08))
                fcntl.flock(web_fd.fileno(), fcntl.LOCK_UN)
                self.assertTrue(acquired.wait(timeout=5.0))
                self.assertEqual(errors, [])
                self.assertEqual(holder.get("mode"), "rb")
                self.assertFalse(holder.get("writable"))

                # 2) worker 持只读 fd 排他锁期间，网页端 a+ 尝试非阻塞加锁必须互斥失败
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(web_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                try:
                    fcntl.flock(web_fd.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                release_worker.set()
                t.join(timeout=5.0)

            self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])

            # 3) worker 释放后，网页端可重新加锁，且正常队列操作可用
            fcntl.flock(web_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(web_fd.fileno(), fcntl.LOCK_UN)

            res = self.qm.add_to_queue("https://example.com/under-ro-lock")
            self.assertTrue(res["ok"])
            self.assertEqual(len(self._read_queue()), 1)

        # 锁文件绝未被删除重建或放宽权限
        st_after = os.stat(self.queue_lock)
        self.assertEqual(st_after.st_ino, orig_ino)
        self.assertEqual(stat.S_IMODE(st_after.st_mode), 0o444)

    @unittest.skipIf(sys.platform == "win32", "Linux/POSIX only")
    def test_linux_unreadable_lock_fails_not_skipped(self):
        with open(self.queue_lock, "w", encoding="utf-8"):
            pass
        os.chmod(self.queue_lock, 0o000)
        orig_ino = os.stat(self.queue_lock).st_ino

        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        if is_root:
            real_open = builtins.open
            lock_abs = os.path.abspath(self.queue_lock)

            def _deny_all(file, mode="r", *args, **kwargs):
                if (
                    isinstance(file, (str, os.PathLike))
                    and os.path.abspath(file) == lock_abs
                ):
                    raise PermissionError(errno.EACCES, "Permission denied", str(file))
                return real_open(file, mode, *args, **kwargs)

            open_ctx = mock.patch("builtins.open", side_effect=_deny_all)
        else:
            open_ctx = contextlib.nullcontext()

        with open_ctx:
            with self.assertRaises(PermissionError):
                self.qm._lock()

        st_after = os.stat(self.queue_lock)
        self.assertEqual(st_after.st_ino, orig_ino)
        self.assertEqual(stat.S_IMODE(st_after.st_mode), 0o000)

    def test_windows_preserves_a_plus_behavior(self):
        with open(self.queue_lock, "w", encoding="utf-8"):
            pass

        # 1) Windows 下 a+ PermissionError 不退回只读打开
        seen_modes = []

        def _fail_open(_file, mode="r", *args, **kwargs):
            seen_modes.append(mode)
            raise PermissionError(errno.EACCES, "denied")

        with mock.patch.object(self.qm, "_IS_WIN", True), mock.patch(
            "builtins.open", side_effect=_fail_open
        ):
            with self.assertRaises(PermissionError):
                self.qm._lock()
        self.assertEqual(seen_modes, ["a+"])

        # 2) Windows 正常路径保持 a+ 与 msvcrt.locking 行为
        fake_msvcrt = types.ModuleType("msvcrt")
        fake_msvcrt.LK_NBLCK = 2
        fake_msvcrt.LK_UNLCK = 0
        fake_msvcrt.locking = mock.MagicMock()

        with mock.patch.object(self.qm, "_IS_WIN", True), mock.patch.dict(
            sys.modules, {"msvcrt": fake_msvcrt}
        ):
            fd = self.qm._lock()
            fileno = fd.fileno()
            self.assertEqual(fd.mode, "a+")
            self.qm._unlock(fd)

        self.assertEqual(
            fake_msvcrt.locking.call_args_list,
            [
                mock.call(fileno, fake_msvcrt.LK_NBLCK, 1),
                mock.call(fileno, fake_msvcrt.LK_UNLCK, 1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
