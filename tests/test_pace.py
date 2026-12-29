#!/usr/bin/env python3
"""
拾光集 · 主页展开子任务下载间隔（pace_sec / SGJ_SUBTASK_GAP）纯函数与隔离单元测试。
不联网、不调用外部命令、不触发真实 sleep。
"""
import importlib
import os
import sys
import tempfile
import types
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


class _StubLogger:
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


def _bootstrap_modules(workdir):
    """安装隔离桩模块并加载 queue_manager 与 download_worker。"""
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)

    cfg = types.ModuleType("config")
    cfg.MEDIA_ROOT = os.path.join(workdir, "media")
    cfg.QUEUE_FILE = os.path.join(workdir, "queue.json")
    cfg.QUEUE_LOCK = os.path.join(workdir, "queue.lock")
    cfg.INGEST_SCRIPT = os.path.join(workdir, "ingest.py")
    cfg.WORKER_PYTHON = sys.executable
    cfg.XHS_PYTHON = ""
    cfg.XHS_DIR = ""
    cfg.XHS_COOKIE_FILE = ""
    cfg.LITE_PARSER_URL = "http://127.0.0.1:8086"
    cfg.PROXY_URL = ""
    cfg.UA_MOBILE = "TestUA-Mobile"
    cfg.UA_DESKTOP = "TestUA-Desktop"
    cfg.BARK_URL = ""

    logger_mod = types.ModuleType("logger")
    logger_mod.log = _StubLogger()

    utils_mod = types.ModuleType("utils")
    utils_mod.clean_title = lambda s="": str(s or "").strip()
    utils_mod.sanitize_filename = lambda s="": str(s or "").strip()
    utils_mod.gen_thumb_ffmpeg = lambda *a, **kw: None
    utils_mod.pick_stream = lambda *a, **kw: None
    utils_mod.parse_xhs_meta = lambda *a, **kw: {}
    utils_mod.trash_duplicate = lambda *a, **kw: None
    utils_mod.content_key_from_url = lambda *a, **kw: ""
    utils_mod.iter_unique_dir_candidates = lambda *a, **kw: iter(())
    utils_mod.make_unique_dir = lambda *a, **kw: ""

    gc_mod = types.ModuleType("gallery_check")
    gc_mod.check_gallery_completeness = lambda *a, **kw: None
    gc_mod.STATUS_COMPLETE = "complete"

    wm_mod = types.ModuleType("wm_worker")
    wm_mod.run_once = lambda: None

    sys.modules["config"] = cfg
    sys.modules["logger"] = logger_mod
    sys.modules["utils"] = utils_mod
    sys.modules["gallery_check"] = gc_mod
    sys.modules["wm_worker"] = wm_mod

    for name in ("queue_manager", "download_worker"):
        sys.modules.pop(name, None)

    qm = importlib.import_module("queue_manager")
    dw = importlib.import_module("download_worker")
    return qm, dw


class TestSubtaskPace(unittest.TestCase):
    _ENV_KEYS = ("SGJ_SUBTASK_GAP", "SGJ_TASK_GAP")
    _MOD_KEYS = (
        "config",
        "logger",
        "utils",
        "gallery_check",
        "wm_worker",
        "queue_manager",
        "download_worker",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV_KEYS}
        for k in self._ENV_KEYS:
            os.environ.pop(k, None)
        self._saved_modules = {k: sys.modules.get(k) for k in self._MOD_KEYS}
        self._tmpdir = tempfile.TemporaryDirectory(prefix="sgj_pace_test_")
        self.workdir = self._tmpdir.name
        self.qm, self.dw = _bootstrap_modules(self.workdir)

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in self._saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self._tmpdir.cleanup()

    def test_default_is_20(self):
        val = self.qm.get_subtask_pace()
        self.assertEqual(val, 20.0)
        self.assertIsInstance(val, float)
        self.assertEqual(self.qm.get_subtask_pace({}), 20.0)

    def test_env_zero_returns_zero(self):
        self.assertEqual(self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": "0"}), 0.0)
        self.assertEqual(self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": "0.0"}), 0.0)
        self.assertEqual(self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": 0}), 0.0)
        os.environ["SGJ_SUBTASK_GAP"] = "0"
        self.assertEqual(self.qm.get_subtask_pace(), 0.0)

    def test_env_15_returns_15(self):
        self.assertEqual(self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": "15"}), 15.0)
        self.assertEqual(self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": " 15.5 "}), 15.5)
        os.environ["SGJ_SUBTASK_GAP"] = "15"
        self.assertEqual(self.qm.get_subtask_pace(), 15.0)
        # 显式传入空映射时不应泄漏 os.environ
        self.assertEqual(self.qm.get_subtask_pace({}), 20.0)

    def test_invalid_env_falls_back_to_20(self):
        invalid_values = [
            "",
            "   ",
            "abc",
            "20s",
            "-1",
            "-20",
            "nan",
            "inf",
            "-inf",
            None,
            True,
            False,
            float("nan"),
            float("inf"),
            -0.5,
        ]
        for bad in invalid_values:
            with self.subTest(bad=bad):
                self.assertEqual(
                    self.qm.get_subtask_pace({"SGJ_SUBTASK_GAP": bad}),
                    20.0,
                )

    def test_item_with_pace_sec_and_single_task_returns_zero(self):
        # 带 pace_sec 的子任务条目解析
        sub_item = {
            "id": 101,
            "url": "https://www.tiktok.com/@demo/video/101",
            "parent_id": 100,
            "pace_sec": 20.0,
        }
        self.assertEqual(self.qm.get_item_pace(sub_item, {}), 20.0)
        self.assertEqual(self.qm.resolve_drain_gap(sub_item, {}), 20.0)

        custom_item = {
            "id": 102,
            "url": "https://x.com/demo/status/102",
            "pace_sec": 12.5,
        }
        self.assertEqual(self.qm.get_item_pace(custom_item, {}), 12.5)

        # 子任务显式 pace_sec=0 时不等待，不回退到 parent_id 默认 20
        zero_sub = {
            "id": 103,
            "url": "https://www.tiktok.com/@demo/video/103",
            "parent_id": 100,
            "pace_sec": 0.0,
        }
        self.assertEqual(self.qm.get_item_pace(zero_sub, {}), 0.0)

        # 旧队列无 pace_sec 但有 parent_id 的子任务：用 get_subtask_pace 兜底
        legacy_sub = {
            "id": 104,
            "url": "https://weibo.com/123/456",
            "parent_id": 100,
        }
        self.assertEqual(self.qm.get_item_pace(legacy_sub, {}), 20.0)
        self.assertEqual(
            self.qm.get_item_pace(legacy_sub, {"SGJ_SUBTASK_GAP": "15"}),
            15.0,
        )
        self.assertEqual(
            self.qm.get_item_pace(legacy_sub, {"SGJ_SUBTASK_GAP": "0"}),
            0.0,
        )

        # 无 pace_sec、无 parent_id 的单条任务返回 0
        single_item = {
            "id": 201,
            "url": "https://www.tiktok.com/@demo/video/201",
            "type": "single",
        }
        self.assertEqual(self.qm.get_item_pace(single_item, {}), 0.0)
        self.assertEqual(self.qm.resolve_drain_gap(single_item, {}), 0.0)

        # 主页父任务本身（无 parent_id、无 pace_sec）也返回 0
        profile_item = {
            "id": 202,
            "url": "https://www.tiktok.com/@demo",
            "type": "profile",
        }
        self.assertEqual(self.qm.get_item_pace(profile_item, {}), 0.0)
        self.assertEqual(self.qm.get_item_pace({}, {}), 0.0)
        self.assertEqual(self.qm.get_item_pace(None, {}), 0.0)

    def test_resolve_drain_gap_preserves_sgj_task_gap(self):
        single = {"id": 1, "url": "https://x.com/u/status/1", "type": "single"}
        sub = {"id": 2, "url": "https://x.com/u/status/2", "parent_id": 1, "pace_sec": 20.0}

        self.assertEqual(self.qm.resolve_drain_gap(single, {"SGJ_TASK_GAP": "6"}), 6.0)
        self.assertEqual(self.qm.resolve_drain_gap(sub, {"SGJ_TASK_GAP": "6"}), 20.0)
        self.assertEqual(self.qm.resolve_drain_gap(sub, {"SGJ_TASK_GAP": "30"}), 30.0)
        self.assertEqual(self.qm.resolve_drain_gap(single, {"SGJ_TASK_GAP": "bad"}), 0.0)

    def test_add_sub_tasks_and_drain_sleep_integration(self):
        # 1. add_sub_tasks 写入 pace_sec（默认 20.0，可被 SGJ_SUBTASK_GAP 覆盖）
        added = self.qm.add_sub_tasks(
            500,
            ["https://www.tiktok.com/@u/video/1"],
            "tiktok",
        )
        self.assertEqual(added, 1)
        os.environ["SGJ_SUBTASK_GAP"] = "15"
        added2 = self.qm.add_sub_tasks(
            500,
            ["https://www.tiktok.com/@u/video/2"],
            "tiktok",
        )
        self.assertEqual(added2, 1)
        os.environ["SGJ_SUBTASK_GAP"] = "0"
        added3 = self.qm.add_sub_tasks(
            500,
            ["https://www.tiktok.com/@u/video/3"],
            "tiktok",
        )
        self.assertEqual(added3, 1)
        os.environ.pop("SGJ_SUBTASK_GAP", None)

        # 追加一条无 pace_sec 的旧子任务 + 一条普通单条链接任务
        q = self.qm.load_queue()
        self.assertEqual([it["pace_sec"] for it in q], [20.0, 15.0, 0.0])
        q.append(
            {
                "id": 9001,
                "url": "https://www.tiktok.com/@u/video/legacy",
                "original_url": "https://www.tiktok.com/@u/video/legacy",
                "status": "pending",
                "type": "single",
                "parent_id": 500,
                "created_at": "2026-12-27 10:00:00",
            }
        )
        self.qm.save_queue(q)
        single_res = self.qm.add_to_queue("https://www.tiktok.com/@u/video/single_fast")
        self.assertTrue(single_res["ok"])
        self.assertNotIn("pace_sec", single_res["item"])
        self.assertNotIn("parent_id", single_res["item"])

        # 2. 验证 drain() 在 remove_items/update_item 之后按规则调用 time.sleep
        slept = []
        queue_len_at_sleep = []

        def _fake_process_one(item):
            item["status"] = "done"
            item["message"] = "完成"
            item["title"] = "mock"
            item["path"] = "TikTok/2026-12-27/mock"

        def _fake_sleep(sec):
            slept.append(sec)
            queue_len_at_sleep.append(len(self.qm.load_queue()))

        orig_process_one = self.dw.process_one
        orig_sleep = self.dw.time.sleep
        self.dw.process_one = _fake_process_one
        self.dw.time.sleep = _fake_sleep
        try:
            # 第 1 条：pace_sec=20.0 -> sleep(20.0)，且 sleep 时该任务已从队列移除（剩余 4 条）
            self.dw.drain()
            # 第 2 条：pace_sec=15.0 -> sleep(15.0)，剩余 3 条
            self.dw.drain()
            # 第 3 条：pace_sec=0.0 -> 不 sleep
            self.dw.drain()
            # 第 4 条：旧子任务无 pace_sec 但有 parent_id -> 兜底 sleep(20.0)，剩余 1 条
            self.dw.drain()
            # 第 5 条：普通单条任务 -> 不 sleep
            self.dw.drain()
        finally:
            self.dw.process_one = orig_process_one
            self.dw.time.sleep = orig_sleep

        self.assertEqual(slept, [20.0, 15.0, 20.0])
        self.assertEqual(queue_len_at_sleep, [4, 3, 1])
        self.assertEqual(self.qm.load_queue(), [])


if __name__ == "__main__":
    unittest.main()
