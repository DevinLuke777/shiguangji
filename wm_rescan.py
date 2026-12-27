#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拾光集 · 水印只读扫描脚本（可断点续跑）

从 media_library.db（只读 URI 模式）按 platform 与 media_type 读取待检条目，
调用同目录 wm_detect.detect() 检测小红书水印，每条原子落盘状态 JSON 并追加日志。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import wm_detect  # noqa: E402

DEFAULT_DB = "/vol1/1000/Docker/shiguangji/media_library.db"
DEFAULT_MEDIA_ROOT = "/vol1/1000/Downloads/拾光集"
DEFAULT_STATE = "~/.hermes/shiguangji-wmscan/wm_rescan_20261226.json"
DEFAULT_PLATFORM = "小红书"
DEFAULT_TYPES = "video,image"
DEFAULT_SLEEP = 0.2
PROGRESS_INTERVAL = 20

VIDEO_EXTS = (".mp4", ".mov", ".m4v")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
MAX_IMAGES = 3


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="拾光集媒体库小红书水印只读扫描（支持断点续跑与定时停止）"
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite 数据库路径（默认: {DEFAULT_DB}）")
    parser.add_argument(
        "--media-root",
        default=DEFAULT_MEDIA_ROOT,
        help=f"媒体根目录（默认: {DEFAULT_MEDIA_ROOT}）",
    )
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        help=f"断点状态 JSON 路径（默认: {DEFAULT_STATE}）",
    )
    parser.add_argument(
        "--log",
        default=None,
        help="逐条扫描日志路径（默认与 --state 同目录同名 .log）",
    )
    parser.add_argument(
        "--platform",
        default=DEFAULT_PLATFORM,
        help=f"筛选平台（默认: {DEFAULT_PLATFORM}）",
    )
    parser.add_argument(
        "--types",
        default=DEFAULT_TYPES,
        help=f"逗号分隔的 media_type 列表（默认: {DEFAULT_TYPES}）",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=DEFAULT_SLEEP,
        help=f"每处理一条后的休眠秒数（默认: {DEFAULT_SLEEP}）",
    )
    parser.add_argument(
        "--until",
        default="",
        help="到点优雅停止时间，格式 HH:MM（默认空，不限时）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="本次最多新扫描条数（默认不限制）",
    )
    return parser.parse_args(argv)


def parse_types(types_str: str) -> List[str]:
    types = [t.strip() for t in types_str.split(",") if t.strip()]
    if not types:
        raise ValueError("--types 不能为空")
    return types


def parse_until(until_str: str, now: Optional[datetime] = None) -> Optional[datetime]:
    s = (until_str or "").strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        raise ValueError(f"--until 格式错误（应为 HH:MM）: {until_str!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"--until 时间越界: {until_str!r}")
    now = now or datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def default_log_path(state_path: str) -> str:
    stem, _ = os.path.splitext(state_path)
    return f"{stem}.log"


def query_items(
    db_path: str, platform: str, media_types: Sequence[str]
) -> List[Tuple[Any, Optional[str], str]]:
    abs_db = os.path.abspath(os.path.expanduser(db_path))
    if not os.path.isfile(abs_db):
        raise FileNotFoundError(f"数据库文件不存在: {abs_db}")
    uri = f"{Path(abs_db).as_uri()}?mode=ro"
    placeholders = ",".join("?" for _ in media_types)
    sql = (
        f"SELECT id, local_path, media_type FROM items "
        f"WHERE platform = ? AND media_type IN ({placeholders}) "
        f"ORDER BY id"
    )
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        cur = conn.execute(sql, [platform, *media_types])
        return cur.fetchall()
    finally:
        conn.close()


def load_state(state_path: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    if not os.path.exists(state_path):
        return {"done": {}}
    with open(state_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("done"), dict):
        raise ValueError(f"状态文件格式异常（缺少 dict 类型的 done 字段）: {state_path}")
    normalized_done = {str(k): v for k, v in data["done"].items()}
    return {"done": normalized_done}


def save_state_atomic(state_path: str, state: Dict[str, Any]) -> None:
    parent = os.path.dirname(state_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{state_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def sanitize_log_text(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()


def append_log(
    log_path: str,
    progress: int,
    total: int,
    item_id: str,
    hit: Optional[bool],
    elapsed_sec: float,
    err: str,
) -> None:
    parent = os.path.dirname(log_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hit_str = json.dumps(hit)
    err_clean = sanitize_log_text(err)
    line = (
        f"{ts}\t{progress}/{total}\tid={item_id}\t"
        f"hit={hit_str}\telapsed={elapsed_sec:.2f}s\terr={err_clean}\n"
    )
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()


def resolve_item_dir(media_root: str, local_path: Optional[str]) -> str:
    if not local_path:
        raise ValueError("local_path 为空")
    item_dir = os.path.join(media_root, local_path)
    if local_path.startswith("/") and not os.path.exists(item_dir):
        alt_dir = os.path.join(media_root, local_path.lstrip("/"))
        if os.path.exists(alt_dir):
            return alt_dir
    return item_dir


def find_media_files(item_dir: str, media_type: str) -> List[str]:
    if not os.path.isdir(item_dir):
        raise FileNotFoundError(f"条目目录不存在: {item_dir}")

    mtype = (media_type or "").lower()
    if mtype == "video":
        exts = VIDEO_EXTS
        limit = 1
    elif mtype == "image":
        exts = IMAGE_EXTS
        limit = MAX_IMAGES
    else:
        raise ValueError(f"不支持的 media_type: {media_type!r}")

    found: List[str] = []
    for name in sorted(os.listdir(item_dir)):
        if name.startswith((".", "_")):
            continue
        if os.path.splitext(name)[1].lower() not in exts:
            continue
        full_path = os.path.join(item_dir, name)
        if os.path.isfile(full_path):
            found.append(full_path)
            if len(found) >= limit:
                break
    return found


def scan_item(media_root: str, local_path: Optional[str], media_type: str) -> Tuple[Optional[bool], str]:
    try:
        item_dir = resolve_item_dir(media_root, local_path)
        files = find_media_files(item_dir, media_type)
        if not files:
            return None, f"未找到 {media_type} 媒体文件: {item_dir}"

        mtype = (media_type or "").lower()
        if mtype == "video":
            return bool(wm_detect.detect(files[0])), ""

        errs: List[str] = []
        for img_path in files:
            try:
                if wm_detect.detect(img_path, is_video=False):
                    return True, ""
            except Exception as exc:
                errs.append(f"{os.path.basename(img_path)}: {type(exc).__name__}: {exc}")

        if errs:
            return None, "; ".join(errs)
        return False, ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def print_summary(
    rows: Sequence[Tuple[Any, Optional[str], str]],
    done: Dict[str, Dict[str, Any]],
    scanned: int,
    run_hits: List[str],
    run_errs: int,
    total_elapsed: float,
    stop_reason: str,
) -> None:
    total = len(rows)
    done_in_query = 0
    all_hit_ids: List[str] = []
    all_errs = 0
    for item_id, _, _ in rows:
        key = str(item_id)
        rec = done.get(key)
        if not isinstance(rec, dict):
            continue
        done_in_query += 1
        if rec.get("hit") is True:
            all_hit_ids.append(key)
        if rec.get("err"):
            all_errs += 1

    print(
        f"=== Summary ({stop_reason}) ===\n"
        f"total={total} done={done_in_query} scan={scanned} t={total_elapsed:.1f}s "
        f"hits={len(all_hit_ids)} (run={len(run_hits)}) "
        f"err={all_errs} (run={run_errs})\n"
        f"hits_ids={all_hit_ids}\n"
        f"run_hits_ids={run_hits}",
        flush=True,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.limit is not None and args.limit < 0:
        print("错误: --limit 不能为负数", file=sys.stderr, flush=True)
        return 2
    if args.sleep < 0:
        print("错误: --sleep 不能为负数", file=sys.stderr, flush=True)
        return 2

    if getattr(wm_detect, "np", None) is None or getattr(wm_detect, "Image", None) is None:
        print(
            "错误: wm_detect 缺少 numpy 或 Pillow 依赖，请使用对应 Python 环境运行",
            file=sys.stderr,
            flush=True,
        )
        return 2

    try:
        media_types = parse_types(args.types)
        deadline = parse_until(args.until)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr, flush=True)
        return 2

    media_root = os.path.expanduser(args.media_root)
    state_path = os.path.abspath(os.path.expanduser(args.state))
    log_path = (
        os.path.abspath(os.path.expanduser(args.log))
        if args.log
        else default_log_path(state_path)
    )

    state = load_state(state_path)
    done = state["done"]
    rows = query_items(args.db, args.platform, media_types)
    total = len(rows)

    already_done = sum(1 for item_id, _, _ in rows if str(item_id) in done)
    stop_requested = False

    def _handle_stop(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)

    start_mono = time.monotonic()
    scanned = 0
    run_hits: List[str] = []
    run_errs = 0
    stop_reason = "completed"

    try:
        for item_id, local_path, media_type in rows:
            if stop_requested:
                stop_reason = "sigterm"
                break
            if deadline is not None and datetime.now() >= deadline:
                stop_reason = f"until {args.until}"
                break
            if args.limit is not None and scanned >= args.limit:
                stop_reason = f"limit {args.limit}"
                break

            key = str(item_id)
            if key in done:
                continue

            t0 = time.monotonic()
            hit, err = scan_item(media_root, local_path, media_type)
            item_elapsed = time.monotonic() - t0

            done[key] = {"hit": hit, "err": err}
            save_state_atomic(state_path, state)

            scanned += 1
            if hit is True:
                run_hits.append(key)
            if err:
                run_errs += 1

            progress = already_done + scanned
            append_log(log_path, progress, total, key, hit, item_elapsed, err)

            if scanned % PROGRESS_INTERVAL == 0:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                elapsed = time.monotonic() - start_mono
                print(
                    f"[{now_str}] {progress}/{total} scan={scanned} "
                    f"hits={len(run_hits)} err={run_errs} t={elapsed:.1f}s",
                    flush=True,
                )

            if args.sleep > 0 and not stop_requested:
                if deadline is not None:
                    rem = (deadline - datetime.now()).total_seconds()
                    if rem <= 0:
                        stop_reason = f"until {args.until}"
                        break
                    time.sleep(min(args.sleep, rem))
                else:
                    time.sleep(args.sleep)
    except KeyboardInterrupt:
        stop_reason = "interrupted"
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if not os.path.exists(state_path):
            save_state_atomic(state_path, state)
        total_elapsed = time.monotonic() - start_mono
        print_summary(rows, done, scanned, run_hits, run_errs, total_elapsed, stop_reason)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
