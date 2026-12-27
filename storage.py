#!/usr/bin/env python3
"""
拾光集 · 存储统计模块
只读遍历数据库 items、本地媒体目录与额外缓存目录，汇总磁盘空间占用分布，不写库、不动文件。
"""
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
VID_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".flv")

BJ_TZ = timezone(timedelta(hours=8))

_SEG_DATE_RE = re.compile(r"^((?:19|20)\d{2})-(0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?$")
_SEG_COMPACT_RE = re.compile(r"^((?:19|20)\d{2})(0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])?$")
_INLINE_DATE_RE = re.compile(
    r"(?:^|[^0-9])((?:19|20)\d{2})[-/](0[1-9]|1[0-2])(?:[-/](?:0[1-9]|[12]\d|3[01]))?(?:$|[^0-9])"
)
_CREATED_MONTH_RE = re.compile(r"^((?:19|20)\d{2})[-/](0[1-9]|1[0-2])")


def _now_beijing_str() -> str:
    """返回北京时间字符串 YYYY-MM-DD HH:MM:SS（UTC+8）"""
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def format_bytes(num_bytes: Union[int, float, None]) -> str:
    """将字节数格式化为易读单位（B / KB / MB / GB / TB）"""
    if num_bytes is None:
        return "0 B"
    val = float(num_bytes)
    if val <= 0:
        return "0 B"
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 ** 2:
        return f"{val / 1024:.1f} KB"
    if val < 1024 ** 3:
        return f"{val / (1024 ** 2):.1f} MB"
    if val < 1024 ** 4:
        return f"{val / (1024 ** 3):.2f} GB"
    return f"{val / (1024 ** 4):.2f} TB"


def _resolve_under_root(root_real: str, rel: str) -> Optional[str]:
    """将相对/绝对路径解析到 media_root 之下；越界、空值或指向根目录本身返回 None"""
    if not root_real or not rel:
        return None
    raw = str(rel)
    if not raw.strip():
        return None
    if os.path.isabs(raw):
        cand = os.path.realpath(raw)
    else:
        cand = os.path.realpath(os.path.join(root_real, raw))
    if cand == root_real:
        return None
    prefix = root_real.rstrip(os.sep) + os.sep
    if not cand.startswith(prefix):
        return None
    return cand


def _open_readonly_conn(db_path: str) -> Optional[sqlite3.Connection]:
    """以严格只读方式打开 SQLite 数据库，文件不存在时不创建"""
    if not db_path or not os.path.isfile(db_path):
        return None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON")
    return con


def _scan_dir_tree(dir_path: str) -> Optional[Tuple[int, bool, bool]]:
    """
    递归统计目录下所有普通文件字节数（不跟随符号链接）。
    顶层目录不存在或无权限打开时返回 None；子目录/单文件权限异常时跳过该项继续累计。
    返回 (total_bytes, has_video, has_image)。
    """
    try:
        with os.scandir(dir_path) as it:
            top_entries = list(it)
    except OSError:
        return None

    total = 0
    has_video = False
    has_image = False
    stack = [top_entries]

    while stack:
        entries = stack.pop()
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    total += max(0, int(st.st_size))
                    name = entry.name
                    if not name.startswith("._"):
                        low = name.lower()
                        if not low.startswith("_thumb"):
                            if low.endswith(VID_EXTS):
                                has_video = True
                            elif low.endswith(IMG_EXTS):
                                has_image = True
                elif entry.is_dir(follow_symlinks=False):
                    try:
                        with os.scandir(entry.path) as sub_it:
                            stack.append(list(sub_it))
                    except OSError:
                        continue
            except OSError:
                continue

    return total, has_video, has_image


def _extract_month(local_path: str, created_at: str) -> str:
    """优先从 items.local_path 解析 YYYY-MM 月份，无法解析时回退到 created_at，均为空或无效返回空串"""
    lp = str(local_path or "")
    if lp.strip():
        for seg in lp.replace("\\", "/").split("/"):
            s = seg.strip()
            if not s:
                continue
            m = _SEG_DATE_RE.match(s)
            if m:
                return f"{m.group(1)}-{m.group(2)}"
            m2 = _SEG_COMPACT_RE.match(s)
            if m2:
                return f"{m2.group(1)}-{m2.group(2)}"
        m_inline = _INLINE_DATE_RE.search(lp)
        if m_inline:
            return f"{m_inline.group(1)}-{m_inline.group(2)}"

    ca = str(created_at or "").strip()
    if ca:
        m_ca = _CREATED_MONTH_RE.match(ca)
        if m_ca:
            return f"{m_ca.group(1)}-{m_ca.group(2)}"
    return ""


def _scan_cache_dirs(
    cache_dirs: Optional[Union[str, os.PathLike, Iterable[Union[str, os.PathLike]]]],
    db_str: str,
) -> int:
    """统计额外缓存目录总字节数；目录不存在或无权限按 0 处理，自动去重避免父子目录重复累计"""
    if cache_dirs is None:
        if db_str:
            db_dir = os.path.dirname(os.path.abspath(db_str))
            raw_dirs = [os.path.join(db_dir, "compat_cache")]
        else:
            raw_dirs = []
    elif isinstance(cache_dirs, (str, bytes, os.PathLike)):
        raw_dirs = [os.fsdecode(os.fspath(cache_dirs))]
    else:
        raw_dirs = [os.fsdecode(os.fspath(d)) for d in cache_dirs if d]

    resolved_unique: List[str] = []
    seen = set()
    for d in raw_dirs:
        s = str(d or "")
        if not s.strip():
            continue
        real_d = os.path.realpath(s)
        if real_d in seen or not os.path.isdir(real_d):
            continue
        seen.add(real_d)
        resolved_unique.append(real_d)

    resolved_unique.sort(key=len)
    kept_dirs: List[str] = []
    for real_d in resolved_unique:
        if any(real_d.startswith(parent.rstrip(os.sep) + os.sep) for parent in kept_dirs):
            continue
        kept_dirs.append(real_d)

    cache_total = 0
    for real_d in kept_dirs:
        scanned = _scan_dir_tree(real_d)
        if scanned is not None:
            cache_total += scanned[0]
    return cache_total


def _empty_result(cache_bytes: int, computed_at: str) -> Dict[str, Any]:
    """构造空库/无可读条目时的默认返回结构"""
    return {
        "total_bytes": 0,
        "item_count": 0,
        "media_types": [
            {"key": "video", "count": 0, "bytes": 0},
            {"key": "image", "count": 0, "bytes": 0},
        ],
        "platforms": [],
        "months": [],
        "top_items": [],
        "cache_bytes": cache_bytes,
        "computed_at": computed_at,
    }


def compute_storage(
    db_path: str,
    media_root: str,
    cache_dirs: Optional[Iterable[str]] = None,
    top_n: int = 15,
) -> Dict[str, Any]:
    """
    只读扫描数据库 items、本地媒体目录与额外缓存目录，不写库、不修改文件。

    返回：
      {
          "total_bytes": int,
          "item_count": int,
          "media_types": [{"key": "video" | "image", "count": int, "bytes": int}],
          "platforms": [{"platform": str, "count": int, "bytes": int}],   # 按 bytes 降序
          "months": [{"month": "YYYY-MM", "count": int, "bytes": int}],   # 按月份升序
          "top_items": [{"id": int, "title": str, "platform": str, "size_bytes": int, "local_path": str}],
          "cache_bytes": int,
          "computed_at": "YYYY-MM-DD HH:MM:SS",  # 北京时间
      }
    """
    computed_at = _now_beijing_str()
    limit_n = max(0, int(top_n)) if top_n is not None else 15
    db_str = os.fspath(db_path) if db_path else ""
    root_real = os.path.realpath(os.fspath(media_root)) if media_root else ""
    cache_bytes = _scan_cache_dirs(cache_dirs, db_str)

    if not root_real or not os.path.isdir(root_real):
        return _empty_result(cache_bytes, computed_at)

    con = _open_readonly_conn(db_str)
    if con is None:
        return _empty_result(cache_bytes, computed_at)

    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(items)").fetchall()]
        if not cols:
            return _empty_result(cache_bytes, computed_at)

        sel_cols = [
            "id",
            "platform" if "platform" in cols else "'' AS platform",
            "title" if "title" in cols else "'' AS title",
            "local_path" if "local_path" in cols else "'' AS local_path",
            "media_type" if "media_type" in cols else "'image' AS media_type",
            "created_at" if "created_at" in cols else "'' AS created_at",
        ]
        rows = con.execute(
            f"SELECT {', '.join(sel_cols)} FROM items ORDER BY id ASC"
        ).fetchall()
    finally:
        con.close()

    total_bytes = 0
    item_count = 0
    type_stats: Dict[str, List[int]] = {
        "video": [0, 0],  # [count, bytes]
        "image": [0, 0],
    }
    plat_stats: Dict[str, List[int]] = {}
    month_stats: Dict[str, List[int]] = {}
    scanned_items: List[Dict[str, Any]] = []
    dir_cache: Dict[str, Optional[Tuple[int, bool, bool]]] = {}

    for row in rows:
        iid, plat, title, lp, mtype, created_at = row
        rel = lp or ""
        full_dir = _resolve_under_root(root_real, rel)
        if full_dir is None or not os.path.isdir(full_dir):
            continue

        if full_dir in dir_cache:
            scanned = dir_cache[full_dir]
        else:
            scanned = _scan_dir_tree(full_dir)
            dir_cache[full_dir] = scanned

        if scanned is None:
            continue

        size_bytes, has_video, has_image = scanned
        iid_int = int(iid)
        plat_s = (plat or "").strip() or "未知"
        title_s = (title or "").strip()

        raw_mt = (mtype or "").strip().lower()
        if raw_mt == "video":
            mt_key = "video"
        elif raw_mt == "image":
            mt_key = "image"
        else:
            mt_key = "video" if (has_video and not has_image) else "image"

        total_bytes += size_bytes
        item_count += 1

        type_stats[mt_key][0] += 1
        type_stats[mt_key][1] += size_bytes

        p_acc = plat_stats.setdefault(plat_s, [0, 0])
        p_acc[0] += 1
        p_acc[1] += size_bytes

        month_key = _extract_month(rel, created_at or "")
        if month_key:
            m_acc = month_stats.setdefault(month_key, [0, 0])
            m_acc[0] += 1
            m_acc[1] += size_bytes

        scanned_items.append({
            "id": iid_int,
            "title": title_s,
            "platform": (plat or "").strip(),
            "size_bytes": size_bytes,
            "local_path": rel,
        })

    media_types = [
        {"key": "video", "count": type_stats["video"][0], "bytes": type_stats["video"][1]},
        {"key": "image", "count": type_stats["image"][0], "bytes": type_stats["image"][1]},
    ]

    platforms = [
        {"platform": plat_name, "count": acc[0], "bytes": acc[1]}
        for plat_name, acc in plat_stats.items()
    ]
    platforms.sort(key=lambda x: (-x["bytes"], -x["count"], x["platform"]))

    months = [
        {"month": mk, "count": acc[0], "bytes": acc[1]}
        for mk, acc in month_stats.items()
    ]
    months.sort(key=lambda x: x["month"])

    scanned_items.sort(key=lambda x: (-x["size_bytes"], x["id"]))
    top_items = scanned_items[:limit_n] if limit_n > 0 else []

    return {
        "total_bytes": total_bytes,
        "item_count": item_count,
        "media_types": media_types,
        "platforms": platforms,
        "months": months,
        "top_items": top_items,
        "cache_bytes": cache_bytes,
        "computed_at": computed_at,
    }
