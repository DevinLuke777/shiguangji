#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拾光集 · 重下无水印版并替换带水印小红书视频

用法示例：
  # 仅预检（下载到临时 MEDIA_ROOT，报告分辨率/大小/时长/水印检测，不动生产）
  python3 fix_watermark.py --ids 8434,8437

  # 正式替换（备份旧 mp4 -> 替换 -> 重生成 _thumb.jpg -> 更新 DB）
  python3 fix_watermark.py --ids 8434,8437 --apply
"""
import argparse
import dataclasses
import datetime as _dt
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_MAX_DURATION_DIFF = 1.5
DEFAULT_DOWNLOAD_TIMEOUT = 300
DEFAULT_FFPROBE_TIMEOUT = 30

_XHS_DOMAINS = ("xiaohongshu.com", "xhslink.com", "xhslink.cn")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_ILLEGAL_FILENAME_CHARS = set(':：/\\*?"<>|')
_LIVE_MP4_RE = re.compile(r"_live\d+\.mp4$", re.IGNORECASE)
_BAD_SRC_TAGS = frozenset(("259", "wm"))
_ALLOWED_UPDATE_COLS = ("fingerprint", "src_tag", "cover_path")


@dataclasses.dataclass(frozen=True)
class VideoMeta:
    size_bytes: int
    width: int
    height: int
    duration: float
    wm_detected: bool


@dataclasses.dataclass(frozen=True)
class DownloadResult:
    rel: str
    nid: str = ""
    real_url: str = ""
    src_tag: str = ""
    warnings: Tuple[str, ...] = ()


@dataclasses.dataclass
class ItemReport:
    item_id: int
    status: str  # applied | ready | rejected | failed
    title: str = ""
    local_path: str = ""
    old_src_tag: str = ""
    new_src_tag: str = ""
    old_meta: Optional[VideoMeta] = None
    new_meta: Optional[VideoMeta] = None
    backup_path: str = ""
    new_fingerprint: str = ""
    cover_updated: Optional[str] = None
    existing_cover: str = ""
    warnings: List[str] = dataclasses.field(default_factory=list)
    error: str = ""


# ════════════════════════════════════════════════════════════
# 纯函数（不联网、不触真库、无全局状态依赖）
# ════════════════════════════════════════════════════════════

def parse_ids(raw: str) -> List[int]:
    """解析逗号分隔的正整数 ID 列表，去重并保留顺序。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("--ids 不能为空")
    out: List[int] = []
    seen = set()
    for part in raw.split(","):
        token = part.strip()
        if not token or not re.fullmatch(r"\d+", token):
            raise ValueError(f"无效的条目 ID: {part!r}")
        val = int(token)
        if val <= 0:
            raise ValueError(f"条目 ID 必须为正整数: {val}")
        if val not in seen:
            seen.add(val)
            out.append(val)
    if not out:
        raise ValueError("--ids 不能为空")
    return out


def default_backup_dir(
    now: Optional[_dt.datetime] = None,
    home: Optional[str] = None,
) -> str:
    """生成默认备份目录：~/.hermes/backups/sgj-wm-<时间戳>。"""
    ts = (now or _dt.datetime.now()).strftime("%Y%m%d-%H%M%S")
    base_home = home if home is not None else os.path.expanduser("~")
    return os.path.join(base_home, ".hermes", "backups", f"sgj-wm-{ts}")


def is_xhs_url(url: Optional[str]) -> bool:
    """判断是否为合法的小红书 HTTP(S) 链接（支持短链与主站）。"""
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u:
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _XHS_DOMAINS)


def validate_item_record(
    row: Optional[Mapping[str, Any]],
    item_id: int,
) -> Tuple[bool, str]:
    """校验数据库记录是否符合小红书视频处理前提。"""
    if row is None:
        return False, f"数据库中未找到条目 id={item_id}"
    platform = str(row.get("platform") or "").strip()
    if platform != "小红书":
        return False, f"仅支持小红书平台，当前 platform={platform!r}"
    media_type = str(row.get("media_type") or "").strip().lower()
    if media_type and media_type != "video":
        return False, f"仅支持视频条目，当前 media_type={media_type!r}"
    local_path = str(row.get("local_path") or "").strip()
    if not local_path:
        return False, "local_path 为空"
    original_url = str(row.get("original_url") or "").strip()
    if original_url.startswith("//"):
        original_url = "https:" + original_url
    if not is_xhs_url(original_url):
        return False, f"original_url 缺失或非小红书链接: {original_url!r}"
    return True, ""


def resolve_safe_subpath(root: str, rel_path: str) -> str:
    """将相对路径安全解析到 root 之下，拒绝绝对路径、空路径、根本身及目录穿越。"""
    if not isinstance(root, str) or not root.strip():
        raise ValueError("根目录不能为空")
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("相对路径不能为空")
    norm = rel_path.strip().replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"不接受绝对路径: {rel_path!r}")
    root_p = Path(root).resolve()
    full_p = (root_p / norm).resolve()
    try:
        rel_resolved = full_p.relative_to(root_p)
    except ValueError as exc:
        raise ValueError(f"路径越界: {rel_path!r}") from exc
    if str(rel_resolved) in ("", "."):
        raise ValueError(f"路径不能指向根目录本身: {rel_path!r}")
    return str(full_p)


def safe_download_title(title: Optional[str], item_id: int, max_len: int = 60) -> str:
    """生成用于临时 MEDIA_ROOT 下载的安全单层目录/文件标题。"""
    s = str(title or "")
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = "".join(
        ch for ch in s
        if ord(ch) >= 32 and ch not in _ILLEGAL_FILENAME_CHARS
    )
    s = s.strip().lstrip(".").strip()
    if max_len > 0:
        s = s[:max_len].rstrip(" .")
    if not s or s in (".", ".."):
        return f"item_{item_id}"
    return s


def _is_non_thumb_image(name: str) -> bool:
    low = name.lower()
    if name.startswith(".") or low == "_thumb.jpg" or low.startswith("_thumb."):
        return False
    return low.endswith(_IMAGE_EXTS)


def _is_allowed_mp4(name: str, dir_name: str) -> bool:
    if not name or not name.lower().endswith(".mp4"):
        return False
    if name.startswith(("_", "..", "._")):
        return False
    if name.startswith("."):
        if not dir_name.startswith("."):
            return False
        return os.path.splitext(name)[0] == dir_name
    return True


def select_video_filename(
    filenames: Sequence[str],
    dir_name: str = "",
    preferred_title: str = "",
) -> Tuple[Optional[str], str]:
    """从目录文件名列表中唯一确定主视频 .mp4 文件名。"""
    valid_mp4s = [n for n in filenames if _is_allowed_mp4(n, dir_name)]
    has_images = any(_is_non_thumb_image(n) for n in filenames)

    non_live = [n for n in valid_mp4s if not _LIVE_MP4_RE.search(n)]
    if non_live:
        cands = non_live
    elif valid_mp4s and not has_images:
        cands = valid_mp4s
    elif valid_mp4s and has_images:
        return None, "目录包含图片及实况片段，非纯视频条目"
    else:
        return None, "目录中未找到 mp4 视频文件"

    if len(cands) == 1:
        return cands[0], ""

    preferred_stems: List[str] = []
    if preferred_title:
        preferred_stems.append(preferred_title)
        sanitized = safe_download_title(preferred_title, 0)
        if sanitized and sanitized != "item_0":
            preferred_stems.append(sanitized)
    if dir_name:
        preferred_stems.append(dir_name)

    for stem in preferred_stems:
        exact = [n for n in cands if os.path.splitext(n)[0] == stem]
        if len(exact) == 1:
            return exact[0], ""
    for stem in preferred_stems:
        low_stem = stem.lower()
        ci = [n for n in cands if os.path.splitext(n)[0].lower() == low_stem]
        if len(ci) == 1:
            return ci[0], ""

    return None, f"目录中存在多个 mp4 文件无法唯一确定: {', '.join(sorted(cands))}"


def pick_thumb_title(mp4_filename: str, db_title: str = "") -> str:
    """选择传给 download_worker.gen_thumb 的 title，确保能命中实际 mp4 文件名。"""
    if db_title and f"{db_title}.mp4" == mp4_filename:
        return db_title
    return os.path.splitext(mp4_filename)[0]


def _parse_pos_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _parse_pos_float(val: Any) -> float:
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return 0.0
    return fv if math.isfinite(fv) and fv > 0 else 0.0


def parse_ffprobe_json(raw_json: str) -> Tuple[int, int, float]:
    """解析 ffprobe JSON 输出，返回 (width, height, duration)。异常或缺失项返回 0。"""
    if not isinstance(raw_json, str) or not raw_json.strip():
        return 0, 0, 0.0
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError):
        return 0, 0, 0.0
    if not isinstance(data, dict):
        return 0, 0, 0.0

    streams = data.get("streams")
    video_streams = [
        s for s in (streams if isinstance(streams, list) else [])
        if isinstance(s, dict) and s.get("codec_type") == "video"
    ]
    vs: Optional[Dict[str, Any]] = None
    for cand in video_streams:
        if _parse_pos_int(cand.get("width")) > 0 and _parse_pos_int(cand.get("height")) > 0:
            vs = cand
            break
    if vs is None and video_streams:
        vs = video_streams[0]

    width = _parse_pos_int(vs.get("width")) if vs else 0
    height = _parse_pos_int(vs.get("height")) if vs else 0

    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration = _parse_pos_float(fmt.get("duration"))
    if duration <= 0 and vs:
        duration = _parse_pos_float(vs.get("duration"))
    return width, height, duration


def parse_download_result(payload: Any) -> Tuple[Optional[DownloadResult], str]:
    """解析并校验下载子进程返回的 JSON 结果字典。"""
    if not isinstance(payload, dict):
        return None, "下载子进程返回格式无效"
    if payload.get("ok") is not True:
        err = str(payload.get("error") or "下载失败").strip()
        return None, err
    rel = str(payload.get("rel") or "").strip()
    if not rel:
        return None, "下载子进程未返回有效 rel 路径"
    raw_warns = payload.get("warnings")
    warnings = tuple(str(w) for w in raw_warns) if isinstance(raw_warns, list) else ()
    return DownloadResult(
        rel=rel,
        nid=str(payload.get("nid") or "").strip(),
        real_url=str(payload.get("real_url") or "").strip(),
        src_tag=str(payload.get("src_tag") or "").strip(),
        warnings=warnings,
    ), ""


def validate_replacement(
    old_meta: VideoMeta,
    new_meta: VideoMeta,
    *,
    max_duration_diff: float = DEFAULT_MAX_DURATION_DIFF,
    new_src_tag: str = "",
) -> Tuple[bool, str]:
    """校验新下载视频是否满足替换条件：无水印、非已知水印流、有效视频且时长差 < 1.5s。"""
    if new_meta.wm_detected:
        return False, "新视频水印检测为 True（仍含水印）"
    tag_low = (new_src_tag or "").strip().lower()
    if tag_low in _BAD_SRC_TAGS:
        return False, f"新视频来源标签为已知水印流 ({new_src_tag})"
    if new_meta.size_bytes <= 0 or new_meta.width <= 0 or new_meta.height <= 0:
        return False, (
            f"新视频无效（大小={new_meta.size_bytes}B，分辨率={new_meta.width}x{new_meta.height}）"
        )
    if old_meta.duration <= 0 or new_meta.duration <= 0:
        return False, (
            f"无法核对视频时长（旧={old_meta.duration:.2f}s，新={new_meta.duration:.2f}s）"
        )
    diff = abs(new_meta.duration - old_meta.duration)
    if diff >= max_duration_diff:
        return False, (
            f"时长差过大（旧={old_meta.duration:.2f}s，新={new_meta.duration:.2f}s，"
            f"差={diff:.2f}s >= {max_duration_diff:.1f}s）"
        )
    return True, ""


def plan_backup_path(
    backup_dir: str,
    item_id: int,
    filename: str,
    existing_names: Collection[str] = (),
) -> str:
    """规划 backup_dir/<id>/<filename> 备份路径，遇同名文件追加数字后缀绝不覆盖。"""
    if not isinstance(backup_dir, str) or not backup_dir.strip():
        raise ValueError("backup_dir 不能为空")
    if item_id <= 0:
        raise ValueError(f"无效 item_id: {item_id}")
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or os.path.basename(filename) != filename
    ):
        raise ValueError(f"无效备份文件名: {filename!r}")

    existing = set(existing_names)
    cand = filename
    if cand in existing:
        stem, ext = os.path.splitext(filename)
        n = 2
        while f"{stem}__{n}{ext}" in existing:
            n += 1
        cand = f"{stem}__{n}{ext}"
    return os.path.join(backup_dir, str(item_id), cand)


def compute_cover_path(local_path: str) -> str:
    """根据条目 local_path 计算 POSIX 格式的 _thumb.jpg 相对路径。"""
    norm = str(local_path or "").replace("\\", "/").strip("/")
    if not norm.strip():
        raise ValueError("local_path 不能为空")
    return f"{norm}/_thumb.jpg"


def build_db_update_fields(
    local_path: str,
    current_cover_path: Optional[str],
    new_fingerprint: str,
    *,
    thumb_exists: bool = True,
    src_tag: str = "orig",
) -> Dict[str, str]:
    """构造 items 表更新字段：始终更新 fingerprint 与 src_tag，cover_path 缺失且有缩略图时补齐。"""
    fields: Dict[str, str] = {
        "fingerprint": new_fingerprint,
        "src_tag": src_tag,
    }
    if not str(current_cover_path or "").strip() and thumb_exists:
        fields["cover_path"] = compute_cover_path(local_path)
    return fields


def build_update_sql(
    fields: Mapping[str, Any],
    item_id: int,
) -> Tuple[str, List[Any]]:
    """根据白名单字段构造参数化 UPDATE SQL 与绑定参数。"""
    if not fields:
        raise ValueError("更新字段不能为空")
    unknown = [k for k in fields if k not in _ALLOWED_UPDATE_COLS]
    if unknown:
        raise ValueError(f"不允许更新的字段: {', '.join(unknown)}")
    cols = [c for c in _ALLOWED_UPDATE_COLS if c in fields]
    set_clause = ", ".join(f"{col}=?" for col in cols)
    sql = f"UPDATE items SET {set_clause} WHERE id=?"
    params: List[Any] = [fields[col] for col in cols] + [int(item_id)]
    return sql, params


def format_size(num_bytes: int) -> str:
    """格式化字节数为可读字符串。"""
    val = float(max(0, int(num_bytes)))
    if val < 1024:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}"
    return f"{val:.2f} TB"


def format_resolution(width: int, height: int) -> str:
    """格式化分辨率。"""
    if width > 0 and height > 0:
        return f"{width}x{height}"
    return "未知"


def format_item_report(report: ItemReport) -> str:
    """格式化单条目的前后对比与执行结果报告。"""
    labels = {
        "applied": "✅ 已替换",
        "ready": "🔍 预检通过(未改生产)",
        "rejected": "⚠️ 校验未通过(未改生产)",
        "failed": "❌ 失败(未改生产)",
    }
    badge = labels.get(report.status, report.status)
    title_part = f" 《{report.title}》" if report.title else ""
    lines = [f"[id={report.item_id}] {badge}{title_part}"]

    if report.old_meta and report.new_meta:
        dur_diff = abs(report.new_meta.duration - report.old_meta.duration)
        lines.append(
            f"  大小: {format_size(report.old_meta.size_bytes)} -> {format_size(report.new_meta.size_bytes)}"
        )
        lines.append(
            f"  分辨率: {format_resolution(report.old_meta.width, report.old_meta.height)}"
            f" -> {format_resolution(report.new_meta.width, report.new_meta.height)}"
        )
        lines.append(
            f"  时长: {report.old_meta.duration:.2f}s -> {report.new_meta.duration:.2f}s"
            f" (差 {dur_diff:.2f}s)"
        )
        lines.append(
            f"  水印检测: {report.old_meta.wm_detected} -> {report.new_meta.wm_detected}"
        )
    elif report.old_meta:
        lines.append(
            f"  旧视频: 大小={format_size(report.old_meta.size_bytes)}, "
            f"分辨率={format_resolution(report.old_meta.width, report.old_meta.height)}, "
            f"时长={report.old_meta.duration:.2f}s, 水印检测={report.old_meta.wm_detected}"
        )

    if report.old_src_tag or report.new_src_tag:
        lines.append(
            f"  src_tag: {report.old_src_tag or '(空)'} -> {report.new_src_tag or '(空)'}"
        )

    if report.status == "applied":
        lines.append(f"  旧文件备份: {report.backup_path}")
        lines.append(f"  新指纹: {report.new_fingerprint or '(空)'}")
        if report.cover_updated:
            lines.append(f"  cover_path: 已补全 {report.cover_updated}")
        else:
            lines.append(f"  cover_path: 保留原有 {report.existing_cover}")

    for w in report.warnings:
        lines.append(f"  提示: {w}")
    if report.error:
        lines.append(f"  原因: {report.error}")

    return "\n".join(lines)


def format_summary(reports: Sequence[ItemReport], apply: bool) -> str:
    """汇总全部条目的统计行。"""
    mode = "正式替换 (--apply)" if apply else "预检模式 (未修改生产)"
    total = len(reports)
    ok_status = "applied" if apply else "ready"
    ok_cnt = sum(1 for r in reports if r.status == ok_status)
    rejected_cnt = sum(1 for r in reports if r.status == "rejected")
    failed_cnt = sum(1 for r in reports if r.status == "failed")
    return (
        f"=== 汇总 [{mode}] 共 {total} 条：成功 {ok_cnt}，校验未通过 {rejected_cnt}，失败 {failed_cnt} ==="
    )


def build_arg_parser(
    default_media_root: str,
    default_db_path: str,
    default_backup_dir_val: str,
) -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="拾光集：重下小红书无水印原片并替换生产带水印视频"
    )
    parser.add_argument(
        "--ids",
        required=True,
        help="必填，逗号分隔的条目 ID 列表，例如 8434,8437",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际执行替换与数据库更新（默认仅下载到暂存并报告检测结果，不动生产）",
    )
    parser.add_argument(
        "--media-root",
        default=default_media_root,
        help=f"生产媒体根目录（默认: {default_media_root}）",
    )
    parser.add_argument(
        "--db",
        default=default_db_path,
        help=f"SQLite 数据库路径（默认: {default_db_path}）",
    )
    parser.add_argument(
        "--backup-dir",
        default=default_backup_dir_val,
        help=f"旧视频备份根目录（默认: {default_backup_dir_val}）",
    )
    return parser


# ════════════════════════════════════════════════════════════
# 副作用层（数据库 / ffprobe / wm_detect / 隔离下载子进程 / 替换与回滚）
# ════════════════════════════════════════════════════════════

_DOWNLOAD_SUBPROCESS_CODE = textwrap.dedent(
    """
    import json
    import sys

    script_dir, url, dl_title, author, result_path = sys.argv[1:6]
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    payload = {"ok": False, "error": "未知错误"}
    try:
        import download_worker as dw

        dw.SRC_TAG = ""
        dw.WARN.clear()
        real, nid, tok, typ = dw.xhs_expand(url)
        html, nid = dw.xhs_get_page(real, nid, tok)
        rel = dw.xhs_download_video(html, nid, dl_title, author, real_url=real)
        payload = {
            "ok": True,
            "rel": rel,
            "nid": nid,
            "real_url": real,
            "src_tag": str(getattr(dw, "SRC_TAG", "") or ""),
            "warnings": list(getattr(dw, "WARN", []) or []),
        }
    except Exception as exc:
        payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }

    with open(result_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    sys.exit(0 if payload.get("ok") else 1)
    """
).strip()


def _ensure_script_dir_on_path() -> None:
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)


def fetch_item_row(db_path: str, item_id: int) -> Optional[Dict[str, Any]]:
    """从 SQLite 只读查询单条 items 记录（绝不隐式建空库）。"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def apply_db_update(
    conn: sqlite3.Connection,
    item_id: int,
    fields: Mapping[str, Any],
) -> int:
    """在事务内执行 UPDATE items，并校验恰好更新 1 行。"""
    sql, params = build_update_sql(fields, item_id)
    with conn:
        cur = conn.execute(sql, params)
        if cur.rowcount != 1:
            raise RuntimeError(f"更新 items(id={item_id}) 异常，影响行数={cur.rowcount}")
        return cur.rowcount


def update_db_item(db_path: str, item_id: int, fields: Mapping[str, Any]) -> int:
    """打开数据库连接并更新条目记录。"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        return apply_db_update(conn, item_id, fields)
    finally:
        conn.close()


def probe_video_file(path: str) -> VideoMeta:
    """采集视频大小、分辨率、时长以及 wm_detect 水印检测结果。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"视频文件不存在: {path}")
    size_bytes = os.path.getsize(path)
    cmd = [
        "ffprobe", "-v", "quiet",
        "-show_entries", "stream=codec_type,width,height,duration:format=duration",
        "-of", "json",
        path,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=DEFAULT_FFPROBE_TIMEOUT,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:160]
        raise RuntimeError(f"ffprobe 失败 (rc={res.returncode}): {err}")
    width, height, duration = parse_ffprobe_json(res.stdout or "")

    _ensure_script_dir_on_path()
    import wm_detect

    wm_detected = bool(wm_detect.detect(path, is_video=True))
    return VideoMeta(
        size_bytes=size_bytes,
        width=width,
        height=height,
        duration=duration,
        wm_detected=wm_detected,
    )


def download_in_temp_subprocess(
    url: str,
    dl_title: str,
    author: str,
    stage_root: str,
    timeout: int = DEFAULT_DOWNLOAD_TIMEOUT,
) -> Tuple[DownloadResult, str]:
    """在独立子进程中用临时 MEDIA_ROOT 调用 download_worker 下载小红书视频。"""
    temp_media_root = os.path.join(stage_root, "media")
    os.makedirs(temp_media_root, exist_ok=True)
    result_path = os.path.join(stage_root, "download_result.json")

    env = dict(os.environ)
    env["MEDIA_ROOT"] = temp_media_root
    env["QUEUE_FILE"] = os.path.join(temp_media_root, "_queue.json")

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _DOWNLOAD_SUBPROCESS_CODE,
            _SCRIPT_DIR,
            url,
            dl_title,
            author,
            result_path,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    payload: Any = None
    if os.path.isfile(result_path):
        try:
            with open(result_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            raise RuntimeError(f"读取下载子进程结果失败: {exc}") from exc

    if payload is not None:
        dl_res, err = parse_download_result(payload)
        if dl_res is None:
            raise RuntimeError(err)
        return dl_res, temp_media_root

    detail = (proc.stderr or proc.stdout or "").strip()[-240:]
    raise RuntimeError(f"下载子进程异常退出 (rc={proc.returncode}): {detail}")


def apply_replacement(
    *,
    item_id: int,
    db_path: str,
    local_path: str,
    current_cover_path: Optional[str],
    prod_dir: str,
    old_mp4_path: str,
    new_mp4_path: str,
    db_title: str,
    backup_dir: str,
    gen_thumb_fn: Optional[Callable[[str, str, bool], Any]] = None,
    gen_thumb_ffmpeg_fn: Optional[Callable[..., Any]] = None,
    fingerprint_fn: Optional[Callable[[str], str]] = None,
    update_db_fn: Optional[Callable[[str, int, Mapping[str, Any]], int]] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    执行四步生产替换（任一步失败均回滚生产文件与缩略图，绝不删除原 mp4）：
      1) shutil.move 旧 mp4 到 backup_dir/<id>/
      2) 复制新 mp4 到生产原目录并命名成旧文件名
      3) 用 download_worker.gen_thumb 重生成 _thumb.jpg
      4) 重算 utils.media_fingerprint 并 UPDATE items
    """
    if gen_thumb_fn is None or gen_thumb_ffmpeg_fn is None or fingerprint_fn is None:
        _ensure_script_dir_on_path()
        if gen_thumb_fn is None:
            import download_worker
            gen_thumb_fn = download_worker.gen_thumb
        if gen_thumb_ffmpeg_fn is None or fingerprint_fn is None:
            import utils
            if gen_thumb_ffmpeg_fn is None:
                gen_thumb_ffmpeg_fn = utils.gen_thumb_ffmpeg
            if fingerprint_fn is None:
                fingerprint_fn = utils.media_fingerprint
    if update_db_fn is None:
        update_db_fn = update_db_item

    old_mp4_name = os.path.basename(old_mp4_path)
    backup_item_dir = os.path.join(backup_dir, str(item_id))
    existing_backups = (
        os.listdir(backup_item_dir) if os.path.isdir(backup_item_dir) else []
    )
    backup_mp4_path = plan_backup_path(
        backup_dir, item_id, old_mp4_name, existing_backups
    )

    thumb_path = os.path.join(prod_dir, "_thumb.jpg")
    # 使用短固定前缀的临时文件名，避免长中文标题拼后缀触发 ENAMETOOLONG
    tmp_prefix = f".wmfix_{item_id}_{os.getpid()}"
    tmp_copy_path = os.path.join(prod_dir, f"{tmp_prefix}.tmp")
    thumb_backup_path = os.path.join(prod_dir, f"{tmp_prefix}.thumb.bak")
    moved_to_backup = False
    replaced_prod_mp4 = False
    entered_thumb_step = False
    stashed_old_thumb = False

    try:
        # 1) 移走生产旧 mp4 到备份目录（shutil.move，绝不删除）
        os.makedirs(backup_item_dir, exist_ok=True)
        shutil.move(old_mp4_path, backup_mp4_path)
        moved_to_backup = True

        # 2) 复制新 mp4 到生产原目录并保持旧文件名（先写临时文件再原子替换）
        shutil.copy2(new_mp4_path, tmp_copy_path)
        os.replace(tmp_copy_path, old_mp4_path)
        replaced_prod_mp4 = True

        # 3) 重生成 _thumb.jpg（先暂存旧缩略图，避免 gen_thumb 静默失败却误把旧图当新图）
        entered_thumb_step = True
        if os.path.isfile(thumb_path):
            os.replace(thumb_path, thumb_backup_path)
            stashed_old_thumb = True
        thumb_title = pick_thumb_title(old_mp4_name, db_title)
        if os.path.isfile(os.path.join(prod_dir, f"{thumb_title}.mp4")):
            gen_thumb_fn(prod_dir, thumb_title, True)
        else:
            gen_thumb_ffmpeg_fn(old_mp4_path, thumb_path, is_image=False)
        thumb_exists = os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0
        if not thumb_exists:
            raise RuntimeError(f"缩略图重生成失败: {thumb_path}")

        # 4) 重算内容指纹并更新 DB（.wmfix_* 为点开头辅助文件，不影响 media_fingerprint）
        new_fp = fingerprint_fn(prod_dir)
        if not new_fp and not old_mp4_name.startswith((".", "_")):
            raise RuntimeError(f"计算目录内容指纹失败: {prod_dir}")
        fields = build_db_update_fields(
            local_path=local_path,
            current_cover_path=current_cover_path,
            new_fingerprint=new_fp,
            thumb_exists=thumb_exists,
            src_tag="orig",
        )
        update_db_fn(db_path, item_id, fields)
        if stashed_old_thumb and os.path.exists(thumb_backup_path):
            try:
                os.remove(thumb_backup_path)
            except OSError:
                pass
        return backup_mp4_path, fields
    except Exception:
        if os.path.exists(tmp_copy_path):
            try:
                os.remove(tmp_copy_path)
            except OSError:
                pass
        if moved_to_backup and os.path.isfile(backup_mp4_path):
            rollback_staging: Optional[str] = None
            try:
                if replaced_prod_mp4 and os.path.isfile(old_mp4_path):
                    rollback_staging = os.path.join(prod_dir, f"{tmp_prefix}.rollback")
                    os.replace(old_mp4_path, rollback_staging)
                shutil.move(backup_mp4_path, old_mp4_path)
                if rollback_staging and os.path.exists(rollback_staging):
                    try:
                        os.remove(rollback_staging)
                    except OSError:
                        pass
                try:
                    os.rmdir(backup_item_dir)
                except OSError:
                    pass
            except Exception:
                # 兜底：若回移旧文件异常，不删除备份文件，并恢复新副本以免生产目录为空
                if (
                    rollback_staging
                    and os.path.isfile(rollback_staging)
                    and not os.path.exists(old_mp4_path)
                ):
                    try:
                        os.replace(rollback_staging, old_mp4_path)
                    except OSError:
                        pass
        if stashed_old_thumb and os.path.isfile(thumb_backup_path):
            try:
                os.replace(thumb_backup_path, thumb_path)
            except OSError:
                pass
        elif entered_thumb_step and not stashed_old_thumb and os.path.isfile(thumb_path):
            try:
                os.remove(thumb_path)
            except OSError:
                pass
        raise


def process_item(
    item_id: int,
    *,
    db_path: str,
    media_root: str,
    backup_dir: str,
    apply: bool,
) -> ItemReport:
    """处理单个条目；任何异常均捕获为失败报告，不中断后续条目。"""
    report = ItemReport(item_id=item_id, status="failed")
    try:
        row = fetch_item_row(db_path, item_id)
        ok, reason = validate_item_record(row, item_id)
        if not ok:
            report.error = reason
            return report
        assert row is not None

        title = str(row.get("title") or "").strip()
        local_path = str(row.get("local_path") or "").strip()
        original_url = str(row.get("original_url") or "").strip()
        if original_url.startswith("//"):
            original_url = "https:" + original_url
        author = str(row.get("author_name") or "").strip()
        current_cover = str(row.get("cover_path") or "").strip()

        report.title = title
        report.local_path = local_path
        report.old_src_tag = str(row.get("src_tag") or "").strip()
        report.existing_cover = current_cover

        prod_dir = resolve_safe_subpath(media_root, local_path)
        if not os.path.isdir(prod_dir):
            report.error = f"生产目录不存在: {prod_dir}"
            return report

        prod_files = [
            n for n in os.listdir(prod_dir)
            if os.path.isfile(os.path.join(prod_dir, n))
        ]
        old_mp4_name, err = select_video_filename(
            prod_files,
            dir_name=os.path.basename(prod_dir),
            preferred_title=title,
        )
        if not old_mp4_name:
            report.error = err
            return report
        old_mp4_path = os.path.join(prod_dir, old_mp4_name)
        report.old_meta = probe_video_file(old_mp4_path)

        dl_title = safe_download_title(title, item_id)
        with tempfile.TemporaryDirectory(prefix=f"sgj_wmfix_{item_id}_") as stage_root:
            dl_res, temp_media_root = download_in_temp_subprocess(
                url=original_url,
                dl_title=dl_title,
                author=author,
                stage_root=stage_root,
            )
            report.new_src_tag = dl_res.src_tag
            report.warnings.extend(dl_res.warnings)

            new_dir = resolve_safe_subpath(temp_media_root, dl_res.rel)
            if not os.path.isdir(new_dir):
                report.error = f"暂存下载目录不存在: {new_dir}"
                return report

            new_files = [
                n for n in os.listdir(new_dir)
                if os.path.isfile(os.path.join(new_dir, n))
            ]
            new_mp4_name, err = select_video_filename(
                new_files,
                dir_name=os.path.basename(new_dir),
                preferred_title=dl_title,
            )
            if not new_mp4_name:
                report.error = f"暂存目录异常: {err}"
                return report
            new_mp4_path = os.path.join(new_dir, new_mp4_name)
            report.new_meta = probe_video_file(new_mp4_path)

            valid, reason = validate_replacement(
                report.old_meta,
                report.new_meta,
                max_duration_diff=DEFAULT_MAX_DURATION_DIFF,
                new_src_tag=dl_res.src_tag,
            )
            if not valid:
                report.status = "rejected"
                report.error = reason
                return report

            if not apply:
                report.status = "ready"
                return report

            backup_mp4_path, updated_fields = apply_replacement(
                item_id=item_id,
                db_path=db_path,
                local_path=local_path,
                current_cover_path=current_cover,
                prod_dir=prod_dir,
                old_mp4_path=old_mp4_path,
                new_mp4_path=new_mp4_path,
                db_title=title,
                backup_dir=backup_dir,
            )
            report.status = "applied"
            report.backup_path = backup_mp4_path
            report.new_fingerprint = updated_fields.get("fingerprint", "")
            report.cover_updated = updated_fields.get("cover_path")
            return report
    except Exception as exc:
        report.status = "failed"
        report.error = f"{type(exc).__name__}: {exc}"
        return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ensure_script_dir_on_path()
    import config

    parser = build_arg_parser(
        default_media_root=config.MEDIA_ROOT,
        default_db_path=config.DB_PATH,
        default_backup_dir_val=default_backup_dir(),
    )
    args = parser.parse_args(argv)

    try:
        item_ids = parse_ids(args.ids)
    except ValueError as exc:
        parser.error(str(exc))

    media_root = os.path.expanduser(args.media_root)
    db_path = os.path.expanduser(args.db)
    backup_dir = os.path.expanduser(args.backup_dir)

    reports: List[ItemReport] = []
    for item_id in item_ids:
        rep = process_item(
            item_id,
            db_path=db_path,
            media_root=media_root,
            backup_dir=backup_dir,
            apply=bool(args.apply),
        )
        reports.append(rep)
        print(format_item_report(rep))
        print()

    print(format_summary(reports, apply=bool(args.apply)))
    ok_status = "applied" if args.apply else "ready"
    return 0 if all(r.status == ok_status for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
