#!/usr/bin/env python3
"""
拾光集 · 失败 Bark 通知同因节流单元测试
运行方式：在项目根目录执行
    python3 -m unittest tests.test_notify_failure -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import download_worker as dw


class _StubLogger:
    def __init__(self):
        self.records = []

    def debug(self, msg):
        self.records.append(("debug", str(msg)))

    def info(self, msg):
        self.records.append(("info", str(msg)))

    def warning(self, msg):
        self.records.append(("warning", str(msg)))

    def error(self, msg):
        self.records.append(("error", str(msg)))


class TestNotifyFailureThrottle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.queue_file = os.path.join(self.tmpdir.name, "_queue.json")
        self.state_file = os.path.join(self.tmpdir.name, ".notify_failure_state.json")

        self.mock_resp = MagicMock()
        self.mock_resp.read.return_value = b'{"code":200}'
        self.mock_opener = MagicMock()
        self.mock_opener.open.return_value = self.mock_resp
        self.stub_log = _StubLogger()

        clean_env = dict(os.environ)
        clean_env.pop("SGJ_NOTIFY_STATE", None)

        patches = [
            patch.dict(os.environ, clean_env, clear=True),
            patch.object(dw, "BARK_URL", "https://bark.example.test/TESTKEY"),
            patch.object(dw, "QUEUE", self.queue_file),
            patch.object(dw, "_OPENER", self.mock_opener),
            patch.object(dw, "log", self.stub_log),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_dedupe_constant_and_signature_normalization(self):
        self.assertEqual(dw.NOTIFY_DEDUPE_SECONDS, 1800)

        sig1 = dw._notify_failure_signature(
            "下载失败：请求 https://www.douyin.com/video/7123456789 超时 12.5s"
        )
        sig2 = dw._notify_failure_signature(
            "下载失败：请求 https://www.douyin.com/video/7987654321 超时 45秒"
        )
        self.assertEqual(sig1, sig2)
        self.assertNotIn("http", sig1)
        self.assertNotIn("7123456789", sig1)
        self.assertLessEqual(len(sig1), 60)

        sig_a = dw._notify_failure_signature(
            "小红书视频身份无法核验：页面未明确匹配目标笔记 65a1b2c3d4e5f60718293a4b"
        )
        sig_b = dw._notify_failure_signature(
            "小红书视频身份无法核验：页面未明确匹配目标笔记 aabbccddeeff001122334455"
        )
        self.assertEqual(sig_a, sig_b)

        sig_diff = dw._notify_failure_signature("本地权限或磁盘异常，已停止自动重下")
        self.assertNotEqual(sig1, sig_diff)

    def test_same_signature_throttled_within_window(self):
        clock = [1000.0]
        with patch.object(dw.time, "time", side_effect=lambda: clock[0]):
            dw._notify_failure(
                "抖音任务#1",
                "登录态失效：请求 https://www.douyin.com/video/111111 耗时 3.2s",
            )
            clock[0] = 1500.0
            dw._notify_failure(
                "抖音任务#2",
                "登录态失效：请求 https://www.douyin.com/video/222222 耗时 890ms",
            )

        self.assertEqual(self.mock_opener.open.call_count, 1)
        info_msgs = [msg for lv, msg in self.stub_log.records if lv == "info"]
        warn_msgs = [msg for lv, msg in self.stub_log.records if lv == "warning"]
        self.assertEqual(len(info_msgs), 1)
        self.assertIn("节流", info_msgs[0])
        self.assertEqual(warn_msgs, [])

        self.assertTrue(os.path.isfile(self.state_file))
        with open(self.state_file, "r", encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(len(state), 1)
        self.assertEqual(next(iter(state.values())), 1000.0)

    def test_different_signatures_both_sent(self):
        clock = [1000.0]
        with patch.object(dw.time, "time", side_effect=lambda: clock[0]):
            dw._notify_failure(
                "抖音任务#1",
                "登录态失效或触发平台风控，已停止自动重下",
            )
            clock[0] = 1010.0
            dw._notify_failure(
                "小红书任务#2",
                "本地权限或磁盘异常，已停止自动重下",
            )

        self.assertEqual(self.mock_opener.open.call_count, 2)

    def test_same_signature_sent_again_after_expiry(self):
        clock = [1000.0]
        with patch.object(dw.time, "time", side_effect=lambda: clock[0]):
            dw._notify_failure("任务#1", "Cookie 已过期（错误码 401）")
            clock[0] = 1000.0 + 1799.0
            dw._notify_failure("任务#2", "Cookie 已过期（错误码 403）")
            clock[0] = 1000.0 + 1800.0
            dw._notify_failure("任务#3", "Cookie 已过期（错误码 429）")
            clock[0] = 1000.0 + 1805.0
            dw._notify_failure("任务#4", "Cookie 已过期（错误码 401）")

        self.assertEqual(self.mock_opener.open.call_count, 2)

    def test_env_state_override_and_corrupted_state_recovery(self):
        custom_state = os.path.join(self.tmpdir.name, "custom_dir", "notify.json")
        os.makedirs(os.path.dirname(custom_state), exist_ok=True)
        with open(custom_state, "w", encoding="utf-8") as f:
            f.write("{corrupted json")

        clock = [2000.0]
        with (
            patch.dict(os.environ, {"SGJ_NOTIFY_STATE": custom_state}),
            patch.object(dw.time, "time", side_effect=lambda: clock[0]),
        ):
            dw._notify_failure("任务#1", "小红书 Cookie 失效 100")
            clock[0] = 2060.0
            dw._notify_failure("任务#2", "小红书 Cookie 失效 200")

        self.assertEqual(self.mock_opener.open.call_count, 1)
        self.assertTrue(os.path.isfile(custom_state))
        self.assertFalse(os.path.exists(self.state_file))
        with open(custom_state, "r", encoding="utf-8") as f:
            parsed = json.load(f)
        self.assertEqual(len(parsed), 1)

    def test_empty_bark_url_noop(self):
        with patch.object(dw, "BARK_URL", ""):
            dw._notify_failure("任务#1", "任意失败原因")
        self.assertEqual(self.mock_opener.open.call_count, 0)
        self.assertFalse(os.path.exists(self.state_file))

    def test_apply_failure_preserves_retry_queue_and_warn(self):
        orig_warn = list(dw.WARN)
        dw.WARN[:] = ["已有告警"]
        self.addCleanup(lambda: dw.WARN.__setitem__(slice(None), orig_warn))

        # 临时超时仍在重试次数内：回 pending，不发 Bark，不动 WARN
        item_retry = {"id": 1, "url": "https://www.douyin.com/video/1", "retries": 0}
        dw._apply_failure(item_retry, item_retry["url"], TimeoutError("read timed out"))
        self.assertEqual(item_retry["status"], "pending")
        self.assertEqual(item_retry["retries"], 1)
        self.assertEqual(self.mock_opener.open.call_count, 0)
        self.assertEqual(dw.WARN, ["已有告警"])

        # 同因不可重试失败连续 2 条：两条都正常标 failed，但 Bark 仅推送 1 次
        item_f1 = {"id": 2, "url": "https://www.douyin.com/video/2", "retries": 0}
        item_f2 = {"id": 3, "url": "https://www.douyin.com/video/3", "retries": 0}
        clock = [3000.0]
        with patch.object(dw.time, "time", side_effect=lambda: clock[0]):
            dw._apply_failure(item_f1, item_f1["url"], RuntimeError("cookie expired 111"))
            clock[0] = 3010.0
            dw._apply_failure(item_f2, item_f2["url"], RuntimeError("cookie expired 222"))

        self.assertEqual(item_f1["status"], "failed")
        self.assertEqual(item_f2["status"], "failed")
        self.assertEqual(self.mock_opener.open.call_count, 1)
        self.assertEqual(dw.WARN, ["已有告警"])


if __name__ == "__main__":
    unittest.main()
