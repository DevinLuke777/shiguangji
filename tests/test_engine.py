#!/usr/bin/env python3
"""
拾光集 1.1.0 引擎单元测试与真实多进程测试。
严格使用独立临时目录、测试 config/logger/wm_worker 桩与模拟 process_one，
不访问网络、不使用真实媒体或外部程序。
"""
import importlib
import json
import multiprocessing
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _StubLogger:
    """将日志同时写入内存与可选 JSONL 文件，便于跨进程检查。"""

    def __init__(self, log_file=None):
        self.records = []
        self.log_file = log_file

    def _emit(self, level, msg):
        entry = {"level": level, "msg": str(msg), "pid": os.getpid()}
        self.records.append(entry)
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except Exception:
                pass

    def debug(self, msg):
        self._emit("DEBUG", msg)

    def info(self, msg):
        self._emit("INFO", msg)

    def warning(self, msg):
        self._emit("WARNING", msg)

    def error(self, msg):
        self._emit("ERROR", msg)


def _bootstrap_sandbox(
    workdir,
    *,
    worker_lock=None,
    set_worker_lock_attr=False,
    wm_mode="noop",
    wm_log_file=None,
    log_file=None,
    xhs_cooldown_until=0.0,
    xhs_min_gap=10.0,
):
    """在当前进程安装隔离的 config/logger/wm_worker 桩，并重新加载被测模块。"""
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)

    import config
    cfg = types.ModuleType("config")
    # Spawned workers also import utils and the full worker configuration.
    for key, value in vars(config).items():
        if key.isupper() and key != 'WORKER_LOCK':
            setattr(cfg, key, value)
    cfg.MEDIA_ROOT = workdir
    cfg.DB_PATH = os.path.join(workdir, 'test.db')
    cfg.QUEUE_FILE = os.path.join(workdir, "queue.json")
    cfg.QUEUE_LOCK = os.path.join(workdir, "queue.lock")
    if set_worker_lock_attr or worker_lock is not None:
        cfg.WORKER_LOCK = worker_lock

    stub_log = _StubLogger(log_file=log_file)
    logger_mod = types.ModuleType("logger")
    logger_mod.log = stub_log

    wm_mod = types.ModuleType("wm_worker")

    def _run_once():
        if wm_log_file:
            with open(wm_log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"pid": os.getpid(), "ts": time.time()}) + "\n")
        if wm_mode == "raise":
            raise RuntimeError("模拟水印处理失败")

    wm_mod.run_once = _run_once

    sys.modules["config"] = cfg
    sys.modules["logger"] = logger_mod
    sys.modules["wm_worker"] = wm_mod

    for mod_name in ("queue_manager", "download_worker"):
        sys.modules.pop(mod_name, None)

    qm = importlib.import_module("queue_manager")
    wt = importlib.import_module("download_worker")

    wt.log = stub_log
    wt.XHS_MIN_GAP = xhs_min_gap
    wt._xhs_cooldown_until = lambda: xhs_cooldown_until
    wt._xhs_state_file = lambda name: os.path.join(workdir, name)

    def _xhs_last_ts():
        p = os.path.join(workdir, ".xhs_last")
        if not os.path.isfile(p):
            return 0.0
        try:
            with open(p, "r", encoding="utf-8") as f:
                return float(f.read().strip())
        except Exception:
            return 0.0

    wt._xhs_last_ts = _xhs_last_ts
    return qm, wt, stub_log


def _append_jsonl(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _read_jsonl(path):
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


# ---------------- 多进程顶层入口（兼容 spawn） ----------------


def _proc_add_urls(workdir, urls, ready_q, go_ev, result_q):
    qm, _, _ = _bootstrap_sandbox(workdir)
    if ready_q is not None:
        ready_q.put(os.getpid())
    if go_ev is not None:
        go_ev.wait(timeout=15)
    results = []
    for u in urls:
        results.append(qm.add_to_queue(u))
    if result_q is not None:
        result_q.put(results)


def _proc_claim_race(workdir, ready_q, go_ev, result_q):
    qm, _, _ = _bootstrap_sandbox(workdir)
    ready_q.put(os.getpid())
    go_ev.wait(timeout=15)
    claimed = qm.claim_next_pending()
    result_q.put((os.getpid(), claimed["id"] if claimed else None))


def _proc_run_worker(workdir, opts, started_ev=None, release_ev=None, result_q=None):
    qm, wt, stub_log = _bootstrap_sandbox(
        workdir,
        worker_lock=opts.get("worker_lock"),
        set_worker_lock_attr=opts.get("set_worker_lock_attr", False),
        wm_mode=opts.get("wm_mode", "noop"),
        wm_log_file=opts.get("wm_log_file"),
        log_file=opts.get("log_file"),
        xhs_cooldown_until=opts.get("xhs_cooldown_until", 0.0),
        xhs_min_gap=opts.get("xhs_min_gap", 10.0),
    )
    events_file = opts.get("events_file")
    executed = []

    def _fake_process_one(target):
        rec = {
            "pid": os.getpid(),
            "id": target.get("id"),
            "url": target.get("url"),
            "status_on_enter": target.get("status"),
        }
        executed.append(rec)
        if events_file:
            _append_jsonl(events_file, rec)

        subtasks = opts.get("add_subtasks")
        if subtasks:
            qm.add_sub_tasks(target["id"], subtasks, opts.get("subtasks_platform", "douyin"))

        if started_ev is not None:
            started_ev.set()

        crash_mode = opts.get("crash_mode")
        if crash_mode == "os_exit":
            os._exit(opts.get("exit_code", 42))
        if crash_mode == "hang_for_kill":
            time.sleep(30)

        if release_ev is not None:
            release_ev.wait(timeout=15)

        outcome = opts.get("outcome", "done")
        if outcome == "done":
            target["status"] = "done"
            target["message"] = "模拟下载完成"
            target["title"] = "mock_title"
            target["path"] = os.path.join(workdir, "mock.mp4")
        elif outcome == "warn":
            target["status"] = "done"
            target["message"] = "⚠️ 模拟部分资源缺失"
        elif outcome == "failed":
            target["status"] = "failed"
            target["message"] = opts.get("fail_msg", "模拟下载失败")
            target["retries"] = (target.get("retries") or 0) + 1

    wt.process_one = _fake_process_one

    entry = opts.get("entry", "main")
    t0 = time.monotonic()
    if entry == "drain":
        wt.drain()
    else:
        wt.main()
    elapsed = time.monotonic() - t0

    if result_q is not None:
        result_q.put(
            {
                "pid": os.getpid(),
                "elapsed": elapsed,
                "executed": executed,
                "logs": stub_log.records,
            }
        )


# ---------------- 测试用例 ----------------


class TestQueueAndWorkerEngine(unittest.TestCase):
    def setUp(self):
        # Child processes inherit these settings. Pacing is covered in test_pace.
        gaps = mock.patch.dict(os.environ, SGJ_SUBTASK_GAP='0', SGJ_TASK_GAP='0')
        gaps.start()
        self.addCleanup(gaps.stop)
        self._saved_modules = {
            k: sys.modules.get(k)
            for k in ("config", "logger", "wm_worker", "queue_manager", "download_worker", "utils", "gallery_check")
        }
        self.tmpdir_obj = tempfile.TemporaryDirectory(prefix="sgj110_test_")
        self.workdir = self.tmpdir_obj.name
        self.ctx = multiprocessing.get_context("spawn")
        self.addCleanup(self._restore_sandbox)
        self.qm, self.wt, self.log = _bootstrap_sandbox(self.workdir)

    def _restore_sandbox(self):
        for k, v in self._saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self.tmpdir_obj.cleanup()

    def _queue_file(self):
        return os.path.join(self.workdir, "queue.json")

    def _queue_lock(self):
        return os.path.join(self.workdir, "queue.lock")

    def _default_worker_lock(self):
        return os.path.abspath(self._queue_lock()) + ".worker"

    def _wait_ready(self, ready_q, count, timeout=15):
        deadline = time.monotonic() + timeout
        got = 0
        while got < count:
            remain = max(0.05, deadline - time.monotonic())
            ready_q.get(timeout=remain)
            got += 1

    # 1. 短锁释放不 unlink + 真实多进程高并发队列读改写无丢数据无 ID 冲突
    def test_short_lock_no_unlink_and_concurrent_queue_writes(self):
        init_res = self.qm.add_to_queue("https://example.com/init")
        self.assertTrue(init_res["ok"])
        self.assertTrue(os.path.isfile(self._queue_lock()))
        initial_inode = os.stat(self._queue_lock()).st_ino

        num_procs = 6
        per_proc = 15
        ready_q = self.ctx.Queue()
        go_ev = self.ctx.Event()
        result_q = self.ctx.Queue()
        procs = []
        expected_urls = {"https://example.com/init"}

        for p_idx in range(num_procs):
            urls = [f"https://example.com/p{p_idx}/item{i}" for i in range(per_proc)]
            expected_urls.update(urls)
            p = self.ctx.Process(
                target=_proc_add_urls,
                args=(self.workdir, urls, ready_q, go_ev, result_q),
            )
            p.start()
            procs.append(p)

        self._wait_ready(ready_q, num_procs)
        go_ev.set()

        # Drain the pipe before joining so a full pipe cannot block worker exit.
        results = [result_q.get(timeout=20) for _ in procs]
        for p in procs:
            p.join(timeout=20)
            self.assertEqual(p.exitcode, 0)

        for res_list in results:
            self.assertEqual(len(res_list), per_proc)
            self.assertTrue(all(r.get("ok") for r in res_list))

        q = self.qm.load_queue()
        self.assertEqual(len(q), 1 + num_procs * per_proc)
        self.assertEqual({it["url"] for it in q}, expected_urls)
        self.assertEqual(len({it["id"] for it in q}), len(q), "并发入队不得产生重复 id")

        # 短锁文件未被 unlink 重建（同一持久化 inode）
        self.assertTrue(os.path.isfile(self._queue_lock()))
        self.assertEqual(os.stat(self._queue_lock()).st_ino, initial_inode)

    # 2. 真实多进程下载周期非阻塞互斥，且下载锁与队列短锁隔离、不 unlink
    def test_worker_exclusive_lock_nonblocking_and_isolated_from_queue_lock(self):
        r1 = self.qm.add_to_queue("https://example.com/v1")
        r2 = self.qm.add_to_queue("https://example.com/v2")
        self.assertTrue(r1["ok"] and r2["ok"])

        events_file = os.path.join(self.workdir, "events.jsonl")
        started_ev = self.ctx.Event()
        release_ev = self.ctx.Event()
        res1_q = self.ctx.Queue()

        p1 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"events_file": events_file}, started_ev, release_ev, res1_q),
        )
        p1.start()
        self.assertTrue(started_ev.wait(timeout=15), "worker1 未按预期进入 process_one")

        # 验证使用了独立持久下载锁文件，不与 QUEUE_LOCK 混用
        worker_lock_path = self._default_worker_lock()
        self.assertNotEqual(os.path.abspath(worker_lock_path), os.path.abspath(self._queue_lock()))
        self.assertTrue(os.path.isfile(worker_lock_path))
        worker_lock_inode = os.stat(worker_lock_path).st_ino

        # 在 worker1 持有独占下载锁期间，并发启动两个竞争 worker，必须非阻塞立即退出且不执行任务
        contenders = []
        contender_qs = []
        for _ in range(2):
            cq = self.ctx.Queue()
            cp = self.ctx.Process(
                target=_proc_run_worker,
                args=(self.workdir, {"events_file": events_file}, None, None, cq),
            )
            cp.start()
            contenders.append(cp)
            contender_qs.append(cq)

        for cp, cq in zip(contenders, contender_qs):
            cp.join(timeout=8)
            self.assertFalse(cp.is_alive(), "竞争 worker 必须非阻塞立即退出")
            self.assertEqual(cp.exitcode, 0)
            info = cq.get(timeout=5)
            self.assertEqual(info["executed"], [])

        # 同时，在 worker1 持有下载锁期间，另一进程写入队列必须不阻塞（证明未与队列短锁混用）
        add_q = self.ctx.Queue()
        p_add = self.ctx.Process(
            target=_proc_add_urls,
            args=(self.workdir, ["https://example.com/v3_during_dl"], None, None, add_q),
        )
        p_add.start()
        p_add.join(timeout=8)
        self.assertFalse(p_add.is_alive(), "下载中新增任务不得被下载锁阻塞")
        self.assertEqual(p_add.exitcode, 0)
        self.assertTrue(add_q.get(timeout=5)[0]["ok"])

        # 放行 worker1 完成 v1
        release_ev.set()
        p1.join(timeout=15)
        self.assertEqual(p1.exitcode, 0)
        info1 = res1_q.get(timeout=5)
        self.assertEqual([e["url"] for e in info1["executed"]], ["https://example.com/v1"])

        # 释放后独立下载锁持久文件依然存在且 inode 未变
        self.assertTrue(os.path.isfile(worker_lock_path))
        self.assertEqual(os.stat(worker_lock_path).st_ino, worker_lock_inode)

        # v1 完成移除，v2 与下载中新增的 v3 均完好保留
        q = self.qm.load_queue()
        self.assertEqual(
            [it["url"] for it in q],
            ["https://example.com/v2", "https://example.com/v3_during_dl"],
        )
        self.assertTrue(all(it["status"] == "pending" for it in q))

        # 若 config 误将 WORKER_LOCK 设为与 QUEUE_LOCK 同路径，仍自动回退独立锁文件不混用
        res_next_q = self.ctx.Queue()
        p_next = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {
                    "events_file": events_file,
                    "worker_lock": self._queue_lock(),
                    "set_worker_lock_attr": True,
                },
                None,
                None,
                res_next_q,
            ),
        )
        p_next.start()
        p_next.join(timeout=15)
        self.assertEqual(p_next.exitcode, 0)
        self.assertEqual(
            [e["url"] for e in res_next_q.get(timeout=5)["executed"]],
            ["https://example.com/v2"],
        )
        self.assertEqual(os.stat(worker_lock_path).st_ino, worker_lock_inode)

    # 3. 原子领取 pending（多进程竞争仅一人成功；领取失败不执行）
    def test_atomic_claim_pending_and_failed_claim_does_not_execute(self):
        added = self.qm.add_to_queue("https://example.com/single_claim")
        self.assertTrue(added["ok"])
        item_id = added["item"]["id"]

        num_procs = 5
        ready_q = self.ctx.Queue()
        go_ev = self.ctx.Event()
        result_q = self.ctx.Queue()
        procs = []
        for _ in range(num_procs):
            p = self.ctx.Process(
                target=_proc_claim_race,
                args=(self.workdir, ready_q, go_ev, result_q),
            )
            p.start()
            procs.append(p)

        self._wait_ready(ready_q, num_procs)
        go_ev.set()

        for p in procs:
            p.join(timeout=15)
            self.assertEqual(p.exitcode, 0)

        outcomes = [result_q.get(timeout=5) for _ in range(num_procs)]
        winners = [cid for _, cid in outcomes if cid is not None]
        self.assertEqual(winners, [item_id], "同一条 pending 只能被一个进程原子领取")

        # 任务已处于 processing，再次按 id 领取必须失败返回 None
        self.assertIsNone(self.qm.claim_item(item_id))

        # 直接调用 drain() 时无 pending 可领取，且因存在 processing 不得执行 process_one 或水印任务
        wm_log = os.path.join(self.workdir, "wm_claim.jsonl")
        res_q = self.ctx.Queue()
        p_drain = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"entry": "drain", "wm_log_file": wm_log}, None, None, res_q),
        )
        p_drain.start()
        p_drain.join(timeout=15)
        self.assertEqual(p_drain.exitcode, 0)
        info = res_q.get(timeout=5)
        self.assertEqual(info["executed"], [])
        self.assertEqual(_read_jsonl(wm_log), [])

    # 4. 进程异常退出（SIGKILL 与 os._exit）：崩溃恢复标记明确失败待人工重试，不自动重下，且避免立即过期
    def test_crash_recovery_sigkill_and_os_exit_mark_failed_without_immediate_expiry(self):
        # 构造一条 3 天前入队的旧任务（模拟排队超时后崩溃），一条正常待处理任务，和一条 3 天前就已失败的真正过期任务
        old_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3 * 86400))
        now_ts = time.strftime("%Y-%m-%d %H:%M:%S")
        seed = [
            {
                "id": 1001,
                "url": "https://example.com/old_crash_sigkill",
                "original_url": "https://example.com/old_crash_sigkill",
                "status": "pending",
                "type": "single",
                "created_at": old_ts,
            },
            {
                "id": 1002,
                "url": "https://example.com/next_normal",
                "original_url": "https://example.com/next_normal",
                "status": "pending",
                "type": "single",
                "created_at": now_ts,
            },
            {
                "id": 1003,
                "url": "https://example.com/truly_expired_failed",
                "original_url": "https://example.com/truly_expired_failed",
                "status": "failed",
                "type": "single",
                "message": "三天前的旧失败",
                "created_at": old_ts,
            },
        ]
        self.qm.save_queue(seed)

        events_file = os.path.join(self.workdir, "crash_events.jsonl")
        started_ev = self.ctx.Event()

        # 场景 A：SIGKILL 强制杀死正在下载的进程
        p_kill = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"events_file": events_file, "crash_mode": "hang_for_kill"},
                started_ev,
                None,
                None,
            ),
        )
        p_kill.start()
        self.assertTrue(started_ev.wait(timeout=15))
        p_kill.kill()
        p_kill.join(timeout=10)
        self.assertNotEqual(p_kill.exitcode, 0)

        # 崩溃后队列中 1001 仍遗留为 processing
        mid_q = {it["id"]: it for it in self.qm.load_queue()}
        self.assertEqual(mid_q[1001]["status"], "processing")

        # 重启新 worker 获取独占锁：应把 1001 标为明确失败待人工重试（保留不立即过期），清理 1003，执行 1002
        res_recover_q = self.ctx.Queue()
        p_recover = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"events_file": events_file}, None, None, res_recover_q),
        )
        p_recover.start()
        p_recover.join(timeout=15)
        self.assertEqual(p_recover.exitcode, 0)
        rec_info = res_recover_q.get(timeout=5)
        # 绝不自动重复下载 1001，只执行了 1002
        self.assertEqual([e["id"] for e in rec_info["executed"]], [1002])

        after_q = {it["id"]: it for it in self.qm.load_queue()}
        self.assertNotIn(1002, after_q, "正常完成的 1002 应被移除")
        self.assertNotIn(1003, after_q, "3 天前已失败的 1003 应被正常清理")
        self.assertIn(1001, after_q, "刚崩溃恢复的旧任务 1001 不得立即过期被清理")
        self.assertEqual(after_q[1001]["status"], "failed")
        self.assertTrue(after_q[1001].get("message"), "必须保留明确失败原因")
        self.assertIn("人工重试", after_q[1001]["message"])
        self.assertTrue(after_q[1001].get("failed_at"), "必须记录失败时间以防立即过期")

        # 人工重试 1001 后才允许再次下载
        self.assertTrue(self.qm.retry_queue_item(1001))
        res_retry_q = self.ctx.Queue()
        p_retry = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"events_file": events_file}, None, None, res_retry_q),
        )
        p_retry.start()
        p_retry.join(timeout=15)
        self.assertEqual(p_retry.exitcode, 0)
        self.assertEqual([e["id"] for e in res_retry_q.get(timeout=5)["executed"]], [1001])
        self.assertEqual(self.qm.load_queue(), [])

        # 场景 B：os._exit 异常退出同样可恢复
        r_exit = self.qm.add_to_queue("https://example.com/crash_os_exit")
        self.assertTrue(r_exit["ok"])
        exit_id = r_exit["item"]["id"]
        p_exit = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"crash_mode": "os_exit", "exit_code": 77}, None, None, None),
        )
        p_exit.start()
        p_exit.join(timeout=15)
        self.assertEqual(p_exit.exitcode, 77)
        self.assertEqual(self.qm.load_queue()[0]["status"], "processing")

        res_after_exit = self.ctx.Queue()
        p_recover2 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {}, None, None, res_after_exit),
        )
        p_recover2.start()
        p_recover2.join(timeout=15)
        self.assertEqual(p_recover2.exitcode, 0)
        self.assertEqual(res_after_exit.get(timeout=5)["executed"], [])
        final_q = self.qm.load_queue()
        self.assertEqual(len(final_q), 1)
        self.assertEqual(final_q[0]["id"], exit_id)
        self.assertEqual(final_q[0]["status"], "failed")
        self.assertIn("人工重试", final_q[0]["message"])

    # 5. 保护下载中新增任务与主页展开子任务不丢（完成移除与失败/告警回写两条路径）
    def test_preserve_tasks_and_subtasks_added_during_download(self):
        # 路径 A：主任务正常完成移除
        p1_res = self.qm.add_to_queue("https://douyin.com/user/demo_profile")
        self.assertTrue(p1_res["ok"])
        self.assertEqual(p1_res["item"]["type"], "profile")

        started_ev = self.ctx.Event()
        release_ev = self.ctx.Event()
        res_q = self.ctx.Queue()
        subtasks = [
            "https://example.com/sub/1",
            "https://example.com/sub/2",
        ]
        p_dl = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"add_subtasks": subtasks, "outcome": "done"},
                started_ev,
                release_ev,
                res_q,
            ),
        )
        p_dl.start()
        self.assertTrue(started_ev.wait(timeout=15))

        # 下载期间由两个外部进程并发追加新任务
        new_urls_a = [f"https://example.com/ext_a/{i}" for i in range(5)]
        new_urls_b = [f"https://example.com/ext_b/{i}" for i in range(5)]
        pa = self.ctx.Process(target=_proc_add_urls, args=(self.workdir, new_urls_a, None, None, None))
        pb = self.ctx.Process(target=_proc_add_urls, args=(self.workdir, new_urls_b, None, None, None))
        pa.start()
        pb.start()
        pa.join(timeout=15)
        pb.join(timeout=15)
        self.assertEqual(pa.exitcode, 0)
        self.assertEqual(pb.exitcode, 0)

        release_ev.set()
        p_dl.join(timeout=15)
        self.assertEqual(p_dl.exitcode, 0)

        urls_after_done = {it["url"] for it in self.qm.load_queue()}
        expected_remaining = set(subtasks) | set(new_urls_a) | set(new_urls_b)
        self.assertEqual(urls_after_done, expected_remaining)

        # 路径 B：主任务失败回写 update_item 时，下载中新增的任务同样不丢
        started_ev2 = self.ctx.Event()
        release_ev2 = self.ctx.Event()
        p_dl2 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"outcome": "failed", "fail_msg": "模拟网络错误"}, started_ev2, release_ev2, None),
        )
        p_dl2.start()
        self.assertTrue(started_ev2.wait(timeout=15))

        p_ext2 = self.ctx.Process(
            target=_proc_add_urls,
            args=(self.workdir, ["https://example.com/added_while_failing"], None, None, None),
        )
        p_ext2.start()
        p_ext2.join(timeout=15)
        self.assertEqual(p_ext2.exitcode, 0)

        release_ev2.set()
        p_dl2.join(timeout=15)
        self.assertEqual(p_dl2.exitcode, 0)

        q2 = self.qm.load_queue()
        urls_after_fail = {it["url"] for it in q2}
        self.assertIn("https://example.com/added_while_failing", urls_after_fail)
        self.assertEqual(len(q2), len(expected_remaining) + 1)
        failed_items = [it for it in q2 if it["status"] == "failed"]
        self.assertEqual(len(failed_items), 1)
        self.assertEqual(failed_items[0]["message"], "模拟网络错误")

    # 6. 损坏队列文件绝不覆盖
    def test_corrupted_queue_never_overwritten(self):
        corrupted_samples = [
            b'[{"id": 1, "url": "https://example.com/truncated',
            b'{"not_a_list": true}',
            b"",
            b"[1, 2, 3]",
        ]
        wm_log = os.path.join(self.workdir, "wm_corrupt.jsonl")

        for idx, raw_bytes in enumerate(corrupted_samples):
            with self.subTest(sample_index=idx):
                with open(self._queue_file(), "wb") as f:
                    f.write(raw_bytes)

                self.assertEqual(self.qm.load_queue(), [])
                add_res = self.qm.add_to_queue("https://example.com/should_not_write")
                self.assertFalse(add_res["ok"])
                self.assertEqual(self.qm.add_sub_tasks(1, ["https://example.com/s"], "x"), 0)
                self.assertFalse(self.qm.update_item(1, {"status": "done"}))
                self.assertEqual(self.qm.remove_items([1]), 0)
                self.assertFalse(self.qm.retry_queue_item(1))
                self.qm.cleanup_queue()
                self.assertIsNone(self.qm.claim_next_pending())
                self.assertEqual(self.qm.recover_stale_processing(), [])
                self.assertEqual(self.qm.clear_queue(), 0)

                res_q = self.ctx.Queue()
                p = self.ctx.Process(
                    target=_proc_run_worker,
                    args=(self.workdir, {"wm_log_file": wm_log}, None, None, res_q),
                )
                p.start()
                p.join(timeout=15)
                self.assertEqual(p.exitcode, 0)
                self.assertEqual(res_q.get(timeout=5)["executed"], [])
                self.assertEqual(_read_jsonl(wm_log), [])

                with open(self._queue_file(), "rb") as f:
                    self.assertEqual(f.read(), raw_bytes, "损坏的队列文件被意外覆盖")

    # 7. 小红书平台冷却（cooldown_until + XHS_MIN_GAP）及非小红书任务绕行
    def test_xhs_cooldown_and_non_xhs_bypass(self):
        self.assertTrue(self.qm.add_to_queue("https://www.xiaohongshu.com/explore/abc123")["ok"])
        wm_log = os.path.join(self.workdir, "wm_xhs.jsonl")

        # 冷却期内：不执行小红书，也不触发水印空闲任务
        res_q1 = self.ctx.Queue()
        p1 = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"xhs_cooldown_until": time.time() + 120, "wm_log_file": wm_log},
                None,
                None,
                res_q1,
            ),
        )
        p1.start()
        p1.join(timeout=15)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(res_q1.get(timeout=5)["executed"], [])
        self.assertEqual(_read_jsonl(wm_log), [])
        self.assertEqual(self.qm.load_queue()[0]["status"], "pending")

        # 再加入一条非小红书任务：小红书冷却期间应绕行执行非小红书任务
        self.assertTrue(self.qm.add_to_queue("https://example.com/other_platform")["ok"])
        res_q2 = self.ctx.Queue()
        p2 = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"xhs_cooldown_until": time.time() + 120},
                None,
                None,
                res_q2,
            ),
        )
        p2.start()
        p2.join(timeout=15)
        self.assertEqual(p2.exitcode, 0)
        self.assertEqual(
            [e["url"] for e in res_q2.get(timeout=5)["executed"]],
            ["https://example.com/other_platform"],
        )
        self.assertEqual(
            [it["url"] for it in self.qm.load_queue()],
            ["https://www.xiaohongshu.com/explore/abc123"],
        )

        # 冷却结束后：小红书正常执行并写入 .xhs_last
        res_q3 = self.ctx.Queue()
        p3 = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"xhs_cooldown_until": 0.0, "xhs_min_gap": 60.0},
                None,
                None,
                res_q3,
            ),
        )
        p3.start()
        p3.join(timeout=15)
        self.assertEqual(p3.exitcode, 0)
        self.assertEqual(
            [e["url"] for e in res_q3.get(timeout=5)["executed"]],
            ["https://www.xiaohongshu.com/explore/abc123"],
        )
        xhs_last_file = os.path.join(self.workdir, ".xhs_last")
        self.assertTrue(os.path.isfile(xhs_last_file))
        with open(xhs_last_file, "r", encoding="utf-8") as f:
            self.assertGreater(float(f.read().strip()), 0.0)

        # 紧接着入队第二条小红书链接，应受 XHS_MIN_GAP 拦截不执行
        self.assertTrue(self.qm.add_to_queue("https://xhslink.com/second_note")["ok"])
        res_q4 = self.ctx.Queue()
        p4 = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"xhs_cooldown_until": 0.0, "xhs_min_gap": 60.0},
                None,
                None,
                res_q4,
            ),
        )
        p4.start()
        p4.join(timeout=15)
        self.assertEqual(p4.exitcode, 0)
        self.assertEqual(res_q4.get(timeout=5)["executed"], [])
        self.assertEqual(self.qm.load_queue()[0]["status"], "pending")

    # 8. 告警保留、水印空闲处理与异常告警、空队列与现有接口回归
    def test_warning_retention_watermark_idle_and_existing_api(self):
        wm_log = os.path.join(self.workdir, "wm_idle.jsonl")

        # 空队列不执行水印空闲任务
        res_empty = self.ctx.Queue()
        p0 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"wm_log_file": wm_log}, None, None, res_empty),
        )
        p0.start()
        p0.join(timeout=15)
        self.assertEqual(p0.exitcode, 0)
        self.assertEqual(_read_jsonl(wm_log), [])

        # 入队一条较旧的任务，执行结果带 ⚠️ 告警 -> 保留在队列且不立即过期
        old_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3 * 86400))
        self.qm.save_queue(
            [
                {
                    "id": 2001,
                    "url": "https://example.com/warn_case",
                    "original_url": "https://example.com/warn_case",
                    "status": "pending",
                    "type": "single",
                    "created_at": old_ts,
                }
            ]
        )
        res_warn = self.ctx.Queue()
        p1 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"outcome": "warn"}, None, None, res_warn),
        )
        p1.start()
        p1.join(timeout=15)
        self.assertEqual(p1.exitcode, 0)
        q_warn = self.qm.load_queue()
        self.assertEqual(len(q_warn), 1)
        self.assertEqual(q_warn[0]["status"], "done")
        self.assertTrue(q_warn[0]["message"].startswith("⚠️"))

        # 队列仅剩 ⚠️ 告警条目（非空且无 pending/processing）-> 空闲触发水印处理
        res_wm = self.ctx.Queue()
        p2 = self.ctx.Process(
            target=_proc_run_worker,
            args=(self.workdir, {"wm_log_file": wm_log}, None, None, res_wm),
        )
        p2.start()
        p2.join(timeout=15)
        self.assertEqual(p2.exitcode, 0)
        self.assertEqual(len(_read_jsonl(wm_log)), 1)
        # 刚才的 ⚠️ 告警记录在 cleanup_queue 后依然保留
        self.assertEqual(len(self.qm.load_queue()), 1)

        # 水印处理异常时捕获并记录告警日志，不崩溃退出
        log_file = os.path.join(self.workdir, "wm_err.jsonl")
        p3 = self.ctx.Process(
            target=_proc_run_worker,
            args=(
                self.workdir,
                {"wm_mode": "raise", "wm_log_file": wm_log, "log_file": log_file},
                None,
                None,
                None,
            ),
        )
        p3.start()
        p3.join(timeout=15)
        self.assertEqual(p3.exitcode, 0)
        warn_logs = [r for r in _read_jsonl(log_file) if r["level"] == "WARNING"]
        self.assertTrue(any("水印重下任务异常" in r["msg"] for r in warn_logs))

        # 现有接口回归：去重、失败重投重置、主页识别、clear_queue
        r_dup1 = self.qm.add_to_queue("https://x.com/demo_author")
        self.assertTrue(r_dup1["ok"])
        self.assertEqual(r_dup1["item"]["type"], "profile")
        r_dup2 = self.qm.add_to_queue("https://x.com/demo_author")
        self.assertFalse(r_dup2["ok"])

        self.assertTrue(self.qm.update_item(r_dup1["item"]["id"], {"status": "failed", "message": "err"}))
        r_re = self.qm.add_to_queue("https://x.com/demo_author")
        self.assertTrue(r_re["ok"])
        self.assertEqual(r_re["item"]["status"], "pending")
        self.assertEqual(r_re["item"]["retries"], 0)

        cleared = self.qm.clear_queue()
        self.assertEqual(cleared, 2)
        self.assertEqual(self.qm.load_queue(), [])


if __name__ == "__main__":
    unittest.main()
