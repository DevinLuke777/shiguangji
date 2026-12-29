#!/usr/bin/env python3
"""
拾光集 · 宿主机视频兼容预转码脚本（HEVC → H.264）

功能：
- 只读扫描 SQLite 中 media_type='video' 条目（或指定 --id）
- 查找目录下 .mp4/.mov 且 ffprobe 探测为 hevc 的视频
- 按 utils.compat_cache_key 输出到 <COMPAT_CACHE_DIR>/<key>.mp4
- 编码器自动降级：h264_qsv → h264_vaapi → libx264 (veryfast)
- 先写 .part 再原子 os.replace，不修改任何原文件与数据库
- 状态文件 <cache>/state.json 缓存 ffprobe 结果（按 size+mtime_ns）与失败次数（失败 2 次跳过）
"""
import argparse
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import config  # noqa: E402
import utils  # noqa: E402

log = logging.getLogger("compat_transcode")

COMPAT_VIDEO_EXTS = (".mp4", ".mov")
MAX_FAILURES = 2
STATE_FILENAME = "state.json"
LOCK_FILENAME = ".transcode.lock"
DEFAULT_LIMIT = 4
DEFAULT_DRM_DEVICE = os.environ.get("COMPAT_DRM_DEVICE", "/dev/dri/renderD128")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN") or (
    "/usr/bin/ffmpeg" if os.path.isfile("/usr/bin/ffmpeg") else "ffmpeg"
)
FFPROBE_BIN = os.environ.get("FFPROBE_BIN") or (
    "/usr/bin/ffprobe" if os.path.isfile("/usr/bin/ffprobe") else "ffprobe"
)
FFPROBE_TIMEOUT = 30
FFMPEG_TIMEOUT = 1800
PROBE_FLUSH_INTERVAL = 25


# ── 状态文件（probe 缓存 + 失败计数）──────────────────
def _empty_state() -> dict:
    return {"version": 1, "probes": {}, "failures": {}}


def _state_path(cache_dir: str) -> str:
    return os.path.join(cache_dir, STATE_FILENAME)


def load_state(cache_dir: str) -> dict:
    """加载 <cache_dir>/state.json；不存在或损坏时返回空状态。"""
    p = _state_path(cache_dir)
    if not os.path.isfile(p):
        return _empty_state()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _empty_state()
        probes = data.get("probes")
        failures = data.get("failures")
        return {
            "version": 1,
            "probes": probes if isinstance(probes, dict) else {},
            "failures": failures if isinstance(failures, dict) else {},
        }
    except Exception as e:
        log.warning("读取状态文件失败，使用空状态 %s: %s", p, e)
        return _empty_state()


def save_state(cache_dir: str, state: dict) -> None:
    """原子保存状态文件到 <cache_dir>/state.json。"""
    os.makedirs(cache_dir, exist_ok=True)
    dst = _state_path(cache_dir)
    tmp = f"{dst}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.flush()
    os.replace(tmp, dst)


# ── 数据库只读扫描 ────────────────────────────────────
def _find_items_table(conn: sqlite3.Connection) -> Tuple[str, set]:
    """定位含 id + local_path 列的条目表（优先 items）。"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    tables = [r[0] for r in rows]
    preferred = [t for t in ("items", "media_items", "media") if t in tables]
    ordered = preferred + [t for t in tables if t not in preferred]
    for tbl in ordered:
        cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
        if {"id", "local_path"}.issubset(cols):
            return tbl, cols
    raise RuntimeError(f"数据库中未找到含 id/local_path 的条目表: {tables}")


def iter_db_video_items(db_path: str, item_id: Optional[int] = None, *,
                        include_all: bool = False) -> List[Tuple[int, str]]:
    """
    只读打开 SQLite，返回 [(item_id, local_path), ...]。
    - 指定 item_id 时精确查询该条目（不限 media_type，方便手动处理 Live 图等）。
    - 未指定时仅查询 media_type='video' 条目，按 id 倒序优先处理最新收藏。
    """
    if not db_path or not os.path.isfile(db_path):
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    uri = f"file:{urllib.parse.quote(os.path.abspath(db_path))}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        tbl, cols = _find_items_table(conn)
        if item_id is not None:
            sql = f'SELECT id, local_path FROM "{tbl}" WHERE id = ?'
            rows = conn.execute(sql, (int(item_id),)).fetchall()
        elif not include_all and "media_type" in cols:
            sql = (
                f'SELECT id, local_path FROM "{tbl}" '
                "WHERE media_type = 'video' AND local_path IS NOT NULL AND local_path != '' "
                "ORDER BY id DESC"
            )
            rows = conn.execute(sql).fetchall()
        else:
            sql = (
                f'SELECT id, local_path FROM "{tbl}" '
                "WHERE local_path IS NOT NULL AND local_path != '' "
                "ORDER BY id DESC"
            )
            rows = conn.execute(sql).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows if r[1]]


# ── 目录内候选视频扫描 ────────────────────────────────
def list_candidate_videos(media_root: str, local_path: str, *, include_live: bool = True,
                          strict: bool = False) -> List[Tuple[str, str]]:
    """列出根目录内的 mp4/mov。清理时向上传递读盘错误，避免把未读到的源当成已删除。"""
    if not media_root or not local_path:
        return []
    root = Path(media_root).resolve()
    try:
        d = (root / local_path).resolve()
        d.relative_to(root)
        names = utils.list_item_names(d, root)
    except (ValueError, FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        if strict:
            raise
        return []

    if not include_live:
        # 存量条目也可能被标成 video，自动扫描只处理未配对的主视频。
        names = [n for n in names if not utils.is_image(n) or (d / n).is_file()]
        _, names, _ = utils.split_item_media(names)
    out = []
    for name in names:
        if not name.lower().endswith(COMPAT_VIDEO_EXTS):
            continue
        try:
            full = (d / name).resolve()
            rel = full.relative_to(root).as_posix()
            if stat.S_ISREG(full.stat().st_mode):
                out.append((rel, str(full)))
        except (ValueError, FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            if strict:
                raise
    return out


def prune_stale_cache(db_path: str, media_root: str, cache_dir: str, state: dict) -> bool:
    """在转码锁内按全库源文件快照回收缓存，返回 state 是否需要保存。"""
    valid = set()
    try:
        if not os.path.isdir(media_root):
            log.warning("媒体根目录不可用，跳过缓存清理")
            return False
        # --id 也能生成 Live 缓存，不能按本轮的 id、limit 或自动扫描范围缩小保护集。
        for _, local_path in iter_db_video_items(db_path, include_all=True):
            for rel, full in list_candidate_videos(media_root, local_path, strict=True):
                st = os.stat(full)
                valid.add(utils.compat_cache_key(rel, st.st_size, st.st_mtime_ns))
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as e:
        log.warning("无法完整枚举源文件，跳过缓存清理: %s", e)
        return False

    removed = 0
    try:
        with os.scandir(cache_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith((".mp4", ".part")):
                    continue
                key = name.removesuffix(".part").removesuffix(".mp4")
                if key in valid:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        os.unlink(entry.path)
                        removed += 1
                except OSError as e:
                    log.warning("删除陈旧缓存失败 %s: %s", name, e)
    except OSError as e:
        log.warning("读取缓存目录失败: %s", e)

    dirty = False
    for records in (state["probes"], state["failures"]):
        for key in records.keys() - valid:
            del records[key]
            dirty = True
    if removed:
        log.info("已清理 %d 个陈旧缓存文件", removed)
    return dirty


# ── ffprobe 探测 ──────────────────────────────────────
def _extract_rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return int(round(float(tags["rotate"])))
        except (TypeError, ValueError):
            pass
    return 0


def _source_bitrate(stream: dict) -> int:
    # 只取所选视频流，避免把音频和容器开销算入视频预算。
    try:
        rate = int(stream.get("bit_rate") or 0)
        if rate > 0:
            return rate
    except (TypeError, ValueError, OverflowError):
        pass
    # 无码率时按每像素每帧约 0.07 bit 粗估（720p30 约 1.94 Mbps）。
    # 优先平均帧率，变帧率视频的标称帧率可能偏高。
    for field in ("avg_frame_rate", "r_frame_rate"):
        try:
            fps = Fraction(str(stream.get(field)))
            width, height = int(stream.get("width")), int(stream.get("height"))
            if fps > 0 and width > 0 and height > 0:
                return int(width * height * fps * 7 / 100)
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            continue
    return 0


def probe_video(full_path: str, ffprobe_bin: Optional[str] = None) -> dict:
    """用 ffprobe 获取视频流编码、码率、分辨率、旋转角与是否存在音轨。"""
    cmd = [
        ffprobe_bin or FFPROBE_BIN,
        "-v", "error",
        "-print_format", "json",
        "-show_streams",
        full_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=FFPROBE_TIMEOUT)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:300]
        raise RuntimeError(f"ffprobe 失败(rc={res.returncode}): {err}")
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe JSON 解析失败: {e}") from e

    streams = data.get("streams") or []
    v_stream = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            v_stream = s
            break
    if v_stream is None:
        for s in streams:
            if s.get("codec_type") == "video":
                v_stream = s
                break

    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    if v_stream is None:
        return {
            "video_codec": "",
            "bit_rate": 0,
            "video_index": None,
            "width": 0,
            "height": 0,
            "rotation": 0,
            "has_audio": has_audio,
        }

    return {
        "video_codec": str(v_stream.get("codec_name") or "").lower(),
        "bit_rate": _source_bitrate(v_stream),
        "video_index": v_stream.get("index"),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "rotation": _extract_rotation(v_stream),
        "has_audio": has_audio,
    }


# ── ffmpeg 命令构造与三档编码器降级 ───────────────────
def _scale_filter(width: int, height: int, rotation: int = 0) -> Optional[str]:
    """
    保持原分辨率；短边 > 1080 时等比缩放到 1080p（横屏高 1080、竖屏宽 1080），
    保证输出宽高均为偶数。
    """
    w, h = int(width or 0), int(height or 0)
    if abs(int(rotation or 0)) % 180 == 90:
        w, h = h, w
    if w > 0 and h > 0:
        if min(w, h) > 1080:
            return "scale=-2:1080" if w >= h else "scale=1080:-2"
        if w % 2 != 0 or h % 2 != 0:
            return "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        return None
    return r"scale=trunc(iw*min(1\,1080/min(iw\,ih))/2)*2:trunc(ih*min(1\,1080/min(iw\,ih))/2)*2"


def build_ffmpeg_commands(
    src_path: str,
    part_path: str,
    probe: dict,
    ffmpeg_bin: Optional[str] = None,
    drm_device: Optional[str] = None,
) -> List[Tuple[str, List[str]]]:
    """
    按优先级构造 3 套转码命令：
    1) Intel QSV (-qsv_device + h264_qsv)
    2) VAAPI     (-vaapi_device + h264_vaapi)
    3) 软件兜底  (libx264 -preset veryfast)
    """
    ff = ffmpeg_bin or FFMPEG_BIN
    dev = drm_device or DEFAULT_DRM_DEVICE
    v_idx = probe.get("video_index")
    video_map = f"0:{v_idx}" if v_idx is not None else "0:v:0"
    has_audio = bool(probe.get("has_audio", False))
    scale_f = _scale_filter(
        probe.get("width", 0),
        probe.get("height", 0),
        probe.get("rotation", 0),
    )

    common_head = [ff, "-y", "-nostdin", "-hide_banner", "-loglevel", "error"]
    map_args = ["-map", video_map] + (["-map", "0:a:0"] if has_audio else [])
    # 平均目标不超过源码率或 4 Mbps，沿用 1.5 倍峰值、2 秒缓冲的比例。
    # 缺少可靠码率和帧率时保留原来的 4M/6M/8M。
    rate = _source_bitrate(probe)
    if 0 < rate < 4_000_000:
        bitrate_args = ["-b:v", str(rate), "-maxrate", str(rate * 3 // 2), "-bufsize", str(rate * 2)]
    else:
        bitrate_args = ["-b:v", "4M", "-maxrate", "6M", "-bufsize", "8M"]
    audio_args = ["-c:a", "aac", "-b:a", "128k"] if has_audio else ["-an"]
    out_args = ["-movflags", "+faststart", "-f", "mp4", part_path]

    qsv_vf = f"{scale_f},format=nv12" if scale_f else "format=nv12"
    cmd_qsv = (
        common_head
        + ["-qsv_device", dev, "-i", src_path]
        + map_args
        + ["-vf", qsv_vf, "-c:v", "h264_qsv"]
        + bitrate_args
        + audio_args
        + out_args
    )

    vaapi_vf = f"{scale_f},format=nv12,hwupload" if scale_f else "format=nv12,hwupload"
    cmd_vaapi = (
        common_head
        + ["-vaapi_device", dev, "-i", src_path]
        + map_args
        + ["-vf", vaapi_vf, "-c:v", "h264_vaapi"]
        + bitrate_args
        + audio_args
        + out_args
    )

    sw_vf_args = ["-vf", scale_f] if scale_f else []
    cmd_sw = (
        common_head
        + ["-i", src_path]
        + map_args
        + sw_vf_args
        + ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
        + bitrate_args
        + audio_args
        + out_args
    )

    return [("qsv", cmd_qsv), ("vaapi", cmd_vaapi), ("libx264", cmd_sw)]


def _cleanup_file(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def transcode_video(
    src_path: str,
    dst_path: str,
    probe: dict,
    ffmpeg_bin: Optional[str] = None,
    drm_device: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """
    顺序尝试 qsv → vaapi → libx264，先写 <dst_path>.part 成功后再原子改名。
    返回 (ok, encoder_used, error_msg)。
    """
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    part_path = dst_path + ".part"
    errors: List[str] = []

    for encoder, cmd in build_ffmpeg_commands(
        src_path, part_path, probe, ffmpeg_bin=ffmpeg_bin, drm_device=drm_device
    ):
        _cleanup_file(part_path)
        succeeded = False
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
            if res.returncode == 0 and os.path.isfile(part_path) and os.path.getsize(part_path) > 0:
                os.replace(part_path, dst_path)
                succeeded = True
                return True, encoder, ""
            detail = (res.stderr or res.stdout or "").strip().splitlines()
            tail = detail[-1][:200] if detail else f"rc={res.returncode}"
            errors.append(f"{encoder}: {tail}")
            log.warning("编码器 %s 失败 (%s): %s", encoder, os.path.basename(src_path), tail)
        except (subprocess.TimeoutExpired, OSError) as e:
            errors.append(f"{encoder}: {e}")
            log.warning("编码器 %s 异常 (%s): %s", encoder, os.path.basename(src_path), e)
        finally:
            if not succeeded:
                _cleanup_file(part_path)

    return False, "", " | ".join(errors)


# ── 单进程顺序调度主流程 ──────────────────────────────
def _acquire_lock(cache_dir: str):
    if fcntl is None:
        return None
    os.makedirs(cache_dir, exist_ok=True)
    lock_path = os.path.join(cache_dir, LOCK_FILENAME)
    fd = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    return fd


def _release_lock(lock_fd) -> None:
    if not lock_fd:
        return
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        lock_fd.close()
    except OSError:
        pass


def run_transcode(
    db_path: Optional[str] = None,
    media_root: Optional[str] = None,
    cache_dir: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    item_id: Optional[int] = None,
    ffmpeg_bin: Optional[str] = None,
    ffprobe_bin: Optional[str] = None,
    drm_device: Optional[str] = None,
) -> Dict[str, object]:
    """单进程顺序扫描并转码至多 limit 个 HEVC 视频。"""
    db_path = db_path or config.DB_PATH
    media_root = media_root or config.MEDIA_ROOT
    cache_dir = cache_dir or (os.environ.get("COMPAT_CACHE_DIR") or utils.COMPAT_CACHE_DIR)
    limit = max(0, int(limit))

    stats: Dict[str, object] = {
        "scanned_items": 0,
        "scanned_files": 0,
        "probed": 0,
        "probe_cached": 0,
        "skipped_exists": 0,
        "skipped_failed": 0,
        "skipped_non_hevc": 0,
        "transcoded": 0,
        "failed": 0,
        "dry_run_candidates": [],
        "locked": False,
    }

    lock_fd = None
    if not dry_run:
        lock_fd = _acquire_lock(cache_dir)
        if lock_fd is False:
            log.info("已有转码进程运行中，本轮跳过")
            stats["locked"] = True
            return stats

    state = load_state(cache_dir)
    state_dirty = False
    new_probes_since_flush = 0
    attempted = 0

    try:
        items = iter_db_video_items(db_path, item_id=item_id)
        if not dry_run:
            state_dirty = prune_stale_cache(db_path, media_root, cache_dir, state)
        for iid, local_path in items:
            if attempted >= limit:
                break
            stats["scanned_items"] += 1
            for relpath, full_path in list_candidate_videos(
                media_root, local_path, include_live=item_id is not None
            ):
                if attempted >= limit:
                    break
                stats["scanned_files"] += 1
                try:
                    st = os.stat(full_path)
                except OSError:
                    continue

                key = utils.compat_cache_key(relpath, st.st_size, st.st_mtime_ns)
                dst_path = os.path.join(cache_dir, f"{key}.mp4")

                # 1) 已存在非空缓存 -> 跳过
                if os.path.isfile(dst_path) and os.path.getsize(dst_path) > 0:
                    stats["skipped_exists"] += 1
                    continue

                # 2) 已失败两次 -> 跳过
                fail_rec = state["failures"].get(key)
                if isinstance(fail_rec, dict) and int(fail_rec.get("count", 0)) >= MAX_FAILURES:
                    stats["skipped_failed"] += 1
                    continue

                # 3) 探测编码（按 size+mtime_ns 命中 probe 缓存，避免每轮全量 ffprobe）
                cached_probe = state["probes"].get(key)
                if (
                    isinstance(cached_probe, dict)
                    and cached_probe.get("size") == st.st_size
                    and cached_probe.get("mtime_ns") == st.st_mtime_ns
                    # 只为待转码的旧 HEVC 记录补探测，避免重扫所有 H.264。
                    and (cached_probe.get("video_codec") != "hevc" or "bit_rate" in cached_probe)
                ):
                    probe = cached_probe
                    stats["probe_cached"] += 1
                else:
                    try:
                        probe = probe_video(full_path, ffprobe_bin=ffprobe_bin)
                    except Exception as e:
                        log.warning("探测失败 item=%s %s: %s", iid, relpath, e)
                        prev = state["failures"].get(key) or {}
                        state["failures"][key] = {
                            "count": int(prev.get("count", 0)) + 1,
                            "relpath": relpath,
                            "last_error": str(e)[:500],
                            "last_at": int(time.time()),
                        }
                        stats["failed"] += 1
                        state_dirty = True
                        if not dry_run:
                            save_state(cache_dir, state)
                            state_dirty = False
                        continue

                    probe_entry = {
                        "relpath": relpath,
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "video_codec": probe["video_codec"],
                        "bit_rate": probe.get("bit_rate", 0),
                        "video_index": probe["video_index"],
                        "width": probe["width"],
                        "height": probe["height"],
                        "rotation": probe["rotation"],
                        "has_audio": probe["has_audio"],
                        "probed_at": int(time.time()),
                    }
                    state["probes"][key] = probe_entry
                    probe = probe_entry
                    stats["probed"] += 1
                    state_dirty = True
                    new_probes_since_flush += 1
                    if not dry_run and new_probes_since_flush >= PROBE_FLUSH_INTERVAL:
                        save_state(cache_dir, state)
                        state_dirty = False
                        new_probes_since_flush = 0

                # 4) 仅转码 HEVC
                if str(probe.get("video_codec") or "").lower() != "hevc":
                    stats["skipped_non_hevc"] += 1
                    continue

                # 5) dry-run 仅汇总不落盘
                if dry_run:
                    log.info(
                        "[dry-run] 待转码 item=%s %s -> %s.mp4 (%sx%s audio=%s)",
                        iid, relpath, key, probe.get("width"), probe.get("height"), probe.get("has_audio"),
                    )
                    stats["dry_run_candidates"].append({
                        "item_id": iid,
                        "relpath": relpath,
                        "key": key,
                        "dst": dst_path,
                        "width": probe.get("width", 0),
                        "height": probe.get("height", 0),
                        "has_audio": probe.get("has_audio", False),
                    })
                    attempted += 1
                    continue

                # 6) 顺序转码
                attempted += 1
                log.info("开始转码 item=%s %s -> %s.mp4", iid, relpath, key)
                ok, encoder, err = transcode_video(
                    full_path, dst_path, probe, ffmpeg_bin=ffmpeg_bin, drm_device=drm_device
                )
                if ok:
                    stats["transcoded"] += 1
                    state["failures"].pop(key, None)
                    log.info("转码完成 (%s) item=%s %s -> %s.mp4", encoder, iid, relpath, key)
                else:
                    stats["failed"] += 1
                    prev = state["failures"].get(key) or {}
                    state["failures"][key] = {
                        "count": int(prev.get("count", 0)) + 1,
                        "relpath": relpath,
                        "last_error": str(err)[:500],
                        "last_at": int(time.time()),
                    }
                    log.error("转码失败 item=%s %s: %s", iid, relpath, err)
                save_state(cache_dir, state)
                state_dirty = False
                new_probes_since_flush = 0
    finally:
        if state_dirty and not dry_run:
            try:
                save_state(cache_dir, state)
            except OSError as e:
                log.error("保存状态文件失败: %s", e)
        _release_lock(lock_fd)

    return stats


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="拾光集 HEVC → H.264 兼容预转码工具")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="本轮最多转码条数（默认 4）")
    parser.add_argument("--dry-run", action="store_true", help="仅扫描探测，不执行转码且不写入缓存")
    parser.add_argument("--id", dest="item_id", type=int, default=None, help="仅处理指定条目 ID")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    stats = run_transcode(limit=args.limit, dry_run=args.dry_run, item_id=args.item_id)
    log.info(
        "完成: items=%s files=%s probed=%s cached_probe=%s exists=%s skip_fail=%s non_hevc=%s transcoded=%s failed=%s dry=%s",
        stats["scanned_items"],
        stats["scanned_files"],
        stats["probed"],
        stats["probe_cached"],
        stats["skipped_exists"],
        stats["skipped_failed"],
        stats["skipped_non_hevc"],
        stats["transcoded"],
        stats["failed"],
        len(stats["dry_run_candidates"]),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
