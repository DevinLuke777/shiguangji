#!/usr/bin/env python3
"""
拾光集 · 队列管理模块
用文件锁保护 JSON 队列读写，防止并发竞态。
"""
import json
import math
import os
import re
import sys
import time
from typing import List, Dict, Any, Optional, Callable, Mapping
from config import QUEUE_FILE, QUEUE_LOCK
from logger import log

# 跨平台文件锁：Linux/Mac 用 fcntl，Windows 用 msvcrt
_IS_WIN = sys.platform == "win32"
if not _IS_WIN:
    import fcntl


class QueueCorruptedError(RuntimeError):
    """队列文件损坏异常；调用方不得覆盖损坏文件。"""


def _open_lock_file():
    """打开持久锁文件；非 Windows 下既有锁文件可读但不可写时退回只读打开供 flock 使用。"""
    try:
        return open(QUEUE_LOCK, "a+")
    except PermissionError:
        if _IS_WIN or not os.path.isfile(QUEUE_LOCK):
            raise
        return open(QUEUE_LOCK, "rb")


def _lock():
    """获取队列文件锁（跨平台，持久锁文件不截断、不删除）"""
    parent = os.path.dirname(QUEUE_LOCK)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    lock_fd = _open_lock_file()
    try:
        if _IS_WIN:
            import msvcrt
            # Windows 用 LK_NBLCK 重试，避免死锁
            retries = 0
            while retries < 100:
                try:
                    lock_fd.seek(0)
                    msvcrt.locking(lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
                    retries += 1
            else:
                raise TimeoutError("获取队列文件锁超时")
        else:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
    except Exception:
        lock_fd.close()
        raise
    return lock_fd


def _unlock(lock_fd):
    """释放队列文件锁（不 unlink，防止 flock inode 漂移）"""
    try:
        if _IS_WIN:
            import msvcrt
            try:
                lock_fd.seek(0)
                msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        else:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
    finally:
        try:
            lock_fd.close()
        except Exception:
            pass


def _read_queue_locked() -> List[Dict[str, Any]]:
    """在已持锁状态下严格读取队列；损坏时抛 QueueCorruptedError 避免覆盖。"""
    if not os.path.exists(QUEUE_FILE):
        return []
    if not os.path.isfile(QUEUE_FILE):
        raise QueueCorruptedError("队列路径不是有效文件")
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        raise QueueCorruptedError(f"队列 JSON 解析失败: {e}") from e
    if not isinstance(d, list) or any(not isinstance(it, dict) for it in d):
        raise QueueCorruptedError("队列数据结构损坏（应为对象列表）")
    return d


def _next_item_id(q: List[Dict[str, Any]]) -> int:
    """生成队列内唯一递增整数 ID，避免同毫秒并发入队碰撞。"""
    now_ms = int(time.time() * 1000)
    max_id = max(
        (it.get("id", 0) for it in q if isinstance(it.get("id"), int)),
        default=0,
    )
    return max(now_ms, max_id + 1)


def _is_expired(ts_str: Any, now_ts: float, ttl: int = 86400) -> bool:
    """判断时间戳字符串是否已超过 ttl 秒。"""
    if not ts_str or not isinstance(ts_str, str):
        return False
    try:
        ct = time.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        return now_ts - time.mktime(ct) > ttl
    except Exception:
        return False


def load_queue() -> List[Dict[str, Any]]:
    """读取队列（只读安全接口；损坏时仅告警返回空列表，绝不覆盖原文件）"""
    if not os.path.isfile(QUEUE_FILE):
        return []
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, list) or any(not isinstance(it, dict) for it in d):
            log.warning("队列读取失败: 队列数据结构损坏（应为对象列表）")
            return []
        return d
    except Exception as e:
        log.warning(f"队列读取失败: {e}")
        return []


def save_queue(q: List[Dict[str, Any]]) -> None:
    """原子写入队列"""
    parent = os.path.dirname(QUEUE_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{QUEUE_FILE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(q, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, QUEUE_FILE)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


def _detect_url_type(url: str) -> str:
    """判断 URL 类型：profile（主页）或 single（单条）"""
    url = (url or "").strip().split("#", 1)[0].split("?", 1)[0]
    profile_patterns = [
        r"tiktok\.com/@[\w.]+/?$",           # TikTok 主页
        r"weibo\.com/u/\d+/?$",              # 微博主页
        r"weibo\.com/[\w]+/?$",              # 微博主页（用户名）
        r"m\.weibo\.cn/profile/\d+",         # 微博移动版主页
        r"xiaohongshu\.com/user/profile/",   # 小红书主页
        r"douyin\.com/(?:share/)?user/",     # 抖音主页
        r"iesdouyin\.com/share/user/",       # 抖音分享主页（短链展开后的形态）
        r"x\.com/[\w]+/?$",                  # X 主页（无 /status/）
        r"twitter\.com/[\w]+/?$",            # Twitter 主页
    ]
    for pat in profile_patterns:
        if re.search(pat, url):
            return "profile"
    return "single"


def add_to_queue(url: str) -> Dict[str, Any]:
    """添加链接到队列（带去重和锁保护）。
    自动识别主页链接 → type=profile；单条 → type=single。
    失败过的同一链接再投一次 = 重置重试，不再堆重复条目。"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝写入以免覆盖: {e}")
            return {"ok": False, "msg": f"队列文件损坏，未写入: {e}"}
        item_type = _detect_url_type(url)
        for item in q:
            if item.get("url") == url or item.get("original_url") == url:
                if item.get("status") in ("pending", "processing"):
                    return {"ok": False, "msg": "该链接已在队列中", "item": item}
                if item.get("status") == "failed":
                    item["status"] = "pending"
                    item["url"] = url
                    item["type"] = item_type
                    item["retries"] = 0
                    item["message"] = "重新入队"
                    item["created_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    item.pop("failed_at", None)
                    item.pop("started_at", None)
                    save_queue(q)
                    return {"ok": True, "msg": "已重新入队（重置原失败记录）", "item": item}
        item = {
            "id": _next_item_id(q),
            "url": url,
            "original_url": url,
            "status": "pending",
            "type": item_type,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        q.append(item)
        save_queue(q)
        return {"ok": True, "item": item}
    finally:
        _unlock(lock_fd)


DEFAULT_SUBTASK_PACE = 20.0


def _parse_nonneg_float(raw: Any) -> Optional[float]:
    """解析非负有限浮点数；空值、布尔、非法值、负数、NaN/Inf 返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return 0.0 if val == 0 else val


def get_subtask_pace(env: Optional[Mapping[str, Any]] = None) -> float:
    """获取主页展开子任务默认下载间隔（秒，默认 20.0）。
    可由环境变量 SGJ_SUBTASK_GAP 覆盖；读不到或非法回落 20.0，0 表示不加等待。"""
    src = os.environ if env is None else env
    if not hasattr(src, "get"):
        return DEFAULT_SUBTASK_PACE
    parsed = _parse_nonneg_float(src.get("SGJ_SUBTASK_GAP"))
    return DEFAULT_SUBTASK_PACE if parsed is None else parsed


def get_item_pace(
    item: Optional[Mapping[str, Any]],
    env: Optional[Mapping[str, Any]] = None,
) -> float:
    """解析单条队列任务的下载间隔（秒，纯函数）：
    - 若条目带合法非负 pace_sec，直接返回该值（含 0.0）；
    - 若无合法 pace_sec 但 parent_id 存在，用 get_subtask_pace(env) 兜底；
    - 单条链接任务（无 parent_id、无 pace_sec）返回 0.0。"""
    if not hasattr(item, "get"):
        return 0.0
    if "pace_sec" in item:
        parsed = _parse_nonneg_float(item.get("pace_sec"))
        if parsed is not None:
            return parsed
    parent_id = item.get("parent_id")
    has_parent = (
        not isinstance(parent_id, bool)
        and bool(parent_id.strip() if isinstance(parent_id, str) else parent_id)
    )
    if has_parent:
        return get_subtask_pace(env)
    return 0.0


def resolve_drain_gap(
    item: Optional[Mapping[str, Any]],
    env: Optional[Mapping[str, Any]] = None,
) -> float:
    """计算 drain() 完成目标任务后的实际休眠秒数（纯函数）：
    合并任务子任务间隔 get_item_pace(item, env) 与全局 SGJ_TASK_GAP（默认 0），取较大值。"""
    src = os.environ if env is None else env
    item_pace = get_item_pace(item, env=src)
    raw_gap = src.get("SGJ_TASK_GAP") if hasattr(src, "get") else None
    task_gap = _parse_nonneg_float(raw_gap)
    if task_gap is None:
        task_gap = 0.0
    return max(item_pace, task_gap)


def add_sub_tasks(parent_id: int, urls: List[str], platform: str) -> int:
    """批量加入子任务（主页展开后调用）。返回实际加入数量。"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝写入子任务以免覆盖: {e}")
            return 0
        existing_urls = {it.get("url") for it in q}
        next_id = _next_item_id(q)
        pace_sec = get_subtask_pace()
        added = 0
        for u in urls:
            if u in existing_urls:
                continue
            existing_urls.add(u)
            q.append({
                "id": next_id,
                "url": u,
                "original_url": u,
                "status": "pending",
                "type": "single",
                "parent_id": parent_id,
                "platform_hint": platform,
                "pace_sec": pace_sec,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            next_id += 1
            added += 1
        if added:
            save_queue(q)
        return added
    finally:
        _unlock(lock_fd)


def update_item(item_id: int, patch: Dict[str, Any]) -> bool:
    """按 id 局部更新队列条目（加锁重读，避免 worker 整表回写覆盖别人刚加的任务）"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝更新条目以免覆盖: {e}")
            return False
        for it in q:
            if it.get("id") == item_id:
                it.update(patch)
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                if patch.get("status") == "failed" and not patch.get("failed_at"):
                    it["failed_at"] = now_str
                elif (
                    patch.get("status") == "done"
                    and str(it.get("message", "")).startswith("⚠️")
                    and not patch.get("warned_at")
                ):
                    it["warned_at"] = now_str
                save_queue(q)
                return True
        return False
    finally:
        _unlock(lock_fd)


def remove_items(ids) -> int:
    """按 id 删除队列条目（加锁重读）"""
    ids = set(ids)
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝删除条目以免覆盖: {e}")
            return 0
        kept = [it for it in q if it.get("id") not in ids]
        n = len(q) - len(kept)
        if n:
            save_queue(kept)
        return n
    finally:
        _unlock(lock_fd)


def retry_queue_item(item_id: int) -> bool:
    """重试失败条目"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝重试以免覆盖: {e}")
            return False
        for item in q:
            if item.get("id") == item_id and item.get("status") == "failed":
                item["status"] = "pending"
                item["message"] = "手动重试中..."
                item.pop("failed_at", None)
                item.pop("started_at", None)
                save_queue(q)
                return True
        return False
    finally:
        _unlock(lock_fd)


def clear_queue() -> int:
    """清空队列，返回清除数量"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝清空以免覆盖损坏现场: {e}")
            return 0
        count = len(q)
        save_queue([])
        return count
    finally:
        _unlock(lock_fd)


def clear_failed_items() -> int:
    """清除队列中所有 failed 条目（短锁内严格读取，损坏不覆盖），返回清除数量"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝清除失败条目以免覆盖: {e}")
            return 0
        kept = [it for it in q if it.get("status") != "failed"]
        removed = len(q) - len(kept)
        if removed:
            save_queue(kept)
        return removed
    finally:
        _unlock(lock_fd)


def cleanup_queue() -> None:
    """清理队列：done 删除（⚠️ 告警保留 1 天），failed 按失败时间保留 1 天"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，跳过清理以免覆盖: {e}")
            return
        now_ts = time.time()
        kept = []
        for it in q:
            st = it.get("status")
            if st == "done":
                msg = str(it.get("message", ""))
                if msg.startswith("⚠️"):
                    if _is_expired(it.get("warned_at") or it.get("created_at", ""), now_ts):
                        continue
                    kept.append(it)
                continue
            if st == "failed":
                if _is_expired(it.get("failed_at") or it.get("created_at", ""), now_ts):
                    continue
            kept.append(it)
        if len(kept) != len(q):
            save_queue(kept)
    finally:
        _unlock(lock_fd)


def claim_next_pending(
    predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """在同一队列短锁内原子领取下一条满足条件的 pending 任务并置为 processing。"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，拒绝领取任务以免覆盖: {e}")
            return None
        for it in q:
            if it.get("status") != "pending":
                continue
            if predicate is not None and not predicate(it):
                continue
            it["status"] = "processing"
            it["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_queue(q)
            return dict(it)
        return None
    finally:
        _unlock(lock_fd)


def claim_item(item_id: int) -> Optional[Dict[str, Any]]:
    """按 id 原子领取指定 pending 任务；若不存在或已非 pending 则返回 None。"""
    return claim_next_pending(lambda it: it.get("id") == item_id)


def recover_stale_processing(
    reason: str = "上次下载进程异常中断，已标记失败，待人工重试",
) -> List[Dict[str, Any]]:
    """获取下载独占锁后，将遗留 processing 标记为明确失败待人工重试，不自动重下。
    同时写入 failed_at，避免旧任务在随后的 cleanup_queue 中立即过期。"""
    lock_fd = _lock()
    try:
        try:
            q = _read_queue_locked()
        except QueueCorruptedError as e:
            log.error(f"队列损坏，跳过遗留任务恢复以免覆盖: {e}")
            return []
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        recovered = []
        for it in q:
            if it.get("status") == "processing":
                it["status"] = "failed"
                it["message"] = reason
                it["failed_at"] = now_str
                recovered.append(dict(it))
        if recovered:
            save_queue(q)
            log.warning(
                f"检测到 {len(recovered)} 条上次异常中断遗留的 processing 任务，"
                "已标记为失败待人工重试"
            )
        return recovered
    finally:
        _unlock(lock_fd)
