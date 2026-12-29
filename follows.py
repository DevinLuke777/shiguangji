#!/usr/bin/env python3
"""
拾光集 · 关注作者监控模块
定时检查关注的作者主页，将发现的新作品加入下载队列（由现有 download_worker 自动下载入库）。
"""
import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import db
import queue_manager
import utils
from logger import log

SUPPORTED_PLATFORMS = ("douyin", "xiaohongshu", "tiktok", "weibo", "x")
VALID_MODES = ("new", "recent20", "all")

CHECK_INTERVAL_HOURS: Dict[str, int] = {
    "douyin": 2,
    "weibo": 2,
    "tiktok": 2,
    "x": 2,
    "xiaohongshu": 4,
}
DEFAULT_INTERVAL_HOURS = 2
DEFAULT_CHECK_GAP = 30.0
MAX_KNOWN_IDS = 200
RECENT_LIMIT = 20
WINDOW_START_HOUR = 7
WINDOW_END_HOUR = 23

_URL_RE = re.compile(r"https?://[^\s\u4e00-\u9fff,，、；;：）)】\]]+")
_URL_TRAILING_PUNCT = ".,;:!?，。；：！？\"'}])>»\\"

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRIGGER_FILE = os.path.join(_BASE_DIR, ".follow_check_now")
COOKIE_EXPORT_TRIGGER = os.path.join(_BASE_DIR, ".douyin_cookie_export")
COOKIE_STATE = os.path.join(_BASE_DIR, ".douyin_cookie_state.json")
COOKIE_LOCAL_FILE = os.path.join(_BASE_DIR, ".douyin_cookie.txt")
COOKIE_HOST_FILE = os.path.expanduser("~/.hermes/workspace/douyin_cookie.txt")

_FOLLOWS_DDL = """
    CREATE TABLE IF NOT EXISTS follows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        profile_url TEXT NOT NULL UNIQUE,
        name TEXT DEFAULT '',
        avatar TEXT DEFAULT '',
        bio TEXT DEFAULT '',
        mode TEXT DEFAULT 'recent20',
        enabled INTEGER DEFAULT 1,
        initial_done INTEGER DEFAULT 0,
        known_ids TEXT DEFAULT '[]',
        last_check_at TEXT DEFAULT '',
        last_result TEXT DEFAULT '',
        created_at TEXT DEFAULT (datetime('now','localtime'))
    )
"""


def _get_worker():
    """延迟导入 download_worker（依赖 playwright 较重，避免阻塞 app 启动）。"""
    import download_worker
    return download_worker


def _parse_known_ids(raw: Any) -> List[str]:
    """将数据库中的 known_ids JSON 文本解析为去重后的字符串列表。"""
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            items = []
    else:
        items = []

    out: List[str] = []
    seen = set()
    for x in items:
        s = str(x).strip() if x is not None else ""
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _merge_known_ids(
    old_known: List[str],
    current_ids: List[str],
    max_len: int = MAX_KNOWN_IDS,
) -> List[str]:
    """合并旧 known_ids 与当前抓到的作品 IDs：最新在前，去重并最多保留 max_len 条。"""
    merged: List[str] = []
    seen = set()
    for iid in current_ids:
        s = str(iid).strip() if iid is not None else ""
        if s and s not in seen:
            seen.add(s)
            merged.append(s)
    for iid in old_known:
        s = str(iid).strip() if iid is not None else ""
        if s and s not in seen:
            seen.add(s)
            merged.append(s)
    return merged[:max_len]


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """将 follows 表记录转换为字典（known_ids 解析为 list[str]）。"""
    d = dict(row)
    d["enabled"] = int(d.get("enabled") or 0)
    d["initial_done"] = int(d.get("initial_done") or 0)
    d["known_ids"] = _parse_known_ids(d.get("known_ids"))
    d["name"] = d.get("name") or ""
    d["avatar"] = d.get("avatar") or ""
    d["bio"] = d.get("bio") or ""
    d["last_check_at"] = d.get("last_check_at") or ""
    d["last_result"] = d.get("last_result") or ""
    d["created_at"] = d.get("created_at") or ""
    return d


def _get_check_gap() -> float:
    """读取每个关注主页之间的休眠秒数（环境变量 FOLLOW_CHECK_GAP，默认 30 秒）。"""
    raw = os.environ.get("FOLLOW_CHECK_GAP", "")
    if not raw or not raw.strip():
        return DEFAULT_CHECK_GAP
    try:
        val = float(raw.strip())
    except ValueError:
        return DEFAULT_CHECK_GAP
    if not math.isfinite(val) or val < 0:
        return DEFAULT_CHECK_GAP
    return val


def _is_in_window(now: datetime) -> bool:
    """本地时间 07:00–23:59 允许执行定时检查。"""
    return WINDOW_START_HOUR <= now.hour <= WINDOW_END_HOUR


def _is_due(platform: str, last_check_at: str, now: datetime) -> bool:
    """判断某条关注是否已到下次检查时间；last_check_at 为空或非法视为到期。"""
    ts = (last_check_at or "").strip()
    if not ts:
        return True
    try:
        last_dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    cur = now.replace(tzinfo=None) if now.tzinfo is not None else now
    hours = CHECK_INTERVAL_HOURS.get(platform, DEFAULT_INTERVAL_HOURS)
    return (cur - last_dt).total_seconds() >= hours * 3600


def _ensure_follows_schema(conn: sqlite3.Connection) -> None:
    """确保 follows 表存在，并对旧表兼容迁移缺失列（如 avatar / bio）。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='follows'"
    ).fetchone()
    changed = False
    if not exists:
        conn.execute(_FOLLOWS_DDL)
        changed = True
    cols = [r[1] for r in conn.execute("PRAGMA table_info(follows)").fetchall()]
    for col_name, alter_sql in (
        ("avatar", "ALTER TABLE follows ADD COLUMN avatar TEXT DEFAULT ''"),
        ("bio", "ALTER TABLE follows ADD COLUMN bio TEXT DEFAULT ''"),
    ):
        if col_name not in cols:
            try:
                conn.execute(alter_sql)
                changed = True
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
    if changed:
        conn.commit()


def ensure_follows_table(conn: Optional[sqlite3.Connection] = None) -> None:
    """确保 follows 表存在并迁移新列（幂等；支持传入已有连接）。"""
    if conn is not None:
        _ensure_follows_schema(conn)
        return
    c = db.get_conn()
    try:
        _ensure_follows_schema(c)
    finally:
        c.close()


def normalize_follow_input(raw: str) -> Tuple[str, str]:
    """规范化用户输入的作者主页链接，返回 (platform, canonical_url)。

    支持从分享文案中提取首条链接；自动展开短链并转为规范主页 URL。
    不是支持的作者主页链接时抛出 ValueError（中文提示）。
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("请输入作者主页链接")

    m = _URL_RE.search(text)
    if not m:
        raise ValueError("请输入有效的作者主页链接（需包含 http/https）")

    url = m.group(0).rstrip(_URL_TRAILING_PUNCT)
    if not url:
        raise ValueError("请输入有效的作者主页链接")

    dw = _get_worker()
    if hasattr(dw, "is_short_url") and dw.is_short_url(url):
        try:
            expanded = dw.expand_short_url(url)
            if expanded:
                url = str(expanded).strip()
        except Exception as e:
            raise ValueError(f"短链展开失败，请重试或粘贴完整主页链接: {e}") from e

    canonical = (dw.canonical_profile_url(url) or url).strip()
    platform = (dw.detect_profile_platform(canonical) or "").strip().lower()
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError("无法识别为支持的作者主页链接（支持抖音 / 小红书 / 微博 / TikTok / X）")

    return platform, canonical


def add_follow(raw_url: str, mode: str = "recent20", name: str = "") -> Dict[str, Any]:
    """添加关注作者（规范化后入库；同一 profile_url 已存在则更新 mode 并返回已有记录）。"""
    clean_mode = (mode if mode is not None else "recent20").strip().lower() or "recent20"
    if clean_mode not in VALID_MODES:
        raise ValueError(f"不支持的下载模式: {clean_mode}（可选: new / recent20 / all）")

    clean_name = (name or "").strip()
    platform, profile_url = normalize_follow_input(raw_url)

    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        row = conn.execute(
            "SELECT * FROM follows WHERE profile_url = ?",
            (profile_url,),
        ).fetchone()
        if row is not None:
            updates: List[str] = []
            params: List[Any] = []
            if row["mode"] != clean_mode:
                updates.append("mode = ?")
                params.append(clean_mode)
            if clean_name and not (row["name"] or "").strip():
                updates.append("name = ?")
                params.append(clean_name)
            if updates:
                params.append(row["id"])
                conn.execute(
                    f"UPDATE follows SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM follows WHERE id = ?",
                    (row["id"],),
                ).fetchone()
            return _row_to_dict(row)

        try:
            cur = conn.execute(
                """
                INSERT INTO follows (platform, profile_url, name, mode)
                VALUES (?, ?, ?, ?)
                """,
                (platform, profile_url, clean_name, clean_mode),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM follows WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return _row_to_dict(row)
        except sqlite3.IntegrityError:
            conn.rollback()
            row = conn.execute(
                "SELECT * FROM follows WHERE profile_url = ?",
                (profile_url,),
            ).fetchone()
            if row is not None:
                if row["mode"] != clean_mode:
                    conn.execute(
                        "UPDATE follows SET mode = ? WHERE id = ?",
                        (clean_mode, row["id"]),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM follows WHERE id = ?",
                        (row["id"],),
                    ).fetchone()
                return _row_to_dict(row)
            raise
    finally:
        conn.close()


def get_follow(fid: int) -> Optional[Dict[str, Any]]:
    """按 ID 获取单条关注记录。"""
    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        row = conn.execute(
            "SELECT * FROM follows WHERE id = ?",
            (int(fid),),
        ).fetchone()
        return _row_to_dict(row) if row is not None else None
    finally:
        conn.close()


def list_follows() -> List[Dict[str, Any]]:
    """获取全部关注记录（按 id 倒序，最新添加的排在前面）。"""
    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        rows = conn.execute(
            "SELECT * FROM follows ORDER BY id DESC"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def set_follow_enabled(fid: int, enabled: bool) -> bool:
    """启用或暂停指定关注记录，返回是否命中记录。"""
    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        cur = conn.execute(
            "UPDATE follows SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, int(fid)),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_follow_mode(fid: int, mode: str) -> bool:
    """修改指定关注的下载模式（变更时重置 initial_done 与 known_ids），返回是否命中记录。"""
    clean_mode = (mode or "").strip().lower() if isinstance(mode, str) else ""
    if clean_mode not in VALID_MODES:
        raise ValueError(f"不支持的下载模式: {clean_mode}（可选: new / recent20 / all）")

    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        row = conn.execute(
            "SELECT mode FROM follows WHERE id = ?",
            (int(fid),),
        ).fetchone()
        if row is None:
            return False
        if (row["mode"] or "").strip().lower() == clean_mode:
            return True
        cur = conn.execute(
            "UPDATE follows SET mode = ?, initial_done = 0, known_ids = '[]' WHERE id = ?",
            (clean_mode, int(fid)),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_follow(fid: int) -> bool:
    """删除指定关注记录，返回是否命中记录。"""
    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        cur = conn.execute(
            "DELETE FROM follows WHERE id = ?",
            (int(fid),),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _update_follow_after_check(
    fid: int,
    initial_done: int,
    known_ids: List[str],
    last_check_at: str,
    last_result: str,
    name: Optional[str] = None,
    avatar: Optional[str] = None,
    bio: Optional[str] = None,
) -> None:
    """短连接回写单条关注的检查结果，避免长时间持有 SQLite 写锁。"""
    clean_name = name.strip() if isinstance(name, str) else ""
    clean_avatar = avatar.strip() if isinstance(avatar, str) else ""
    clean_bio = bio.strip() if isinstance(bio, str) else ""
    sets = [
        "initial_done = ?",
        "known_ids = ?",
        "last_check_at = ?",
        "last_result = ?",
    ]
    params: List[Any] = [
        int(initial_done),
        json.dumps(known_ids, ensure_ascii=False),
        last_check_at,
        last_result,
    ]
    if clean_name:
        sets.append("name = ?")
        params.append(clean_name)
    if clean_avatar:
        sets.append("avatar = ?")
        params.append(clean_avatar)
    if clean_bio:
        sets.append("bio = ?")
        params.append(clean_bio)
    params.append(int(fid))

    conn = db.get_conn()
    try:
        ensure_follows_table(conn)
        conn.execute(
            f"UPDATE follows SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        conn.commit()
    finally:
        conn.close()


def _lookup_author_from_items(items: List[Tuple[str, str]]) -> Tuple[str, str]:
    """兜底：当 PROFILE_META 未取到时，从 items 表按已有作品补齐作者名称和头像。"""
    if not items:
        return "", ""
    found_name, found_avatar = "", ""
    conn = db.get_conn()
    try:
        for iid, u in items[:10]:
            row = conn.execute(
                "SELECT author_name, author_avatar FROM items WHERE original_url = ? LIMIT 1",
                (u,),
            ).fetchone()
            if row is None and len(iid) >= 10:
                row = conn.execute(
                    "SELECT author_name, author_avatar FROM items WHERE original_url LIKE ? LIMIT 1",
                    (f"%{iid}%",),
                ).fetchone()
            if row is not None:
                if not found_name:
                    found_name = (row[0] or "").strip()
                if not found_avatar:
                    found_avatar = (row[1] or "").strip()
                if found_name and found_avatar:
                    break
    except Exception:
        pass
    finally:
        conn.close()
    return found_name, found_avatar


def check_follows(
    force: bool = False,
    now: Optional[datetime] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """执行一轮关注主页检查，返回汇总字典。

    - 本地时间 07:00–23:59 才执行；窗口外且 force=False 时直接跳过返回。
    - 间隔：抖音/微博/TikTok/X 为 2 小时，小红书为 4 小时；force=True 忽略间隔与时间窗。
    - 仅检查 enabled=1 且到期的关注；单个关注失败不影响其余关注继续检查。
    - 每个被检查的关注之间休眠 FOLLOW_CHECK_GAP 秒（默认 30）。
    """
    ensure_follows_table()
    run_now = now if now is not None else datetime.now()
    rows = list_follows()

    if not force and not _is_in_window(run_now):
        return {
            "checked": 0,
            "added": 0,
            "failed": 0,
            "skipped": len(rows),
            "reason": "outside_window",
        }

    summary: Dict[str, Any] = {
        "checked": 0,
        "added": 0,
        "failed": 0,
        "skipped": 0,
    }

    due_rows: List[Dict[str, Any]] = []
    for row in rows:
        if not row.get("enabled"):
            summary["skipped"] += 1
            continue
        if not force and not _is_due(row["platform"], row.get("last_check_at", ""), run_now):
            summary["skipped"] += 1
            continue
        due_rows.append(row)

    if not due_rows:
        return summary

    dw = _get_worker()
    gap = _get_check_gap()
    sleeper = sleep_fn if sleep_fn is not None else time.sleep

    for idx, row in enumerate(due_rows):
        if idx > 0 and gap > 0:
            sleeper(gap)

        fid = row["id"]
        platform = row["platform"]
        profile_url = row["profile_url"]
        mode = row.get("mode") or "recent20"
        initial_done = int(row.get("initial_done") or 0)
        old_known = list(row.get("known_ids") or [])
        known_set = set(old_known)

        summary["checked"] += 1
        check_ts = (now if now is not None else datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

        try:
            parser = dw.PROFILE_PARSERS.get(platform)
            if parser is None:
                raise RuntimeError(f"未找到平台 {platform} 的主页解析器")

            raw_urls = parser(profile_url) or []
            meta_obj = getattr(dw, "PROFILE_META", None)
            meta_name = ""
            meta_avatar = ""
            meta_bio = ""
            if isinstance(meta_obj, dict):
                raw_name = meta_obj.get("name")
                raw_avatar = meta_obj.get("avatar")
                raw_bio = meta_obj.get("bio")
                meta_name = raw_name.strip() if isinstance(raw_name, str) else ""
                meta_avatar = raw_avatar.strip() if isinstance(raw_avatar, str) else ""
                meta_bio = raw_bio.strip() if isinstance(raw_bio, str) else ""

            items: List[Tuple[str, str]] = []
            seen_batch = set()
            for u in raw_urls:
                if not isinstance(u, str):
                    continue
                u = u.strip()
                if not u:
                    continue
                iid = dw._item_id_of(u)
                iid_str = str(iid).strip() if iid is not None else ""
                if not iid_str or iid_str in seen_batch:
                    continue
                seen_batch.add(iid_str)
                items.append((iid_str, u))

            if (not meta_name or not meta_avatar) and items:
                fb_name, fb_avatar = _lookup_author_from_items(items)
                if not meta_name:
                    meta_name = fb_name
                if not meta_avatar:
                    meta_avatar = fb_avatar

            current_ids = [iid for iid, _ in items]

            if initial_done == 0:
                if mode == "new":
                    candidates: List[Tuple[str, str]] = []
                elif mode == "all":
                    candidates = items
                else:
                    candidates = items[:RECENT_LIMIT]
                to_enqueue = [
                    (iid, u) for iid, u in candidates
                    if not dw._already_ingested(iid)
                ]
            else:
                to_enqueue = [
                    (iid, u) for iid, u in items
                    if iid not in known_set and not dw._already_ingested(iid)
                ]

            follow_added = 0
            for iid, item_url in to_enqueue:
                # 优先区分平台，无法从链接提取完整键时再用作品 ID。仍计入 known_ids。
                key = utils.content_key_from_url(item_url, resolve=False) or iid
                if db.is_deleted_key(key):
                    continue
                res = queue_manager.add_to_queue(item_url)
                if isinstance(res, dict) and res.get("ok"):
                    follow_added += 1

            merged_known = _merge_known_ids(old_known, current_ids, MAX_KNOWN_IDS)
            if follow_added > 0:
                result_text = f"新增 {follow_added} 条"
            elif initial_done == 0 and mode == "new" and current_ids:
                result_text = f"已初始化（记录 {len(current_ids)} 条）"
            else:
                result_text = "无新内容"

            _update_follow_after_check(
                fid=fid,
                initial_done=1,
                known_ids=merged_known,
                last_check_at=check_ts,
                last_result=result_text,
                name=meta_name or None,
                avatar=meta_avatar or None,
                bio=meta_bio or None,
            )
            summary["added"] += follow_added
            log.info(f"关注检查完成 [{platform}] {profile_url}: {result_text}")

        except Exception as e:
            summary["failed"] += 1
            err_detail = str(e).strip() or type(e).__name__
            err_msg = f"失败: {err_detail}"[:200]
            _update_follow_after_check(
                fid=fid,
                initial_done=initial_done,
                known_ids=old_known,
                last_check_at=check_ts,
                last_result=err_msg,
            )
            log.warning(f"关注检查失败 [{platform}] {profile_url}: {e}")
        finally:
            meta_obj = getattr(dw, "PROFILE_META", None)
            if isinstance(meta_obj, dict):
                meta_obj.clear()

    return summary


def request_check() -> bool:
    """网页「立即检查」用：写触发文件，宿主机下一轮 CLI 检查读到后 force 跑一次。"""
    try:
        with open(TRIGGER_FILE, "w", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return True
    except OSError:
        return False


def _write_secret_file(path: str, content: str) -> None:
    """以 0600 权限写入敏感文件（如 Cookie）。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        f = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with f:
        f.write(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_cookie_state(state: Dict[str, Any]) -> None:
    tmp = f"{COOKIE_STATE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, COOKIE_STATE)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        try:
            with open(COOKIE_STATE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except OSError as e:
            log.warning(f"写入 Cookie 状态文件失败: {e}")


def run_cookie_export() -> Dict[str, Any]:
    """宿主机导出抖音 Cookie 并同步到项目目录 .douyin_cookie.txt，最后清理触发文件。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cmd = [
        os.path.expanduser("~/.hermes/hermes-agent/venv/bin/python"),
        os.path.expanduser("~/.hermes/skills/devops/docker-browser-on-nas/scripts/cookie_export.py"),
        "--domain",
        "douyin.com",
    ]
    state: Dict[str, Any]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"退出码 {proc.returncode}").strip()[:200]
            state = {"at": now_str, "ok": False, "detail": f"导出失败: {err}"}
            log.warning(f"抖音 Cookie 导出失败: {err}")
        else:
            cookie = (proc.stdout or "").replace("\r", "").replace("\n", "").strip()
            has_sid = any(
                p.split("=", 1)[0].strip().lower() == "sessionid" and p.split("=", 1)[1].strip()
                for p in cookie.split(";")
                if "=" in p
            )
            if not cookie or not has_sid:
                state = {"at": now_str, "ok": False, "detail": "导出结果缺少 sessionid，请先在浏览器扫码登录"}
                log.warning("抖音 Cookie 导出结果缺少 sessionid")
            else:
                _write_secret_file(COOKIE_HOST_FILE, cookie)
                _write_secret_file(COOKIE_LOCAL_FILE, cookie)
                state = {"at": now_str, "ok": True, "detail": "已更新"}
                log.info("抖音 Cookie 已更新")
    except subprocess.TimeoutExpired:
        state = {"at": now_str, "ok": False, "detail": "导出超时（超过 60 秒）"}
        log.warning("抖音 Cookie 导出超时")
    except Exception as e:
        err = (str(e).strip() or type(e).__name__)[:200]
        state = {"at": now_str, "ok": False, "detail": f"导出异常: {err}"}
        log.warning(f"抖音 Cookie 导出异常: {e}")
    finally:
        try:
            if os.path.exists(COOKIE_EXPORT_TRIGGER):
                os.remove(COOKIE_EXPORT_TRIGGER)
        except OSError as e:
            log.warning(f"删除 Cookie 导出触发文件失败: {e}")

    _write_cookie_state(state)
    return state


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="拾光集 · 关注作者监控工具")
    parser.add_argument("--check", action="store_true", help="执行一轮关注主页检查")
    parser.add_argument("--force", action="store_true", help="忽略时间窗和检查间隔强制检查")
    args = parser.parse_args(argv)

    if args.check:
        if os.path.exists(COOKIE_EXPORT_TRIGGER):
            try:
                run_cookie_export()
            except Exception as e:
                log.warning(f"处理抖音 Cookie 导出触发失败: {e}")
        # 网页「立即检查」写的触发文件 → 强制跑一轮（宿主机容器里没有 playwright，检查必须在宿主机跑）
        if os.path.exists(TRIGGER_FILE):
            args.force = True
            try:
                os.remove(TRIGGER_FILE)
            except OSError:
                pass
        summary = check_follows(force=args.force)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
