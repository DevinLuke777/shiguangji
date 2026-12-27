#!/usr/bin/env python3
"""拾光集失败分类与重试策略单元测试（全模拟，不触碰真实网络/文件/入库/通知/队列）。"""
import contextlib
import errno
import http.client
import io
import os
import socket
import ssl
import sys
import types
import unittest
import urllib.error
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import download_worker  # noqa: E402


class FakeXhsRiskBlocked(RuntimeError):
    """模拟小红书风控冷却异常。"""


class FakeXhsFatal(RuntimeError):
    """模拟小红书确定性失败异常。"""


class FakeIGNoCookie(RuntimeError):
    """模拟 Instagram 缺少 Cookie 异常。"""


class FakeHttpResponseError(RuntimeError):
    """模拟 requests/httpx 风格带 response.status_code 的异常。"""

    def __init__(self, message, status_code):
        super().__init__(message)
        self.response = types.SimpleNamespace(status_code=status_code)


class FakeLog:
    """捕获所有日志用于断言脱敏与行为。"""

    def __init__(self):
        self.records = []

    def info(self, msg):
        self.records.append(("info", str(msg)))

    def warning(self, msg):
        self.records.append(("warning", str(msg)))

    def error(self, msg):
        self.records.append(("error", str(msg)))

    def all_text(self):
        return "\n".join(msg for _, msg in self.records)


class FakeQueueManager:
    """纯内存队列桩，按 queue_manager.py 契约模拟加锁持久化与人工重试。"""

    def __init__(self, items=None):
        self.items = [dict(it) for it in (items or [])]
        self.calls = []

    def load_queue(self):
        return [dict(it) for it in self.items]

    def cleanup_queue(self):
        self.calls.append(("cleanup_queue",))

    def claim_next_pending(self, predicate=None):
        self.calls.append(("claim_next_pending",))
        for it in self.items:
            if it.get("status") != "pending":
                continue
            if predicate is not None and not predicate(it):
                continue
            it["status"] = "processing"
            it["started_at"] = "2026-12-26 17:00:00"
            return dict(it)
        return None

    def update_item(self, item_id, patch):
        self.calls.append(("update_item", item_id, dict(patch)))
        for it in self.items:
            if it.get("id") == item_id:
                it.update(patch)
                if patch.get("status") == "failed" and not patch.get("failed_at"):
                    it["failed_at"] = "2026-12-26 17:00:01"
                elif (
                    patch.get("status") == "done"
                    and str(it.get("message", "")).startswith("⚠️")
                    and not patch.get("warned_at")
                ):
                    it["warned_at"] = "2026-12-26 17:00:01"
                return True
        return False

    def remove_items(self, ids):
        id_set = set(ids)
        self.calls.append(("remove_items", list(ids)))
        before = len(self.items)
        self.items = [it for it in self.items if it.get("id") not in id_set]
        return before - len(self.items)

    def manual_retry(self, item_id):
        """镜像 queue_manager.retry_queue_item：只重置状态与消息，不重置 retries。"""
        for it in self.items:
            if it.get("id") == item_id and it.get("status") == "failed":
                it["status"] = "pending"
                it["message"] = "手动重试中..."
                it.pop("failed_at", None)
                it.pop("started_at", None)
                return True
        return False

    def get(self, item_id):
        for it in self.items:
            if it.get("id") == item_id:
                return it
        return None


class WorkerRetryTestBase(unittest.TestCase):
    """隔离注入 download_worker 外部依赖，完全屏蔽网络、磁盘、子进程、入库与通知。"""

    def setUp(self):
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)

        self.fake_log = FakeLog()
        self.warn_list = []
        self.notifications = []
        self.ingest_calls = []
        self.audio_calls = []
        self.scan_bumps = 0
        self.xhs_cooldown_trips = 0
        self.xhs_cooldown_until_val = 0.0
        self.xhs_last_ts_val = 0.0
        self.xhs_last_writes = []
        self.wm_ticks = 0
        self.profile_calls = []

        self.download_douyin = mock.Mock(
            return_value=("douyin/2026/dy1", "抖音标题", "抖音", "抖音作者A")
        )
        self.download_xiaohongshu = mock.Mock(
            return_value=("xhs/2026/xhs1", "小红书标题", "小红书", "avatar.jpg", "小红书作者B")
        )
        self.download_x = mock.Mock(
            return_value=("x/2026/x1", "X标题", "X", "X作者C")
        )
        self.download_weibo = mock.Mock(
            return_value=("weibo/2026/wb1", "微博标题", "微博", "微博作者D")
        )
        self.download_tiktok = mock.Mock(
            return_value=("tiktok/2026/tt1", "TK标题", "TikTok", "TK作者E")
        )
        self.download_instagram = mock.Mock(
            return_value=("ig/2026/ig1", "IG标题", "Instagram", "IG作者F")
        )

        self.is_short_url = mock.Mock(return_value=False)
        self.expand_short_url = mock.Mock(side_effect=lambda u: u)
        self.is_profile_url = mock.Mock(return_value=False)
        self.canonical_profile_url = mock.Mock(side_effect=lambda u: u)
        self._sec_uid_of = mock.Mock(return_value=None)
        self._xhs_uid_of = mock.Mock(return_value=None)

        def _fake_process_profile(item):
            self.profile_calls.append(dict(item))
            item["status"] = "done"
            item["message"] = "主页已展开"

        def _fake_ensure_audio(rel):
            self.audio_calls.append(rel)

        def _fake_ingest(rel, title, url, plat, author=None, avatar=None, src_tag=""):
            self.ingest_calls.append({
                "rel": rel,
                "title": title,
                "url": url,
                "plat": plat,
                "author": author,
                "avatar": avatar,
                "src_tag": src_tag,
            })

        def _fake_bump():
            self.scan_bumps += 1

        def _fake_trip_cooldown():
            self.xhs_cooldown_trips += 1
            self.xhs_cooldown_until_val = 2000.0

        def _fake_notify(ref, reason):
            self.notifications.append((ref, reason))

        self.ensure_browser_audio = mock.Mock(side_effect=_fake_ensure_audio)
        self.ingest = mock.Mock(side_effect=_fake_ingest)
        self.bump_scan_counter = mock.Mock(side_effect=_fake_bump)
        self.process_profile = mock.Mock(side_effect=_fake_process_profile)
        self.subprocess_run = mock.Mock(
            return_value=types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        )

        self.fake_qm = FakeQueueManager()

        fake_ig_mod = types.SimpleNamespace(
            download_instagram=self.download_instagram,
            IGNoCookie=FakeIGNoCookie,
        )
        fake_qm_mod = types.SimpleNamespace(
            resolve_drain_gap=lambda item: 0,
            cleanup_queue=self.fake_qm.cleanup_queue,
            claim_next_pending=self.fake_qm.claim_next_pending,
            update_item=self.fake_qm.update_item,
            remove_items=self.fake_qm.remove_items,
        )
        fake_wm_mod = types.SimpleNamespace(
            run_once=self._fake_wm_run_once,
        )

        self._stack.enter_context(
            mock.patch.dict(
                sys.modules,
                {
                    "ig_downloader": fake_ig_mod,
                    "queue_manager": fake_qm_mod,
                    "wm_worker": fake_wm_mod,
                },
            )
        )
        self._stack.enter_context(
            mock.patch.object(download_worker.subprocess, "run", self.subprocess_run)
        )

        # 拦截 drain 写 .xhs_last 的内置 open，禁止任何真实文件写入
        def _fake_open(path, mode="r", *args, **kwargs):
            buf = io.StringIO()
            orig_write = buf.write

            def _recording_write(data):
                self.xhs_last_writes.append((path, mode, data))
                return orig_write(data)

            buf.write = _recording_write
            return buf

        self._stack.enter_context(mock.patch("builtins.open", side_effect=_fake_open))

        globals_patch = {
            "SRC_TAG": "",
            "WARN": self.warn_list,
            "log": self.fake_log,
            "XhsRiskBlocked": FakeXhsRiskBlocked,
            "XhsFatal": FakeXhsFatal,
            "XHS_MIN_GAP": 10.0,
            "_xhs_trip_cooldown": _fake_trip_cooldown,
            "_xhs_cooldown_until": lambda: self.xhs_cooldown_until_val,
            "_xhs_last_ts": lambda: self.xhs_last_ts_val,
            "_xhs_state_file": lambda name: f"/virtual/{name}",
            "_notify_failure": _fake_notify,
            "load_queue": self.fake_qm.load_queue,
            "is_short_url": self.is_short_url,
            "expand_short_url": self.expand_short_url,
            "is_profile_url": self.is_profile_url,
            "canonical_profile_url": self.canonical_profile_url,
            "_sec_uid_of": self._sec_uid_of,
            "_xhs_uid_of": self._xhs_uid_of,
            "process_profile": self.process_profile,
            "download_douyin": self.download_douyin,
            "download_xiaohongshu": self.download_xiaohongshu,
            "download_x": self.download_x,
            "download_weibo": self.download_weibo,
            "download_tiktok": self.download_tiktok,
            "ensure_browser_audio": self.ensure_browser_audio,
            "ingest": self.ingest,
            "bump_scan_counter": self.bump_scan_counter,
        }
        for attr, val in globals_patch.items():
            self._stack.enter_context(
                mock.patch.object(download_worker, attr, val, create=True)
            )

    def _fake_wm_run_once(self):
        self.wm_ticks += 1

    def _make_item(self, url="https://www.douyin.com/video/12345", **extra):
        item = {
            "id": 101,
            "url": url,
            "original_url": url,
            "status": "processing",
            "type": "single",
        }
        item.update(extra)
        return item

    def _assert_has_chinese_next_step(self, msg):
        self.assertIn("下一步", msg, f"缺少中文下一步提示: {msg}")

    def _assert_no_secrets_leaked(self, item, forbidden_tokens):
        texts = [str(item.get("message", "")), self.fake_log.all_text()]
        for ref, reason in self.notifications:
            texts.append(str(ref))
            texts.append(str(reason))
        combined = "\n".join(texts)
        for secret in forbidden_tokens:
            self.assertNotIn(secret, combined, f"敏感信息泄露({secret}): {combined}")


class TestTransientNetworkRetry(WorkerRetryTestBase):
    """明确临时网络超时、断连和 5xx 在现有 2 次重试上限内自动重试。"""

    def test_timeout_retries_up_to_two_then_fails_with_hint(self):
        self.download_douyin.side_effect = TimeoutError("Read timed out")
        item = self._make_item()

        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["retries"], 1)
        self.assertIn("(1/2)", item["message"])
        self.assertEqual(self.notifications, [])

        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["retries"], 2)
        self.assertIn("(2/2)", item["message"])
        self.assertEqual(self.notifications, [])

        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 2)
        self._assert_has_chinese_next_step(item["message"])
        self.assertEqual(len(self.notifications), 1)

    def test_transient_timeout_variants_are_retryable(self):
        cases = [
            socket.timeout("timed out"),
            urllib.error.URLError(TimeoutError("connect timed out")),
            OSError(errno.ETIMEDOUT, "Connection timed out"),
            RuntimeError("请求超时: read timed out"),
            RuntimeError("curl: (28) Operation timed out"),
        ]
        for exc in cases:
            with self.subTest(exc=repr(exc)):
                self.notifications.clear()
                self.download_douyin.side_effect = exc
                item = self._make_item()
                download_worker.process_one(item)
                self.assertEqual(item["status"], "pending")
                self.assertEqual(item["retries"], 1)
                self.assertEqual(self.notifications, [])

    def test_transient_disconnect_variants_are_retryable(self):
        cases = [
            ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            http.client.IncompleteRead(b"partial"),
            ssl.SSLEOFError("EOF occurred in violation of protocol"),
            urllib.error.URLError(ConnectionAbortedError("Connection aborted")),
            RuntimeError("网络连接断开: Connection reset by peer"),
            RuntimeError("curl: (56) Recv failure: Connection reset"),
        ]
        for exc in cases:
            with self.subTest(exc=repr(exc)):
                self.notifications.clear()
                self.download_x.side_effect = exc
                item = self._make_item(url="https://x.com/alice/status/999")
                download_worker.process_one(item)
                self.assertEqual(item["status"], "pending")
                self.assertEqual(item["retries"], 1)
                self.assertEqual(self.notifications, [])

    def test_transient_http_5xx_variants_are_retryable(self):
        cases = [
            urllib.error.HTTPError(
                "https://weibo.com/1/2", 502, "Bad Gateway", {}, None
            ),
            FakeHttpResponseError("503 Server Error", status_code=503),
            RuntimeError("HTTP 504 Gateway Timeout"),
            RuntimeError("服务端返回 500 Internal Server Error"),
        ]
        for exc in cases:
            with self.subTest(exc=repr(exc)):
                self.notifications.clear()
                self.download_weibo.side_effect = exc
                item = self._make_item(url="https://weibo.com/123/AbCd")
                download_worker.process_one(item)
                self.assertEqual(item["status"], "pending")
                self.assertEqual(item["retries"], 1)
                self.assertEqual(self.notifications, [])

    def test_retries_none_normalized_without_type_error(self):
        self.download_douyin.side_effect = TimeoutError("timed out")
        item = self._make_item(retries=None)
        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["retries"], 1)

    def test_expand_short_url_transient_timeout_retries_cleanly(self):
        self.is_short_url.return_value = True
        self.expand_short_url.side_effect = TimeoutError("connect timed out")
        item = self._make_item(url="https://v.douyin.com/iShort/")
        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["retries"], 1)
        self.assertEqual(self.notifications, [])


class TestNonRetryableFailures(WorkerRetryTestBase):
    """非临时异常直接失败，已分类错误给出下一步，未知错误保留脱敏摘要。"""

    def _assert_immediate_failed(self, exc, url="https://www.douyin.com/video/12345",
                                 downloader_attr="download_douyin", expected_keywords=(),
                                 expected_detail=None):
        self.notifications.clear()
        getattr(self, downloader_attr).side_effect = exc
        item = self._make_item(url=url)
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed", f"不应自动重试: {exc!r} -> {item}")
        self.assertEqual(item["retries"], 0, f"非重试错误不应增加 retries: {exc!r}")
        if expected_detail is None:
            self._assert_has_chinese_next_step(item["message"])
        else:
            self.assertTrue(item['message'].startswith('下载失败：'))
            self.assertIn(expected_detail, item['message'])
        self.assertEqual(len(self.notifications), 1)
        for kw in expected_keywords:
            self.assertIn(kw, item["message"], f"缺少关键词 {kw}: {item['message']}")
        return item

    def test_dir_conflict_not_retried(self):
        for exc in (
            FileExistsError(errno.EEXIST, "File exists", "/data/old_dir"),
            OSError(errno.ENOTEMPTY, "Directory not empty"),
            RuntimeError("旧目录冲突: 目标目录已存在"),
        ):
            with self.subTest(exc=repr(exc)):
                self._assert_immediate_failed(exc, expected_keywords=("目录",))

    def test_identity_unknown_not_retried(self):
        for exc in (
            RuntimeError("作者身份不明，无法归档"),
            RuntimeError("无法解析作者: missing uid"),
            RuntimeError("unknown identity for post"),
        ):
            with self.subTest(exc=repr(exc)):
                self._assert_immediate_failed(exc, expected_keywords=("身份",))

    def test_media_missing_or_unverified_source_not_retried(self):
        for exc in (
            RuntimeError("图片缺失：期望 6 张仅获取到 4 张"),
            RuntimeError("来源无法核实，拒绝落盘"),
            RuntimeError("source verification failed: unverified origin"),
        ):
            with self.subTest(exc=repr(exc)):
                self._assert_immediate_failed(
                    exc, expected_keywords=("图片", "来源")
                )

    def test_permission_and_disk_not_retried(self):
        for exc in (
            PermissionError(errno.EACCES, "Permission denied", "/media/x"),
            OSError(errno.ENOSPC, "No space left on device"),
            OSError(errno.EROFS, "Read-only file system"),
            RuntimeError("磁盘空间不足，写入失败"),
            RuntimeError("目录权限不足，不可写"),
        ):
            with self.subTest(exc=repr(exc)):
                self._assert_immediate_failed(exc, expected_keywords=("权限", "磁盘"))

    def test_login_and_risk_control_not_retried(self):
        cases = [
            (
                FakeIGNoCookie("Instagram 缺少 cookie"),
                "https://www.instagram.com/p/ABC/",
                "download_instagram",
            ),
            (
                urllib.error.HTTPError("https://x.com/u/status/1", 401, "Unauthorized", {}, None),
                "https://x.com/u/status/1",
                "download_x",
            ),
            (
                urllib.error.HTTPError("https://x.com/u/status/1", 403, "Forbidden", {}, None),
                "https://x.com/u/status/1",
                "download_x",
            ),
            (
                FakeHttpResponseError("429 Too Many Requests", status_code=429),
                "https://weibo.com/1/2",
                "download_weibo",
            ),
            (
                RuntimeError("登录态失效，请重新登录 Cookie expired"),
                "https://www.tiktok.com/@u/video/1",
                "download_tiktok",
            ),
            (
                # 含 503 但明确是风控/人机验证，风控优先，不得按 5xx 重试
                RuntimeError("触发风控拦截 HTTP 503 请完成人机验证"),
                "https://www.douyin.com/video/12345",
                "download_douyin",
            ),
        ]
        for exc, url, attr in cases:
            with self.subTest(exc=repr(exc)):
                self._assert_immediate_failed(exc, url=url, downloader_attr=attr)

    def test_unknown_and_non_transient_errors_not_retried(self):
        cases = [
            (ValueError('unexpected json schema'), 'unexpected json schema'),
            (KeyError('aweme_detail'), 'aweme_detail'),
            (urllib.error.HTTPError('https://www.douyin.com/video/1', 404, 'Not Found', {}, None), '404'),
            (ssl.SSLCertVerificationError('certificate verify failed'), 'certificate verify failed'),
            # URL 里含 502 不得被误判成 HTTP 5xx
            (RuntimeError('解析失败 https://example.com/status/502'), '解析失败 [已脱敏链接]'),
            # 本地队列锁超时不得误判成网络超时
            (TimeoutError('获取队列文件锁超时'), '获取队列文件锁超时'),
        ]
        for exc, detail in cases:
            with self.subTest(exc=repr(exc)):
                item = self._assert_immediate_failed(exc, expected_detail=detail)
                self._assert_no_secrets_leaked(item, ['example.com', 'douyin.com'])
        self._assert_immediate_failed(RuntimeError())

    def test_xhs_fatal_preserves_non_retry_and_sanitizes(self):
        self.download_xiaohongshu.side_effect = FakeXhsFatal(
            "笔记已失效 https://www.xiaohongshu.com/explore/abc?xsec_token=SECRET_XHS"
        )
        item = self._make_item(
            url="https://www.xiaohongshu.com/explore/abc?xsec_token=SECRET_XHS"
        )
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 2)
        self._assert_has_chinese_next_step(item["message"])
        self.assertEqual(len(self.notifications), 1)
        self._assert_no_secrets_leaked(
            item, ["https://", "xiaohongshu.com", "SECRET_XHS", "xsec_token"]
        )


class TestPostDownloadAndIngestProtection(WorkerRetryTestBase):
    """开始入库或已有落盘结果后发生任何异常（含超时/断连/5xx）都不得盲目重下。"""

    def test_ensure_browser_audio_timeout_after_download_not_retried(self):
        self.ensure_browser_audio.side_effect = TimeoutError("ffmpeg audio timed out")
        item = self._make_item()
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 0)
        self.assertEqual(item["path"], "douyin/2026/dy1")
        self.assertIn("落盘", item["message"])
        self._assert_has_chinese_next_step(item["message"])
        self.assertEqual(len(self.notifications), 1)
        self.ingest.assert_not_called()

    def test_ingest_transient_errors_not_retried(self):
        for exc in (
            TimeoutError("ingest db timeout"),
            ConnectionResetError("Connection reset by peer"),
            FakeHttpResponseError("HTTP 503 Service Unavailable", status_code=503),
        ):
            with self.subTest(exc=repr(exc)):
                self.notifications.clear()
                self.ingest.side_effect = exc
                item = self._make_item()
                download_worker.process_one(item)
                self.assertEqual(item["status"], "failed")
                self.assertEqual(item["retries"], 0)
                self.assertEqual(item["path"], "douyin/2026/dy1")
                self.assertIn("入库", item["message"])
                self._assert_has_chinese_next_step(item["message"])
                self.assertEqual(len(self.notifications), 1)

    def test_bump_scan_counter_failure_after_ingest_not_retried(self):
        self.bump_scan_counter.side_effect = ConnectionResetError("connection reset")
        item = self._make_item()
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 0)
        self.assertIn("入库", item["message"])
        self._assert_has_chinese_next_step(item["message"])
        self.assertEqual(len(self.notifications), 1)

    def test_downloader_partial_landed_output_not_retried(self):
        err = TimeoutError("下载中断，部分文件已写入磁盘")
        err.landed = True
        self.download_douyin.side_effect = err
        item = self._make_item()
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 0)
        self.assertIn("落盘", item["message"])
        self._assert_has_chinese_next_step(item["message"])

    def test_existing_item_path_prevents_blind_auto_retry(self):
        self.download_douyin.side_effect = TimeoutError("read timed out")
        item = self._make_item(path="douyin/2026/already_landed")
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retries"], 0)
        self.assertIn("落盘", item["message"])
        self._assert_has_chinese_next_step(item["message"])


class TestSecretAndUrlSanitization(WorkerRetryTestBase):
    """错误提示、通知与日志均不得泄露 URL、代理账密、Cookie、Bearer/JWT 等凭据。"""

    SENSITIVE_URL = (
        "https://alice:TopPass99@www.xiaohongshu.com/explore/67890"
        "?xsec_token=XSEC_SECRET_123&token=TOK_URL_456"
    )
    SENSITIVE_ERR = (
        "HTTP 502 fetching https://cdn.example.com/media/1.jpg?sig=SIG_SECRET_789 "
        "via http://proxyuser:ProxyPass88@proxy.corp.com:8080 "
        "Cookie: web_session=COOKIE_SECRET_AAA; a1=COOKIE_B "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJ1IjoxfQ.JWT_SECRET_BBB "
        "api_key=sk-SecretKeyValue99999"
    )
    FORBIDDEN = [
        "https://",
        "http://",
        "xiaohongshu.com",
        "cdn.example.com",
        "proxy.corp.com",
        "TopPass99",
        "ProxyPass88",
        "XSEC_SECRET_123",
        "TOK_URL_456",
        "SIG_SECRET_789",
        "COOKIE_SECRET_AAA",
        "JWT_SECRET_BBB",
        "sk-SecretKeyValue99999",
    ]

    def test_no_leak_during_retry_and_after_exhaustion(self):
        self.download_xiaohongshu.side_effect = FakeHttpResponseError(
            self.SENSITIVE_ERR, status_code=502
        )
        item = self._make_item(url=self.SENSITIVE_URL)

        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self._assert_no_secrets_leaked(item, self.FORBIDDEN)

        download_worker.process_one(item)
        download_worker.process_one(item)
        self.assertEqual(item["status"], "failed")
        self._assert_has_chinese_next_step(item["message"])
        self.assertEqual(len(self.notifications), 1)
        self._assert_no_secrets_leaked(item, self.FORBIDDEN)

    def test_no_leak_on_non_retryable_and_xhs_cooldown(self):
        self.download_xiaohongshu.side_effect = FakeXhsRiskBlocked(self.SENSITIVE_ERR)
        item = self._make_item(url=self.SENSITIVE_URL)
        download_worker.process_one(item)
        self.assertEqual(item["status"], "pending")
        self.assertIn("小红书风控冷却30分钟", item["message"])
        self.assertEqual(self.notifications, [])
        self._assert_no_secrets_leaked(item, self.FORBIDDEN)

        self.fake_log.records.clear()
        self.download_xiaohongshu.side_effect = RuntimeError(
            "403 Forbidden: " + self.SENSITIVE_ERR
        )
        item2 = self._make_item(id=102, url=self.SENSITIVE_URL)
        download_worker.process_one(item2)
        self.assertEqual(item2["status"], "failed")
        self._assert_has_chinese_next_step(item2["message"])
        self.assertEqual(len(self.notifications), 1)
        self._assert_no_secrets_leaked(item2, self.FORBIDDEN)


class TestPreservedBehaviorsAndDrain(WorkerRetryTestBase):
    """保留小红书冷却、跨平台绕行、人工重试、队列锁持久化、作者传递与成功逻辑。"""

    def test_xhs_cooldown_and_cross_platform_bypass_in_drain(self):
        xhs_url = "https://www.xiaohongshu.com/explore/note1"
        dy_url = "https://www.douyin.com/video/vid1"
        self.fake_qm.items = [
            {"id": 1, "url": xhs_url, "original_url": xhs_url, "status": "pending", "type": "single"},
            {"id": 2, "url": dy_url, "original_url": dy_url, "status": "pending", "type": "single"},
        ]

        # 第一次 drain：小红书触发风控冷却，落回 pending，不记失败通知
        self.download_xiaohongshu.side_effect = FakeXhsRiskBlocked("触发滑动验证")
        with mock.patch.object(download_worker.time, "time", return_value=1000.0):
            download_worker.drain()

        self.assertEqual(self.xhs_cooldown_trips, 1)
        self.assertEqual(self.notifications, [])
        xhs_after = self.fake_qm.get(1)
        self.assertEqual(xhs_after["status"], "pending")
        self.assertEqual(xhs_after["retries"], 0)
        self.assertIn("小红书风控冷却30分钟", xhs_after["message"])
        self.assertTrue(any(c[0] == "update_item" and c[1] == 1 for c in self.fake_qm.calls))
        self.assertTrue(len(self.xhs_last_writes) >= 1)

        # 第二次 drain：仍在小红书冷却期内，跨平台绕行领取抖音任务并成功移除
        with mock.patch.object(download_worker.time, "time", return_value=1100.0):
            download_worker.drain()

        self.assertIsNone(self.fake_qm.get(2))
        self.assertEqual(self.fake_qm.get(1)["status"], "pending")
        self.assertTrue(any(c == ("remove_items", [2]) for c in self.fake_qm.calls))
        self.assertEqual(self.ingest_calls[-1]["author"], "抖音作者A")
        self.assertIsNone(self.ingest_calls[-1]["avatar"])

        # 第三次 drain：队列仅剩冷却中的小红书任务，不执行 wm_worker
        with mock.patch.object(download_worker.time, "time", return_value=1200.0):
            download_worker.drain()
        self.assertEqual(self.wm_ticks, 0)

        # 第四次 drain：冷却期结束，小红书恢复执行并传递 author 与 avatar
        self.download_xiaohongshu.side_effect = None
        with mock.patch.object(download_worker.time, "time", return_value=2100.0):
            download_worker.drain()

        self.assertIsNone(self.fake_qm.get(1))
        self.download_xiaohongshu.assert_called_with(xhs_url, include_author=True)
        self.assertEqual(self.ingest_calls[-1]["plat"], "小红书")
        self.assertEqual(self.ingest_calls[-1]["author"], "小红书作者B")
        self.assertEqual(self.ingest_calls[-1]["avatar"], "avatar.jpg")

    def test_manual_retry_after_non_retryable_failure_succeeds(self):
        dy_url = "https://www.douyin.com/video/manual1"
        self.fake_qm.items = [
            {"id": 10, "url": dy_url, "original_url": dy_url, "status": "pending", "type": "single"},
        ]
        self.download_douyin.side_effect = PermissionError(errno.EACCES, "Permission denied")

        with mock.patch.object(download_worker.time, "time", return_value=1000.0):
            download_worker.drain()

        failed_item = self.fake_qm.get(10)
        self.assertEqual(failed_item["status"], "failed")
        self.assertEqual(failed_item["retries"], 0)
        self.assertIn("failed_at", failed_item)

        # 人工修复权限后手动重试
        self.assertTrue(self.fake_qm.manual_retry(10))
        self.download_douyin.side_effect = None
        with mock.patch.object(download_worker.time, "time", return_value=1020.0):
            download_worker.drain()

        self.assertIsNone(self.fake_qm.get(10))
        self.assertTrue(any(c == ("remove_items", [10]) for c in self.fake_qm.calls))

    def test_manual_retry_after_exhausted_transient_retries_respects_limit(self):
        dy_url = "https://www.douyin.com/video/manual2"
        self.fake_qm.items = [
            {"id": 11, "url": dy_url, "original_url": dy_url, "status": "pending", "type": "single"},
        ]
        self.download_douyin.side_effect = TimeoutError("timed out")

        for ts in (1000.0, 1020.0, 1040.0):
            with mock.patch.object(download_worker.time, "time", return_value=ts):
                download_worker.drain()

        it = self.fake_qm.get(11)
        self.assertEqual(it["status"], "failed")
        self.assertEqual(it["retries"], 2)

        # 人工重试一次仍超时：不得再自动重回 pending
        self.assertTrue(self.fake_qm.manual_retry(11))
        with mock.patch.object(download_worker.time, "time", return_value=1060.0):
            download_worker.drain()
        it = self.fake_qm.get(11)
        self.assertEqual(it["status"], "failed")
        self.assertEqual(it["retries"], 2)

        # 再次人工重试且恢复成功：归零 retries 并移除队列
        self.assertTrue(self.fake_qm.manual_retry(11))
        self.download_douyin.side_effect = None
        with mock.patch.object(download_worker.time, "time", return_value=1080.0):
            download_worker.drain()
        self.assertIsNone(self.fake_qm.get(11))

    def test_success_with_warning_persists_via_update_item_not_removed(self):
        dy_url = "https://www.douyin.com/video/warn1"
        self.fake_qm.items = [
            {"id": 20, "url": dy_url, "original_url": dy_url, "status": "pending", "type": "single", "retries": 1},
        ]

        def _download_with_warn(url):
            download_worker.WARN.append("部分字幕缺失")
            download_worker.SRC_TAG = "douyin_web"
            return ("douyin/2026/w1", "带告警视频", "抖音", "作者W")

        self.download_douyin.side_effect = _download_with_warn
        self.subprocess_run.side_effect = RuntimeError("fix_covers failed")

        with mock.patch.object(download_worker.time, "time", return_value=1000.0):
            download_worker.drain()

        kept = self.fake_qm.get(20)
        self.assertIsNotNone(kept)
        self.assertEqual(kept["status"], "done")
        self.assertEqual(kept["retries"], 0)
        self.assertEqual(kept["title"], "带告警视频")
        self.assertEqual(kept["path"], "douyin/2026/w1")
        self.assertTrue(kept["message"].startswith("⚠️ "))
        self.assertEqual(download_worker.WARN, [])
        self.assertEqual(self.scan_bumps, 1)
        self.assertEqual(self.ingest_calls[-1]["author"], "作者W")
        self.assertEqual(self.ingest_calls[-1]["src_tag"], "douyin_web")
        self.assertFalse(any(c[0] == "remove_items" for c in self.fake_qm.calls))

    def test_author_passing_all_platforms_and_queue_persistence_keys(self):
        platform_cases = [
            ("https://www.douyin.com/video/1", "抖音", "抖音作者A", None),
            ("https://www.xiaohongshu.com/explore/2", "小红书", "小红书作者B", "avatar.jpg"),
            ("https://x.com/u/status/3", "X", "X作者C", None),
            ("https://weibo.com/u/4", "微博", "微博作者D", None),
            ("https://www.tiktok.com/@u/video/5", "TikTok", "TK作者E", None),
            ("https://www.instagram.com/p/6/", "Instagram", "IG作者F", None),
        ]
        for idx, (url, plat, author, avatar) in enumerate(platform_cases, start=1):
            with self.subTest(plat=plat):
                item = self._make_item(id=200 + idx, url=url, original_url=f"{url}?orig=1", retries=1)
                download_worker.process_one(item)
                self.assertEqual(item["status"], "done")
                self.assertEqual(item["retries"], 0)
                self.assertEqual(item["message"], "完成")
                call = self.ingest_calls[-1]
                self.assertEqual(call["plat"], plat)
                self.assertEqual(call["author"], author)
                self.assertEqual(call["avatar"], avatar)
                self.assertEqual(call["url"], f"{url}?orig=1")

    def test_drain_persists_exact_existing_patch_schema(self):
        dy_url = "https://www.douyin.com/video/schema1"
        self.fake_qm.items = [
            {"id": 30, "url": dy_url, "original_url": dy_url, "status": "pending", "type": "single"},
        ]
        self.download_douyin.side_effect = RuntimeError("旧目录冲突")
        with mock.patch.object(download_worker.time, "time", return_value=1000.0):
            download_worker.drain()

        update_calls = [c for c in self.fake_qm.calls if c[0] == "update_item"]
        self.assertEqual(len(update_calls), 1)
        _, item_id, patch = update_calls[0]
        self.assertEqual(item_id, 30)
        self.assertEqual(
            set(patch.keys()),
            {"status", "message", "retries", "type", "url", "title", "path"},
        )
        self.assertEqual(patch["status"], "failed")
        self.assertEqual(patch["retries"], 0)

    def test_short_url_profile_routing_preserved(self):
        self.is_short_url.return_value = True
        self.expand_short_url.side_effect = None
        self.expand_short_url.return_value = "https://www.iesdouyin.com/share/user/MS4wLjAB"
        self.is_profile_url.return_value = True
        self.canonical_profile_url.side_effect = None
        self.canonical_profile_url.return_value = "https://www.douyin.com/user/MS4wLjAB"
        item = self._make_item(url="https://v.douyin.com/profileShort/")

        download_worker.process_one(item)
        self.assertEqual(item["type"], "profile")
        self.assertEqual(item["url"], "https://www.douyin.com/user/MS4wLjAB")
        self.assertEqual(item["status"], "done")
        self.assertEqual(len(self.profile_calls), 1)
        self.download_douyin.assert_not_called()


if __name__ == "__main__":
    unittest.main()
