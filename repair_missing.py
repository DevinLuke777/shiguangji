#!/usr/bin/env python3
"""
拾光集 · 坏条目重下修复脚本

针对 DB 中目录缺失或同目录多条目冲突的历史条目，按 ID 读取 original_url，
在独立隔离暂存目录通过子进程调用 download_worker 重下并校验媒体文件；
默认仅演练（下载到暂存并报告，不改生产），加 --apply 才移入生产并更新 DB。

用法示例:
  python3 repair_missing.py --ids 7305,8346,8348
  python3 repair_missing.py --ids 7261,7296,7661,7671 --apply --sleep 5
"""
import argparse
import contextlib
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import config

VIDEO_EXT = config.VIDEO_EXT
IMAGE_EXT = config.IMAGE_EXT
MEDIA_EXT = VIDEO_EXT + IMAGE_EXT

DEFAULT_SLEEP_SEC = 4.0
DOWNLOAD_TIMEOUT_SEC = 600

# 默认沿用落盘文件的属主和组。旧 NAS 可显式指定需要归属的系统账号。
DOUYIN_OWNER = os.environ.get('DOUYIN_ARCHIVE_OWNER', '')
DOUYIN_GROUP = os.environ.get('DOUYIN_ARCHIVE_GROUP', '')

_PLACEHOLDER_AUTHORS = frozenset({
    "未知作者",
    "小红书用户",
    "微博用户",
    "TikTok用户",
})

_PLATFORM_ALIASES = {
    "抖音": "douyin",
    "douyin": "douyin",
    "小红书": "xiaohongshu",
    "xiaohongshu": "xiaohongshu",
    "xhs": "xiaohongshu",
    "微博": "weibo",
    "weibo": "weibo",
    "x": "x",
    "twitter": "x",
    "tiktok": "tiktok",
}

_ALLOWED_UPDATE_COLS = frozenset({
    "local_path",
    "cover_path",
    "fingerprint",
    "author_name",
})

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_ILLEGAL_FNAME_RE = re.compile(r'[:：/\\*?"<>|]+')
_TRAILING_TAGS_RE = re.compile(r"(?:\s*#\S+\s*)+$")
_ALNUM_CJK_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]+")
_LEAD_VALID_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


@dataclass
class RepairResult:
    item_id: int
    platform: str = ""
    title: str = ""
    old_path: str = ""
    new_path: str = ""
    cover_path: str = ""
    fingerprint: str = ""
    author_added: str = ""
    media_count: int = 0
    ok: bool = False
    applied: bool = False
    staged_dir: str = ""
    landed_dir: str = ""
    error: str = ""
    warnings: List[str] = field(default_factory=list)


# ── 纯函数工具 ────────────────────────────────────────────


def _parse_ids(raw: str) -> List[int]:
    """解析逗号分隔的正整数 ID 列表，去重并保持输入顺序。"""
    if raw is None or not str(raw).strip():
        raise ValueError("--ids 不能为空")
    parts = str(raw).split(",")
    ids: List[int] = []
    seen: Set[int] = set()
    for part in parts:
        token = part.strip()
        if not token:
            raise ValueError(f"--ids 存在空项: {raw!r}")
        if not token.isdigit():
            raise ValueError(f"--ids 包含非法 ID: {token!r}")
        val = int(token)
        if val <= 0:
            raise ValueError(f"--ids 必须为正整数: {token!r}")
        if val not in seen:
            seen.add(val)
            ids.append(val)
    if not ids:
        raise ValueError("--ids 不能为空")
    return ids


def _normalize_platform(platform: str) -> str:
    """将数据库或命令行中的平台名称规范为内部分发键。"""
    raw = (platform or "").strip()
    if not raw:
        raise ValueError("平台名称为空")
    key = _PLATFORM_ALIASES.get(raw) or _PLATFORM_ALIASES.get(raw.lower())
    if not key:
        raise ValueError(f"不支持的平台: {raw}")
    return key


def _normalize_rel_path(rel: str) -> str:
    """规范化相对媒体路径（POSIX 斜杠），拒绝绝对路径、盘符、空路径及 . / .. 段。"""
    if not isinstance(rel, str):
        raise ValueError(f"非法相对路径: {rel!r}")
    if "\x00" in rel:
        raise ValueError(f"路径包含非法空字符: {rel!r}")
    s = rel.strip()
    if not s:
        raise ValueError("相对路径为空")
    if s.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(s):
        raise ValueError(f"拒绝绝对路径或带盘符路径: {rel!r}")
    s = s.replace("\\", "/").rstrip("/")
    if not s:
        raise ValueError(f"相对路径为空: {rel!r}")
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"路径包含非法段: {rel!r}")
    return "/".join(parts)


def _safe_join_under(root: str, rel: str, *, follow_symlinks: bool = True) -> str:
    """将相对路径安全拼接到 root 下，确保目标严格位于 root 内部。"""
    rel_norm = _normalize_rel_path(rel)
    root_path = Path(root).resolve()
    lexical = Path(os.path.normpath(str(root_path.joinpath(*rel_norm.split("/")))))
    try:
        lexical.relative_to(root_path)
    except ValueError as exc:
        raise ValueError(f"路径越界: {rel!r} 不在 {root!r} 下") from exc
    if lexical == root_path:
        raise ValueError(f"目标路径不能等于根目录: {rel!r}")
    if not follow_symlinks:
        return str(lexical)
    target = lexical.resolve()
    try:
        target.relative_to(root_path)
    except ValueError as exc:
        raise ValueError(f"路径越界: {rel!r} 不在 {root!r} 下") from exc
    if target == root_path:
        raise ValueError(f"目标路径不能等于根目录: {rel!r}")
    return str(target)


def _build_staging_env(
    base_env: Mapping[str, str],
    staging_media_root: str,
    log_dir: str,
    tmp_dir: Optional[str] = None,
) -> Dict[str, str]:
    """构造子进程隔离环境变量（不修改传入的 base_env）。"""
    if not str(staging_media_root or "").strip():
        raise ValueError("staging_media_root 不能为空")
    if not str(log_dir or "").strip():
        raise ValueError("log_dir 不能为空")
    env = dict(base_env)
    media_str = str(staging_media_root)
    env["MEDIA_ROOT"] = media_str
    env["LOG_DIR"] = str(log_dir)
    env["QUEUE_FILE"] = os.path.join(media_str, "_queue.json")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if tmp_dir:
        env["TMPDIR"] = str(tmp_dir)
    return env


def _find_media_files(directory: str) -> List[str]:
    """列出目录内非空有效媒体文件名（排除 . / _ 开头辅助文件及空文件）。"""
    if not directory or not os.path.isdir(directory):
        return []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    found: List[str] = []
    for name in names:
        if name.startswith((".", "_")):
            continue
        if not name.lower().endswith(MEDIA_EXT):
            continue
        full = os.path.join(directory, name)
        try:
            if os.path.isfile(full) and os.path.getsize(full) > 0:
                found.append(name)
        except OSError:
            continue
    return found


def _choose_cover(full_dir: str, rel: str) -> str:
    """选择封面相对路径：存在 _thumb.jpg 用 rel/_thumb.jpg，否则首张图片，否则空串。"""
    if not full_dir or not os.path.isdir(full_dir) or not rel:
        return ""
    try:
        rel_norm = _normalize_rel_path(rel)
    except ValueError:
        return ""
    thumb = os.path.join(full_dir, "_thumb.jpg")
    if os.path.isfile(thumb):
        try:
            if os.path.getsize(thumb) > 0:
                return f"{rel_norm}/_thumb.jpg"
        except OSError:
            pass
    try:
        names = sorted(os.listdir(full_dir))
    except OSError:
        return ""
    for name in names:
        if name.startswith((".", "_")):
            continue
        if not name.lower().endswith(IMAGE_EXT):
            continue
        if os.path.isfile(os.path.join(full_dir, name)):
            return f"{rel_norm}/{name}"
    return ""


def _unique_dest(
    media_root: str,
    rel: str,
    reserved: Optional[AbstractSet[str]] = None,
) -> Tuple[str, str]:
    """计算生产目录目标路径；若 media_root/rel 已存在则改为同级唯一名 rel_repairN。"""
    rel_norm = _normalize_rel_path(rel)
    reserved_set = set(reserved) if reserved else set()

    cand_rel = rel_norm
    cand_abs = _safe_join_under(media_root, cand_rel, follow_symlinks=False)
    if cand_rel not in reserved_set and not os.path.lexists(cand_abs):
        return cand_rel, cand_abs

    idx = 1
    while True:
        cand_rel = f"{rel_norm}_repair{idx}"
        cand_abs = _safe_join_under(media_root, cand_rel, follow_symlinks=False)
        if cand_rel not in reserved_set and not os.path.lexists(cand_abs):
            return cand_rel, cand_abs
        idx += 1


def _parse_download_json(stdout: str) -> Dict[str, Any]:
    """从子进程 stdout 最后一行非空文本解析下载结果 JSON。"""
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        raise ValueError("子进程 stdout 为空，未输出 JSON 结果")
    last_line = lines[-1]
    try:
        data = json.loads(last_line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"子进程最后一行不是合法 JSON: {last_line[:160]}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        raise ValueError(f"子进程 JSON 缺少布尔字段 ok: {last_line[:160]}")
    return data


def _is_valid_author(author: Optional[str]) -> bool:
    """判断下载得到的作者名是否为有效作者（非空且非占位默认值）。"""
    val = (author or "").strip()
    return bool(val) and val not in _PLACEHOLDER_AUTHORS


def _build_update_fields(
    existing_author: Optional[str],
    new_rel: str,
    cover_path: str,
    fingerprint: str,
    downloaded_author: Optional[str],
) -> Dict[str, str]:
    """构造单条 DB UPDATE 字段字典（author_name 仅在原值为空且拿到有效作者时补全）。"""
    fields: Dict[str, str] = {
        "local_path": _normalize_rel_path(new_rel),
        "cover_path": str(cover_path or ""),
        "fingerprint": str(fingerprint or ""),
    }
    if not (existing_author or "").strip() and _is_valid_author(downloaded_author):
        fields["author_name"] = str(downloaded_author).strip()
    return fields


def _resolve_media_root(
    cli_media_root: Optional[str],
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """解析生产 MEDIA_ROOT：命令行参数 > 环境变量 MEDIA_ROOT > config.MEDIA_ROOT。"""
    if cli_media_root:
        return os.path.abspath(cli_media_root)
    source_env = os.environ if env is None else env
    env_val = (source_env.get("MEDIA_ROOT") or "").strip()
    if env_val:
        return os.path.abspath(env_val)
    return os.path.abspath(config.MEDIA_ROOT)


def _resolve_db_path(cli_db_path: Optional[str]) -> str:
    """解析 SQLite 数据库路径：命令行参数 > config.DB_PATH。"""
    return os.path.abspath(cli_db_path or config.DB_PATH)


def _validate_staging_vs_media(staging_root: str, media_root: str) -> None:
    """校验暂存目录与生产 MEDIA_ROOT 不能相同或互为父子目录。"""
    stage_p = Path(staging_root).resolve()
    media_p = Path(media_root).resolve()
    if stage_p == media_p or stage_p in media_p.parents or media_p in stage_p.parents:
        raise ValueError(
            f"暂存目录 ({stage_p}) 不能与生产 media_root ({media_p}) 重合或互相包含"
        )


def _format_result_table(
    results: Sequence[RepairResult],
    apply: bool,
    db_path: str,
    media_root: str,
    staging_root: str,
) -> str:
    """格式化每个 ID 的修复结果简报表格。"""
    mode = "APPLY（已移入生产并更新 DB）" if apply else "DRY-RUN（演练模式，未改生产与 DB）"
    lines = [
        "=" * 88,
        f"模式: {mode}",
        f"DB: {db_path}",
        f"MEDIA_ROOT: {media_root}",
        f"STAGING: {staging_root}",
        "-" * 88,
        f"{'ID':<8} {'平台':<8} {'状态':<10} {'媒体数':<6} {'新路径 / 失败原因'}",
        "-" * 88,
    ]
    ok_cnt = 0
    fail_cnt = 0
    for r in results:
        if r.ok:
            ok_cnt += 1
            if r.applied:
                status = "已修复"
            elif r.landed_dir:
                status = "发现落盘"
            else:
                status = "暂存成功"
            detail_parts = [r.new_path or "-"]
            if r.cover_path:
                detail_parts.append(f"cover={os.path.basename(r.cover_path)}")
            else:
                detail_parts.append("cover=(空)")
            if r.author_added:
                detail_parts.append(f"+author={r.author_added}")
            if r.fingerprint:
                detail_parts.append(f"fp={r.fingerprint[:18]}...")
            else:
                detail_parts.append("fp=(空)")
            if not r.applied and r.landed_dir:
                detail_parts.append(f"landed={r.landed_dir}")
            elif not r.applied and r.staged_dir:
                detail_parts.append(f"staged={r.staged_dir}")
            if r.warnings:
                detail_parts.append("warn=" + "; ".join(r.warnings))
            detail = " | ".join(detail_parts)
        else:
            fail_cnt += 1
            status = "失败"
            detail = r.error or "未知错误"
        plat = r.platform or "-"
        lines.append(f"{r.item_id:<8} {plat:<8} {status:<10} {r.media_count:<6} {detail}")
    lines.append("-" * 88)
    lines.append(f"总计: {len(results)} 条 | 成功: {ok_cnt} | 失败: {fail_cnt}")
    lines.append("=" * 88)
    return "\n".join(lines)


# ── 抖音落盘识别与归位工具 ────────────────────────────────


def _today_str() -> str:
    """返回当天日期目录名 YYYY-MM-DD。"""
    return time.strftime("%Y-%m-%d")


def _is_douyin_timeout_error(exc_or_msg: Any) -> bool:
    """判断异常或错误信息是否属于抖音等待落盘/下载超时。"""
    if isinstance(exc_or_msg, (TimeoutError, subprocess.TimeoutExpired)):
        return True
    msg = str(exc_or_msg or "").lower()
    return ("超时" in msg) or ("timeout" in msg) or ("timed out" in msg)


def _norm_title_forms(text: str) -> Tuple[str, str, str, str]:
    """生成用于抖音落盘目录名匹配的 4 级规范化形式。"""
    s0 = re.sub(r"\s+", " ", (text or "").strip()).lower()
    if not s0:
        return ("", "", "", "")
    s1 = re.sub(r"\s+", " ", _ILLEGAL_FNAME_RE.sub("", s0)).strip().lstrip(".").strip()
    s2 = s1
    while s2 and not _LEAD_VALID_RE.match(s2[0]):
        s2 = s2[1:]
    s2 = _TRAILING_TAGS_RE.sub("", s2).strip().rstrip(".…").strip()
    s3 = "".join(_ALNUM_CJK_RE.findall(s2))
    return (s0, s1, s2, s3)


def _douyin_title_match_score(dir_name: str, search_titles: Sequence[str]) -> int:
    """
    计算落盘目录名与目标标题列表的匹配分：
      3 = 精确匹配（原文或规范化后相等）
      2 = 搜索标题为目录名前缀（长度 >= 2）
      1 = 目录名为搜索标题截断前缀（长度 >= 4）
      0 = 不匹配
    """
    dir_forms = _norm_title_forms(dir_name)
    if not any(dir_forms):
        return 0
    best = 0
    for title in search_titles:
        title_forms = _norm_title_forms(title)
        for df, tf in zip(dir_forms, title_forms):
            if not df or not tf:
                continue
            if df == tf:
                return 3
            if len(tf) >= 2 and df.startswith(tf):
                if best < 2:
                    best = 2
            elif len(df) >= 4 and tf.startswith(df):
                if best < 1:
                    best = 1
    return best


def _snapshot_subdirs(date_dir: str) -> Set[str]:
    """记录日期目录下当前的直接子目录名集合（排除隐藏目录与软链）。"""
    if not date_dir or not os.path.isdir(date_dir):
        return set()
    names: Set[str] = set()
    try:
        entries = os.listdir(date_dir)
    except OSError:
        return set()
    for name in entries:
        if name.startswith("."):
            continue
        full = os.path.join(date_dir, name)
        try:
            if not os.path.islink(full) and os.path.isdir(full):
                names.add(name)
        except OSError:
            continue
    return names


def _dir_media_mtime(directory: str, media_files: Sequence[str]) -> float:
    """返回目录内有效媒体文件的最新修改时间戳。"""
    latest = 0.0
    for name in media_files:
        try:
            mt = os.path.getmtime(os.path.join(directory, name))
            if mt > latest:
                latest = mt
        except OSError:
            continue
    return latest


def _select_douyin_landed_dir(
    date_dir: str,
    search_titles: Sequence[str],
    pre_snapshot: Optional[AbstractSet[str]] = None,
) -> Optional[str]:
    """
    扫描 <media_root>/<YYYY-MM-DD>/ 挑选含有效媒体文件的抖音落盘目录。

    规则：
    1. 仅考虑直接真实子目录（排除软链、隐藏目录、无有效媒体文件的目录）；
    2. 必须命中「开始前快照差集（本次新建）」或「标题/标题前缀匹配（含已存在同名目录）」；
    3. 优先：新建且匹配标题 > 标题匹配度更高 > 本次新建 > 媒体最新 mtime > 目录名。
    """
    if not date_dir or not os.path.isdir(date_dir):
        return None
    pre_set = set(pre_snapshot) if pre_snapshot is not None else set()
    clean_titles = [
        t.strip() for t in (search_titles or []) if isinstance(t, str) and t.strip()
    ]

    try:
        names = sorted(os.listdir(date_dir))
    except OSError:
        return None

    best_key: Optional[Tuple[int, int, int, float, str]] = None
    best_path: Optional[str] = None

    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(date_dir, name)
        try:
            if os.path.islink(full) or not os.path.isdir(full):
                continue
        except OSError:
            continue

        media_files = _find_media_files(full)
        if not media_files:
            continue

        is_new = name not in pre_set
        title_score = _douyin_title_match_score(name, clean_titles)
        if not is_new and title_score <= 0:
            continue

        key = (
            1 if (is_new and title_score > 0) else 0,
            title_score,
            1 if is_new else 0,
            _dir_media_mtime(full, media_files),
            name,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_path = full

    return best_path


def _apply_ug_rwX(path: str, *, is_dir: bool) -> None:
    """对单个非软链路径执行等效于 chmod u+rwX,g+rwX 的权限调整。"""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return
    mode = stat.S_IMODE(st.st_mode)
    add_bits = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP
    if is_dir or (mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)):
        add_bits |= stat.S_IXUSR | stat.S_IXGRP
    new_mode = mode | add_bits
    if new_mode != mode:
        os.chmod(path, new_mode)


def _fix_douyin_permissions(
    target_path: str,
    owner: str = DOUYIN_OWNER,
    group: str = DOUYIN_GROUP,
) -> None:
    """递归添加 u+rwX,g+rwX 权限，仅在指定归档账号或组时调整归属。"""
    import grp
    import pwd

    try:
        uid = pwd.getpwnam(owner).pw_uid if owner else -1
        gid = grp.getgrnam(group).gr_gid if group else -1
    except KeyError as exc:
        raise RuntimeError(f"系统不存在用户或用户组 {owner}:{group}: {exc}") from exc

    def _fix_entry(entry_path: str, *, is_dir: bool) -> None:
        st = os.lstat(entry_path)
        if owner or group:
            os.lchown(entry_path, uid, gid)
        if not stat.S_ISLNK(st.st_mode):
            _apply_ug_rwX(entry_path, is_dir=is_dir)

    root_st = os.lstat(target_path)
    is_root_dir = stat.S_ISDIR(root_st.st_mode)
    _fix_entry(target_path, is_dir=is_root_dir)
    if not is_root_dir:
        return

    for dirpath, dirnames, filenames in os.walk(
        target_path, topdown=True, followlinks=False
    ):
        for dname in dirnames:
            dpath = os.path.join(dirpath, dname)
            st = os.lstat(dpath)
            _fix_entry(dpath, is_dir=stat.S_ISDIR(st.st_mode))
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            st = os.lstat(fpath)
            _fix_entry(fpath, is_dir=stat.S_ISDIR(st.st_mode))


def _fix_single_entry_best_effort(
    entry_path: str,
    *,
    is_dir: bool,
    owner: str = DOUYIN_OWNER,
    group: str = DOUYIN_GROUP,
) -> None:
    """尽力调整单个新建父目录或缩略图的属主与权限（失败静默忽略）。"""
    try:
        import grp
        import pwd

        uid = pwd.getpwnam(owner).pw_uid if owner else -1
        gid = grp.getgrnam(group).gr_gid if group else -1
        st = os.lstat(entry_path)
        if owner or group:
            os.lchown(entry_path, uid, gid)
        if not stat.S_ISLNK(st.st_mode):
            _apply_ug_rwX(entry_path, is_dir=is_dir)
    except Exception:
        pass


def _makedirs_tracking(path: str, stop_at: str) -> List[str]:
    """创建目标目录树，返回本次新建的目录绝对路径列表（从父到子）。"""
    target = Path(path).resolve()
    stop = Path(stop_at).resolve()
    missing: List[Path] = []
    cur = target
    while cur != stop and not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    os.makedirs(str(target), exist_ok=True)
    return [str(p) for p in reversed(missing)]


def _pick_thumb_title(
    full_dir: str,
    fallback_title: str,
    is_video: bool,
    media_files: Sequence[str],
) -> str:
    """为 download_worker.gen_thumb 选择可命中实际视频/图片文件的标题参数。"""
    dir_name = os.path.basename(full_dir.rstrip(os.sep))
    if is_video:
        for cand in (fallback_title, dir_name):
            if cand and os.path.isfile(os.path.join(full_dir, f"{cand}.mp4")):
                return cand
        for name in media_files:
            if name.endswith(".mp4"):
                return name[:-4]
    return fallback_title or dir_name


def _run_gen_thumb(
    full_dir: str,
    title: str,
    is_video: bool,
    log_dir: Optional[str] = None,
) -> None:
    """调用 download_worker.gen_thumb 生成缩略图。"""
    if log_dir and "logger" not in sys.modules and not os.environ.get("LOG_DIR"):
        config.LOG_DIR = str(log_dir)
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import download_worker

    download_worker.gen_thumb(full_dir, title, is_video)


# ── 子进程下载模式 ────────────────────────────────────────


def _dl_douyin(dw: Any, url: str) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    rel, title, plat, author = dw.download_douyin(url)
    return rel, title, plat, None, author


def _dl_xiaohongshu(
    dw: Any, url: str
) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    rel, title, plat, avatar, author = dw.download_xiaohongshu(url, include_author=True)
    return rel, title, plat, avatar, author


def _dl_weibo(dw: Any, url: str) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    rel, title, plat, author = dw.download_weibo(url)
    return rel, title, plat, None, author


def _dl_x(dw: Any, url: str) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    rel, title, plat, author = dw.download_x(url)
    return rel, title, plat, None, author


def _dl_tiktok(dw: Any, url: str) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    rel, title, plat, author = dw.download_tiktok(url)
    return rel, title, plat, None, author


_DOWNLOAD_HANDLERS: Dict[
    str, Callable[[Any, str], Tuple[str, str, str, Optional[str], Optional[str]]]
] = {
    "douyin": _dl_douyin,
    "xiaohongshu": _dl_xiaohongshu,
    "weibo": _dl_weibo,
    "x": _dl_x,
    "tiktok": _dl_tiktok,
}


def _run_download_worker(platform: str, url: str) -> int:
    """内部子进程模式（--_download <platform> <url>）：调用 download_worker 并输出 JSON。"""
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        plat_key = _normalize_platform(platform)
        handler = _DOWNLOAD_HANDLERS.get(plat_key)
        if handler is None:
            raise ValueError(f"不支持的平台: {platform}")

        import download_worker

        download_worker.SRC_TAG = ""
        if hasattr(download_worker, "WARN") and isinstance(download_worker.WARN, list):
            download_worker.WARN.clear()

        rel, title, plat, avatar, author = handler(download_worker, url)

        payload: Dict[str, Any] = {
            "ok": True,
            "rel": rel or "",
            "title": title or "",
            "platform": plat or platform,
            "author": author or "",
            "avatar": avatar or "",
            "src_tag": getattr(download_worker, "SRC_TAG", "") or "",
            "warnings": list(getattr(download_worker, "WARN", []) or []),
        }
        sys.stdout.write("\n" + json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "error_type": type(exc).__name__,
        }
        sys.stdout.write("\n" + json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return 1


def _invoke_download_subprocess(
    platform: str,
    url: str,
    staging_media_root: str,
    log_dir: str,
    script_path: Optional[str] = None,
    base_env: Optional[Mapping[str, str]] = None,
    timeout: int = DOWNLOAD_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """拉起隔离环境子进程执行 --_download <platform> <url> 并解析末行 JSON。"""
    target_script = os.path.abspath(script_path or __file__)
    env = _build_staging_env(
        base_env if base_env is not None else os.environ,
        staging_media_root=staging_media_root,
        log_dir=log_dir,
    )
    cmd = [sys.executable, target_script, "--_download", platform, url]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            cwd=os.path.dirname(target_script),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"下载子进程超时({timeout}s)") from exc

    try:
        data = _parse_download_json(proc.stdout)
    except ValueError as exc:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = tail[-1][:160] if tail else "无输出"
        raise RuntimeError(
            f"下载子进程异常退出(rc={proc.returncode}): {exc}; {hint}"
        ) from exc

    if not data.get("ok"):
        err = str(data.get("error") or f"下载失败(rc={proc.returncode})")
        raise RuntimeError(err)
    if proc.returncode != 0:
        raise RuntimeError(f"下载子进程返回非零退出码(rc={proc.returncode})")
    return data


# ── 指纹与数据库操作 ──────────────────────────────────────


def _compute_fingerprint(full_dir: str, log_dir: Optional[str] = None) -> str:
    """调用 utils.media_fingerprint 计算目录内容指纹，空串返回空串。"""
    if log_dir and "logger" not in sys.modules and not os.environ.get("LOG_DIR"):
        config.LOG_DIR = str(log_dir)
    import utils

    return utils.media_fingerprint(full_dir) or ""


def _fetch_item_row(db_path: str, item_id: int) -> Optional[Dict[str, Any]]:
    """按 ID 从指定 SQLite 数据库读取条目元数据。"""
    with contextlib.closing(sqlite3.connect(db_path, timeout=30.0)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, platform, title, author_name, local_path, original_url "
            "FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def _update_item_row(
    db_path: str,
    item_id: int,
    fields: Mapping[str, str],
) -> None:
    """仅更新指定 ID 的白名单字段，不改动任何其它行。"""
    if not fields:
        raise ValueError("更新字段不能为空")
    unknown = set(fields.keys()) - _ALLOWED_UPDATE_COLS
    if unknown:
        raise ValueError(f"包含不允许更新的字段: {sorted(unknown)}")
    cols = list(fields.keys())
    set_sql = ", ".join(f"{col} = ?" for col in cols)
    params: List[Any] = [fields[col] for col in cols] + [item_id]

    with contextlib.closing(sqlite3.connect(db_path, timeout=30.0)) as conn:
        try:
            cur = conn.execute(f"UPDATE items SET {set_sql} WHERE id = ?", params)
            if cur.rowcount != 1:
                raise RuntimeError(f"预期更新 1 行，实际更新 {cur.rowcount} 行 (id={item_id})")
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _cleanup_item_staging(
    item_stage: str,
    staging_root: str,
    media_root: str,
) -> None:
    """仅清理本次为单条任务新建的暂存子目录，绝不触碰生产目录或其它现有目录。"""
    try:
        item_p = Path(item_stage).resolve()
        stage_p = Path(staging_root).resolve()
        media_p = Path(media_root).resolve()
        if item_p == stage_p or stage_p not in item_p.parents:
            return
        if item_p == media_p or media_p in item_p.parents or item_p in media_p.parents:
            return
        shutil.rmtree(str(item_p), ignore_errors=True)
    except OSError:
        pass


# ── 单条与批量修复编排 ────────────────────────────────────


def _finish_staged_item(
    result: RepairResult,
    *,
    item_id: int,
    dl_res: Mapping[str, Any],
    existing_author: Optional[str],
    item_stage: str,
    item_media_root: str,
    item_log_dir: str,
    db_path: str,
    media_root: str,
    staging_root: str,
    apply: bool,
    reserved_rels: Optional[Set[str]],
    parent_log_dir: Optional[str],
    fp_fn: Callable[[str, Optional[str]], str],
) -> RepairResult:
    """完成暂存目录校验、演练报告或 --apply 移入生产并更新 DB。"""
    raw_rel = str(dl_res.get("rel") or "")
    rel_norm = _normalize_rel_path(raw_rel)
    if len(rel_norm.split("/")) < 3:
        result.error = f"下载返回的 rel 路径段数不足(应为 平台/日期/目录): {rel_norm!r}"
        return result

    staged_dir = _safe_join_under(item_media_root, rel_norm)
    result.staged_dir = staged_dir
    if not os.path.isdir(staged_dir):
        result.error = f"暂存目录不存在: {staged_dir}"
        return result

    staged_media = _find_media_files(staged_dir)
    if not staged_media:
        result.error = f"暂存目录为空或无有效媒体文件: {rel_norm}"
        return result

    result.media_count = len(staged_media)
    downloaded_author = str(dl_res.get("author") or "")
    result.warnings = [str(w) for w in (dl_res.get("warnings") or []) if w]

    fp_log_dir = parent_log_dir or item_log_dir

    if not apply:
        dest_rel, _ = _unique_dest(media_root, rel_norm, reserved=reserved_rels)
        if reserved_rels is not None:
            reserved_rels.add(dest_rel)
        cover_path = _choose_cover(staged_dir, dest_rel)
        fingerprint = fp_fn(staged_dir, fp_log_dir) or ""
        fields = _build_update_fields(
            existing_author=existing_author,
            new_rel=dest_rel,
            cover_path=cover_path,
            fingerprint=fingerprint,
            downloaded_author=downloaded_author,
        )
        result.new_path = dest_rel
        result.cover_path = cover_path
        result.fingerprint = fingerprint
        result.author_added = fields.get("author_name", "")
        result.ok = True
        result.applied = False
        return result

    # --apply: 移入生产目录 -> 核对 -> 更新 DB
    dest_rel, dest_abs = _unique_dest(media_root, rel_norm)
    os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
    if os.path.lexists(dest_abs):
        dest_rel, dest_abs = _unique_dest(media_root, rel_norm)
        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)

    shutil.move(staged_dir, dest_abs)

    if not os.path.isdir(dest_abs):
        result.error = f"移入生产后目录校验失败(不存在): {dest_abs}"
        return result

    prod_media = _find_media_files(dest_abs)
    if not prod_media:
        result.error = f"移入生产后目录无有效媒体文件: {dest_rel}"
        return result

    cover_path = _choose_cover(dest_abs, dest_rel)
    fingerprint = fp_fn(dest_abs, fp_log_dir) or ""
    fields = _build_update_fields(
        existing_author=existing_author,
        new_rel=dest_rel,
        cover_path=cover_path,
        fingerprint=fingerprint,
        downloaded_author=downloaded_author,
    )

    try:
        _update_item_row(db_path, item_id, fields)
    except Exception as db_exc:
        result.new_path = dest_rel
        result.error = (
            f"文件已移入生产({dest_rel})但 DB 更新失败: "
            f"{type(db_exc).__name__}: {db_exc}"
        )
        return result

    result.media_count = len(prod_media)
    result.new_path = dest_rel
    result.cover_path = cover_path
    result.fingerprint = fingerprint
    result.author_added = fields.get("author_name", "")
    result.ok = True
    result.applied = True

    _cleanup_item_staging(item_stage, staging_root, media_root)
    return result


def _repair_douyin_item(
    result: RepairResult,
    *,
    item_id: int,
    platform: str,
    title: str,
    original_url: str,
    existing_author: Optional[str],
    db_path: str,
    media_root: str,
    staging_root: str,
    apply: bool,
    reserved_rels: Optional[Set[str]],
    parent_log_dir: Optional[str],
    dl_fn: Callable[[str, str, str, str], Dict[str, Any]],
    fp_fn: Callable[[str, Optional[str]], str],
    today_fn: Callable[[], str],
    fix_perm_fn: Optional[Callable[[str], None]],
    gen_thumb_fn: Optional[Callable[[str, str, bool], None]],
) -> Tuple[RepairResult, bool]:
    """
    抖音专用修复路径：
    1) 调 download_douyin 允许等待落盘超时异常；
    2) 扫描 <media_root>/<YYYY-MM-DD>/ 下本次新建或同名/前缀匹配且含媒体的目录；
    3) 不加 --apply 只报告找到的落盘目录（不留暂存，不改生产/DB）；
    4) 加 --apply 才递归 chown+chmod、创建 抖音/<日期>/、_unique_dest 防冲突、
       os.rename 移入、调 gen_thumb（失败忽略）、算 cover/fingerprint 并更新 DB。
    """
    date_before = today_fn()
    drop_dir_before = os.path.join(media_root, date_before)
    pre_snapshot_before = _snapshot_subdirs(drop_dir_before)

    item_stage = tempfile.mkdtemp(prefix=f"item_{item_id}_", dir=staging_root)
    item_media_root = os.path.join(item_stage, "media")
    item_log_dir = os.path.join(item_stage, "logs")
    os.makedirs(item_media_root, exist_ok=True)
    os.makedirs(item_log_dir, exist_ok=True)

    attempted_download = True
    keep_staging = False
    dl_res: Optional[Dict[str, Any]] = None
    dl_error = ""
    timed_out = False

    try:
        try:
            raw_res = dl_fn(platform, original_url, item_media_root, item_log_dir)
            if isinstance(raw_res, dict) and raw_res.get("ok"):
                dl_res = raw_res
            else:
                err_msg = (
                    str(raw_res.get("error") or "下载失败")
                    if isinstance(raw_res, dict)
                    else "下载返回格式非法"
                )
                if _is_douyin_timeout_error(err_msg):
                    timed_out = True
                    dl_error = err_msg
                else:
                    result.error = err_msg
                    return result, attempted_download
        except Exception as exc:
            if _is_douyin_timeout_error(exc):
                timed_out = True
                dl_error = f"{type(exc).__name__}: {exc}"
            else:
                result.error = f"{type(exc).__name__}: {exc}"
                return result, attempted_download

        date_after = today_fn()
        search_titles: List[str] = []
        if dl_res and dl_res.get("title"):
            search_titles.append(str(dl_res.get("title")))
        if title:
            search_titles.append(title)

        landed_dir: Optional[str] = None
        landed_date = date_after
        if date_after != date_before:
            landed_dir = _select_douyin_landed_dir(
                os.path.join(media_root, date_after),
                search_titles,
                pre_snapshot=set(),
            )
        if landed_dir is None:
            landed_date = date_before
            landed_dir = _select_douyin_landed_dir(
                drop_dir_before,
                search_titles,
                pre_snapshot=pre_snapshot_before,
            )

        if landed_dir is None:
            # 兼容下载器实际写到暂存目录的场景（含旧单测隔离桩）
            if dl_res is not None:
                raw_rel = str(dl_res.get("rel") or "")
                staged_candidate = None
                if raw_rel:
                    try:
                        rel_norm = _normalize_rel_path(raw_rel)
                        if len(rel_norm.split("/")) >= 3:
                            cand = _safe_join_under(item_media_root, rel_norm)
                            if os.path.isdir(cand):
                                staged_candidate = cand
                    except ValueError:
                        staged_candidate = None
                if staged_candidate is not None:
                    res = _finish_staged_item(
                        result,
                        item_id=item_id,
                        dl_res=dl_res,
                        existing_author=existing_author,
                        item_stage=item_stage,
                        item_media_root=item_media_root,
                        item_log_dir=item_log_dir,
                        db_path=db_path,
                        media_root=media_root,
                        staging_root=staging_root,
                        apply=apply,
                        reserved_rels=reserved_rels,
                        parent_log_dir=parent_log_dir,
                        fp_fn=fp_fn,
                    )
                    if not apply and res.ok:
                        keep_staging = True
                    return res, attempted_download

            if timed_out:
                result.error = (
                    f"{dl_error}；且未在 {date_after} 目录找到含媒体文件的抖音落盘目录"
                )
            else:
                result.error = f"未在 {date_after} 目录找到含媒体文件的抖音落盘目录"
            return result, attempted_download

        landed_media = _find_media_files(landed_dir)
        if not landed_media:
            result.error = f"落盘目录为空或无有效媒体文件: {landed_dir}"
            return result, attempted_download

        landed_name = os.path.basename(landed_dir.rstrip(os.sep))
        dest_name = landed_name.replace("\\", "＼").strip() or f"抖音_{item_id}"
        target_rel = f"抖音/{landed_date}/{dest_name}"

        result.landed_dir = landed_dir
        result.media_count = len(landed_media)
        downloaded_author = str((dl_res or {}).get("author") or "")
        warnings = [str(w) for w in ((dl_res or {}).get("warnings") or []) if w]
        if timed_out:
            warnings.append("download_douyin等待超时，已命中生产落盘目录")
        result.warnings = warnings

        if not apply:
            dest_rel, _ = _unique_dest(media_root, target_rel, reserved=reserved_rels)
            if reserved_rels is not None:
                reserved_rels.add(dest_rel)
            cover_path = _choose_cover(landed_dir, dest_rel)
            fingerprint = fp_fn(landed_dir, item_log_dir) or ""
            fields = _build_update_fields(
                existing_author=existing_author,
                new_rel=dest_rel,
                cover_path=cover_path,
                fingerprint=fingerprint,
                downloaded_author=downloaded_author,
            )
            result.new_path = dest_rel
            result.cover_path = cover_path
            result.fingerprint = fingerprint
            result.author_added = fields.get("author_name", "")
            result.ok = True
            result.applied = False
            return result, attempted_download

        # --apply: 权限归位 -> 创建 抖音/<日期>/ -> 唯一目标名 -> os.rename -> gen_thumb -> 更新 DB
        perm_fn = fix_perm_fn or _fix_douyin_permissions
        perm_fn(landed_dir)

        dest_rel, dest_abs = _unique_dest(media_root, target_rel)
        created_parents = _makedirs_tracking(os.path.dirname(dest_abs), stop_at=media_root)
        if os.path.lexists(dest_abs):
            dest_rel, dest_abs = _unique_dest(media_root, target_rel)
            created_parents.extend(
                _makedirs_tracking(os.path.dirname(dest_abs), stop_at=media_root)
            )
        if fix_perm_fn is None:
            for parent_dir in created_parents:
                _fix_single_entry_best_effort(parent_dir, is_dir=True)

        try:
            os.rename(landed_dir, dest_abs)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                shutil.move(landed_dir, dest_abs)
            else:
                raise

        if not os.path.isdir(dest_abs):
            result.error = f"移入生产后目录校验失败(不存在): {dest_abs}"
            return result, attempted_download

        prod_media = _find_media_files(dest_abs)
        if not prod_media:
            result.error = f"移入生产后目录无有效媒体文件: {dest_rel}"
            return result, attempted_download

        is_video = any(name.lower().endswith(VIDEO_EXT) for name in prod_media)
        thumb_title = _pick_thumb_title(
            dest_abs,
            str((dl_res or {}).get("title") or title or dest_name),
            is_video,
            prod_media,
        )
        fp_log_dir = parent_log_dir or item_log_dir
        try:
            if gen_thumb_fn is not None:
                gen_thumb_fn(dest_abs, thumb_title, is_video)
            else:
                _run_gen_thumb(dest_abs, thumb_title, is_video, log_dir=fp_log_dir)
        except Exception as thumb_exc:
            result.warnings.append(
                f"缩略图生成失败已忽略: {type(thumb_exc).__name__}: {thumb_exc}"
            )

        thumb_abs = os.path.join(dest_abs, "_thumb.jpg")
        if fix_perm_fn is None and os.path.isfile(thumb_abs):
            _fix_single_entry_best_effort(thumb_abs, is_dir=False)

        cover_path = _choose_cover(dest_abs, dest_rel)
        fingerprint = fp_fn(dest_abs, fp_log_dir) or ""
        fields = _build_update_fields(
            existing_author=existing_author,
            new_rel=dest_rel,
            cover_path=cover_path,
            fingerprint=fingerprint,
            downloaded_author=downloaded_author,
        )

        try:
            _update_item_row(db_path, item_id, fields)
        except Exception as db_exc:
            result.new_path = dest_rel
            result.error = (
                f"文件已移入生产({dest_rel})但 DB 更新失败: "
                f"{type(db_exc).__name__}: {db_exc}"
            )
            return result, attempted_download

        result.media_count = len(prod_media)
        result.new_path = dest_rel
        result.cover_path = cover_path
        result.fingerprint = fingerprint
        result.author_added = fields.get("author_name", "")
        result.ok = True
        result.applied = True
        return result, attempted_download
    finally:
        if not keep_staging:
            _cleanup_item_staging(item_stage, staging_root, media_root)


def repair_one(
    item_id: int,
    *,
    db_path: str,
    media_root: str,
    staging_root: str,
    apply: bool = False,
    reserved_rels: Optional[Set[str]] = None,
    parent_log_dir: Optional[str] = None,
    downloader_fn: Optional[Callable[[str, str, str, str], Dict[str, Any]]] = None,
    fingerprint_fn: Optional[Callable[[str, Optional[str]], str]] = None,
    today_fn: Optional[Callable[[], str]] = None,
    fix_perm_fn: Optional[Callable[[str], None]] = None,
    gen_thumb_fn: Optional[Callable[[str, str, bool], None]] = None,
) -> Tuple[RepairResult, bool]:
    """
    修复单个条目。捕获所有异常并记录失败原因，永不中断批量流程。
    返回 (RepairResult, attempted_download)。
    """
    result = RepairResult(item_id=item_id)
    attempted_download = False
    dl_fn = downloader_fn or _invoke_download_subprocess
    fp_fn = fingerprint_fn or _compute_fingerprint
    cur_today_fn = today_fn or _today_str

    try:
        row = _fetch_item_row(db_path, item_id)
        if row is None:
            result.error = "DB 中不存在该 id"
            return result, attempted_download

        platform = (row.get("platform") or "").strip()
        title = (row.get("title") or "").strip()
        old_path = (row.get("local_path") or "").strip()
        original_url = (row.get("original_url") or "").strip()
        existing_author = row.get("author_name")

        result.platform = platform
        result.title = title
        result.old_path = old_path

        if not platform:
            result.error = "DB 中 platform 为空"
            return result, attempted_download
        plat_key = _normalize_platform(platform)

        if not original_url or not original_url.startswith(("http://", "https://")):
            result.error = f"original_url 无效: {original_url or '(空)'}"
            return result, attempted_download

        if plat_key == "douyin":
            return _repair_douyin_item(
                result,
                item_id=item_id,
                platform=platform,
                title=title,
                original_url=original_url,
                existing_author=existing_author,
                db_path=db_path,
                media_root=media_root,
                staging_root=staging_root,
                apply=apply,
                reserved_rels=reserved_rels,
                parent_log_dir=parent_log_dir,
                dl_fn=dl_fn,
                fp_fn=fp_fn,
                today_fn=cur_today_fn,
                fix_perm_fn=fix_perm_fn,
                gen_thumb_fn=gen_thumb_fn,
            )

        item_stage = tempfile.mkdtemp(prefix=f"item_{item_id}_", dir=staging_root)
        item_media_root = os.path.join(item_stage, "media")
        item_log_dir = os.path.join(item_stage, "logs")
        os.makedirs(item_media_root, exist_ok=True)
        os.makedirs(item_log_dir, exist_ok=True)

        attempted_download = True
        dl_res = dl_fn(platform, original_url, item_media_root, item_log_dir)
        if not isinstance(dl_res, dict) or not dl_res.get("ok"):
            err = dl_res.get("error") if isinstance(dl_res, dict) else "下载返回格式非法"
            result.error = str(err or "下载失败")
            return result, attempted_download

        result = _finish_staged_item(
            result,
            item_id=item_id,
            dl_res=dl_res,
            existing_author=existing_author,
            item_stage=item_stage,
            item_media_root=item_media_root,
            item_log_dir=item_log_dir,
            db_path=db_path,
            media_root=media_root,
            staging_root=staging_root,
            apply=apply,
            reserved_rels=reserved_rels,
            parent_log_dir=parent_log_dir,
            fp_fn=fp_fn,
        )
        return result, attempted_download
    except Exception as exc:
        result.ok = False
        result.error = f"{type(exc).__name__}: {exc}"
        return result, attempted_download


def repair_items(
    ids: Sequence[int],
    *,
    db_path: str,
    media_root: str,
    staging_root: str,
    apply: bool = False,
    sleep_sec: float = DEFAULT_SLEEP_SEC,
    downloader_fn: Optional[Callable[[str, str, str, str], Dict[str, Any]]] = None,
    fingerprint_fn: Optional[Callable[[str, Optional[str]], str]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    today_fn: Optional[Callable[[], str]] = None,
    fix_perm_fn: Optional[Callable[[str], None]] = None,
    gen_thumb_fn: Optional[Callable[[str, str, bool], None]] = None,
) -> List[RepairResult]:
    """按顺序批量修复条目，任意单条异常不中断后续条目。"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")
    _validate_staging_vs_media(staging_root, media_root)
    os.makedirs(staging_root, exist_ok=True)
    if apply:
        os.makedirs(media_root, exist_ok=True)

    parent_log_dir = os.path.join(staging_root, "_repair_logs")
    reserved_rels: Set[str] = set()
    results: List[RepairResult] = []
    total = len(ids)

    for idx, item_id in enumerate(ids):
        res, attempted = repair_one(
            item_id,
            db_path=db_path,
            media_root=media_root,
            staging_root=staging_root,
            apply=apply,
            reserved_rels=reserved_rels if not apply else None,
            parent_log_dir=parent_log_dir,
            downloader_fn=downloader_fn,
            fingerprint_fn=fingerprint_fn,
            today_fn=today_fn,
            fix_perm_fn=fix_perm_fn,
            gen_thumb_fn=gen_thumb_fn,
        )
        results.append(res)
        if attempted and sleep_sec > 0 and idx < total - 1:
            sleep_fn(sleep_sec)

    return results


# ── CLI 入口 ──────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="拾光集坏条目重下修复脚本（默认只下载到暂存并报告，--apply 才改生产）"
    )
    parser.add_argument(
        "--ids",
        default=None,
        help="必填：逗号分隔的 DB 条目 ID，例如 7305,8346,8348",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="将暂存目录移入生产 media_root 并更新 DB（不带则仅演练不改生产）",
    )
    parser.add_argument(
        "--media-root",
        default=None,
        help="生产媒体根目录（默认环境变量 MEDIA_ROOT，其次 config.MEDIA_ROOT）",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite 数据库路径（默认 config.DB_PATH）",
    )
    parser.add_argument(
        "--staging",
        default=None,
        help="暂存根目录（默认在 TMPDIR 下 tempfile.mkdtemp 创建）",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=DEFAULT_SLEEP_SEC,
        help=f"相邻下载间隔秒数（默认 {int(DEFAULT_SLEEP_SEC)}）",
    )
    parser.add_argument(
        "--_download",
        nargs=2,
        metavar=("PLATFORM", "URL"),
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args._download is not None:
        plat, url = args._download
        return _run_download_worker(plat, url)

    if not args.ids:
        parser.error("缺少必填参数 --ids")
    if args.sleep < 0:
        parser.error("--sleep 不能小于 0")

    try:
        ids = _parse_ids(args.ids)
    except ValueError as exc:
        parser.error(str(exc))

    media_root = _resolve_media_root(args.media_root)
    db_path = _resolve_db_path(args.db)
    if not os.path.isfile(db_path):
        print(f"启动修复失败: 数据库文件不存在: {db_path}", file=sys.stderr)
        return 1

    auto_staging = not bool(args.staging)
    if args.staging:
        staging_root = os.path.abspath(args.staging)
        os.makedirs(staging_root, exist_ok=True)
    else:
        base_tmp = os.environ.get("TMPDIR") or None
        if base_tmp:
            os.makedirs(base_tmp, exist_ok=True)
        staging_root = os.path.abspath(
            tempfile.mkdtemp(prefix="sgj_repair_", dir=base_tmp)
        )

    try:
        results = repair_items(
            ids,
            db_path=db_path,
            media_root=media_root,
            staging_root=staging_root,
            apply=args.apply,
            sleep_sec=args.sleep,
        )
    except Exception as exc:
        if auto_staging:
            try:
                if os.path.isdir(staging_root) and not os.listdir(staging_root):
                    os.rmdir(staging_root)
            except OSError:
                pass
        print(f"启动修复失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(
        _format_result_table(
            results,
            apply=args.apply,
            db_path=db_path,
            media_root=media_root,
            staging_root=staging_root,
        )
    )

    has_kept_staging = any(
        bool(r.staged_dir) and os.path.exists(r.staged_dir)
        for r in results
    )
    if auto_staging and not has_kept_staging and os.path.isdir(staging_root):
        remaining = [n for n in os.listdir(staging_root) if n != "_repair_logs"]
        if not remaining:
            parent_log_dir = os.path.join(staging_root, "_repair_logs")
            if os.path.isdir(parent_log_dir):
                _cleanup_item_staging(parent_log_dir, staging_root, media_root)
            try:
                if not os.listdir(staging_root):
                    os.rmdir(staging_root)
            except OSError:
                pass

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
