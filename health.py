#!/usr/bin/env python3
"""
拾光集 · 收藏健康检查模块
只读遍历数据库 items 与本地媒体目录，统计 6 类异常及样例，不写库、不动文件。
"""
import os
import posixpath
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
VID_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
MEDIA_EXTS = IMG_EXTS + VID_EXTS

BJ_TZ = timezone(timedelta(hours=8))

CATEGORY_SPECS = (
    ("missing_dir", "目录不存在"),
    ("no_media", "目录无媒体"),
    ("missing_cover", "封面缺失"),
    ("dup_content_key", "重复 content_key"),
    ("dup_fingerprint", "重复 fingerprint"),
    ("dup_local_path", "同目录多条目"),
)


def _now_beijing_str() -> str:
    """返回北京时间字符串 YYYY-MM-DD HH:MM:SS（UTC+8）"""
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _short(text: str, max_len: int = 36) -> str:
    """截断过长字符串用于简短原因展示"""
    s = str(text or "")
    if len(s) <= max_len:
        return s
    return s[: max(1, max_len - 1)] + "…"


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


def _normalize_rel_key(rel: str, root_real: str) -> str:
    """规范化 local_path 作为同目录归并键"""
    raw = str(rel or "")
    if not raw.strip():
        return ""
    if root_real and os.path.isabs(raw):
        cand = _resolve_under_root(root_real, raw)
        if cand:
            return os.path.relpath(cand, root_real)
    norm = posixpath.normpath(raw).strip("/")
    if norm in ("", "."):
        return ""
    return norm


def _make_entry(item_id: int, title: str, platform: str, reason: str = "") -> Dict[str, Any]:
    """构造单条异常样例字典"""
    entry: Dict[str, Any] = {
        "id": int(item_id),
        "title": title,
        "platform": platform,
    }
    if reason:
        entry["reason"] = reason
    return entry


def _open_readonly_conn(db_path: str) -> Optional[sqlite3.Connection]:
    """以严格只读方式打开 SQLite 数据库，文件不存在时不创建"""
    if not db_path or not os.path.isfile(db_path):
        return None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON")
    return con


def _expand_duplicates(
    groups: Dict[str, List[Tuple[int, str, str]]],
    key_max_len: int = 26,
    verb: str = "重复",
) -> List[Dict[str, Any]]:
    """展开重复分组（成员数 > 1）为逐条可跳转样例"""
    out: List[Dict[str, Any]] = []
    for key_val, members in groups.items():
        if len(members) <= 1:
            continue
        short_k = _short(key_val.strip() or key_val, key_max_len)
        for iid, title_s, plat_s in members:
            peers = [m[0] for m in members if m[0] != iid]
            peer_str = ", ".join(f"#{pid}" for pid in peers[:3])
            if len(peers) > 3:
                peer_str += f" 等{len(peers)}条"
            reason = f"{short_k}（与 {peer_str} {verb}）"
            out.append(_make_entry(iid, title_s, plat_s, reason))
    return out


def _build_result(
    total: int,
    buckets: Dict[str, List[Dict[str, Any]]],
    max_items: int,
    computed_at: str,
) -> Dict[str, Any]:
    """汇总各异常分类与总数"""
    categories: List[Dict[str, Any]] = []
    issue_total = 0
    for key, label in CATEGORY_SPECS:
        all_items = buckets.get(key, [])
        cnt = len(all_items)
        issue_total += cnt
        categories.append({
            "key": key,
            "label": label,
            "count": cnt,
            "items": all_items[:max_items],
        })
    return {
        "total": total,
        "categories": categories,
        "issue_total": issue_total,
        "computed_at": computed_at,
    }


def compute_health(db_path: str, media_root: str, limit: int = 50) -> Dict[str, Any]:
    """
    只读遍历数据库 items 并检查本地媒体状态，不写库、不修改任何文件。

    检查口径（参考 audit_library.py 并扩展封面文件存在校验）：
      1. missing_dir     目录不存在（local_path 为空、非法或目录不存在）
      2. no_media        目录无媒体（目录存在但无除 _thumb* 外的图片/视频文件）
      3. missing_cover   封面缺失（cover_path 为空或其文件不存在）
      4. dup_content_key 重复 content_key
      5. dup_fingerprint 重复 fingerprint
      6. dup_local_path  同目录多条目

    返回：
      {
          "total": int,
          "categories": [
              {"key": str, "label": str, "count": int, "items": [{"id", "title", "platform", "reason"?}]}
          ],
          "issue_total": int,
          "computed_at": "YYYY-MM-DD HH:MM:SS",  # 北京时间
      }
    """
    computed_at = _now_beijing_str()
    max_items = max(0, int(limit)) if limit is not None else 50
    db_str = os.fspath(db_path) if db_path else ""
    root_real = os.path.realpath(os.fspath(media_root)) if media_root else ""

    con = _open_readonly_conn(db_str)
    if con is None:
        return _build_result(0, {}, max_items, computed_at)

    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(items)").fetchall()]
        if not cols:
            return _build_result(0, {}, max_items, computed_at)

        sel_cols = [
            "id",
            "platform" if "platform" in cols else "'' AS platform",
            "title" if "title" in cols else "'' AS title",
            "local_path" if "local_path" in cols else "'' AS local_path",
            "cover_path" if "cover_path" in cols else "'' AS cover_path",
            "content_key" if "content_key" in cols else "'' AS content_key",
            "fingerprint" if "fingerprint" in cols else "'' AS fingerprint",
        ]
        rows = con.execute(
            f"SELECT {', '.join(sel_cols)} FROM items ORDER BY id ASC"
        ).fetchall()
    finally:
        con.close()

    missing_dir_items: List[Dict[str, Any]] = []
    no_media_items: List[Dict[str, Any]] = []
    missing_cover_items: List[Dict[str, Any]] = []
    key_map: Dict[str, List[Tuple[int, str, str]]] = {}
    fp_map: Dict[str, List[Tuple[int, str, str]]] = {}
    path_map: Dict[str, List[Tuple[int, str, str]]] = {}

    for row in rows:
        iid, plat, title, lp, cover, ck, fp = row
        iid = int(iid)
        plat_s = (plat or "").strip()
        title_s = (title or "").strip()
        rel = lp or ""
        cover_s = cover or ""

        # 1 & 2. 目录存在性 + 目录媒体文件检查
        if not rel.strip():
            missing_dir_items.append(_make_entry(iid, title_s, plat_s, "本地路径为空"))
        else:
            full_dir = _resolve_under_root(root_real, rel)
            if full_dir is None:
                missing_dir_items.append(_make_entry(iid, title_s, plat_s, "目录路径非法或越界"))
            elif not os.path.isdir(full_dir):
                missing_dir_items.append(_make_entry(iid, title_s, plat_s, f"不存在: {_short(rel.strip(), 36)}"))
            else:
                try:
                    with os.scandir(full_dir) as it:
                        entries = list(it)
                except OSError:
                    no_media_items.append(_make_entry(iid, title_s, plat_s, "目录无法读取"))
                else:
                    has_media = False
                    has_thumb = False
                    has_any = False
                    for entry in entries:
                        name = entry.name
                        if name.startswith("._"):
                            continue
                        has_any = True
                        low = name.lower()
                        if low.startswith("_thumb"):
                            has_thumb = True
                            continue
                        if low.endswith(MEDIA_EXTS):
                            try:
                                if entry.is_file():
                                    has_media = True
                                    break
                            except OSError:
                                continue
                    if not has_media:
                        if has_thumb:
                            reason = "仅含缩略图，无媒体文件"
                        elif has_any:
                            reason = "无有效图片或视频"
                        else:
                            reason = "目录为空"
                        no_media_items.append(_make_entry(iid, title_s, plat_s, reason))

        # 3. 封面缺失检查（cover_path 为空或其文件不存在）
        if not cover_s.strip():
            missing_cover_items.append(_make_entry(iid, title_s, plat_s, "封面路径为空"))
        else:
            cover_full = _resolve_under_root(root_real, cover_s)
            if cover_full is None:
                missing_cover_items.append(_make_entry(iid, title_s, plat_s, "封面路径非法或越界"))
            elif not os.path.isfile(cover_full):
                missing_cover_items.append(
                    _make_entry(iid, title_s, plat_s, f"文件不存在: {_short(os.path.basename(cover_s).strip(), 28)}")
                )

        # 4, 5, 6. 重复检查分组
        ck_s = (ck or "").strip()
        if ck_s:
            key_map.setdefault(ck_s, []).append((iid, title_s, plat_s))
        fp_s = (fp or "").strip()
        if fp_s:
            fp_map.setdefault(fp_s, []).append((iid, title_s, plat_s))
        norm_rel = _normalize_rel_key(rel, root_real)
        if norm_rel:
            path_map.setdefault(norm_rel, []).append((iid, title_s, plat_s))

    buckets = {
        "missing_dir": missing_dir_items,
        "no_media": no_media_items,
        "missing_cover": missing_cover_items,
        "dup_content_key": _expand_duplicates(key_map, key_max_len=28, verb="重复"),
        "dup_fingerprint": _expand_duplicates(fp_map, key_max_len=22, verb="重复"),
        "dup_local_path": _expand_duplicates(path_map, key_max_len=32, verb="共用目录"),
    }
    return _build_result(len(rows), buckets, max_items, computed_at)
