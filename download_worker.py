#!/usr/bin/env python3
"""
拾光集 · 后台自动入库队列 worker（模块化重构版）
从 _queue.json 读取 pending 链接，自动:
  抖音    -> 轻解析(8086) 解析下载 -> 归档 -> ingest
  小红书视频 -> 短链展开 -> 挖 309/258 无水印流 -> 下载 -> 归档 -> ingest
  小红书图文 -> XHS-Downloader + cookie 下无水印原图 -> 归档 -> ingest
               (token 过期则降级 sns-webpic 带水印渲染图并标记 degraded)
用法: python3 download_worker.py --drain    # 处理一次队列里所有 pending
用 cron 每 2 分钟调用一次。
"""
import argparse
import contextlib
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import List

from config import (
    MEDIA_ROOT, QUEUE_FILE, QUEUE_LOCK, INGEST_SCRIPT,
    WORKER_PYTHON, XHS_PYTHON, XHS_DIR, XHS_COOKIE_FILE,
    LITE_PARSER_URL, PROXY_URL, UA_MOBILE, UA_DESKTOP, BARK_URL,
)
from queue_manager import (
    load_queue,
    save_queue,
    get_subtask_pace,
    get_item_pace,
    resolve_drain_gap,
)
from utils import (clean_title, sanitize_filename, gen_thumb_ffmpeg, pick_stream,
                  parse_xhs_meta, trash_duplicate, content_key_from_url,
                  iter_unique_dir_candidates, make_unique_dir)
import io
import struct
import zlib
from gallery_check import check_gallery_completeness, STATUS_COMPLETE

_IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.webp', '.gif')
from logger import log

MEDIA = MEDIA_ROOT
SRC_TAG = ""   # 当前任务的素材来源标签（309/258=无水印流 259=水印流 orig=原图 render=带水印渲染 wm=带水印 ok=干净）
QUEUE = QUEUE_FILE
LOCK = QUEUE_LOCK
INGEST = INGEST_SCRIPT
PY = WORKER_PYTHON
XHS_VENV = XHS_PYTHON

UA_I = UA_MOBILE
UA_D = UA_DESKTOP

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
WARN = []

class XhsFatal(RuntimeError):
    """小红书确定性失败（身份/内容/参数问题），不自动重试"""

class NoMediaSkip(RuntimeError):
    """纯文字/无媒体帖子：直接当正常跳过，不算失败"""

class XhsRiskBlocked(RuntimeError):
    """小红书命中验证墙/风控，需要冷却"""

XHS_MIN_GAP = 30
XHS_COOLDOWN_S = 1800

def _xhs_state_file(name):
    return os.path.join(os.path.dirname(QUEUE), name)

def _xhs_cooldown_until():
    try:
        return float(open(_xhs_state_file(".xhs_cooldown")).read().strip() or 0)
    except Exception:
        return 0.0

def _xhs_last_ts():
    try:
        return float(open(_xhs_state_file(".xhs_last")).read().strip() or 0)
    except Exception:
        return 0.0

def _xhs_trip_cooldown():
    try:
        with open(_xhs_state_file(".xhs_cooldown"), "w") as f:
            f.write(str(time.time() + XHS_COOLDOWN_S))
    except Exception:
        pass

def _xhs_is_wall(text):
    t = text or ""
    return "/website-login" in t or "website-login/captcha" in t or "/captcha?" in t


def fetch(url, timeout=20, referer=None):
    """HTTP 请求（不走代理）"""
    headers = {"User-Agent": UA_I}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return _OPENER.open(req, timeout=timeout).read()


def today():
    return time.strftime("%Y-%m-%d")


def gen_thumb(d, title, is_video):
    """生成 _thumb.jpg：定位源文件（video 找 {title}.mp4，image 找第一张图）后调 ffmpeg"""
    src = os.path.join(d, f"{title}.mp4") if is_video else os.path.join(d, f"{title}_1.png")
    if not os.path.isfile(src):
        cands = sorted(glob.glob(os.path.join(d, "*.png")) + glob.glob(os.path.join(d, "*.jpg"))
                       + glob.glob(os.path.join(d, "*.jpeg")) + glob.glob(os.path.join(d, "*.webp")))
        if not cands:
            return
        src = cands[0]
    gen_thumb_ffmpeg(src, os.path.join(d, "_thumb.jpg"), is_image=not is_video)


# ── 抖音 ──────────────────────────────────────────────
def download_douyin(url):
    """轻解析解析+下载，返回 (relative_path, title, platform, author)"""
    real = url
    m = re.search(r"v\.douyin\.com/([A-Za-z0-9_-]+)/", url)
    if not m and re.search(r"douyin\.com", url):
        mm = re.search(r"/(video|note)/(\d+)", url)
        if mm:
            real = f"https://www.iesdouyin.com/share/{mm.group(1)}/{mm.group(2)}/"
    if "iesdouyin" not in real:
        short = re.search(r"https://v\.douyin\.com/[A-Za-z0-9_-]+/?", url)
        if short:
            try:
                real = _OPENER.open(urllib.request.Request(short.group(0), headers={"User-Agent": UA_I}), timeout=15).geturl()
            except Exception:
                real = url
    date_str = today()
    base = os.path.join(MEDIA, "抖音", date_str)
    os.makedirs(base, exist_ok=True)
    # 优先直链下载，不再依赖轻解析落盘；仅在直链失败时回退盯 抖音/日期 与暂存目录/日期。
    staging_root = (os.environ.get("LITE_STAGING_DIR") or "").strip() or "/vol1/1000/拾光集暂存"
    staging_base = os.path.join(staging_root, date_str)
    watch_dirs = [base, staging_base]
    old_untitled = os.path.join(base, "untitled")
    if os.path.isdir(old_untitled):
        try:
            shutil.rmtree(old_untitled)
        except Exception:
            pass

    def _sudo_chown(p):
        try:
            subprocess.run(["/usr/bin/sudo", "-n", "chown", "-R",
                            f"{os.getuid()}:{os.getgid()}", p],
                           capture_output=True, timeout=30)
        except Exception:
            pass

    def _listdir_safe(p):
        try:
            return os.listdir(p)
        except PermissionError:
            _sudo_chown(p)
            try:
                return os.listdir(p)
            except Exception:
                return []
        except OSError:
            return []

    def _dy_norm_url(u):
        if not isinstance(u, str):
            return ""
        s = u.strip()
        if not s:
            return ""
        if s.startswith("//"):
            s = "https:" + s
        if not s.lower().startswith(("http://", "https://")):
            return ""
        return s

    _DY_VIDEO_BOXES = (b"ftyp", b"moov", b"mdat", b"wide", b"free")

    def _is_valid_dy_video_bytes(data):
        return (
            isinstance(data, (bytes, bytearray))
            and len(data) >= 12
            and bytes(data[4:8]) in _DY_VIDEO_BOXES
        )

    def _dy_fetch_direct(target_url, timeout=60):
        last_err = None
        req_headers = {"User-Agent": UA_I, "Referer": "https://www.douyin.com/"}
        for attempt in range(2):
            resp = None
            try:
                req = urllib.request.Request(target_url, headers=req_headers)
                resp = _OPENER.open(req, timeout=timeout)
                blob = resp.read()
                if not blob:
                    raise RuntimeError("空响应(0字节)")
                return blob
            except Exception as e:
                last_err = e
                if attempt == 0:
                    continue
            finally:
                if resp is not None and hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception:
                        pass
        raise last_err if last_err is not None else RuntimeError("直链下载失败")

    def _dy_fetch_to_file(target_url, dst_path, timeout=120):
        last_err = None
        req_headers = {"User-Agent": UA_I, "Referer": "https://www.douyin.com/"}
        part = dst_path + ".part"
        for attempt in range(2):
            resp = None
            try:
                req = urllib.request.Request(target_url, headers=req_headers)
                resp = _OPENER.open(req, timeout=timeout)
                head = bytearray()
                total = 0
                with open(part, "wb") as f:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        if len(head) < 12:
                            head.extend(chunk[:12 - len(head)])
                            if len(head) >= 12 and not _is_valid_dy_video_bytes(head):
                                raise RuntimeError("非有效视频容器头")
                        f.write(chunk)
                        total += len(chunk)
                if total == 0:
                    raise RuntimeError("空响应(0字节)")
                if not _is_valid_dy_video_bytes(head):
                    raise RuntimeError("非有效视频容器头")
                rem = getattr(resp, "length", None)
                if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0:
                    raise RuntimeError(f"响应提前结束(剩余 {rem} 字节)")
                cl = None
                hdrs = getattr(resp, "headers", None)
                if hdrs is not None and hasattr(hdrs, "get"):
                    cl = hdrs.get("Content-Length")
                if cl is None and hasattr(resp, "getheader"):
                    cl = resp.getheader("Content-Length")
                if cl is not None:
                    cl_s = str(cl).strip()
                    if re.fullmatch(r"[0-9]+", cl_s) and total < int(cl_s):
                        raise RuntimeError(f"响应被截断({total}/{cl_s} 字节)")
                os.replace(part, dst_path)
                return
            except Exception as e:
                last_err = e
                if attempt == 0:
                    continue
            finally:
                if resp is not None and hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception:
                        pass
                if os.path.exists(part):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
        raise last_err if last_err is not None else RuntimeError("直链下载失败")

    def _dy_write_atomic(dst_path, blob):
        part = dst_path + ".part"
        try:
            with open(part, "wb") as f:
                f.write(blob)
            os.replace(part, dst_path)
        finally:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass

    def _dy_img_ext(blob, img_url):
        _fmt, sniff_ext = _sniff_image_format(blob)
        if sniff_ext:
            return sniff_ext
        path_part = urllib.parse.urlsplit(img_url).path or ""
        url_ext = os.path.splitext(path_part)[1].lower()
        if url_ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            return url_ext
        return ".jpg"

    pre_names = {w: set(_listdir_safe(w)) for w in watch_dirs}
    started = time.time()
    enc = urllib.parse.quote(real, safe="")
    api = f"{LITE_PARSER_URL}/video/share/url/parse?url={enc}"
    d = json.loads(fetch(api, timeout=40).decode("utf-8", "ignore"))
    if d.get("code") != 200:
        raise RuntimeError(f"轻解析失败: {d.get('msg','?')}")
    data = d.get("data") or {}
    author = (data.get("author") or {}).get("name") or "未知作者"
    title = clean_title(data.get("title")) or clean_title(author) or f"抖音_{int(time.time())}"
    base_dir = sanitize_filename(title) or f"抖音_{int(time.time())}"

    # ── 直链优先下载（视频或图文）──
    video_url = _dy_norm_url(data.get("video_url"))
    raw_images = data.get("images") if isinstance(data.get("images"), (list, tuple)) else []
    if video_url:
        target = make_unique_dir(base, base_dir)
        final_dir = os.path.basename(target)
        dst = os.path.join(target, f"{final_dir}.mp4")
        video_ok = False
        try:
            _dy_fetch_to_file(video_url, dst, timeout=120)
            video_ok = True
        except Exception as e:
            log.warning(f"抖音视频直链下载失败，回退等待轻解析落盘: {type(e).__name__}: {_sanitize_error_text(e)}")
            for p in (dst, dst + ".part"):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            try:
                os.rmdir(target)
            except OSError:
                pass
        if video_ok:
            gen_thumb(target, final_dir, is_video=True)
            return os.path.join("抖音", date_str, final_dir), title, "抖音", author
    elif raw_images:
        target = make_unique_dir(base, base_dir)
        final_dir = os.path.basename(target)
        saved_images = 0
        total_images = 0
        for idx, item in enumerate(raw_images, 1):
            if isinstance(item, dict):
                primary = _dy_norm_url(item.get("url"))
                raw_fb = item.get("fallback_urls")
                fallbacks = raw_fb if isinstance(raw_fb, (list, tuple)) else []
                live_url = _dy_norm_url(item.get("live_photo_url"))
            elif isinstance(item, str):
                primary = _dy_norm_url(item)
                fallbacks = []
                live_url = ""
            else:
                continue
            cand_urls = []
            seen_u = set()
            for raw_u in [primary] + list(fallbacks):
                u = _dy_norm_url(raw_u)
                if u and u not in seen_u:
                    seen_u.add(u)
                    cand_urls.append(u)
            if not cand_urls:
                continue
            total_images += 1
            img_blob = None
            used_url = ""
            for cand in cand_urls:
                try:
                    cand_blob = _dy_fetch_direct(cand, timeout=60)
                except Exception as e:
                    log.warning(f"抖音图 {idx} 候选直链失败: {type(e).__name__}: {_sanitize_error_text(e)}")
                    continue
                fmt, _sniff_ext = _sniff_image_format(cand_blob)
                if not fmt:
                    log.warning(f"抖音图 {idx} 候选直链返回非图片内容，继续尝试候选")
                    continue
                img_blob = cand_blob
                used_url = cand
                break
            if not img_blob:
                continue
            ext = _dy_img_ext(img_blob, used_url)
            img_path = os.path.join(target, f"{final_dir}_{idx}{ext}")
            try:
                _dy_write_atomic(img_path, img_blob)
                saved_images += 1
            except Exception as e:
                log.warning(f"抖音图 {idx} 落盘失败: {type(e).__name__}: {_sanitize_error_text(e)}")
                continue
            if live_url:
                live_path = os.path.join(target, f"{final_dir}_live{idx}.mp4")
                try:
                    _dy_fetch_to_file(live_url, live_path, timeout=60)
                except Exception as e:
                    log.warning(f"抖音实况 {idx} 直链下载失败（已跳过）: {type(e).__name__}: {_sanitize_error_text(e)}")
                    for p in (live_path, live_path + ".part"):
                        if os.path.exists(p):
                            try:
                                os.remove(p)
                            except OSError:
                                pass
        if saved_images > 0:
            if saved_images < total_images:
                WARN.append(
                    f"抖音图文缺图：仅成功保存 {saved_images}/{total_images} 张（缺失 {total_images - saved_images} 张）"
                )
            gen_thumb(target, final_dir, is_video=False)
            return os.path.join("抖音", date_str, final_dir), title, "抖音", author
        log.warning("抖音图文直链全部失败，回退等待轻解析落盘")
        try:
            os.rmdir(target)
        except OSError:
            pass
    else:
        log.warning("抖音轻解析未返回直链(video_url/images 均为空)，回退等待轻解析落盘")

    def newest_mtime(p):
        try:
            return max((os.path.getmtime(os.path.join(p, f)) for f in os.listdir(p)), default=0)
        except OSError:
            return 0

    def _dy_title_score(dirname: str) -> float:
        """目录名与当前 title 的相似度（0~1）。轻解析目录名带 #话题，用 clean_title 归一比较。"""
        a = clean_title(dirname) or ""
        b = title or ""
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        if a.startswith(b) or b.startswith(a):
            return 0.8
        # 去掉空白/标点后的包含关系
        na = re.sub(r"[\s\W_]+", "", a)
        nb = re.sub(r"[\s\W_]+", "", b)
        if na and nb and (na in nb or nb in na):
            return 0.6
        return 0.0

    found = None
    waited = 0
    _seen_cands = {}
    _fallback_done = False
    while waited < 90 or not _fallback_done:
        _cands = []
        for wd in watch_dirs:
            now_names = set(_listdir_safe(wd))
            new = now_names - pre_names[wd]
            stale = [n for n in (now_names & pre_names[wd])
                     if os.path.isdir(os.path.join(wd, n))
                     and newest_mtime(os.path.join(wd, n)) >= started - 3]
            for name in list(new) + stale:
                _p = os.path.join(wd, name)
                if not os.path.isdir(_p):
                    continue
                _sc = _dy_title_score(name)
                _cands.append((_sc, wd, name))
                _seen_cands[_p] = (_sc, wd, name)
        if waited < 90:
            _picked = sorted([c for c in _cands if c[0] >= 0.8], key=lambda x: x[0], reverse=True)
        else:
            _fallback_done = True
            _picked = sorted(_seen_cands.values(), key=lambda x: x[0], reverse=True)
        for _sc, wd, _cand_name in _picked:
            for name in (_cand_name,):
                p = os.path.join(wd, name)
                if not os.path.isdir(p):
                    continue
                files = _listdir_safe(p)
                media_files = [f for f in files if f.lower().endswith((".mp4", ".jpg", ".jpeg", ".png", ".mov"))]
                if media_files:
                    if wd == staging_base:
                        _sudo_chown(p)      # 轻解析以 root 写，权限 700，先改属主
                    found = p
                    break
            if found:
                break
        if found:
            break
        time.sleep(5)
        waited += 5
    if not found:
        if os.path.isdir(old_untitled):
            files = [f for f in os.listdir(old_untitled)]
            if any(f.lower().endswith((".mp4", ".mov", ".jpg", ".jpeg", ".png")) for f in files):
                found = old_untitled
    if not found:
        raise RuntimeError("等待抖音落盘超时")

    target = os.path.join(base, base_dir)
    suffix = 2
    while os.path.isdir(target):
        target = os.path.join(base, f"{base_dir}_{suffix}")
        suffix += 1
    os.makedirs(target, exist_ok=True)
    final_dir = os.path.basename(target)
    moved_video = False
    for f in list(os.listdir(found)):
        if f.startswith("."):
            continue
        src = os.path.join(found, f)
        low = f.lower()
        if low.endswith((".mp4", ".mov", ".webm", ".mkv")):
            dst = os.path.join(target, f"{final_dir}.mp4")
            if os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
            moved_video = True
        elif low.endswith((".jpg", ".jpeg", ".png")):
            nm = re.match(r"image_0*(\d+)\.(jpg|jpeg|png)", low)
            if nm:
                dst = os.path.join(target, f"{final_dir}_{nm.group(1)}.{nm.group(2)}")
            else:
                img_count = sum(1 for x in os.listdir(target) if x.lower().endswith((".jpg", ".jpeg", ".png")))
                dst = os.path.join(target, f"{final_dir}_{img_count+1}.{low.split('.')[-1]}")
            if os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
        elif low.endswith(".mp3"):
            os.remove(src)
        else:
            shutil.move(src, os.path.join(target, f))
    if os.path.isdir(found) and os.listdir(found) == []:
        try:
            os.rmdir(found)
        except Exception:
            pass
    if found and (found.rstrip("/") + "/").startswith(staging_base.rstrip("/") + "/"):
        _sudo_chown(target)   # 从轻解析暂存目录搬来的文件归 root，统一交回本人
    rel = os.path.join("抖音", date_str, final_dir)
    d = os.path.join(MEDIA, rel)
    is_图文 = (not moved_video) and any(f.lower().endswith((".jpg", ".jpeg", ".png")) for f in os.listdir(d))
    gen_thumb(d, final_dir, is_video=not is_图文)
    return rel, title, "抖音", author


def _lite_leftovers_to_trash(date_str=None):
    """轻解析 auto_save 写到 MEDIA/<日期>/<标题>/（没有「平台」这一层）的残留：
    属主是 lite.parser、库里没引用 → 移到回收目录（绝不 rm）。返回处理条数。"""
    n = 0
    try:
        import pwd
        from db import get_paths_in_dir
        from utils import trash_duplicate
        dstr = date_str or today()
        root = os.path.join(MEDIA, dstr)
        if not os.path.isdir(root):
            return 0
        refs = get_paths_in_dir(dstr)
        for name in os.listdir(root):
            full = os.path.join(root, name)
            if not os.path.isdir(full):
                continue
            try:
                own = pwd.getpwuid(os.stat(full).st_uid).pw_name
            except Exception:
                continue
            if own != "lite.parser":
                continue
            # 库里有任何平台的记录指向这个目录就保留
            if any(r.endswith("/" + name) for r in refs):
                continue
            # 只有 emoji/空壳名的不动（用户手动创建的也可能是 lite.parser 属主？）
            trash_duplicate(full, "轻解析残留", tag=dstr)
            n += 1
    except Exception as e:
        log.warning(f"轻解析残留清理失败: {e}")
    return n


# ── 小红书 ─────────────────────────────────────────────
def xhs_expand(url):
    """展开 xhslink 短链；也接受已经是 /explore/<id> 或 /discovery/item/<id> 的规范链接"""
    m = re.search(r"xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-fA-F]{24})", url or "")
    if m:
        tok = re.search(r"xsec_token=([A-Za-z0-9_\-]+=?)", url or "")
        tm = re.search(r"type=(\w+)", url or "")
        return url, m.group(1), tok.group(1) if tok else None, tm.group(1) if tm else "normal"
    r = _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA_I}), timeout=15)
    real = r.geturl()
    if _xhs_is_wall(real):
        raise XhsRiskBlocked("小红书短链展开命中验证墙")
    m = re.search(r"/discovery/item/([0-9a-fA-F]{24})", real) or \
        re.search(r"/explore/([0-9a-fA-F]{24})", real)
    if not m:
        # 小红书风控常把短链跳到 /404/sec_xxx?originalUrl=<编码后的真链>，要解开再匹配
        om = re.search(r"[?&]originalUrl=([^&]+)", real or "")
        if om:
            try:
                real2 = urllib.parse.unquote(om.group(1))
                m = re.search(r"/(?:discovery/item|explore)/([0-9a-fA-F]{24})", real2)
                if m:
                    real = real2
            except Exception:
                pass
    if not m:
        raise RuntimeError(f"小红书短链展开失败（落到: {real[:80]}）")
    nid = m.group(1)
    tok = re.search(r"xsec_token=([A-Za-z0-9_\-]+=?)", real)
    if not tok:
        tok = re.search(r"xsec_token=([A-Za-z0-9_\-]+=?)", url or "")
    tok = tok.group(1) if tok else None
    typ = "normal"
    tm = re.search(r"type=(\w+)", real)
    if tm:
        typ = tm.group(1)
    return real, nid, tok, typ


def _xhs_cookie():
    """读 cookie 文件（可能不存在）"""
    if XHS_COOKIE_FILE and os.path.isfile(XHS_COOKIE_FILE):
        try:
            return open(XHS_COOKIE_FILE, encoding="utf-8").read().strip()
        except Exception:
            return ""
    return ""


def xhs_has_note(html):
    """页面里是否已经有笔记数据（视频流 / 图集 / noteDetailMap 任一）"""
    return bool(html) and ("masterUrl" in html or "imageList" in html)


def _unesc(u):
    return (u or "").replace("\\u002F", "/").replace("\\/", "/")


def xhs_note_state(html, nid=''):
    """解析 window.__INITIAL_STATE__ → noteDetailMap 里的 note dict；失败返回 {}。
    比正则挖字段可靠：能一次拿到 video.media.stream(多编码) + imageList(含 livePhoto)。"""
    m = re.search('window\\.__INITIAL_STATE__\\s*=\\s*', html or '')
    if not m:
        return {}
    start = m.end()
    depth, end, quoted, escaped = (0, None, False, False)
    for i in range(start, len(html)):
        c = html[i]
        if quoted:
            if escaped:
                escaped = False
            elif c == '\\':
                escaped = True
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if not end:
        return {}
    try:
        raw = re.sub('new\\s+(?:Map|Set)\\s*\\(\\s*\\[\\s*\\]\\s*\\)', 'null', html[start:end]).replace('undefined', 'null')
        st = json.loads(raw)
    except Exception:
        return {}
    return _xhs_pick_target(st, nid) if nid else _xhs_pick_note(st)



def _xhs_pick_target(st, nid):
    """Only return a note explicitly bound to the requested ID."""
    if not re.fullmatch('[0-9a-fA-F]{24}', nid or '') or not isinstance(st, dict):
        return {}
    target = nid.lower()
    matches = []

    def valid(note, key=None):
        if not isinstance(note, dict):
            return False
        ids = [str(note[k]).lower() for k in ('noteId', 'note_id', 'id') if note.get(k)]
        return (key is not None or bool(ids)) and all((i == target for i in ids))
    root = st.get('note')
    detail = root.get('noteDetailMap') if isinstance(root, dict) else None
    if isinstance(detail, dict):
        for key, value in detail.items():
            if str(key).lower() == target and isinstance(value, dict):
                note = value.get('note')
                if valid(note, key):
                    matches.append(note)
    nd = st.get('noteData')
    if isinstance(nd, dict):
        data = nd.get('data')
        for note in (data.get('noteData') if isinstance(data, dict) else None, nd.get('note')):
            if valid(note):
                matches.append(note)
    if not matches or any((n != matches[0] for n in matches[1:])):
        return {}
    return matches[0]



def _xhs_pick_note(st):
    """在小红书的几种 state 形状里找 note 对象：
    1) 前端路由渲染：state.note.noteDetailMap[<id>].note
    2) 服务端直出：state.noteData.data.noteData（本身就是 note）
    3) 兜底：任意层级的 noteDetailMap"""
    if not isinstance(st, dict):
        return {}
    ndm = (st.get('note') or {}).get('noteDetailMap') or {}
    if isinstance(ndm, dict):
        for v in ndm.values():
            n = (v or {}).get('note') or {}
            if n and n.get('imageList'):
                return n
    nd = st.get('noteData') or {}
    for cand in ((nd.get('data') or {}).get('noteData'), nd.get('note')):
        if isinstance(cand, dict) and (cand.get('imageList') or cand.get('video')):
            return cand

    def _walk(o, depth=0):
        if depth > 6:
            return None
        if isinstance(o, dict):
            if 'noteDetailMap' in o and isinstance(o['noteDetailMap'], dict):
                for v in o['noteDetailMap'].values():
                    n = (v or {}).get('note') or {}
                    if n:
                        return n
            for v in o.values():
                r = _walk(v, depth + 1)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = _walk(v, depth + 1)
                if r:
                    return r
        return None
    return _walk(st) or {}



def xhs_page_via_browser(nid, tok):
    """真实浏览器渲染笔记页。
    小红书对「仅 App 内查看」的笔记和风控命中的请求只下发壳页
    （纯 HTTP 只能看到「当前内容仅支持在小红书 APP 内查看」），
    浏览器执行完前端 JS 后 __INITIAL_STATE__ / DOM 里才有 masterUrl、imageList。"""
    cookie = _xhs_cookie()
    urls = []
    if tok:
        urls.append(f"https://www.xiaohongshu.com/explore/{nid}?xsec_source=pc_feed&xsec_token={tok}")
    urls.append(f"https://www.xiaohongshu.com/explore/{nid}")
    if tok:
        urls.append(f"https://www.xiaohongshu.com/discovery/item/{nid}?xsec_source=app_share&xsec_token={tok}")
    reason = "未尝试"
    feed_msg = ""
    with browser_page() as page:
        if cookie:
            try:
                page.context.set_extra_http_headers({"Cookie": cookie})
            except Exception:
                pass

        def _on_resp(r):
            nonlocal feed_msg
            if "/api/sns/web/v1/feed" in r.url and not feed_msg:
                try:
                    if r.status >= 400 or '"success":false' in r.text()[:200]:
                        feed_msg = r.text()[:120].strip()
                except Exception:
                    pass

        try:
            page.on("response", _on_resp)
        except Exception:
            pass
        for u in urls:
            try:
                page.goto(u, wait_until="domcontentloaded", timeout=45000)
            except XhsRiskBlocked:
                raise
            except Exception as e:
                reason = f"打开页面失败({type(e).__name__})"
                continue
            for _ in range(15):
                page.wait_for_timeout(1000)
                try:
                    html = page.content()
                except Exception:
                    html = ""
                if xhs_has_note(html):
                    return html
                try:
                    cur = page.url or ""
                except Exception:
                    cur = ""
                if _xhs_is_wall(cur):
                    raise XhsRiskBlocked("小红书浏览器渲染命中验证码风控墙")
                # 已经掉到 404 / 首页说明这条笔记的 token 无效，没必要再等
                if "/404" in cur or cur.rstrip("/").endswith("/explore") or "/login" in cur:
                    break
            try:
                reason = f"渲染后仍无笔记数据(落在 {page.url[:70]})"
            except Exception:
                reason = "渲染后仍无笔记数据"
    if feed_msg:
        reason += f"；feed 接口返回 {feed_msg}"
    raise RuntimeError(reason)


def xhs_get_page(real_url, nid, tok):
    """抓小红书笔记页：先 HTTP（快），拿不到笔记数据再用浏览器渲染兜底。
    返回 (html, nid)。全失败时错误信息写清每一步卡在哪。"""
    url = f"https://www.xiaohongshu.com/discovery/item/{nid}"
    if tok:
        tok2 = tok if tok.endswith("=") else tok + "="   # 官方 token 以 = 收尾，别重复加
        url += f"?xsec_source=app_share&xsec_token={tok2}"
    cookie = _xhs_cookie()
    passes = [(UA_D, ""), (UA_I, "")]
    if cookie:
        passes += [(UA_I, cookie), (UA_D, cookie)]
    why = []
    app_only = False
    for ua, ck in passes:
        try:
            headers = {"User-Agent": ua, "Referer": "https://www.xiaohongshu.com/"}
            if ck:
                headers["Cookie"] = ck
            req = urllib.request.Request(url, headers=headers)
            html = _OPENER.open(req, timeout=25).read().decode("utf-8", "ignore")
            if len(html) > 10000 and xhs_has_note(html):
                return html, nid
            if _xhs_is_wall(html) or "website-login/captcha" in html:
                raise XhsRiskBlocked("小红书笔记页命中验证码风控墙")
            if "仅支持在小红书 APP 内查看" in html or "IP at risk" in html:
                app_only = True
                break          # 换 UA 也没用，直接上浏览器
            why.append(f"HTTP {len(html)}B 无笔记数据")
        except Exception as e:
            why.append(f"HTTP {type(e).__name__}")
    if app_only:
        why.insert(0, "HTTP 只拿到「仅支持在小红书 APP 内查看」/风控壳页")
    try:
        html = xhs_page_via_browser(nid, tok)
        log.info("小红书页面 HTTP 无数据，浏览器渲染成功")
        return html, nid
    except Exception as e:
        why.append(f"浏览器渲染: {str(e)[:80]}")
    raise RuntimeError("小红书笔记数据抓取失败：" + "；".join(dict.fromkeys(why))
                       + "（token 可能已过期，需在 App 重新分享该笔记）")


def xhs_stream_urls(html, nid=""):
    """仅提取目标笔记结构内的视频流；来源标签不代表水印检测结果。"""
    if not re.fullmatch(r"[0-9a-fA-F]{24}", nid or ""):
        return []
    note = xhs_note_state(html, nid)
    if not note:
        return []
    ntype = (note.get("type") or "").lower()
    if ntype and ntype != "video":
        return []          # 图文/实况笔记，走图片+实况路径
    cands = []
    stream = (((note.get("video") or {}).get("media") or {}).get("stream") or {})
    for codec, arr in (stream or {}).items():
        if not isinstance(arr, list):
            continue
        for it in arr:
            u = _unesc((it or {}).get("masterUrl") or (it or {}).get("url") or "")
            if not u:
                continue
            # 仅以真实 URL 后缀确定来源，不以编码格式推断水印。
            tag = ""
            if "_259.mp4" in u:
                tag = "259"
            cands.append((u, tag))
    seen, out = set(), []
    for u, tag in cands:
        if u.startswith("http://"):
            u = "https://" + u[len("http://"):]
        if u in seen:
            continue
        seen.add(u)
        if not tag:
            mt = re.search(r"_(259|258|309)\.mp4", u)
            tag = mt.group(1) if mt else ""
        out.append((u, tag))
    rank = {"309": 0, "258": 1, "": 2, "259": 3}
    out.sort(key=lambda x: rank.get(x[1], 2))
    return out



def xhs_downloader_video(nid, real_url, title, d):
    """用 XHS-Downloader 下视频"""
    if not (XHS_COOKIE_FILE and os.path.isfile(XHS_COOKIE_FILE) and XHS_VENV and os.path.isfile(XHS_VENV)):
        return False
    tok = re.search(r"xsec_token=([A-Za-z0-9_\-]+)=", real_url or "")
    url = f"https://www.xiaohongshu.com/discovery/item/{nid}"
    if tok:
        url += f"?xsec_source=app_share&xsec_token={tok.group(1)}="
    work = tempfile.mkdtemp(prefix="xhs_vid_")
    try:
        cookie = open(XHS_COOKIE_FILE, encoding="utf-8").read().strip()
        subprocess.run([XHS_VENV, os.path.join(XHS_DIR, "main.py"), "--url", url,
                        "--cookie", cookie, "--work_path", work, "--download_record", "false"],
                       capture_output=True, timeout=240)
        mp4s = glob.glob(os.path.join(work, "Download", "**", "*.mp4"), recursive=True)
        if not mp4s:
            return False
        src = max(mp4s, key=os.path.getsize)
        if os.path.getsize(src) < 50000:
            return False
        shutil.copyfile(src, os.path.join(d, f"{title}.mp4"))
        shutil.rmtree(work, ignore_errors=True)
        return True
    except Exception:
        return False


def xhs_video_candidates(note):
    """按可信度排序返回 [(tier, tag, [urls], meta)]；tier 0=原片 1=_309/_258 2=可疑流。"""
    v = note.get("video") or {}
    exp = float((v.get("capa") or {}).get("duration") or 0) or None
    out = []
    key = str((v.get("consumer") or {}).get("originVideoKey") or "").strip()
    if key and re.fullmatch(r"[\w\-./]+", key):
        out.append((0, "orig", [f"https://sns-video-bd.xhscdn.com/{key}"], {"dur": exp, "h": 0}))
    for arr in (((v.get("media") or {}).get("stream")) or {}).values():
        if not isinstance(arr, list):
            continue
        for it in arr:
            if not isinstance(it, dict) or it.get("livePhoto"):
                continue
            desc = str(it.get("streamDesc") or "").upper()
            if "LIVE" in desc:
                continue
            urls = []
            for raw in [it.get("masterUrl")] + list(it.get("backupUrls") or [])[:1]:
                u = _unesc(raw or "")
                if u.startswith("http://"):
                    u = "https://" + u[len("http://"):]
                if u.startswith("https://") and u not in urls:
                    urls.append(u)
            if not urls:
                continue
            m = re.search(r"_(309|258|259)\.mp4", urls[0])
            tag = "wm" if ("WM_" in desc or desc.endswith("_WM")) else (m.group(1) if m else "unk")
            tier = 1 if tag in ("309", "258") else 2
            dur = (it.get("duration") or 0) / 1000.0 or exp
            out.append((tier, tag, urls[:2], {"dur": dur or None, "h": it.get("height") or 0}))
    out.sort(key=lambda c: (c[0], 1 if c[1] in ("259", "wm") else 0, -(c[3].get("h") or 0)))
    return out


def _fetch_to(url, path, timeout=60):
    """流式直连下载到 .part 再原子改名，避免大文件占满内存或一次性 read 超时。"""
    part = path + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": UA_I, "Referer": "https://www.xiaohongshu.com/"})
    try:
        with _OPENER.open(req, timeout=timeout) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f, length=1024 * 1024)
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass


def _probe_video(path):
    r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries",
                        "stream=codec_type,width,height:format=duration", "-of", "json",
                        path], capture_output=True, text=True, timeout=30)
    data = json.loads(r.stdout or "{}")
    vs = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    dur = float((data.get("format") or {}).get("duration") or 0)
    return (vs[0] if vs else None), dur


def _xhs_video_ok(path, meta):
    if not os.path.isfile(path) or os.path.getsize(path) < 200 * 1024:
        return "文件小于200KB"
    with open(path, "rb") as f:
        head = f.read(12)
    if head[4:8] != b"ftyp":
        return "非MP4容器"
    try:
        vs, dur = _probe_video(path)
    except Exception:
        return "ffprobe失败"
    if not vs or min(vs.get("width") or 0, vs.get("height") or 0) < 240:
        return "无有效视频流或分辨率过低"
    exp = meta.get("dur")
    if exp and abs(dur - exp) > max(2.0, exp * 0.03):
        return f"时长{dur:.1f}s与期望{exp:.1f}s不符"
    return ""


def _wm_hit(path):
    try:
        from wm_detect import detect
        return bool(detect(path))
    except Exception as e:
        log.warning(f"水印形状检测不可用: {e}")
        return False


def xhs_download_video(html, nid, title, author, real_url=""):
    """优先 originVideoKey 原片，其次 309/258；只有可疑流时标 suspect，绝不静默冒充无水印。"""
    global SRC_TAG
    note = xhs_note_state(html, nid) if re.fullmatch(r"[0-9a-fA-F]{24}", nid or "") else {}
    if not note:
        raise XhsFatal(f"小红书视频身份无法核验：页面未明确匹配目标笔记 {nid}")
    if (note.get("type") or "").lower() != "video":
        raise XhsFatal("目标笔记不是视频笔记(type!=video)，拒绝按主视频下载")
    cands = xhs_video_candidates(note)
    if not cands:
        raise XhsFatal("目标笔记 state 中没有 originVideoKey 或可用视频流")
    d = make_unique_dir(os.path.join(MEDIA, "小红书", today()), title)
    dst = os.path.join(d, f"{title}.mp4")
    budget, errs, neterr, picked = 4, [], False, None
    try:
        for tier, tag, urls, meta in cands:
            if picked:
                break
            for u in urls:
                if budget <= 0:
                    break
                budget -= 1
                try:
                    _fetch_to(u, dst)
                except Exception as e:
                    errs.append(f"{tag}下载失败({type(e).__name__})")
                    neterr = True
                    continue
                why = _xhs_video_ok(dst, meta)
                if why:
                    errs.append(f"{tag}:{why}")
                    if os.path.exists(dst):
                        os.remove(dst)
                    continue
                picked = (tier, tag)
                break
        if not picked:
            raise (RuntimeError if neterr else XhsFatal)("小红书视频候选全部失败：" + "；".join(errs))
        tier, tag = picked
        SRC_TAG = tag
        if tier == 2:
            WARN.append(f"⚠️ 未拿到原片/已知无水印流，已用来源不明或可疑流(src_tag={tag})入库并标记疑似水印，请人工核验")
        elif _wm_hit(dst):
            SRC_TAG = "wm"
            WARN.append("⚠️ 水印形状检测命中，已标疑似水印")
        gen_thumb(d, title, is_video=True)
        return _xhs_rel(d)
    except Exception:
        for p in (dst, dst + ".part"):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        try:
            os.rmdir(d)  # 仅当目录为空（全是我们清理后的）才删，绝不动已有内容
        except OSError:
            pass
        raise


def _import_pil_image():
    try:
        from PIL import Image
        return Image
    except Exception:
        return None

def _sniff_image_format(raw):
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return ('PNG', '.png')
    if raw.startswith(b'\xff\xd8\xff'):
        return ('JPEG', '.jpg')
    if raw.startswith((b'GIF87a', b'GIF89a')):
        return ('GIF', '.gif')
    if len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        return ('WEBP', '.webp')
    return (None, None)

def _verify_png(raw):
    if len(raw) < 33 or not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return False
    pos = 8
    seen_ihdr = False
    seen_iend = False
    idat_parts = []
    while pos + 12 <= len(raw):
        length = struct.unpack('>I', raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > len(raw):
            return False
        chunk_data = raw[data_start:data_end]
        expected_crc = struct.unpack('>I', raw[data_end:crc_end])[0]
        if (zlib.crc32(ctype + chunk_data) & 0xffffffff) != expected_crc:
            return False
        if not seen_ihdr:
            if ctype != b'IHDR' or length != 13:
                return False
            width, height = struct.unpack('>II', chunk_data[:8])
            if width <= 0 or height <= 0:
                return False
            seen_ihdr = True
        elif ctype == b'IDAT':
            idat_parts.append(chunk_data)
        elif ctype == b'IEND':
            if length != 0:
                return False
            seen_iend = True
            pos = crc_end
            break
        pos = crc_end
    if not (seen_ihdr and seen_iend and idat_parts):
        return False
    try:
        decompressed = zlib.decompress(b''.join(idat_parts))
    except Exception:
        return False
    return len(decompressed) > 0

def _verify_jpeg(raw):
    if len(raw) < 20 or not raw.startswith(b'\xff\xd8\xff'):
        return False
    pos = 2
    n = len(raw)
    seen_sof = False
    seen_sos = False
    while pos < n:
        if raw[pos] != 0xff:
            return False
        while pos < n and raw[pos] == 0xff:
            pos += 1
        if pos >= n:
            return False
        marker = raw[pos]
        pos += 1
        if marker == 0xd9:
            return seen_sof and seen_sos
        if marker == 0xd8 or (0xd0 <= marker <= 0xd7) or marker == 0x01:
            continue
        if pos + 2 > n:
            return False
        seg_len = struct.unpack('>H', raw[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            return False
        if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
            if seg_len < 7:
                return False
            height, width = struct.unpack('>HH', raw[pos + 3:pos + 7])
            if width <= 0 or height <= 0:
                return False
            seen_sof = True
        pos += seg_len
        if marker == 0xda:
            seen_sos = True
            while pos < n:
                if raw[pos] != 0xff:
                    pos += 1
                    continue
                if pos + 1 >= n:
                    return False
                nxt = raw[pos + 1]
                if nxt == 0x00 or (0xd0 <= nxt <= 0xd7):
                    pos += 2
                    continue
                if nxt == 0xff:
                    pos += 1
                    continue
                break
    return False

def _verify_gif(raw):
    if len(raw) < 14 or not raw.startswith((b'GIF87a', b'GIF89a')):
        return False
    width, height = struct.unpack('<HH', raw[6:10])
    if width <= 0 or height <= 0:
        return False
    return raw.endswith(b'\x3b') and (b'\x2c' in raw[13:])

def _verify_webp(raw):
    if len(raw) < 20 or raw[:4] != b'RIFF' or raw[8:12] != b'WEBP':
        return False
    riff_size = struct.unpack('<I', raw[4:8])[0]
    if riff_size < 12 or 8 + riff_size > len(raw):
        return False
    fourcc = raw[12:16]
    if fourcc not in (b'VP8 ', b'VP8L', b'VP8X'):
        return False
    chunk_size = struct.unpack('<I', raw[16:20])[0]
    if chunk_size <= 0 or 20 + chunk_size > 8 + riff_size:
        return False
    if fourcc == b'VP8X':
        if chunk_size < 10 or len(raw) < 30:
            return False
        w = 1 + int.from_bytes(raw[24:27], 'little')
        h = 1 + int.from_bytes(raw[27:30], 'little')
        return w > 0 and h > 0
    if fourcc == b'VP8L':
        if chunk_size < 5 or len(raw) < 25 or raw[20] != 0x2f:
            return False
        bits = struct.unpack('<I', raw[21:25])[0]
        w = (bits & 0x3fff) + 1
        h = ((bits >> 14) & 0x3fff) + 1
        return w > 0 and h > 0
    if chunk_size < 10 or len(raw) < 30 or raw[23:26] != b'\x9d\x01\x2a':
        return False
    w = struct.unpack('<H', raw[26:28])[0] & 0x3fff
    h = struct.unpack('<H', raw[28:30])[0] & 0x3fff
    return w > 0 and h > 0

def _validate_image_bytes(data):
    """校验非空、真实图片类型且可解码；合法返回真实扩展名（如 '.png'），否则返回 None。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return None
    raw = bytes(data)
    fmt, ext = _sniff_image_format(raw)
    if not fmt:
        return None
    pil_image = _import_pil_image()
    if pil_image is not None:
        try:
            with pil_image.open(io.BytesIO(raw)) as img:
                if img.format != fmt:
                    return None
                w, h = img.size
                if w <= 0 or h <= 0:
                    return None
                img.load()
        except Exception:
            return None
        if fmt == 'PNG' and not _verify_png(raw):
            return None
        if fmt == 'JPEG' and not _verify_jpeg(raw):
            return None
        return ext
    verifier = {
        'PNG': _verify_png,
        'JPEG': _verify_jpeg,
        'GIF': _verify_gif,
        'WEBP': _verify_webp,
    }.get(fmt)
    return ext if (verifier and verifier(raw)) else None

def _is_valid_live_video_bytes(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return False
    return bytes(data[4:8]) == b'ftyp'

def _norm_xhs_url(url):
    if not isinstance(url, str):
        return ''
    unesc = globals().get('_unesc')
    s = unesc(url) if callable(unesc) else url.replace('\\u002F', '/').replace('\\u002f', '/').replace('\\/', '/')
    s = (s or '').strip()
    if not s or any(ch.isspace() for ch in s):
        return ''
    if s.startswith('//'):
        s = 'https:' + s
    low = s.lower()
    if not (low.startswith('https://') or low.startswith('http://')):
        return ''
    rest = s.split('://', 1)[1]
    host = rest.split('/', 1)[0].split('?', 1)[0].split('#', 1)[0]
    return s if host else ''

def _xhs_entry_sources(im):
    """从单条已校验 imageList dict 提取 (fileId, orig, primary_url, candidate_urls, live_url)。"""
    raw_fid = im.get('fileId')
    fid = ''
    if isinstance(raw_fid, str):
        cand_fid = raw_fid.strip()
        if (
            cand_fid
            and not any(ch.isspace() for ch in cand_fid)
            and not cand_fid.startswith('/')
            and '?' not in cand_fid
            and '#' not in cand_fid
            and '..' not in cand_fid
        ):
            fid = cand_fid
    orig = f'https://ci.xiaohongshu.com/{fid}?imageView2/format/png' if fid else ''

    primary_url = ''
    for key in ('urlDefault', 'urlPre', 'url'):
        cand = _norm_xhs_url(im.get(key))
        if cand:
            primary_url = cand
            break
    info_list = im.get('infoList') if isinstance(im.get('infoList'), list) else []
    if not primary_url:
        for info in info_list:
            if isinstance(info, dict) and info.get('imageScene') == 'WB_DFT':
                cand = _norm_xhs_url(info.get('url'))
                if cand:
                    primary_url = cand
                    break
    if not primary_url:
        for info in info_list:
            if isinstance(info, dict):
                cand = _norm_xhs_url(info.get('url'))
                if cand:
                    primary_url = cand
                    break

    ordered = []
    seen = set()
    def _add(u):
        if u and u not in seen:
            seen.add(u)
            ordered.append(u)

    _add(orig)
    _add(primary_url)
    for key in ('urlDefault', 'urlPre', 'url'):
        _add(_norm_xhs_url(im.get(key)))
    for info in info_list:
        if isinstance(info, dict) and info.get('imageScene') == 'WB_DFT':
            _add(_norm_xhs_url(info.get('url')))
    for info in info_list:
        if isinstance(info, dict):
            _add(_norm_xhs_url(info.get('url')))

    live = ''
    stream = im.get('stream')
    if isinstance(stream, dict):
        for arr in stream.values():
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                live = _norm_xhs_url(arr[0].get('masterUrl') or arr[0].get('url') or '')
                if live:
                    break
    lp = im.get('livePhoto')
    if isinstance(lp, str):
        lp_url = _norm_xhs_url(lp)
        if lp_url:
            live = lp_url
    return (fid, orig, primary_url, ordered, live)

def _check_no_collision(d, planned_names, title, image_indices):
    """写盘前检查目标目录中是否存在同名或同序号已有文件；遇冲突直接抛 FileExistsError。"""
    if not os.path.isdir(d):
        return
    for name in planned_names:
        dst = os.path.join(d, name)
        if os.path.exists(dst):
            raise FileExistsError(f'目标文件已存在，拒绝覆盖: {dst}')
    for idx in image_indices:
        for ext in _IMAGE_EXTS:
            cand = os.path.join(d, f'{title}_{idx}{ext}')
            if os.path.exists(cand):
                raise FileExistsError(f'同序号图片文件已存在，拒绝覆盖: {cand}')

def _write_exclusive(dst, raw):
    with open(dst, 'xb') as f:
        f.write(raw)

def _commit_staged_gallery(stage_dir, d, title, image_list):
    """校验暂存目录图片与 imageList 1..N 严格一致且均可解码后，在父目录独占隐藏临时目录写入并通过 Linux libc.renameat2(RENAME_NOREPLACE) 原子发布。"""
    import ctypes
    import errno

    target_d = os.path.normpath(d)
    if os.path.lexists(target_d):
        raise FileExistsError(f'目标目录或文件已存在，拒绝覆盖: {target_d}')
    img_pat = re.compile('^' + re.escape(title) + r'_([1-9]\d*)(\.[A-Za-z0-9]+)$', re.I)
    live_pat = re.compile('^' + re.escape(title) + r'_(?:live)?([1-9]\d*)\.mp4$', re.I)
    verified_indices = []
    staged_files = []
    for name in sorted(os.listdir(stage_dir)):
        src = os.path.join(stage_dir, name)
        if not os.path.isfile(src):
            continue
        if live_pat.fullmatch(name):
            with open(src, 'rb') as f:
                lraw = f.read()
            if _is_valid_live_video_bytes(lraw):
                staged_files.append((name, lraw))
            continue
        m = img_pat.fullmatch(name)
        if not m:
            continue
        if m.group(2).lower() not in _IMAGE_EXTS:
            continue
        with open(src, 'rb') as f:
            raw = f.read()
        real_ext = _validate_image_bytes(raw)
        if real_ext is None:
            raise RuntimeError(f'暂存图片校验失败（非有效可解码图片）: {name}')
        idx = int(m.group(1))
        verified_indices.append(idx)
        staged_files.append((f'{title}_{idx}{real_ext}', raw))
    check = check_gallery_completeness(image_list, verified_indices)
    if not check.is_complete:
        raise RuntimeError(f'图集完整性校验失败：{check.reason}')

    if sys.platform != 'linux':
        raise OSError(errno.ENOSYS, '当前系统不支持 Linux renameat2(RENAME_NOREPLACE) 原子发布', target_d)
    renameat2 = None
    for lib_name in (None, 'libc.so.6'):
        try:
            libc = ctypes.CDLL(lib_name, use_errno=True)
        except OSError:
            continue
        fn = getattr(libc, 'renameat2', None)
        if fn is not None:
            fn.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fn.restype = ctypes.c_int
            renameat2 = fn
            break
    if renameat2 is None:
        import ctypes.util
        libc_name = ctypes.util.find_library('c')
        if libc_name:
            try:
                libc = ctypes.CDLL(libc_name, use_errno=True)
                fn = getattr(libc, 'renameat2', None)
                if fn is not None:
                    fn.argtypes = [
                        ctypes.c_int,
                        ctypes.c_char_p,
                        ctypes.c_int,
                        ctypes.c_char_p,
                        ctypes.c_uint,
                    ]
                    fn.restype = ctypes.c_int
                    renameat2 = fn
            except OSError:
                pass
    if renameat2 is None:
        raise OSError(errno.ENOSYS, '当前 libc 不支持 renameat2(RENAME_NOREPLACE) 原子发布', target_d)

    abs_target = os.path.abspath(target_d)
    parent = os.path.dirname(abs_target)
    target_name = os.path.basename(abs_target)
    if not target_name:
        raise ValueError(f'无效目标目录路径: {target_d}')
    os.makedirs(parent, exist_ok=True)
    publish_tmp = tempfile.mkdtemp(prefix='.xhs_commit_', dir=parent)
    published = False
    try:
        for name, raw in staged_files:
            _write_exclusive(os.path.join(publish_tmp, name), raw)
        dirfd = os.open(parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            ctypes.set_errno(0)
            ret = renameat2(
                dirfd,
                os.fsencode(os.path.basename(publish_tmp)),
                dirfd,
                os.fsencode(target_name),
                1,
            )
            err = ctypes.get_errno() if ret != 0 else 0
        finally:
            os.close(dirfd)
        if ret != 0:
            if err == errno.EEXIST:
                raise FileExistsError(err, os.strerror(err), target_d)
            if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(err, f'系统或文件系统不支持 renameat2(RENAME_NOREPLACE): {os.strerror(err)}', target_d)
            raise OSError(err or errno.EIO, os.strerror(err) if err else 'renameat2 failed', target_d)
        published = True
    finally:
        if not published:
            shutil.rmtree(publish_tmp, ignore_errors=True)


def _commit_staged_gallery_unique(stage_dir, parent_dir, base_name, title, image_list):
    """在 parent_dir 下为暂存图集分配不冲突目录（标题、标题_2、标题_3…）并原子发布。"""
    for cand in iter_unique_dir_candidates(parent_dir, base_name):
        if os.path.lexists(cand):
            continue
        try:
            _commit_staged_gallery(stage_dir, cand, title, image_list)
            return cand
        except FileExistsError:
            continue
    raise FileExistsError(f'无法为目录分配不冲突名称: {os.path.join(parent_dir, base_name)}')

def _xhs_live_url_matches(actual, expected):
    """实况视频 URL 核对：完全相同，或同路径仅 xhscdn 子域不同（CDN 别名）视为同一资源。"""
    if not actual or not expected:
        return False
    if actual == expected:
        return True
    from urllib.parse import urlsplit
    a, e = urlsplit(actual), urlsplit(expected)
    hosts = (a.hostname or '').lower(), (e.hostname or '').lower()
    return bool(a.path) and a.path == e.path and all(h.endswith('.xhscdn.com') for h in hosts)


def xhs_api_download(nid, real_url, title, d, video=False, *, image_list=None):
    """走小红书签名接口（xhs_api.py）：图文原图 + 实况 Live 视频一起下。
    图文模式仅在返回明确绑定目标 nid、提供逐张来源映射清单且经 imageList 完整校验（1..N、非空、可解码）
    后才返回 True；实况文件不计入图片，遇已有同名文件直接抛 FileExistsError 而不覆盖。
    video=True 时把主视频存成 <title>.mp4（视频笔记用）。"""
    global SRC_TAG
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'xhs_api.py')
    if not (XHS_VENV and os.path.isfile(XHS_VENV) and os.path.isfile(script)):
        return False
    if not video:
        if not re.fullmatch('[0-9a-fA-F]{24}', nid or ''):
            return False
        src_check = check_gallery_completeness(image_list, [])
        if src_check.expected_count is None:
            log.warning(f'签名接口拒绝执行：目标 imageList 不可验证（{src_check.reason}）')
            return False
    tok = re.search('xsec_token=([A-Za-z0-9_\\-]+=*)', real_url or '')
    url = f'https://www.xiaohongshu.com/discovery/item/{nid}'
    if tok:
        url += f'?xsec_source=app_share&xsec_token={tok.group(1)}'
    tmp = tempfile.mkdtemp(prefix='xhs_api_')
    try:
        env = dict(os.environ, XHS_DIR=XHS_DIR or '', XHS_COOKIE_FILE=XHS_COOKIE_FILE or '')
        r = subprocess.run([XHS_VENV, script, url, tmp], capture_output=True, text=True, timeout=420, env=env)
        if r.returncode != 0:
            log.warning(f'签名接口返回非零退出码: {r.returncode}')
            return False
        out = (r.stdout or '').strip().splitlines()
        data = json.loads(out[-1]) if out and out[-1].startswith('{') else {}
        if not isinstance(data, dict) or data.get('ok') is not True:
            return False
        if video:
            staged_video = []
            for name in data.get('files', []) or []:
                if not isinstance(name, str) or os.path.basename(name) != name:
                    continue
                src = os.path.join(tmp, name)
                if not os.path.isfile(src):
                    continue
                ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
                if ext in ('mp4', 'mov') and ('_live' not in name.lower()):
                    staged_video.append((src, f'{title}.mp4'))
                    break
            if not staged_video:
                return False
            src, out_name = staged_video[0]
            dst = os.path.join(d, out_name)
            if os.path.exists(dst):
                raise FileExistsError(f'目标视频已存在，拒绝覆盖: {dst}')
            with open(src, 'rb') as f:
                raw = f.read()
            _write_exclusive(dst, raw)
            SRC_TAG = ''
            WARN.append('⚠️ 签名接口视频来源未知，无法确认是否有水印')
            return True

        api_nid = data.get('nid') or data.get('note_id') or data.get('noteId')
        if not isinstance(api_nid, str) or api_nid.strip().lower() != nid.lower():
            log.warning('签名接口返回缺少或错配目标 nid，拒绝采信')
            return False
        manifest = data.get('items') if isinstance(data.get('items'), list) else data.get('manifest')
        if not isinstance(manifest, list) or not manifest:
            log.warning('签名接口未返回逐张来源映射清单，拒绝按文件数或文件名序号假称完整')
            return False

        expected_count = len(image_list)
        entry_sources = [_xhs_entry_sources(im) for im in image_list]
        verified_indices = []
        staged_images = []
        for item in manifest:
            if not isinstance(item, dict):
                return False
            idx = item.get('index')
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 1 or idx > expected_count:
                return False
            name = item.get('file') or item.get('filename')
            if not isinstance(name, str) or not name or os.path.basename(name) != name:
                return False
            src = os.path.join(tmp, name)
            if not os.path.isfile(src):
                return False
            fid_expected, _orig, _u, cand_urls, _live = entry_sources[idx - 1]
            expected_urls = set(cand_urls)
            item_fid = item.get('fileId') if item.get('fileId') is not None else item.get('file_id')
            item_url = item.get('source_url') if item.get('source_url') is not None else item.get('url')
            if item_fid is None and item_url is None:
                return False
            if item_fid is not None:
                if not isinstance(item_fid, str) or not fid_expected or item_fid.strip() != fid_expected:
                    return False
            if item_url is not None:
                norm_item_url = _norm_xhs_url(item_url)
                if not norm_item_url or norm_item_url not in expected_urls:
                    return False
            with open(src, 'rb') as f:
                raw = f.read()
            real_ext = _validate_image_bytes(raw)
            if real_ext is None:
                return False
            verified_indices.append(idx)
            staged_images.append((idx, f'{title}_{idx}{real_ext}', raw))

        check = check_gallery_completeness(image_list, verified_indices)
        if not check.is_complete:
            log.warning(f'签名接口图集完整性校验失败：{check.reason}')
            return False

        staged_live = []
        live_items = data.get('live_items')
        if isinstance(live_items, list):
            seen_live_idx = set()
            for litem in live_items:
                if not isinstance(litem, dict):
                    WARN.append('⚠️ 签名接口存在无法确认关联的实况条目，已跳过')
                    continue
                lidx = litem.get('index')
                lname = litem.get('file') or litem.get('filename')
                lurl = _norm_xhs_url(litem.get('source_url') or litem.get('url') or '')
                if (
                    isinstance(lidx, bool)
                    or not isinstance(lidx, int)
                    or lidx < 1
                    or lidx > expected_count
                    or lidx in seen_live_idx
                    or not isinstance(lname, str)
                    or os.path.basename(lname) != lname
                ):
                    WARN.append('⚠️ 签名接口实况索引或文件名异常，拒绝猜配')
                    continue
                expected_live_url = entry_sources[lidx - 1][4]
                if not _xhs_live_url_matches(lurl, expected_live_url):
                    WARN.append(f'⚠️ 签名接口第 {lidx} 张实况来源无法核对，拒绝猜配')
                    continue
                lsrc = os.path.join(tmp, lname)
                if not os.path.isfile(lsrc):
                    continue
                with open(lsrc, 'rb') as f:
                    lraw = f.read()
                if not _is_valid_live_video_bytes(lraw):
                    WARN.append(f'⚠️ 签名接口第 {lidx} 张实况文件非有效视频，已跳过')
                    continue
                seen_live_idx.add(lidx)
                staged_live.append((f'{title}_live{lidx}.mp4', lraw))
        elif data.get('live'):
            WARN.append('⚠️ 签名接口返回未绑定索引与来源的实况文件，拒绝猜配')

        planned_names = [fname for _, fname, _ in staged_images] + [lname for lname, _ in staged_live]
        _check_no_collision(d, planned_names, title, verified_indices)
        for _, fname, raw in staged_images:
            _write_exclusive(os.path.join(d, fname), raw)
        for lname, lraw in staged_live:
            _write_exclusive(os.path.join(d, lname), lraw)
        SRC_TAG = 'orig'
        return True
    except FileExistsError:
        raise
    except Exception as e:
        log.warning(f'签名接口下载失败: {e}')
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def _img_ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:3] == b"GIF":
        return ".gif"
    return ".jpg"


def _xhs_state_media(note):
    """state 的 imageList → [(图 url, 原图 url, 实况视频 url)]（实况视频没有则为空串）。
    不擅自忽略任何源图条目；若 imageList 含非法条目则抛出 ValueError。"""
    if not isinstance(note, dict):
        return []
    raw_list = note.get('imageList')
    if not raw_list:
        return []
    check = check_gallery_completeness(raw_list, [])
    if check.expected_count is None:
        raise ValueError(f'imageList 存在不可验证条目: {check.reason}')
    out = []
    for im in raw_list:
        _fid, orig, url, _cands, live = _xhs_entry_sources(im)
        out.append((url, orig, live))
    return out



def _finalize_live_pairs(d, title):
    """把目录里已有的实况 mp4（{title}_liveN.mp4 或 {title}_N.mp4，XHS-Downloader/签名
    接口就是这么命名的）与同序号图片配对转成同名 .mov。返回转换个数。"""
    from utils import make_live_photo
    conv = 0
    if not os.path.isdir(d):
        return 0
    pat = re.compile('^' + re.escape(title) + r'_(?:live)?([1-9]\d*)\.mp4$', re.I)
    by_idx = {}
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if not os.path.isfile(p):
            continue
        m = pat.fullmatch(name)
        if not m:
            continue
        idx = int(m.group(1))
        by_idx.setdefault(idx, []).append(p)
    for idx, paths in sorted(by_idx.items()):
        if len(paths) != 1:
            msg = f'⚠️ 第 {idx} 张存在多个候选实况文件，关联冲突无法确认，拒绝猜配'
            log.warning(msg)
            WARN.append(msg)
            continue
        p = paths[0]
        try:
            with open(p, 'rb') as f:
                lraw = f.read()
        except Exception as e:
            log.warning(f'读取实况文件失败 {p}: {e}')
            continue
        if not _is_valid_live_video_bytes(lraw):
            msg = f'⚠️ 第 {idx} 张实况文件非有效视频，已跳过配对'
            log.warning(msg)
            WARN.append(msg)
            continue
        imgs = []
        for ext in _IMAGE_EXTS:
            cand = os.path.join(d, f'{title}_{idx}{ext}')
            if os.path.isfile(cand):
                imgs.append(cand)
        if len(imgs) != 1:
            msg = f'⚠️ 第 {idx} 张实况缺少唯一配对图片，关联无法确认，拒绝猜配'
            log.warning(msg)
            WARN.append(msg)
            continue
        img = imgs[0]
        mov_path = os.path.splitext(img)[0] + '.mov'
        if os.path.exists(mov_path):
            msg = f'⚠️ 第 {idx} 张实况目标 .mov 已存在，拒绝覆盖: {mov_path}'
            log.warning(msg)
            WARN.append(msg)
            continue
        try:
            make_live_photo(img, p)
            conv += 1
        except Exception as e:
            log.warning(f'实况转 mov 失败 {p}: {e}')
    if conv:
        WARN.append(f'{conv} 个实况已转 iPhone Live Photo 格式（同名 .mov）')
    return conv



def xhs_download_images(html, nid, title, author, real_url):
    """图文/实况: 仅在目标 nid 明确绑定且 imageList 可验证时下载。
    通道顺序: 签名接口原图（需可验证映射） → 页面 JSON(imageList) 原图优先直下。
    同名目录自动避让为 标题_2、标题_3…，绝不覆盖、移动或删除已有媒体。"""
    global SRC_TAG
    SRC_TAG = ''
    note = xhs_note_state(html, nid)
    if not note:
        raise RuntimeError('小红书图文身份无法核验：页面未明确匹配目标笔记')
    image_list = note.get('imageList')
    source_check = check_gallery_completeness(image_list, [])
    if source_check.expected_count is None:
        raise RuntimeError(f'小红书图文来源无法核验：{source_check.reason}')

    parent_dir = os.path.join(MEDIA, '小红书', today())
    stage_dir = tempfile.mkdtemp(prefix='xhs_stage_')
    last_reason = '所有可验证通道均未获得完整图集'
    try:
        if xhs_api_download(nid, real_url, title, stage_dir, image_list=image_list):
            d = _commit_staged_gallery_unique(stage_dir, parent_dir, title, title, image_list)
            _finalize_live_pairs(d, title)
            gen_thumb(d, title, is_video=False)
            return _xhs_rel(d)

        for leftover in os.listdir(stage_dir):
            p = os.path.join(stage_dir, leftover)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                os.remove(p)

        pairs = _xhs_state_media(note)
        verified_indices = []
        live_pairs = []
        for i, (im, (_u, _orig, live)) in enumerate(zip(image_list, pairs), 1):
            _fid, _e_orig, _e_u, cand_urls, _e_live = _xhs_entry_sources(im)
            data = None
            real_ext = None
            for _cand in cand_urls:
                try:
                    _d = fetch(_cand, timeout=90, referer='https://www.xiaohongshu.com/')
                except Exception:
                    continue
                _ext = _validate_image_bytes(_d)
                if _ext is not None:
                    data = _d
                    real_ext = _ext
                    break
            if data is None:
                continue
            _write_exclusive(os.path.join(stage_dir, f'{title}_{i}{real_ext}'), bytes(data))
            verified_indices.append(i)
            if live:
                live_pairs.append((i, live))

        direct_check = check_gallery_completeness(image_list, verified_indices)
        if direct_check.is_complete:
            d = _commit_staged_gallery_unique(stage_dir, parent_dir, title, title, image_list)
            _download_xhs_live_photos(live_pairs, d, title)
            gen_thumb(d, title, is_video=False)
            return _xhs_rel(d)
        last_reason = f'imageList 直下不完整（{direct_check.reason}）'
        log.warning(f'小红书 {last_reason}，拒绝按部分结果报成功')

        log.warning('sns-webpic 页面正则兜底无法证明与目标 imageList 的逐张映射，拒绝报完整')
        raise RuntimeError(f'小红书图文下载失败：{last_reason}，且无其他可验证来源映射的通道')
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)



def _download_xhs_live_photos(live_urls, d, title):
    """下载小红书 Live 图配对视频，转成 iPhone Live Photo 格式。
    - 仅接受显式 (图序号, url) 配对，无法确认关联的条目只告警、绝不猜配
    - 不截断 20 张；校验真实 MP4/MOV 视频头，拒绝把 HTML 当实况
    - 不覆盖或删除已有媒体文件
    - 失败不阻塞图文入库（锦上添花）"""
    if not live_urls:
        return
    from utils import make_live_photo
    ok = 0
    converted = 0
    seen_idx = set()
    for item in live_urls:
        if not (isinstance(item, (tuple, list)) and len(item) == 2):
            msg = '⚠️ 检测到缺少图片序号绑定的实况链接，无法确认关联，拒绝猜配'
            log.warning(msg)
            WARN.append(msg)
            continue
        i, u = (item[0], item[1])
        if isinstance(i, bool) or not isinstance(i, int) or i < 1 or i in seen_idx:
            msg = f'⚠️ 实况索引非法或重复（{i!r}），无法确认关联，拒绝猜配'
            log.warning(msg)
            WARN.append(msg)
            continue
        norm_u = _norm_xhs_url(u)
        if not norm_u:
            msg = f'⚠️ 第 {i} 张实况链接无效，已跳过'
            log.warning(msg)
            WARN.append(msg)
            continue
        seen_idx.add(i)
        imgs = []
        for ext in _IMAGE_EXTS:
            cand = os.path.join(d, f'{title}_{i}{ext}')
            if os.path.isfile(cand):
                imgs.append(cand)
        if len(imgs) != 1:
            msg = f'⚠️ 第 {i} 张实况缺少唯一配对图片，无法确认关联，拒绝下载配对'
            log.warning(msg)
            WARN.append(msg)
            continue
        img = imgs[0]
        tmp_mp4 = os.path.join(d, f'{title}_live{i}.mp4')
        mov_path = os.path.splitext(img)[0] + '.mov'
        if os.path.exists(tmp_mp4) or os.path.exists(mov_path):
            msg = f'⚠️ 第 {i} 张实况目标文件已存在，拒绝覆盖'
            log.warning(msg)
            WARN.append(msg)
            continue
        try:
            data = fetch(norm_u, timeout=60, referer='https://www.xiaohongshu.com/')
            if not _is_valid_live_video_bytes(data):
                msg = f'⚠️ 第 {i} 张实况下载内容非有效视频，已跳过'
                log.warning(msg)
                WARN.append(msg)
                continue
            _write_exclusive(tmp_mp4, bytes(data))
            ok += 1
            make_live_photo(img, tmp_mp4)
            converted += 1
        except Exception as e:
            log.warning(f'第 {i} 张实况处理失败: {e}')
    if ok > 0:
        msg = f'已下载 {ok} 个 Live 图'
        if converted > 0:
            msg += f'，{converted} 个已转 iPhone Live Photo 格式'
        WARN.append(msg)



def _xhs_rel(d):
    """入库 rel 必须等于磁盘实际目录名：title 可能被 clean_title 改写或为空，
    直接用 title 拼 rel 会让 DB 指向「平台/日期/」这种没有媒体的目录。"""
    return os.path.join("小红书", today(), os.path.basename(d.rstrip("/")))


def download_xiaohongshu(url, *, include_author=False):
    real, nid, tok, typ = xhs_expand(url)
    html, _ = xhs_get_page(real, nid, tok)
    meta = parse_xhs_meta(html) or {}
    note = xhs_note_state(html, nid)
    if not note:
        if typ == 'video' or meta.get('has_video') or '"masterUrl"' in (html or ''):
            raise RuntimeError('小红书视频身份无法核验：页面未明确匹配目标笔记')
        raise RuntimeError('小红书图文身份无法核验：页面未明确匹配目标笔记')
    ntype = (note.get('type') or '').lower()
    title = clean_title(meta.get('title') or '')
    if not title:
        title = clean_title((note.get('title') or '') or (note.get('desc') or '')) or ''
    title = title or '小红书笔记'
    user = note.get('user') if isinstance(note.get('user'), dict) else {}
    author = ''
    for key in ('nickname', 'nickName'):
        val = user.get(key)
        if isinstance(val, str) and val.strip():
            author = val.strip()
            break
    author = author or '小红书用户'
    raw_avatar = user.get('avatar')
    avatar = raw_avatar.strip() if isinstance(raw_avatar, str) and raw_avatar.strip() else None
    cands = xhs_stream_urls(html, nid)
    raw_images = note.get('imageList')
    has_live = isinstance(raw_images, list) and any(
        isinstance(im, dict) and bool(im.get('livePhoto')) for im in raw_images
    )
    if ntype:
        is_video = ntype == 'video'
    elif has_live or not (typ == 'video' or meta.get('has_video') or cands):
        is_video = False
    else:
        raise XhsFatal('笔记 state 缺 type 字段，无法排除实况片段，拒绝按视频下载')
    if is_video:
        rel = xhs_download_video(html, nid, title, author, real_url=real)
    else:
        rel = xhs_download_images(html, nid, title, author, real)
    if include_author:
        return (rel, title, '小红书', avatar, author)
    return (rel, title, '小红书', avatar)



# ── 微博 ──────────────────────────────────────────────
def _wb_pid_from_url(u):
    m = re.search(r"/(?:mw2000|large|orj\d+|original)/([a-zA-Z0-9]+)\.", u)
    return m.group(1) if m else None


def download_weibo(url):
    """微博链接下载"""
    real = url
    if "t.cn" in url or "/short/" in url:
        try:
            real = _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA_I}), timeout=15).geturl()
        except Exception:
            real = url
    enc = urllib.parse.quote(real, safe="")
    api = f"{LITE_PARSER_URL}/video/share/url/parse?url={enc}"
    last_err = None
    d = None
    for attempt in range(2):
        try:
            d = json.loads(fetch(api, timeout=60).decode("utf-8", "ignore"))
            break
        except Exception as e:
            last_err = e
            time.sleep(3)
    if d is None:
        raise RuntimeError(f"轻解析微博接口两次失败: {last_err}")
    if d.get("code") != 200:
        raise RuntimeError(f"轻解析微博失败: {d.get('msg','?')}")
    data = d.get("data") or {}
    raw_title = (data.get("title") or "").strip()
    title = clean_title(raw_title) or "微博"
    author = (data.get("author") or {}).get("name") or "微博用户"
    video_url = data.get("video_url") or ""
    images = data.get("images") or []

    if not video_url and not images:
        raise NoMediaSkip("微博纯文字/无媒体")

    date_str = today()
    base = make_unique_dir(os.path.join(MEDIA, "微博", date_str), title)
    final_dir = os.path.basename(base)

    saved_video = False
    if video_url:
        try:
            r = _OPENER.open(urllib.request.Request(video_url, headers={
                "User-Agent": UA_I, "Referer": "https://weibo.com/",
            }), timeout=120)
            with open(os.path.join(base, f"{title}.mp4"), "xb") as f:
                f.write(r.read())
            saved_video = True
        except Exception as e:
            WARN.append(f"微博视频下载失败: {str(e)[:80]}")

    saved_n = 0
    # 实况图取流：轻解析返回的 images[].live_photo_url 恒为空，
    # 改走微博 status 接口（weibo_live.py：游客 cookie → mix_media_info[].video）。
    live_map = {}   # pic_id -> 实况视频 url
    if images and not saved_video:
        try:
            from weibo_live import live_pics
            for _p in live_pics(real):
                if _p.get("video"):
                    live_map[_p["pic_id"]] = _p["video"]
        except Exception as e:
            log.warning(f"微博实况取流失败: {str(e)[:100]}")

    if not saved_video and images:
        for idx, im in enumerate(images, 1):
            short_url = im.get("url") or ""
            live_url = im.get("live_photo_url") or ""
            pid = _wb_pid_from_url(short_url)
            # 直接下原始 URL（large/mw2000 会保留动图），再按文件头决定扩展名。
            # 以前写死 /original/*.jpg → 动图被转成静图。
            orig_url = f"https://wx1.sinaimg.cn/original/{pid}.jpg" if pid else short_url
            blob = None
            for cand in (short_url, orig_url):
                if not cand:
                    continue
                try:
                    r = _OPENER.open(urllib.request.Request(cand, headers={
                        "User-Agent": UA_I, "Referer": "https://weibo.com/",
                    }), timeout=60)
                    b = r.read()
                    if b and len(b) > 1000:
                        blob = b
                        break
                except Exception:
                    continue
            if blob:
                if blob[:4] == b"GIF8":
                    _ext = ".gif"
                elif blob[:8] == b"\x89PNG\r\n\x1a\n":
                    _ext = ".png"
                elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
                    _ext = ".webp"
                else:
                    _ext = ".jpg"
                img_path = os.path.join(base, f"{title}_{idx}{_ext}")
                with open(img_path, "xb") as f:
                    f.write(blob)
                saved_n += 1
                # 实况图：下配套视频 → mp4/mov 转同名 .mov（iPhone Live Photo 配对）
                live_v = live_map.get(pid or "") or live_url
                if live_v:
                    try:
                        from weibo_live import download_pic
                        from utils import make_live_photo
                        tmp_mov = os.path.join(base, f".live_{idx}.mov")
                        ok = (download_pic(real, tmp_mov, pid=pid) if pid
                              else download_pic(real, tmp_mov, idx=idx - 1))
                        if ok:
                            make_live_photo(img_path, tmp_mov)
                    except Exception as e:
                        WARN.append(f"微博实况视频失败: {str(e)[:60]}")

    if not saved_video and saved_n == 0:
        try:
            os.rmdir(base)
        except OSError:
            pass
        raise RuntimeError("微博媒体下载全部失败(原图+压缩图都拿不到)")

    rel = os.path.join("微博", date_str, final_dir)

    # 清理 lite.parser 残留孤儿目录（必须在 rel 赋值之后）
    try:
        import pwd as _pwd
        date_dir = os.path.dirname(rel)
        full_date = os.path.join(MEDIA, date_dir)
        if os.path.isdir(full_date):
            from db import get_paths_in_dir
            refs = get_paths_in_dir(date_dir)
            for sibling in os.listdir(full_date):
                if sibling == title or sibling == os.path.basename(rel):
                    continue
                full = os.path.join(full_date, sibling)
                if not os.path.isdir(full):
                    continue
                try:
                    own = _pwd.getpwuid(os.stat(full).st_uid).pw_name
                except Exception:
                    continue
                if own != "lite.parser" or "#" not in sibling:
                    continue
                sib_rel = os.path.join(date_dir, sibling)
                if sib_rel in refs:
                    continue
                try:
                    shutil.rmtree(full)
                except Exception:
                    pass
    except Exception:
        pass

    gen_thumb(base, title, is_video=saved_video)
    return rel, title, "微博", author


# ── X / Twitter ──────────────────────────────────────────────
def download_x(url):
    """X/Twitter 链接下载（支持多图 / 多视频 / GIF 混排，全部落地）"""
    url = re.sub(r'/video/\d+', '', url)
    m = re.search(r'/([^/]+)/status/(\d+)', url)
    if not m:
        raise RuntimeError("X 链接格式错(需 /<user>/status/<id>)")
    user, tid = m.group(1), m.group(2)
    api = f"https://api.fxtwitter.com/{user}/status/{tid}"
    with _OPENER.open(api, timeout=20) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    tweet = d.get("tweet") or {}
    text = (tweet.get("text") or "").strip()
    author = (tweet.get("author") or {}).get("name") or "未知作者"
    media_all = (tweet.get("media") or {}).get("all") or []
    if not media_all:
        raise NoMediaSkip("X 推文无媒体")

    if text:
        title = clean_title(text[:60]) or f"{author}_{tid[-8:]}"
    else:
        title = f"{author}_{tid[-8:]}"
    title = sanitize_filename(title) or f"{author}_{tid[-8:]}"

    items = []  # (media_url, ext)
    for med in media_all:
        mt = (med.get("type") or "").lower()
        if mt in ("video", "gif"):
            variants = med.get("variants") or []
            mp4s = [v for v in variants
                    if v.get("content_type") == "video/mp4" or str(v.get("url", "")).endswith(".mp4")]
            u = ""
            if mp4s:
                u = max(mp4s, key=lambda v: v.get("bitrate", 0) or 0).get("url") or ""
            if not u:
                u = med.get("url") or ""
            if u:
                items.append((u, "mp4"))
        else:
            u = med.get("url") or ""
            if u:
                items.append((u, "jpg"))
    if not items:
        raise RuntimeError("X 媒体 url 为空")

    date_str = today()
    d_dir = make_unique_dir(os.path.join(MEDIA, "X", date_str), title)
    final_dir = os.path.basename(d_dir)
    proxy_handler = urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
    opener = urllib.request.build_opener(proxy_handler)
    opener.addheaders = [("User-Agent", UA_D)]

    saved = []
    try:
        for i, (vurl, ext) in enumerate(items, 1):
            fname = f"{title}.{ext}" if len(items) == 1 else f"{title}_{i}.{ext}"
            path = os.path.join(d_dir, fname)
            try:
                with opener.open(vurl, timeout=120) as r:
                    data = r.read()
            except Exception:
                with urllib.request.urlopen(urllib.request.Request(
                        vurl, headers={"User-Agent": UA_D}), timeout=120) as r:
                    data = r.read()
            if not data:
                continue
            with open(path, "xb") as f:
                f.write(data)
            saved.append((path, ext))

        if not saved:
            raise RuntimeError("X 媒体下载失败")
    except Exception:
        if not saved:
            try:
                os.rmdir(d_dir)
            except OSError:
                pass
        raise
    first_path, first_ext = saved[0]
    try:
        gen_thumb_ffmpeg(first_path, os.path.join(d_dir, "_thumb.jpg"),
                         is_image=(first_ext != "mp4"))
    except Exception as e:
        log.warning(f"X 封面生成失败: {str(e)[:80]}")
    return os.path.join("X", date_str, final_dir), title, "X", author


YTDLP_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
YTDLP_MP4_FORMAT = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"


def _decode_output(val) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", "replace")
    return str(val)


def _build_ytdlp_argv(args, proxy_url=None) -> List[str]:
    """拼装 yt-dlp 调用参数（纯函数）。"""
    proxy = PROXY_URL if proxy_url is None else proxy_url
    return [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-warnings",
        "--no-playlist",
        "--proxy",
        proxy or "",
    ] + list(args)


def _build_ytdlp_env(base_env=None) -> dict:
    """构造前置 /app/vendor 到 PYTHONPATH 的环境变量字典（纯函数）。"""
    env = dict(os.environ if base_env is None else base_env)
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{YTDLP_VENDOR_DIR}{os.pathsep}{old_pp}" if old_pp else YTDLP_VENDOR_DIR
    )
    return env


def _run_ytdlp(args, timeout=600, *, run_fn=None):
    """调用容器 /app/vendor 下的 yt-dlp；失败抛 RuntimeError(stderr 尾部 200 字)。"""
    cmd = _build_ytdlp_argv(args)
    env = _build_ytdlp_env()
    runner = subprocess.run if run_fn is None else run_fn
    r = runner(cmd, env=env, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        err_text = _decode_output(r.stderr).strip()
        if not err_text:
            err_text = _decode_output(r.stdout).strip()
        tail = err_text[-200:] if err_text else f"yt-dlp exited with code {r.returncode}"
        raise RuntimeError(tail)
    return r


def normalize_youtube_url(url: str) -> str:
    """将 YouTube 单视频 URL（watch?v= / youtu.be/<id> / shorts/<id>）或视频 ID
    规范化为 https://www.youtube.com/watch?v=<id>（纯函数）。不合法抛 ValueError。"""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("空的 YouTube 链接")
    if not any(ch in raw for ch in "/.:?#&=") and _RE_YT_VID.fullmatch(raw):
        return f"https://www.youtube.com/watch?v={raw}"

    rel_cand = raw.lstrip("/")
    if rel_cand.lower().startswith("watch?"):
        qs = urllib.parse.parse_qs(rel_cand.split("?", 1)[1].split("#", 1)[0])
        vid = (qs.get("v") or [""])[0].strip()
        if vid and _RE_YT_VID.fullmatch(vid):
            return f"https://www.youtube.com/watch?v={vid}"
        raise ValueError(f"YouTube watch 链接缺少有效 v 参数: {url}")
    if rel_cand.lower().startswith("shorts/"):
        seg = rel_cand.split("/", 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
        seg = seg.split("/", 1)[0]
        if seg and _RE_YT_VID.fullmatch(seg):
            return f"https://www.youtube.com/watch?v={seg}"
        raise ValueError(f"YouTube shorts 链接缺少有效视频 ID: {url}")

    u = raw
    if u.startswith("//"):
        u = "https:" + u
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        if re.match(r"^(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)(?:[:/?#]|$)", u, re.I):
            u = "https://" + u
        else:
            raise ValueError(f"不支持的 YouTube 视频链接: {url}")

    parts = urllib.parse.urlsplit(u)
    host = (parts.hostname or "").lower()
    if host == "youtu.be" or host.endswith(".youtu.be"):
        segs = [s for s in parts.path.split("/") if s]
        if segs and _RE_YT_VID.fullmatch(segs[0]):
            return f"https://www.youtube.com/watch?v={segs[0]}"
        raise ValueError(f"youtu.be 链接缺少有效视频 ID: {url}")

    if host == "youtube.com" or host.endswith(".youtube.com"):
        segs = [s for s in parts.path.split("/") if s]
        if len(segs) == 1 and segs[0].lower() == "watch":
            qs = urllib.parse.parse_qs(parts.query)
            vid = (qs.get("v") or [""])[0].strip()
            if vid and _RE_YT_VID.fullmatch(vid):
                return f"https://www.youtube.com/watch?v={vid}"
            raise ValueError(f"YouTube watch 链接缺少有效 v 参数: {url}")
        if len(segs) >= 2 and segs[0].lower() in ("shorts", "live", "embed", "v"):
            vid = segs[1]
            if _RE_YT_VID.fullmatch(vid):
                return f"https://www.youtube.com/watch?v={vid}"
            raise ValueError(f"YouTube {segs[0]} 链接缺少有效视频 ID: {url}")
        raise ValueError(f"不支持的 YouTube 视频路径: {url}")

    raise ValueError(f"非 YouTube 域名: {url}")


def _pick_downloaded_mp4(tmp_dir: str) -> str:
    """在 yt-dlp 临时下载目录中定位产出的非空视频文件。"""
    files = [
        os.path.join(tmp_dir, fn)
        for fn in os.listdir(tmp_dir)
        if not fn.startswith(".")
        and not fn.endswith((".part", ".ytdl", ".temp"))
        and os.path.isfile(os.path.join(tmp_dir, fn))
    ]
    if not files:
        raise RuntimeError("yt-dlp 未产出媒体文件")
    mp4s = [p for p in files if p.lower().endswith(".mp4")]
    picked = max(mp4s or files, key=os.path.getsize)
    if os.path.getsize(picked) <= 0:
        raise RuntimeError("yt-dlp 下载的媒体文件为空")
    return picked


# ── TikTok (yt-dlp + tikwm 兜底) ──────────────────────────────
def _download_tiktok_tikwm(url):
    """TikTok 链接: tikwm API 解析 → 无水印视频/图片下载 → 归档。
    tikwm 返回 data.play(无水印mp4) / data.wmplay(带水印) / data.images(图文)。
    海外 CDN 需走代理。"""
    # 提取视频 ID（用于缓存和校验）
    m = re.search(r"/video/(\d+)", url) or re.search(r"/@[\w.]+/video/(\d+)", url)
    if not m:
        # 短链 t.tiktok.com 需展开
        if "t.tiktok.com" in url or "vm.tiktok.com" in url:
            try:
                real = _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA_I}), timeout=15).geturl()
                m = re.search(r"/video/(\d+)", real)
                if m:
                    url = real
            except Exception:
                pass
    api = f"https://www.tikwm.com/api/?url={urllib.parse.quote(url, safe='')}"
    resp = fetch(api, timeout=30)
    d = json.loads(resp.decode("utf-8", "ignore"))
    if d.get("code") != 0:
        raise RuntimeError(f"tikwm 解析失败: {d.get('msg', '?')}")
    data = d.get("data") or {}
    author_obj = data.get("author") or {}
    author = author_obj.get("nickname") or author_obj.get("unique_id") or "TikTok用户"
    avatar = author_obj.get("avatar") or ""
    text = (data.get("title") or "").strip()
    title = clean_title(text[:60]) or f"TikTok_{author[:20]}"

    # 媒体选择：图文(images)优先，否则视频(play)
    images = data.get("images") or []
    play_url = data.get("play") or data.get("wmplay") or ""
    if not images and not play_url:
        raise RuntimeError("TikTok 无媒体(图/视频都没有)")

    date_str = today()
    d = make_unique_dir(os.path.join(MEDIA, "TikTok", date_str), title)
    final_dir = os.path.basename(d)

    saved = 0
    if images:
        # 图文：逐张下载
        for i, img_url in enumerate(images, 1):
            try:
                data_bytes = fetch(img_url, timeout=60, use_proxy=True)
                ext = "jpg"
                if ".png" in img_url:
                    ext = "png"
                elif ".webp" in img_url:
                    ext = "webp"
                with open(os.path.join(d, f"{title}_{i}.{ext}"), "xb") as f:
                    f.write(data_bytes)
                saved += 1
            except Exception as e:
                log.warning(f"TikTok 图 {i} 下载失败: {e}")
        is_video = False
    else:
        # 视频：下无水印 mp4
        try:
            data_bytes = fetch(play_url, timeout=120, use_proxy=True)
            with open(os.path.join(d, f"{title}.mp4"), "xb") as f:
                f.write(data_bytes)
            saved = 1
        except Exception as e:
            # 无水印失败，试带水印
            wm = data.get("wmplay") or ""
            if wm:
                try:
                    data_bytes = fetch(wm, timeout=120, use_proxy=True)
                    with open(os.path.join(d, f"{title}.mp4"), "xb") as f:
                        f.write(data_bytes)
                    saved = 1
                    global SRC_TAG
                    SRC_TAG = "wm"
                    WARN.append("TikTok 无水印下载失败，已用带水印版")
                except Exception:
                    pass
            if saved == 0:
                try:
                    os.rmdir(d)
                except OSError:
                    pass
                raise RuntimeError(f"TikTok 视频下载失败: {e}")
        is_video = True

    gen_thumb(d, title, is_video=is_video)
    return os.path.join("TikTok", date_str, final_dir), title, "TikTok", author


def _download_tiktok_ytdlp(url):
    """TikTok 单条走 yt-dlp 下载，返回 (rel, title, 'TikTok', author)。"""
    meta_res = _run_ytdlp(["-J", url])
    info = json.loads(_decode_output(meta_res.stdout) or "{}")
    author = (
        (info.get("uploader") or info.get("creator") or info.get("uploader_id") or "").strip()
        or "TikTok用户"
    )
    raw_title = (info.get("title") or info.get("description") or "").strip()
    vid = str(info.get("id") or "").strip()
    fallback_title = (
        sanitize_filename(f"TikTok_{author[:20]}")
        or (sanitize_filename(f"TikTok_{vid}") if vid else "")
        or f"TikTok_{int(time.time())}"
    )
    title = sanitize_filename(clean_title(raw_title)) or fallback_title

    tmp_dir = tempfile.mkdtemp(prefix="ytdlp_tt_")
    try:
        out_tmpl = os.path.join(tmp_dir, "%(id)s.%(ext)s")
        _run_ytdlp(["-f", YTDLP_MP4_FORMAT, "-o", out_tmpl, url])
        src_file = _pick_downloaded_mp4(tmp_dir)
        date_str = today()
        d = make_unique_dir(os.path.join(MEDIA, "TikTok", date_str), title)
        final_dir = os.path.basename(d)
        rel = os.path.join("TikTok", date_str, final_dir)
        dst = os.path.join(d, f"{title}.mp4")
        if os.path.exists(dst):
            raise FileExistsError(f"目标文件已存在，拒绝覆盖: {dst}")
        shutil.move(src_file, dst)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    gen_thumb(d, title, is_video=True)
    return rel, title, "TikTok", author


def download_tiktok(url):
    """TikTok 链接下载：优先走 yt-dlp，失败时调用 _download_tiktok_tikwm 兜底。"""
    try:
        return _download_tiktok_ytdlp(url)
    except Exception as ytdlp_err:
        log.warning(f"TikTok yt-dlp 下载失败，尝试 tikwm 兜底: {ytdlp_err}")
        try:
            return _download_tiktok_tikwm(url)
        except Exception as tikwm_err:
            raise RuntimeError(
                f"TikTok 下载失败 (yt-dlp: {ytdlp_err}; tikwm: {tikwm_err})"
            ) from tikwm_err


# ════════════════════════════════════════════════════════════
# 主页批量解析（profile → 单条 URL 列表）
# ════════════════════════════════════════════════════════════

PROFILE_MAX = int(os.environ.get("PROFILE_MAX", "20"))  # 主页最多展开条数

# ── 真浏览器（Playwright + Chromium）────────────────────
# 抖音/小红书主页都是前端渲染 + 风控，纯 HTTP 拿不到，必须过浏览器
CHROME_PATH = os.environ.get("CHROME_PATH") or "/home/16675244747/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome"

_STEALTH_JS = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    "window.chrome=window.chrome||{runtime:{}};"
    "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh','en']});"
    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
)

# Chromium 在这台机器的 /tmp 上起不来（zygote write: Broken pipe），必须给它一个可用 TMPDIR
BROWSER_TMP = os.environ.get("BROWSER_TMP") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".tmp")

SHORT_HOSTS = ("v.douyin.com", "xhslink.com", "xhslink.cn")


def is_short_url(url: str) -> bool:
    """是不是需要展开的短链（抖音/小红书分享链）"""
    return any(h in url for h in SHORT_HOSTS)


def expand_short_url(url: str, timeout: int = 15) -> str:
    """跟随短链跳转拿真实地址；失败原样返回（不抛错，交给上层判定）"""
    if not is_short_url(url):
        return url
    try:
        r = _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA_I}), timeout=timeout)
        return r.geturl() or url
    except urllib.error.HTTPError as e:
        return getattr(e, "url", "") or url
    except Exception:
        return url


def _sec_uid_of(u: str) -> str:
    """从抖音主页链接抠 sec_uid（/user/<sec>、/share/user/<sec>）"""
    m = re.search(r"(?:douyin|iesdouyin)\.com/(?:share/)?user/([A-Za-z0-9_\-]+)", u or "")
    return m.group(1) if m else ""


def _xhs_uid_of(u: str) -> str:
    """从小红书主页链接抠 user_id（/user/profile/<id>）"""
    m = re.search(r"xiaohongshu\.com/user/profile/([0-9a-zA-Z]+)", u or "")
    return m.group(1) if m else ""


def canonical_profile_url(url: str) -> str:
    """（可能是短链/share 页）→ 平台标准主页地址；不是主页就原样返回"""
    u = expand_short_url(url)
    sec = _sec_uid_of(u)
    if sec:
        return f"https://www.douyin.com/user/{sec}"
    uid = _xhs_uid_of(u)
    if uid:
        return f"https://www.xiaohongshu.com/user/profile/{uid}"
    return url


def is_profile_url(url: str) -> bool:
    """短链展开后判断真实地址是不是作者主页"""
    u = expand_short_url(url) if is_short_url(url) else url
    if _sec_uid_of(u) or _xhs_uid_of(u):
        return True
    return "tiktok.com/@" in u or "weibo.com/u/" in u


@contextlib.contextmanager
def browser_page(headless=True):
    """起一个 Playwright Chromium（走 PROXY_URL），yield page，退出自动关闭"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:  # pragma: no cover
        raise RuntimeError(f"浏览器解析不可用：playwright 未安装（{type(e).__name__}）")
    exe = CHROME_PATH if os.path.isfile(CHROME_PATH) else None
    args = ["--disable-blink-features=AutomationControlled", "--no-sandbox",
            "--disable-dev-shm-usage", "--disable-gpu", "--lang=zh-CN"]
    try:
        os.makedirs(BROWSER_TMP, exist_ok=True)
    except Exception:
        pass
    env = dict(os.environ)
    env["TMPDIR"] = BROWSER_TMP          # /tmp 上 chromium 起不来，强制换目录
    with sync_playwright() as p:
        b = p.chromium.launch(headless=headless, executable_path=exe, args=args, env=env)
        try:
            ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  f"(KHTML, like Gecko) Chrome/{b.version} Safari/537.36")
            ctx = b.new_context(
                proxy={"server": PROXY_URL} if PROXY_URL else None,
                locale="zh-CN", timezone_id="Asia/Shanghai",
                viewport={"width": 1512, "height": 900}, user_agent=ua,
            )
            ctx.add_init_script(_STEALTH_JS)
            page = ctx.new_page()
            page.set_default_timeout(45000)
            yield page
        finally:
            try:
                b.close()
            except Exception:
                pass


def _item_id_of(url: str) -> str:
    """从单条链接里抠作品 ID（抖音 aweme_id / 小红书 noteId / 微博 bid）"""
    m = re.search(r"/(?:video|note)/(\d{10,})", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/detail/(\w{6,})", url or "")
    return m.group(1) if m else ""


def _already_ingested(item_id: str) -> bool:
    """库里是否已经有这个作品（按 ID 匹配 original_url 或 content_key，跨短链/换 token 有效）"""
    if not item_id:
        return False
    try:
        from db import get_conn
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM items WHERE original_url LIKE ? OR content_key LIKE ? LIMIT 1",
                (f"%{item_id}%", f"%:{item_id}")).fetchone()
            return bool(row)
        finally:
            conn.close()
    except Exception:
        return False



def normalize_youtube_profile_url(url: str) -> str:
    """将 YouTube 频道链接（/@handle、/@handle/videos、/channel/UC..、/c/..、/user/..）
    先 strip query/hash，无 tab 时后接 /videos（纯函数）。不合法抛 ValueError。"""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("空的 YouTube 频道链接")
    u = raw
    if u.startswith("//"):
        u = "https:" + u
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        if re.match(r"^(?:(?:www|m)\.)?youtube\.com(?:[:/?#]|$)", u, re.I):
            u = "https://" + u
        else:
            raise ValueError(f"不支持的 YouTube 频道链接: {url}")

    parts = urllib.parse.urlsplit(u)
    host = (parts.hostname or "").lower()
    if not (host == "youtube.com" or host.endswith(".youtube.com")):
        raise ValueError(f"非 YouTube 域名: {url}")

    segs = [s for s in parts.path.split("/") if s]
    if not segs:
        raise ValueError(f"YouTube 频道链接缺少路径: {url}")

    first = segs[0]
    if first.startswith("@"):
        if len(first) <= 1:
            raise ValueError(f"YouTube @handle 为空: {url}")
        norm_path = f"/{first}/videos" if len(segs) == 1 else f"/{first}/{segs[1]}"
        return f"https://www.youtube.com{norm_path}"

    low_first = first.lower()
    if low_first in ("channel", "c", "user"):
        if len(segs) < 2 or not segs[1].strip():
            raise ValueError(f"YouTube /{low_first}/ 缺少频道标识: {url}")
        ident = segs[1]
        norm_path = (
            f"/{low_first}/{ident}/videos"
            if len(segs) == 2
            else f"/{low_first}/{ident}/{segs[2]}"
        )
        return f"https://www.youtube.com{norm_path}"

    raise ValueError(f"不支持的 YouTube 频道路径: {url}")


def _is_youtube_profile_url(url: str) -> bool:
    try:
        normalize_youtube_profile_url(url)
        return True
    except ValueError:
        return False


def _parse_youtube_entries(entries) -> List[str]:
    """从 yt-dlp flat-playlist entries 提取并规范化为 https://www.youtube.com/watch?v=<id>（纯函数）。"""
    urls: List[str] = []
    seen = set()
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("_type") == "playlist":
            continue
        cand = str(entry.get("id") or "").strip() or str(
            entry.get("url") or entry.get("webpage_url") or ""
        ).strip()
        if not cand:
            continue
        try:
            watch_url = normalize_youtube_url(cand)
        except ValueError:
            fallback = str(entry.get("url") or entry.get("webpage_url") or "").strip()
            if not fallback or fallback == cand:
                continue
            try:
                watch_url = normalize_youtube_url(fallback)
            except ValueError:
                continue
        if watch_url not in seen:
            seen.add(watch_url)
            urls.append(watch_url)
    return urls


def parse_youtube_profile(url: str) -> List[str]:
    """YouTube 频道/主页 → 最新 N 条视频 URL（走 yt-dlp --flat-playlist）。"""
    try:
        target_url = normalize_youtube_profile_url(url)
    except ValueError as e:
        raise RuntimeError(str(e)) from e
    res = _run_ytdlp([
        "--flat-playlist", "-J", "--playlist-end", str(PROFILE_MAX), target_url,
    ])
    data = json.loads(_decode_output(res.stdout) or "{}")
    urls = _parse_youtube_entries(data.get("entries") or [])
    return urls[:PROFILE_MAX]


def _parse_tiktok_entries(entries, username: str) -> List[str]:
    """从 yt-dlp flat-playlist entries 组成 TikTok 单视频 URL（entries 有 url 直接用，否则用 id 拼）。"""
    urls: List[str] = []
    seen = set()
    clean_user = (username or "").lstrip("@").strip("/")
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        raw_url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
        u = ""
        if raw_url:
            if raw_url.startswith(("http://", "https://")):
                u = raw_url
            elif raw_url.startswith("//"):
                u = "https:" + raw_url
            elif raw_url.startswith("/"):
                u = "https://www.tiktok.com" + raw_url
        if not u:
            vid = str(entry.get("id") or "").strip()
            if vid and clean_user:
                u = f"https://www.tiktok.com/@{clean_user}/video/{vid}"
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


def parse_tiktok_profile(url: str) -> List[str]:
    """TikTok 主页 → 最新 N 条视频 URL（走 yt-dlp --flat-playlist）。"""
    m = re.search(r"tiktok\.com/@([\w.\-]+)", url or "")
    if not m:
        raise RuntimeError("TikTok 主页格式错（需 /@username）")
    username = m.group(1)
    profile_url = f"https://www.tiktok.com/@{username}"
    res = _run_ytdlp([
        "--flat-playlist", "-J", "--playlist-end", str(PROFILE_MAX), profile_url,
    ])
    data = json.loads(_decode_output(res.stdout) or "{}")
    urls = _parse_tiktok_entries(data.get("entries") or [], username)
    return urls[:PROFILE_MAX]


def parse_weibo_profile(url: str) -> List[str]:
    """微博主页 → 最新 N 条微博 URL。
    m.weibo.cn API: container/getIndex?type=uid&value=<uid>&containerid=107603<uid>"""
    # 提取 UID
    m = re.search(r"weibo\.com/u/(\d+)", url) or re.search(r"m\.weibo\.cn/profile/(\d+)", url)
    if not m:
        # 用户名形式 → 需要展开拿 uid
        try:
            real = _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA_I}), timeout=15).geturl()
            m = re.search(r"weibo\.com/u/(\d+)", real) or re.search(r"m\.weibo\.cn/profile/(\d+)", real)
        except Exception:
            pass
    if not m:
        raise RuntimeError("微博主页无法提取 UID")
    uid = m.group(1)
    # 主页时间线
    api = f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}&containerid=107603{uid}"
    headers = {"User-Agent": UA_I, "Referer": f"https://m.weibo.cn/profile/{uid}",
               "X-Requested-With": "XMLHttpRequest"}
    try:
        _wb_ck = os.path.expanduser("~/.hermes/workspace/weibo_cookie.txt")
        if os.path.isfile(_wb_ck):
            with open(_wb_ck, encoding="utf-8") as _f:
                _ck = _f.read().strip()
            if _ck:
                headers["Cookie"] = _ck
    except Exception:
        pass
    items = []
    since_id = ""
    for _page in range(3):
        papi = api + (f"&since_id={since_id}" if since_id else "")
        req = urllib.request.Request(papi, headers=headers)
        resp = _OPENER.open(req, timeout=20).read().decode("utf-8", "ignore")
        d = json.loads(resp)
        data = d.get("data") or {}
        cards = data.get("cards", [])
        for card in cards:
            mblog = card.get("mblog")
            if not mblog:
                continue
            bid = mblog.get("bid")
            mid = mblog.get("id") or mblog.get("mid")
            if not bid and not mid:
                continue
            ts = 0
            try:
                import email.utils
                ts = int(email.utils.parsedate_to_datetime(mblog.get("created_at") or "").timestamp())
            except Exception:
                ts = 0
            if mid:
                items.append((ts, f"https://weibo.com/{uid}/{mid}"))
            else:
                items.append((ts, f"https://m.weibo.cn/detail/{bid}"))
        if len(items) >= PROFILE_MAX:
            break
        since_id = str((data.get("cardlistInfo") or {}).get("since_id") or "")
        if not since_id:
            break
    # 去重（翻页边界可能重复）
    seen = set(); uniq = []
    for ts, u in items:
        if u in seen: continue
        seen.add(u); uniq.append((ts, u))
    uniq.sort(key=lambda x: -x[0])              # 发布时间倒序（最新在前）
    return [u for _, u in uniq[:PROFILE_MAX]]


PROFILE_META: dict = {}


def parse_xhs_profile(url: str) -> List[str]:
    """小红书主页 → 最新 N 条笔记 URL。

    小红书主页必须带 cookie（不带会被弹到 /login），所以顺序是：
      1) cookie + 主页 HTML：页面内嵌 JSON 里有成对的 noteId / xsecToken，直接拼带 token 的笔记链接
      2) cookie 灌进浏览器再读 DOM（拿不到 JSON 时的兜底）
      3) 都没有 cookie → 明确报「需要 cookie」
    """
    PROFILE_META.clear()
    user_id = _xhs_uid_of(url)
    if not user_id:
        raise RuntimeError("小红书主页格式错（需 /user/profile/<id>）")
    page_url = f"https://www.xiaohongshu.com/user/profile/{user_id}"

    cookie = ""
    if XHS_COOKIE_FILE and os.path.isfile(XHS_COOKIE_FILE):
        cookie = open(XHS_COOKIE_FILE, encoding="utf-8").read().strip()

    urls: List[str] = []
    seen = set()
    timed: List[tuple] = []   # (发布时间ms, url)，最后按时间倒序取最新 PROFILE_MAX 条

    def _push(nid, tok=None, raw=None, ts=0) -> None:
        nid = nid or ""
        if not re.fullmatch(r"[0-9a-fA-F]{24}", nid) or nid in seen:
            return
        seen.add(nid)
        if raw:
            u = raw.split("#")[0]
        elif tok:
            u = f"https://www.xiaohongshu.com/explore/{nid}?xsec_token={tok}&xsec_source=pc_user"
        else:
            u = f"https://www.xiaohongshu.com/explore/{nid}"
        timed.append((int(ts or 0), u))

    # 1) cookie + HTML
    if cookie:
        try:
            headers = {"User-Agent": UA_D, "Referer": "https://www.xiaohongshu.com/", "Cookie": cookie}
            html = _OPENER.open(urllib.request.Request(page_url, headers=headers),
                                timeout=25).read().decode("utf-8", "ignore")
            for m in re.finditer(
                    r'"noteId":"([0-9a-fA-F]{24})".{0,900}?"xsecToken":"([^"]+)"', html, re.S):
                t = re.search(r'"time":(\d{10,13})', m.group(0))
                _push(m.group(1), m.group(2), ts=t.group(1) if t else 0)
            if not urls and not timed:  # 没配对成功就只取 id（token 缺失可能下载失败，但至少能展开）
                for nid in re.findall(r'"noteId":"([0-9a-fA-F]{24})"', html):
                    _push(nid)
        except Exception as e:
            log.warning(f"小红书主页 HTTP 抓取失败: {type(e).__name__}")

    # 2) 浏览器兜底（cookie 灌进上下文）
    if not timed:
        try:
            with browser_page() as page:
                if cookie:
                    try:
                        page.context.set_extra_http_headers({"Cookie": cookie})
                    except Exception:
                        pass
                page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
                page.goto(page_url, wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
                for _ in range(5):
                    if len(timed) >= PROFILE_MAX:
                        break
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(1500)
                hrefs = page.eval_on_selector_all(
                    "a[href*='/explore/'], a[href*='/discovery/item/']",
                    "els=>els.map(e=>e.getAttribute('href'))") or []
                html = page.content()
                for m in re.finditer(
                        r'"noteId":"([0-9a-fA-F]{24})".{0,900}?"xsecToken":"([^"]+)"', html, re.S):
                    t = re.search(r'"time":(\d{10,13})', m.group(0))
                    _push(m.group(1), m.group(2), ts=t.group(1) if t else 0)
                for h in hrefs:
                    full = urllib.parse.urljoin("https://www.xiaohongshu.com", h)
                    m = re.search(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})", full)
                    if m:
                        _push(m.group(1), raw=full)
        except Exception as e:
            log.warning(f"小红书主页浏览器解析失败: {e}")

    if timed:
        timed.sort(key=lambda x: -x[0])          # 发布时间倒序 = 最新在前
        result_urls = [u for _, u in timed[:PROFILE_MAX]]
        if result_urls:
            try:
                note_headers = {"User-Agent": UA_D, "Referer": "https://www.xiaohongshu.com/"}
                if cookie:
                    note_headers["Cookie"] = cookie
                note_html = _OPENER.open(
                    urllib.request.Request(result_urls[0], headers=note_headers),
                    timeout=20,
                ).read().decode("utf-8", "ignore")
                m = re.search(r"/explore/([0-9a-fA-F]{24})", result_urls[0])
                nid = m.group(1) if m else ""
                st = xhs_note_state(note_html, nid) or {}
                user = st.get("user") if isinstance(st.get("user"), dict) else {}
                aname = str(user.get("nickname") or user.get("nickName") or "").strip()
                aavatar = str(user.get("avatar") or "").strip()
                if not aname and not aavatar:
                    meta = parse_xhs_meta(note_html) or {}
                    aname = str(meta.get("author_name") or "").strip()
                    aavatar = str(meta.get("author_avatar") or "").strip()
                if aavatar.startswith("//"):
                    aavatar = "https:" + aavatar
                if aname:
                    PROFILE_META["name"] = aname
                if aavatar:
                    PROFILE_META["avatar"] = aavatar
            except Exception:
                pass
        return result_urls
    if not cookie:
        raise RuntimeError("小红书主页解析需要 cookie（XHS_COOKIE_FILE 未配置）")
    raise RuntimeError("小红书主页未解析到笔记（cookie 可能已失效，需要在网页端重新登录后更新 cookie）")


def _douyin_pw_cookies() -> List[dict]:
    """读取已登录抖音 cookie（优先 douyin_cookie.txt，其次轻解析 custom_cookies）转为 Playwright cookie 列表。"""
    raw = ""
    fp = os.path.expanduser("~/.hermes/workspace/douyin_cookie.txt")
    if os.path.isfile(fp):
        raw = open(fp, encoding="utf-8").read().strip()
    if "sessionid=" not in raw:
        try:
            cfg = json.load(open("/vol1/@appdata/lite.parser/app_config.json", encoding="utf-8"))
            raw = ((cfg.get("custom_cookies") or {}).get("douyin") or "").strip()
        except Exception:
            raw = ""
    out, seen = [], set()
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append({"name": k, "value": v, "domain": ".douyin.com", "path": "/"})
    return out


_DY_WEB_SALT = "A96D855A08C0A9707F8BEF0D9A527E4E"
_DY_WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
_DY_WEB_BASE_PARAMS = {
    "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web", "pc_client_type": "1",
    "pc_libra_divert": "Windows", "cookie_enabled": "true", "browser_language": "zh-CN",
    "browser_platform": "Win32", "browser_name": "Chrome", "browser_online": "true", "engine_name": "Blink",
    "os_name": "Windows", "os_version": "10", "device_memory": "8", "platform": "PC", "downlink": "10",
    "effective_type": "4g", "round_trip_time": "0", "update_version_code": "170400", "whale_cut_token": "",
    "version_code": "290100", "version_name": "29.1.0", "screen_width": "1707", "screen_height": "1067",
    "browser_version": "142.0.0.0", "engine_version": "142.0.0.0", "cpu_core_num": "32", "support_h265": "1",
    "support_dash": "1", "webid": "7574080345697584675", "locate_item_id": "7576282367263807451",
    "locate_query": "false", "show_live_replay_strategy": "1", "need_time_list": "1", "time_list_query": "0",
    "publish_video_strategy_type": "2", "from_user_page": "1", "msToken": "",
}


def _dy_web_cookie_raw() -> str:
    """读取已登录抖音 cookie 原串（优先 ~/.hermes/workspace/douyin_cookie.txt，其次轻解析 custom_cookies 的 douyin 字段）；去掉换行；没有返回 ""。"""
    import os
    p = os.path.expanduser("~/.hermes/workspace/douyin_cookie.txt")
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                raw = "".join(f.read().splitlines()).strip()
            if raw:
                return raw
    except Exception:
        pass
    try:
        seen = set()
        parts = []
        for c in (_douyin_pw_cookies() or []):
            if not isinstance(c, dict):
                continue
            k = str(c.get("name") or "").strip()
            v = "" if c.get("value") is None else str(c.get("value")).strip()
            if k and k not in seen:
                seen.add(k)
                parts.append(f"{k}={v}")
        if parts:
            return "".join("; ".join(parts).splitlines()).strip()
    except Exception:
        pass
    return ""


def _dy_web_parse_cookie(raw: str) -> dict:
    """解析 Cookie 原串为 {k: v}，同名保留第一个。"""
    cm = {}
    for part in (raw or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k and k not in cm:
                cm[k] = v.strip()
    return cm


def douyin_web_post_http(sec_uid: str, count: int = None, max_cursor: int = 0):
    """纯 HTTP 签名请求 aweme/post → 返回 aweme_list（list[dict]）；失败/被拦截/无 cookie 返回 None。"""
    import time
    import urllib.parse
    import urllib.request

    if not sec_uid:
        return None
    if count is None:
        count = PROFILE_MAX
    cookie = _dy_web_cookie_raw()
    if not cookie:
        return None
    try:
        cm = _dy_web_parse_cookie(cookie)
        uifid = ""
        for name in ("uifid", "uifid_temp", "uifidtemp"):
            for k, v in cm.items():
                if k.lower() == name and v:
                    uifid = v
                    break
            if uifid:
                break
        sv = cm.get("s_v_web_id", "")
        params = dict(_DY_WEB_BASE_PARAMS)
        params.update({
            "sec_user_id": sec_uid,
            "max_cursor": str(max_cursor),
            "count": str(count),
        })
        pairs = list(params.items())
        ts = ""
        if uifid:
            if sv:
                pairs += [("verifyFp", sv), ("fp", sv)]
            ts = str(int(time.time()))
            pairs += [("uifid", uifid), ("timestamp", ts)]
        q = "&".join(
            urllib.parse.quote(str(k), safe="-._~*") + "=" + urllib.parse.quote(str(v), safe="-._~*")
            for k, v in pairs
        )
        headers = {
            "User-Agent": _DY_WEB_UA,
            "Referer": "https://www.douyin.com/user/",
            "Origin": "https://www.douyin.com",
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie,
        }
        if uifid:
            sig = hashlib.md5(f"{uifid}_{ts}_{_DY_WEB_SALT}_{q}".encode("utf-8")).hexdigest()
            q = q + "&x-secsdk-web-signature=" + sig
            headers.update({
                "uifid": uifid,
                "x-secsdk-web-signature": sig,
                "x-secsdk-web-expire": ts,
            })
        url = "https://www.douyin.com/aweme/v1/web/aweme/post/?" + q
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read().decode("utf-8", "ignore")
        if not body or body.strip() == "blocked" or "ArgusSecurityPlugin" in body:
            return None
        data = json.loads(body)
        if not isinstance(data, dict):
            return None
        items = data.get("aweme_list")
        return items if isinstance(items, list) and items else None
    except Exception as e:
        log.warning(f"抖音 aweme/post 纯 HTTP 请求失败: {e}")
        return None


def parse_douyin_profile(url: str) -> List[str]:
    """抖音主页 → 最新 N 条视频 URL。

    抖音 web 端 pure HTTP 走不通（aweme/post 需要 a_bogus 签名 + 匿名请求直接返回空体），
    这里用 Playwright Chromium 真浏览器打开主页，同时监听 aweme/post 响应与读 DOM 视频卡片。
    注意：未登录访客抖音只放出约 8 条作品，所以实际条数常小于 PROFILE_MAX。"""
    PROFILE_META.clear()
    sec_uid = _sec_uid_of(url)
    if not sec_uid:
        raise RuntimeError("抖音主页无法提取 sec_uid")

    # 优先纯 HTTP + 签名（快；失败/被拦再退回 Playwright）
    try:
        _items = douyin_web_post_http(sec_uid, count=PROFILE_MAX)
        if _items:
            _ids: List[str] = []
            for aw in _items:
                aid = str(aw.get("aweme_id") or "").strip()
                if aid.isdigit() and aid not in _ids:
                    _ids.append(aid)
                author = aw.get("author") or {}
                if isinstance(author, dict):
                    if not PROFILE_META.get("name"):
                        nick = str(author.get("nickname") or "").strip()
                        if nick:
                            PROFILE_META["name"] = nick
                    if not PROFILE_META.get("bio"):
                        bio = str(author.get("signature") or "").strip()
                        if bio:
                            PROFILE_META["bio"] = bio
                    if not PROFILE_META.get("avatar"):
                        for av_key in ("avatar_thumb", "avatar_medium", "avatar_larger"):
                            av_obj = author.get(av_key) or {}
                            if isinstance(av_obj, dict):
                                av_url = next((u.strip() for u in (av_obj.get("url_list") or [])
                                               if isinstance(u, str) and u.strip()), "")
                                if av_url:
                                    if av_url.startswith("//"):
                                        av_url = "https:" + av_url
                                    PROFILE_META["avatar"] = av_url
                                    break
            if _ids:
                _ids.sort(key=lambda x: int(x), reverse=True)
                return [f"https://www.douyin.com/video/{i}" for i in _ids[:PROFILE_MAX]]
    except Exception as e:
        log.warning(f"抖音主页纯 HTTP 失败，退回浏览器解析: {e}")

    ids: List[str] = []
    net_ids: List[str] = []   # aweme/post 接口返回的（作者本人作品）

    def _push(aid) -> None:
        a = str(aid or "").strip()
        if a.isdigit() and len(a) >= 15 and a not in ids:
            ids.append(a)

    hrefs, title, body = [], "", ""
    with browser_page() as page:
        _ck = _douyin_pw_cookies()
        if _ck:
            try:
                page.context.add_cookies(_ck)
            except Exception as e:
                log.warning(f"抖音主页注入 cookie 失败: {type(e).__name__}")
        def on_resp(r):
            if "aweme/post" not in r.url:
                return
            try:
                d = json.loads(r.text() or "{}")
            except Exception:
                return
            for aw in (d.get("aweme_list") or []):
                aid = str(aw.get("aweme_id") or "").strip()
                if aid.isdigit() and len(aid) >= 15 and aid not in net_ids:
                    net_ids.append(aid)
                _push(aid)
                author = aw.get("author") or {}
                if isinstance(author, dict):
                    if not PROFILE_META.get("name"):
                        nick = str(author.get("nickname") or "").strip()
                        if nick:
                            PROFILE_META["name"] = nick
                    if not PROFILE_META.get("bio"):
                        bio = str(author.get("signature") or "").strip()
                        if bio:
                            PROFILE_META["bio"] = bio
                    if not PROFILE_META.get("avatar"):
                        for av_key in ("avatar_thumb", "avatar_medium", "avatar_larger"):
                            av_obj = author.get(av_key) or {}
                            if isinstance(av_obj, dict):
                                av_url = next(
                                    (u.strip() for u in (av_obj.get("url_list") or []) if isinstance(u, str) and u.strip()),
                                    "",
                                )
                                if av_url:
                                    if av_url.startswith("//"):
                                        av_url = "https:" + av_url
                                    PROFILE_META["avatar"] = av_url
                                    break

        page.on("response", on_resp)
        # 先访问首页拿 __ac_nonce/__ac_signature，否则直连用户页会被「验证码中间页」拦下
        page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        page.goto(f"https://www.douyin.com/user/{sec_uid}", wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        for _ in range(6):
            if len(ids) >= PROFILE_MAX:
                break
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(1500)
        title = page.title() or ""
        hrefs = page.eval_on_selector_all(
            "a[href*='/video/']", "els=>els.map(e=>e.getAttribute('href'))") or []
        if not ids and not hrefs:
            try:
                body = page.inner_text("body")[:300]
            except Exception:
                pass

    if net_ids:
        # 接口拿到的是作者本人作品；DOM 的 href 会混入推荐/广告视频，丢弃
        ids = list(net_ids)
    else:
        for h in hrefs:
            m = re.search(r"/video/(\d{10,})", h or "")
            if m:
                _push(m.group(1))
    if not ids:
        if "验证" in title or "验证" in body:
            raise RuntimeError("抖音主页解析被风控拦截（验证码页），请稍后重试或换代理节点")
        if "登录" in body:
            raise RuntimeError("抖音主页解析需要登录（页面只给了登录墙）")
        raise RuntimeError(f"抖音主页未解析到视频（{title[:20] or '空白页'}）")
    # aweme_id 是随时间单调递增的雪花 ID，按数值倒序 ≈ 发布时间倒序（最新在前）
    ids.sort(key=lambda x: int(x), reverse=True)
    return [f"https://www.douyin.com/video/{i}" for i in ids[:PROFILE_MAX]]



X_COOKIE_FILE = os.path.expanduser("~/.hermes/workspace/x_cookie.txt")
X_BEARER = ("AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
            "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")


def _x_cookie_header() -> str:
    """读 X 登录 cookie（Netscape cookies.txt 或单行 Cookie 头）→ Cookie 头字符串"""
    try:
        lines = open(X_COOKIE_FILE, encoding="utf-8").read().splitlines()
    except Exception:
        return ""
    if any("\t" in l for l in lines):
        parts = []
        for l in lines:
            l = l.strip()
            if not l or l.startswith("#"):
                continue
            f = l.split("\t")
            if len(f) >= 7 and f[6]:
                parts.append(f"{f[5]}={f[6]}")
        return "; ".join(parts)
    return lines[0].strip() if lines else ""


def parse_x_profile(url: str) -> List[str]:
    """X/Twitter 主页 → 最新 PROFILE_MAX 条（带媒体）推文 URL。
    用登录 cookie 调 X 内部 GraphQL：UserByScreenName（取 user_id）+ UserMedia。"""
    u = (url or "").strip().split("#", 1)[0].split("?", 1)[0]
    m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,30})/?$", u)
    if not m:
        raise RuntimeError("X 主页格式错（需 /username）")
    username = m.group(1)
    ck = _x_cookie_header()
    if not ck:
        raise RuntimeError("缺少 X 登录 cookie（~/.hermes/workspace/x_cookie.txt）")
    ct0 = ""
    for part in ck.split(";"):
        if part.strip().startswith("ct0="):
            ct0 = part.strip().split("=", 1)[1]
            break
    if not ct0:
        raise RuntimeError("X cookie 缺少 ct0（登录态不完整）")
    headers = {
        "authorization": "Bearer " + X_BEARER,
        "x-csrf-token": ct0,
        "x-twitter-active-user": "yes",
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-client-language": "en",
        "user-agent": UA_D,
        "cookie": ck,
        "accept": "*/*",
    }
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))

    def _get(path: str):
        try:
            with opener.open(urllib.request.Request("https://x.com" + path, headers=headers),
                             timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"X GraphQL HTTP {e.code}（cookie 可能失效或触发风控）")

    v1 = urllib.parse.quote(json.dumps({"screen_name": username, "withGrokTranslatedBio": False}))
    d1 = _get("/i/api/graphql/AMIBMjtxEEATh4z8V9GtRg/UserByScreenName?variables=" + v1)
    user = ((d1.get("data") or {}).get("user") or {}).get("result") or {}
    uid = user.get("rest_id")
    if not uid:
        raise RuntimeError("X 主页解析失败（用户不存在或 cookie 失效）")

    v2 = urllib.parse.quote(json.dumps({
        "userId": uid, "count": max(20, PROFILE_MAX),
        "includePromotedContent": False, "withClientEventToken": False,
        "withBirdwatchNotes": False, "withVoice": True, "withV2Timeline": True,
    }))
    d2 = _get("/i/api/graphql/jCRhbOzdgOHp6u9H4g2tEg/UserMedia?variables=" + v2)

    ids = []

    def _walk(o):
        if isinstance(o, dict):
            if o.get("__typename") == "Tweet" and o.get("rest_id"):
                ids.append(str(o["rest_id"]))
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)

    _walk(d2.get("data") or {})
    out = []
    seen = set()
    for i in ids:
        if i in seen:
            continue
        seen.add(i)
        out.append(f"https://x.com/{username}/status/{i}")
    if not out:
        raise RuntimeError("X 主页没有带媒体的推文（或 cookie 失效）")
    return out[:PROFILE_MAX]

# 主页解析分发
PROFILE_PARSERS = {
    "tiktok": parse_tiktok_profile,
    "weibo": parse_weibo_profile,
    "xiaohongshu": parse_xhs_profile,
    "douyin": parse_douyin_profile,
    "x": parse_x_profile,
}


def detect_profile_platform(url: str) -> str:
    """判断主页 URL 属于哪个平台"""
    if _sec_uid_of(url):
        return "douyin"
    if _xhs_uid_of(url):
        return "xiaohongshu"
    if "tiktok.com/@" in url:
        return "tiktok"
    if "weibo.com" in url or "m.weibo.cn/profile" in url:
        return "weibo"
    if "douyin.com/user/" in url:
        return "douyin"
    if "x.com/" in url or "twitter.com/" in url:
        return "x"
    return ""


def process_profile(item):
    """处理主页任务：解析主页 → 拿单条 URL 列表 → 去重 → 加入队列"""
    raw = (item.get("url") or "").strip()
    try:
        url = canonical_profile_url(raw)   # 短链/share 页统一成标准主页地址
    except Exception:
        url = raw
    platform = detect_profile_platform(url)
    if not platform:
        item["status"] = "failed"
        item["message"] = "无法识别主页平台"
        return
    parser = PROFILE_PARSERS.get(platform)
    if not parser:
        item["status"] = "failed"
        item["message"] = f"不支持 {platform} 主页解析"
        return
    try:
        from queue_manager import add_sub_tasks
        from db import get_item_by_url
        urls = parser(url)[:PROFILE_MAX]   # 各平台统一上限：最新 20 条
        # 去重：库里有（按作品 ID 查，跨短链/换 token 都算重）或队列里已有
        filtered = []
        for u in urls:
            iid = _item_id_of(u)
            if iid and _already_ingested(iid):
                continue
            if get_item_by_url(u):
                continue
            filtered.append(u)
        added = add_sub_tasks(item["id"], filtered, platform)
        item["url"] = url
        item["status"] = "done"
        item["title"] = f"主页展开 {platform}"
        item["message"] = f"解析 {len(urls)} 条，去重后 {len(filtered)} 条已加入队列，新增 {added} 条"
        log.info(f"主页展开 [{platform}] {url}: {len(urls)} 条 → 加入 {added} 条")
    except Exception as e:
        item["status"] = "failed"
        item["message"] = f"主页解析失败: {str(e)[:120]}"
        log.error(f"主页解析失败 [{platform}] {url}: {e}")


_BROWSER_AUDIO_OK = {"aac", "mp3", "opus", "vorbis"}


def ensure_browser_audio(rel):
    """下载后自检音轨：不是浏览器兼容格式（如 PCM/sowt）就只把音频转成 AAC，视频原样复制。失败不阻断入库。"""
    d = os.path.join(MEDIA, rel)
    if not os.path.isdir(d):
        return
    for fn in os.listdir(d):
        if fn.startswith("_") or not fn.lower().endswith((".mp4", ".mov", ".m4v")):
            continue
        p = os.path.join(d, fn)
        tmp = None
        try:
            pr = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "stream=codec_type,codec_name:format=duration", "-of", "json", p],
                                capture_output=True, timeout=30)
            info = json.loads((pr.stdout or b"{}").decode("utf-8", "ignore"))
            audios = [x for x in info.get("streams", []) if x.get("codec_type") == "audio"]
            if not audios or all((x.get("codec_name") or "").lower() in _BROWSER_AUDIO_OK for x in audios):
                continue
            odur = float((info.get("format") or {}).get("duration") or 0)
            ext = os.path.splitext(p)[1]
            tmp = p[:-len(ext)] + ".aacfix" + ext
            r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", p, "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                                "-ar", "48000", "-ac", "2", "-movflags", "+faststart", tmp], capture_output=True, timeout=1800)
            if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 1024:
                raise RuntimeError((r.stderr or b"")[-120:].decode("utf-8", "ignore"))
            p2 = json.loads(subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "json", tmp],
                                           capture_output=True, timeout=30).stdout or b"{}")
            ndur = float((p2.get("format") or {}).get("duration") or 0)
            if odur and abs(ndur - odur) > 1.0:
                raise RuntimeError(f"转码后时长不符 {ndur:.2f} vs {odur:.2f}")
            os.replace(tmp, p)
            log.info(f"🔊 音轨已转 AAC（原 {audios[0].get('codec_name')}）: {fn}")
        except Exception as e:
            log.warning(f"音轨自检/转码失败（保留原文件）: {fn}: {e}")
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass


def ingest(rel, title, url, platform, author=None, avatar=None, src_tag=None):
    """调用 ingest.py 入库（src_tag 仅用于调用方语义，ingest.py 没有该参数）"""
    args = [PY, INGEST, f"--platform={platform}", f"--url={url}", f"--path={rel}", f"--title={title}"]
    if author and author != "未知作者":
        args.append(f"--author={author}")
    if avatar:
        args.append(f"--avatar={avatar}")
    if platform == "小红书" and src_tag:
        args.append(f"--src-tag={src_tag}")
    r = subprocess.run(args, capture_output=True, timeout=60)
    out = (r.stdout or b"").decode("utf-8", "ignore")
    err = (r.stderr or b"").decode("utf-8", "ignore")
    if "DUP " in out or "已收藏过" in out or "内容重复" in out or "跳过" in out:
        # 重复内容：文件移到回收目录，绝不 rm（用户要求可回溯）
        d = os.path.join(MEDIA, rel)
        referenced = False
        try:
            from db import is_path_referenced
            referenced = is_path_referenced(rel)
        except Exception:
            referenced = True
        if os.path.isdir(d) and not referenced:
            dst = trash_duplicate(d, platform, tag="dup")
            if dst:
                log.info(f"♻️ 重复目录已移入回收站: {dst}")
        return False
    if r.returncode != 0:
        raise RuntimeError(f"入库失败({r.returncode}): {(err or out).strip()[:150]}")
    return True


SCAN_EVERY = int(os.environ.get("WM_SCAN_EVERY", "20"))
WM_SCAN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wm_scan.py")


def bump_scan_counter():
    """水印检测仅由每日定时任务触发，不再随每批入库触发。"""
    return


import errno
import http.client
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
from collections import namedtuple

MAX_AUTO_RETRIES = 2

FAIL_TRANSIENT_TIMEOUT = "transient_timeout"
FAIL_TRANSIENT_DISCONNECT = "transient_disconnect"
FAIL_TRANSIENT_5XX = "transient_5xx"
FAIL_DIR_CONFLICT = "dir_conflict"
FAIL_IDENTITY_UNKNOWN = "identity_unknown"
FAIL_MEDIA_MISSING = "media_missing_or_unverified"
FAIL_PERMISSION_DISK = "permission_or_disk"
FAIL_LOGIN_RISK = "login_or_risk"
FAIL_POST_DOWNLOAD = "post_download_landed"
FAIL_POST_INGEST = "post_ingest"
FAIL_XHS_COOLDOWN = "xhs_cooldown"
FAIL_XHS_FATAL = "xhs_fatal"
FAIL_UNKNOWN = "unknown"

FailureDecision = namedtuple(
    "FailureDecision",
    ("category", "retryable", "failed_message", "http_status"),
)

_FS_CONFLICT_ERRNOS = frozenset(
    err for err in (
        getattr(errno, "EEXIST", None),
        getattr(errno, "ENOTEMPTY", None),
    )
    if err is not None
)

_FS_PERMISSION_DISK_ERRNOS = frozenset(
    err for err in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EROFS", None),
        getattr(errno, "ENOSPC", None),
        getattr(errno, "EDQUOT", None),
        getattr(errno, "EIO", None),
        getattr(errno, "EFBIG", None),
        getattr(errno, "ENAMETOOLONG", None),
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENFILE", None),
    )
    if err is not None
)

_TRANSIENT_TIMEOUT_ERRNOS = frozenset(
    err for err in (getattr(errno, "ETIMEDOUT", None),)
    if err is not None
)

_TRANSIENT_DISCONNECT_ERRNOS = frozenset(
    err for err in (
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "EPIPE", None),
        getattr(errno, "ECONNREFUSED", None),
        getattr(errno, "ENETRESET", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ESHUTDOWN", None),
        getattr(socket, "EAI_AGAIN", None),
    )
    if err is not None
)

_RE_FULL_URL = re.compile(
    r"(?i)\b(?:https?|wss?|ftp|socks[45]h?)://[^\s'\"<>\]\)）}，。；,;]+"
)
_RE_PROTO_REL_URL = re.compile(
    r"(?<![:\w])//[\w.-]+\.[a-zA-Z]{2,}(?::\d+)?(?:/[^\s'\"<>\]\)）}，。；,;]*)?"
)
_RE_BARE_DOMAIN_URL = re.compile(
    r"(?i)\b(?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"\.(?:com|cn|net|org|io|co|me|tv|cc|app|xyz|top|live|gg|link)"
    r"(?::\d+)?(?:/[^\s'\"<>\]\)）}，。；,;]*)?"
)
_RE_IP_PORT_PATH = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}:\d+(?:/[^\s'\"<>\]\)）}，。；,;]*)?"
)
_RE_AUTH_HEADER = re.compile(
    r"(?i)['\"]?(?:proxy-)?authorization['\"]?\s*[:=]\s*"
    r"['\"]?(?:(?:bearer|basic|token|digest)\s+)?[^\s,;'\"\]\)\}]+['\"]?"
)
_RE_COOKIE_HEADER = re.compile(
    r"(?i)['\"]?(?:set-)?cookies?['\"]?\s*[:=]\s*"
    r"(?:'[^']*'|\"[^\"]*\"|[^\r\n\"'\[\]\)\}]+)"
)
_RE_SECRET_KV = re.compile(
    r"(?i)(?<![A-Za-z0-9_])['\"]?"
    r"(?:sessionid|session_id|web_session|xsec_token|xsec_source|"
    r"csrftoken|csrf_token|csrf|xsrf[-_]?token|auth_token|ct0|"
    r"ds_user_id|ttwid|mstoken|s_v_web_id|passport_csrf_token|"
    r"access_token|refresh_token|id_token|api[-_]?key|"
    r"secret(?:_key)?|app[-_]?secret|client[-_]?secret|"
    r"password|passwd|pwd|token|sig|signature|sign|credential|auth)"
    r"['\"]?\s*[:=]\s*(?:'[^']*'|\"[^\"]*\"|[^\s&;,\"'\]\)\}]+)"
)
_RE_WEIBO_SUB = re.compile(
    r"(?<![A-Za-z0-9_])['\"]?SUBP?['\"]?\s*[:=]\s*"
    r"(?:'[^']*'|\"[^\"]*\"|[^\s&;,\"'\]\)\}]+)"
)
_RE_BEARER_BASIC = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"
)
_RE_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]{4,})?"
)
_RE_API_KEY_PREFIX = re.compile(
    r"\b(?:sk|pk|ghp|gho|xoxb|xoxp)-[A-Za-z0-9_-]{8,}\b"
)
_RE_USERINFO = re.compile(
    r"\b[A-Za-z0-9._%+-]+:[^\s@/'\"]+@[A-Za-z0-9._-]+"
)
_RE_QUERY_STRING = re.compile(
    r"\?[A-Za-z0-9_.-]+=[^\s'\"<>\]\)\}]+(?:&[A-Za-z0-9_.-]+=[^\s'\"<>\]\)\}]+)*"
)
_RE_WHITESPACE = re.compile(r"\s+")

_RE_HTTP_STATUS_LIST = (
    re.compile(
        r"(?i)\bhttp(?:/\d(?:\.\d)?)?\s*(?:error|status|code)?\s*[:=]?\s*([45]\d{2})\b"
    ),
    re.compile(
        r"(?i)(?:\b(?:http_status|status_code|status)\b|状态码|返回码|响应码)\s*[:=：]?\s*([45]\d{2})\b"
    ),
    re.compile(r"(?:接口|服务端|服务器)\s*(?:返回|报错|错误)?\s*([45]\d{2})\b"),
    re.compile(
        r"(?i)\b(400\s+bad\s+request|401\s+unauthorized|403\s+forbidden|"
        r"404\s+not\s+found|407\s+proxy\s+authentication|"
        r"410\s+gone|429\s+too\s+many\s+requests|"
        r"500\s+internal\s+server\s+error|502\s+bad\s+gateway|"
        r"503\s+service\s+unavailable|504\s+gateway\s+time[\s-]?out|"
        r"[45]\d{2}\s+(?:client|server)\s+error)\b"
    ),
)

_DIR_CONFLICT_KEYWORDS = (
    "旧目录",
    "目录冲突",
    "目录已存在",
    "目标目录已存在",
    "同名目录",
    "文件夹已存在",
    "已有旧目录",
    "目录非空",
    "保存目录已存在",
    "输出目录冲突",
    "directory already exists",
    "dir already exists",
    "dir conflict",
    "directory conflict",
    "folder already exists",
    "target directory exists",
    "destination already exists",
    "directory not empty",
)

_IDENTITY_UNKNOWN_KEYWORDS = (
    "身份不明",
    "身份无法识别",
    "无法确认身份",
    "无法识别身份",
    "作者不明",
    "作者身份不明",
    "作者信息缺失",
    "无法识别作者",
    "无法解析作者",
    "未获取到作者",
    "归属不明",
    "无法确定归属",
    "作者id缺失",
    "uid缺失",
    "sec_uid缺失",
    "作品id缺失",
    "笔记id缺失",
    "无法识别作品id",
    "无法识别帖子id",
    "unknown identity",
    "identity unknown",
    "cannot resolve identity",
    "cannot identify author",
    "unknown author",
    "unidentified author",
    "missing author",
    "missing uid",
    "missing user id",
    "ambiguous identity",
)

_MEDIA_MISSING_KEYWORDS = (
    "图片缺失",
    "缺图",
    "少图",
    "无图片",
    "未获取到图片",
    "未找到图片",
    "图片不完整",
    "图片下载不完整",
    "图片数量不足",
    "图片数量不匹配",
    "原图缺失",
    "封面缺失",
    "媒体缺失",
    "素材缺失",
    "无有效图片",
    "未解析到图片",
    "来源无法核实",
    "无法核实来源",
    "来源未核实",
    "来源不明",
    "来源不可信",
    "来源校验失败",
    "无法验证来源",
    "来源不匹配",
    "溯源失败",
    "出处无法核实",
    "无法确认来源",
    "missing image",
    "image missing",
    "images missing",
    "no images found",
    "no image found",
    "incomplete images",
    "missing media",
    "source unverifiable",
    "unverified source",
    "cannot verify source",
    "unable to verify source",
    "source verification failed",
    "source mismatch",
    "unverifiable origin",
)

_PERMISSION_DISK_KEYWORDS = (
    "permission denied",
    "operation not permitted",
    "read-only file system",
    "readonly file system",
    "no space left on device",
    "no space left",
    "disk full",
    "not enough space",
    "disk quota exceeded",
    "input/output error",
    "权限不足",
    "无写入权限",
    "没有写入权限",
    "无权限写入",
    "目录权限",
    "只读文件系统",
    "不可写",
    "磁盘空间不足",
    "磁盘已满",
    "空间不足",
    "存储空间不足",
    "磁盘错误",
    "磁盘读写",
    "写入磁盘失败",
    "配额已满",
)

_PERMISSION_NON_HTTP_KEYWORDS = (
    "access is denied",
    "拒绝访问",
    "无权限",
)

_LOGIN_RISK_KEYWORDS = (
    "需要登录",
    "请登录",
    "未登录",
    "登录失效",
    "登录过期",
    "重新登录",
    "登陆失效",
    "登陆过期",
    "扫码登录",
    "会话过期",
    "鉴权失败",
    "认证失败",
    "缺少cookie",
    "缺cookie",
    "无cookie",
    "cookie失效",
    "cookie过期",
    "cookie无效",
    "风控",
    "人机验证",
    "滑块验证",
    "滑块",
    "验证码",
    "安全验证",
    "异常访问",
    "访问受限",
    "频控",
    "限流",
    "请求过于频繁",
    "账号受限",
    "账号异常",
    "封禁",
    "反爬",
    "拦截",
    "not logged in",
    "logged out",
    "login required",
    "please login",
    "sign in required",
    "authentication failed",
    "auth required",
    "unauthorized",
    "forbidden",
    "proxy authentication required",
    "cookie expired",
    "missing cookie",
    "no cookie",
    "invalid cookie",
    "session expired",
    "token expired",
    "invalid token",
    "invalid credential",
    "captcha",
    "verify you are human",
    "human verification",
    "risk control",
    "risk blocked",
    "anti-bot",
    "antibot",
    "waf",
    "challenge required",
    "checkpoint",
    "rate limit",
    "rate-limit",
    "too many requests",
    "account suspended",
)

_LANDED_OUTPUT_ATTRS = (
    "has_landed_output",
    "landed",
    "partial_files",
    "saved_path",
    "output_path",
    "landed_path",
)

_LANDED_OUTPUT_KEYWORDS = (
    "已有落盘",
    "已落盘",
    "落盘后",
    "部分已落盘",
    "已写入磁盘",
    "已保存部分文件",
    "部分文件已下载",
    "部分文件已写入",
    "开始入库",
    "入库失败",
    "入库异常",
    "already saved",
    "files already written",
    "partially downloaded",
    "partial files written",
    "ingest failed",
    "ingest error",
)

_SSL_CERT_ERROR_KEYWORDS = (
    "certificate verify failed",
    "sslcertverificationerror",
    "self signed certificate",
    "self-signed certificate",
    "certificate has expired",
    "hostname mismatch",
    "wrong version number",
)

_LOCAL_LOCK_TIMEOUT_KEYWORDS = (
    "文件锁超时",
    "队列文件锁",
    "database is locked",
    "lock timeout",
    "acquire lock",
)

_TRANSIENT_TIMEOUT_CLASS_NAMES = frozenset(
    (
        "ReadTimeout",
        "ConnectTimeout",
        "ReadTimeoutError",
        "ConnectTimeoutError",
        "TimeoutException",
        "PoolTimeout",
        "WriteTimeout",
        "ServerTimeoutError",
        "Timeout",
    )
)

_TRANSIENT_TIMEOUT_KEYWORDS = (
    "read timed out",
    "connect timed out",
    "connection timed out",
    "socket timeout",
    "socket timed out",
    "network timeout",
    "request timed out",
    "request timeout",
    "http timeout",
    "operation timed out",
    "handshake operation timed out",
    "the read operation timed out",
    "etimedout",
    "curl: (28)",
    "网络超时",
    "连接超时",
    "请求超时",
    "读取超时",
    "响应超时",
    "下载超时",
    "网关超时",
)

_TRANSIENT_DISCONNECT_CLASS_NAMES = frozenset(
    (
        "RemoteDisconnected",
        "IncompleteRead",
        "RemoteProtocolError",
        "ServerDisconnectedError",
        "ClientConnectorError",
        "ClientPayloadError",
        "ChunkedEncodingError",
        "ProtocolError",
        "ConnectError",
        "ReadError",
        "WriteError",
        "NewConnectionError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "ConnectionRefusedError",
        "SSLEOFError",
    )
)

_TRANSIENT_DISCONNECT_KEYWORDS = (
    "connection reset",
    "connection aborted",
    "connection broken",
    "connection closed",
    "connection dropped",
    "connection refused",
    "connection prematurely closed",
    "remote end closed connection",
    "remotedisconnected",
    "incomplete read",
    "incompleteread",
    "broken pipe",
    "unexpected eof",
    "eof occurred in violation of protocol",
    "server disconnected",
    "network is unreachable",
    "host is unreachable",
    "temporary failure in name resolution",
    "chunkedencodingerror",
    "econnreset",
    "econnaborted",
    "econnrefused",
    "curl: (52)",
    "curl: (56)",
    "curl: (18)",
    "curl: (7)",
    "连接重置",
    "连接被重置",
    "连接断开",
    "网络断开",
    "网络断连",
    "断连",
    "连接中断",
    "网络中断",
    "远程主机强迫关闭",
    "对端关闭",
    "远端关闭",
    "连接意外关闭",
    "连接被关闭",
    "服务器断开",
    "网络连接失败",
    "临时断连",
)


def _get_retries(item):
    raw = item.get("retries")
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _platform_label(url):
    u = (url or "").lower()
    if "douyin" in u or "iesdouyin" in u:
        return "抖音"
    if "xhslink" in u or "xiaohongshu" in u:
        return "小红书"
    if "x.com" in u or "twitter.com" in u:
        return "X"
    if "weibo.com" in u or "m.weibo.cn" in u or "t.cn" in u:
        return "微博"
    if "tiktok.com" in u:
        return "TikTok"
    if "instagram.com" in u:
        return "Instagram"
    return "未知平台"


def _safe_task_ref(item, url):
    label = _platform_label(url)
    item_id = item.get("id")
    if item_id is not None:
        return f"{label}任务#{item_id}"
    return f"{label}任务"


def _strip_urls(text):
    if not text:
        return ""
    out = _RE_FULL_URL.sub("[已脱敏链接]", text)
    out = _RE_PROTO_REL_URL.sub("[已脱敏链接]", out)
    out = _RE_BARE_DOMAIN_URL.sub("[已脱敏链接]", out)
    out = _RE_IP_PORT_PATH.sub("[已脱敏链接]", out)
    return out


def _sanitize_error_text(err, max_len=160):
    text = str(err) if err is not None else ""
    if not text:
        return ""
    out = _strip_urls(text)
    out = _RE_AUTH_HEADER.sub("[已脱敏凭据]", out)
    out = _RE_COOKIE_HEADER.sub("[已脱敏凭据]", out)
    out = _RE_SECRET_KV.sub("[已脱敏凭据]", out)
    out = _RE_WEIBO_SUB.sub("[已脱敏凭据]", out)
    out = _RE_BEARER_BASIC.sub("[已脱敏凭据]", out)
    out = _RE_JWT.sub("[已脱敏凭据]", out)
    out = _RE_API_KEY_PREFIX.sub("[已脱敏凭据]", out)
    out = _RE_USERINFO.sub("[已脱敏凭据]", out)
    out = _RE_QUERY_STRING.sub("[已脱敏参数]", out)
    out = _RE_WHITESPACE.sub(" ", out).strip()
    if max_len and len(out) > max_len:
        return out[:max_len]
    return out


def _iter_exception_chain(exc, limit=16):
    chain = []
    seen = set()
    queue = [exc]
    while queue and len(chain) < limit:
        cur = queue.pop(0)
        if not isinstance(cur, BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))
        chain.append(cur)
        for attr in ("__cause__", "__context__", "reason"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException) and id(nxt) not in seen:
                queue.append(nxt)
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException) and id(arg) not in seen:
                queue.append(arg)
    return chain


def _mro_class_names(exc):
    return {cls.__name__ for cls in type(exc).__mro__}


def _extract_errnos(chain):
    errnos = set()
    for e in chain:
        if isinstance(e, OSError):
            val = getattr(e, "errno", None)
            if isinstance(val, int) and not isinstance(val, bool):
                errnos.add(val)
    return errnos


def _valid_http_code(val):
    return isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599


def _extract_http_status(chain, clean_text):
    for e in chain:
        resp = getattr(e, "response", None)
        if resp is not None:
            for attr in ("status_code", "status"):
                code = getattr(resp, attr, None)
                if _valid_http_code(code):
                    return code
        for attr in ("http_status", "status_code"):
            code = getattr(e, attr, None)
            if _valid_http_code(code):
                return code
        if isinstance(e, urllib.error.HTTPError) and _valid_http_code(getattr(e, "code", None)):
            return e.code
        cls_name = type(e).__name__.lower()
        if "http" in cls_name or "response" in cls_name:
            for attr in ("status", "code"):
                code = getattr(e, attr, None)
                if _valid_http_code(code):
                    return code
    matched = []
    for pat in _RE_HTTP_STATUS_LIST:
        for m in pat.finditer(clean_text):
            try:
                code = int(m.group(1)[:3])
            except (TypeError, ValueError):
                continue
            if 400 <= code <= 599:
                matched.append(code)
    for code in matched:
        if code in (401, 403, 407, 429):
            return code
    if matched:
        return matched[0]
    return None


def _exception_has_landed_attr(chain):
    for e in chain:
        for attr in _LANDED_OUTPUT_ATTRS:
            if getattr(e, attr, None):
                return True
    return False


def _exception_indicates_landed_output(chain, lower_text):
    if _exception_has_landed_attr(chain):
        return True
    return any(kw in lower_text for kw in _LANDED_OUTPUT_KEYWORDS)


def _is_dir_conflict(chain, errnos, lower_text):
    if any(isinstance(e, FileExistsError) for e in chain):
        return True
    if errnos & _FS_CONFLICT_ERRNOS:
        return True
    return any(kw in lower_text for kw in _DIR_CONFLICT_KEYWORDS)


def _is_identity_unknown(class_names, lower_text):
    for name in class_names:
        lname = name.lower()
        if "identityunknown" in lname or "unknownidentity" in lname or "authorunknown" in lname or "unknownauthor" in lname:
            return True
    return any(kw in lower_text for kw in _IDENTITY_UNKNOWN_KEYWORDS)


def _is_media_missing_or_unverified(class_names, lower_text):
    for name in class_names:
        lname = name.lower()
        if "missingimage" in lname or "imagemissing" in lname or "unverifiedsource" in lname or "sourceverify" in lname:
            return True
    return any(kw in lower_text for kw in _MEDIA_MISSING_KEYWORDS)


def _is_permission_or_disk(chain, errnos, lower_text, http_status):
    if any(isinstance(e, PermissionError) for e in chain):
        return True
    if errnos & _FS_PERMISSION_DISK_ERRNOS:
        return True
    if any(kw in lower_text for kw in _PERMISSION_DISK_KEYWORDS):
        return True
    if http_status not in (401, 403, 407, 429):
        if any(kw in lower_text for kw in _PERMISSION_NON_HTTP_KEYWORDS):
            return True
    return False


def _is_login_or_risk(chain, class_names, lower_text, http_status, ig_no_cookie_cls):
    if ig_no_cookie_cls is not None and any(isinstance(e, ig_no_cookie_cls) for e in chain):
        return True
    if "IGNoCookie" in class_names:
        return True
    if http_status in (401, 403, 407, 429):
        return True
    return any(kw in lower_text for kw in _LOGIN_RISK_KEYWORDS)


def _classify_transient_network(chain, class_names, errnos, lower_text, http_status):
    if http_status is not None and 400 <= http_status < 500:
        return None
    if (
        any(isinstance(e, ssl.SSLCertVerificationError) for e in chain)
        or "SSLCertVerificationError" in class_names
        or any(kw in lower_text for kw in _SSL_CERT_ERROR_KEYWORDS)
    ):
        return None
    if any(kw in lower_text for kw in _LOCAL_LOCK_TIMEOUT_KEYWORDS):
        return None

    if http_status is not None and 500 <= http_status <= 599:
        return FailureDecision(FAIL_TRANSIENT_5XX, True, "", http_status)

    if (
        any(isinstance(e, (TimeoutError, socket.timeout)) for e in chain)
        or bool(errnos & _TRANSIENT_TIMEOUT_ERRNOS)
        or bool(class_names & _TRANSIENT_TIMEOUT_CLASS_NAMES)
        or any(kw in lower_text for kw in _TRANSIENT_TIMEOUT_KEYWORDS)
    ):
        return FailureDecision(FAIL_TRANSIENT_TIMEOUT, True, "", http_status)

    has_conn_class = (
        "ConnectionError" in class_names
        and ("SSLError" not in class_names or "SSLEOFError" in class_names or "eof" in lower_text)
    )
    if (
        any(
            isinstance(
                e,
                (
                    ConnectionError,
                    http.client.RemoteDisconnected,
                    http.client.IncompleteRead,
                    http.client.BadStatusLine,
                    http.client.CannotSendRequest,
                    http.client.ResponseNotReady,
                    ssl.SSLEOFError,
                ),
            )
            for e in chain
        )
        or bool(errnos & _TRANSIENT_DISCONNECT_ERRNOS)
        or bool(class_names & _TRANSIENT_DISCONNECT_CLASS_NAMES)
        or has_conn_class
        or any(kw in lower_text for kw in _TRANSIENT_DISCONNECT_KEYWORDS)
    ):
        return FailureDecision(FAIL_TRANSIENT_DISCONNECT, True, "", http_status)

    return None


def classify_failure(
    exc,
    stage="download",
    landed_path=None,
    ig_no_cookie_cls=None,
    xhs_fatal_cls=None,
):
    """对异常做失败分类：仅明确临时网络超时/断连/5xx在落盘入库前可自动重试。"""
    chain = _iter_exception_chain(exc)
    raw_text = " | ".join(str(e) for e in chain if str(e))
    clean_text = _strip_urls(raw_text)
    lower_text = clean_text.lower()
    errnos = _extract_errnos(chain)
    http_status = _extract_http_status(chain, clean_text)
    class_names = set()
    for e in chain:
        class_names.update(_mro_class_names(e))

    if stage in ("ingest", "post_ingest"):
        if _is_permission_or_disk(chain, errnos, lower_text, http_status):
            msg = "已进入入库阶段遇到权限或磁盘异常，已停止自动重下；下一步：请检查目录写权限与磁盘空间，核对落盘与库内记录后再处理"
        else:
            msg = "已进入入库阶段发生异常，已停止自动重下；下一步：请核对落盘目录与库内记录后再处理"
        return FailureDecision(FAIL_POST_INGEST, False, msg, http_status)

    if stage == "post_download" or bool(landed_path) or _exception_has_landed_attr(chain):
        if _is_permission_or_disk(chain, errnos, lower_text, http_status):
            msg = "已有落盘结果后遇到权限或磁盘异常，已停止自动重下；下一步：请检查目录写权限与磁盘空间，核对落盘文件后再手动重试"
        else:
            msg = "已有落盘结果后发生异常，已停止自动重下；下一步：请检查已落盘文件与目录状态后再手动重试"
        return FailureDecision(FAIL_POST_DOWNLOAD, False, msg, http_status)

    if _is_dir_conflict(chain, errnos, lower_text):
        return FailureDecision(
            FAIL_DIR_CONFLICT,
            False,
            "旧目录冲突，已停止自动重下；下一步：请检查并清理或重命名旧目录后再手动重试",
            http_status,
        )

    if _is_identity_unknown(class_names, lower_text):
        return FailureDecision(
            FAIL_IDENTITY_UNKNOWN,
            False,
            "作者或内容身份不明，已停止自动重下；下一步：请核对原链接与作者信息后再手动重试",
            http_status,
        )

    if _is_media_missing_or_unverified(class_names, lower_text):
        return FailureDecision(
            FAIL_MEDIA_MISSING,
            False,
            "图片缺失或来源无法核实，已停止自动重下；下一步：请核实原帖图片完整且来源有效后再手动重试",
            http_status,
        )

    if _is_permission_or_disk(chain, errnos, lower_text, http_status):
        return FailureDecision(
            FAIL_PERMISSION_DISK,
            False,
            "本地权限或磁盘异常，已停止自动重下；下一步：请检查目录写权限与磁盘空间后再手动重试",
            http_status,
        )

    if _is_login_or_risk(chain, class_names, lower_text, http_status, ig_no_cookie_cls):
        is_ig_no_cookie = (
            (ig_no_cookie_cls is not None and any(isinstance(e, ig_no_cookie_cls) for e in chain))
            or "IGNoCookie" in class_names
        )
        if is_ig_no_cookie:
            msg = "缺少Instagram登录凭据，已停止自动重下；下一步：请配置有效Cookie后再手动重试"
        else:
            msg = "登录态失效或触发平台风控，已停止自动重下；下一步：请更新平台登录态/Cookie或完成验证后再手动重试"
        return FailureDecision(FAIL_LOGIN_RISK, False, msg, http_status)

    if _exception_indicates_landed_output(chain, lower_text):
        return FailureDecision(
            FAIL_POST_DOWNLOAD,
            False,
            "已有落盘结果后发生异常，已停止自动重下；下一步：请检查已落盘文件与目录状态后再手动重试",
            http_status,
        )

    if xhs_fatal_cls is not None and any(isinstance(e, xhs_fatal_cls) for e in chain):
        return FailureDecision(
            FAIL_XHS_FATAL,
            False,
            "小红书确定性失败，已停止自动重下；下一步：请确认原帖有效且登录态正常后再手动重试",
            http_status,
        )

    transient = _classify_transient_network(chain, class_names, errnos, lower_text, http_status)
    if transient is not None:
        return transient

    _detail = re.sub(r"\s+", " ", clean_text or "").strip()[:70]
    _msg = ("下载失败：" + _detail) if _detail else "发生未知异常，已停止自动重下；下一步：请查看脱敏日志定位原因后再手动重试"
    return FailureDecision(
        FAIL_UNKNOWN,
        False,
        _msg,
        http_status,
    )


def _format_retry_message(decision, next_retries, max_retries):
    if decision.category == FAIL_TRANSIENT_5XX:
        if decision.http_status:
            return f"远端服务临时异常(HTTP {decision.http_status})，自动重试中({next_retries}/{max_retries})"
        return f"远端服务5xx临时异常，自动重试中({next_retries}/{max_retries})"
    if decision.category == FAIL_TRANSIENT_DISCONNECT:
        return f"临时网络断连，自动重试中({next_retries}/{max_retries})"
    return f"临时网络超时，自动重试中({next_retries}/{max_retries})"


def _format_exhausted_message(decision, retries):
    if decision.category == FAIL_TRANSIENT_5XX:
        if decision.http_status:
            return (
                f"远端服务临时异常(HTTP {decision.http_status}，已重试{retries}次)，"
                "已停止自动重试；下一步：请待目标站点恢复后再手动重试"
            )
        return f"远端服务5xx临时异常(已重试{retries}次)，已停止自动重试；下一步：请待目标站点恢复后再手动重试"
    if decision.category == FAIL_TRANSIENT_DISCONNECT:
        return f"临时网络断连(已重试{retries}次)，已停止自动重试；下一步：请检查网络连接后再手动重试"
    return f"临时网络超时(已重试{retries}次)，已停止自动重试；下一步：请检查网络或代理后再手动重试"


def _handle_xhs_cooldown(item, url, exc):
    _xhs_trip_cooldown()
    item["retries"] = _get_retries(item)
    item["status"] = "pending"
    item["message"] = "小红书风控冷却30分钟，冷却后自动重试；若持续触发请检查登录态"
    log.warning(
        f"小红书风控冷却 [{_safe_task_ref(item, url)}]: {_sanitize_error_text(exc)}"
    )


def _apply_failure(
    item,
    url,
    exc,
    stage="download",
    landed_path=None,
    ig_no_cookie_cls=None,
    xhs_fatal_cls=None,
):
    decision = classify_failure(
        exc,
        stage=stage,
        landed_path=landed_path,
        ig_no_cookie_cls=ig_no_cookie_cls,
        xhs_fatal_cls=xhs_fatal_cls,
    )
    retries = _get_retries(item)
    safe_ref = _safe_task_ref(item, url)
    safe_err = _sanitize_error_text(exc)
    is_xhs_fatal = xhs_fatal_cls is not None and isinstance(exc, xhs_fatal_cls)

    # 限制在现有重试次数上限(MAX_AUTO_RETRIES=2)内，仅临时网络超时/断连/5xx自动重试
    if decision.retryable and retries < MAX_AUTO_RETRIES:
        next_retries = retries + 1
        item["retries"] = next_retries
        item["status"] = "pending"  # 改回 pending，下次 drain 再试
        item["message"] = _sanitize_error_text(
            _format_retry_message(decision, next_retries, MAX_AUTO_RETRIES),
            max_len=150,
        )
        log.warning(
            f"自动重试 [{safe_ref}] [{decision.category}] "
            f"({next_retries}/{MAX_AUTO_RETRIES}): {safe_err}"
        )
        return

    item["status"] = "failed"
    item["retries"] = max(retries, MAX_AUTO_RETRIES) if is_xhs_fatal else retries
    if decision.retryable:
        raw_msg = _format_exhausted_message(decision, retries)
    else:
        raw_msg = decision.failed_message
    msg = _sanitize_error_text(raw_msg, max_len=150)
    item["message"] = msg
    log.error(
        f"处理失败 [{safe_ref}] [{decision.category}] (已重试{retries}次): {safe_err}"
    )
    # 失败 Bark 通知（使用脱敏标识与提示，避免泄露 URL 和凭据）
    _notify_failure(safe_ref, msg[:100])


_WM_AUTOFIX_LOCK = threading.Lock()
_WM_AUTOFIX_RUN_LOCK = threading.Lock()
_WM_AUTOFIX_ATTEMPTED = set()  # 本进程已触发过自动水印重下的 item_id，避免重复触发


def _wm_giveup_path():
    state_dir = os.environ.get("WM_STATE_DIR") or os.path.expanduser(
        "~/.hermes/shiguangji-wmscan"
    )
    return os.path.join(state_dir, "wm_giveup.json")


def _load_wm_giveup():
    gp = _wm_giveup_path()
    try:
        with open(gp, encoding="utf-8") as f:
            data = json.load(f)
        return set(data) if isinstance(data, list) else set()
    except Exception:
        return set()


def _mark_wm_giveup(item_id):
    gp = _wm_giveup_path()
    try:
        os.makedirs(os.path.dirname(gp), exist_ok=True)
        with _WM_AUTOFIX_LOCK:
            try:
                with open(gp, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, list):
                    data = []
            except Exception:
                data = []
            if item_id not in data:
                data.append(item_id)
                tmp = f"{gp}.{os.getpid()}.{threading.get_ident()}.tmp"
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, gp)
                finally:
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
    except Exception:
        pass


def _run_wm_autofix(item_id, safe_ref):
    """后台执行单条水印原片重下替换；成功静默替换，失败保留原样并 log.warning。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fix_watermark.py")
    with _WM_AUTOFIX_RUN_LOCK:
        try:
            log.info(f"疑似水印，后台自动重下原片 [{safe_ref}] id={item_id}")
            r = subprocess.run(
                [sys.executable, script, "--ids", str(item_id), "--apply"],
                capture_output=True,
                timeout=600,
            )
            out = (
                _decode_output(getattr(r, "stdout", b""))
                + _decode_output(getattr(r, "stderr", b""))
            )
            if "✅ 已替换" in out:
                log.info(f"自动替换原片成功 [{safe_ref}] id={item_id}")
            else:
                _mark_wm_giveup(item_id)
                log.warning(f"自动替换原片未成功（保留原样，已标记） [{safe_ref}] id={item_id}")
        except Exception as e:
            log.warning(
                f"自动替换原片异常 [{safe_ref}] id={item_id}: {_sanitize_error_text(e)}"
            )


def _schedule_wm_autofix(item_id, safe_ref):
    """将疑似水印条目交给后台 daemon 线程重下替换，不阻塞主队列；同条不重复触发。"""
    if not item_id:
        return None
    with _WM_AUTOFIX_LOCK:
        if item_id in _WM_AUTOFIX_ATTEMPTED:
            log.info(f"疑似水印条目已触发过自动重下，跳过重复提交 [{safe_ref}] id={item_id}")
            return None
        if item_id in _load_wm_giveup():
            log.info(f"疑似水印条目已标记放弃，跳过自动重下 [{safe_ref}] id={item_id}")
            return None
        _WM_AUTOFIX_ATTEMPTED.add(item_id)
    t = threading.Thread(
        target=_run_wm_autofix,
        args=(item_id, safe_ref),
        name=f"wm-autofix-{item_id}",
        daemon=True,
    )
    t.start()
    return t


def process_one(item):
    global SRC_TAG
    SRC_TAG = ""
    WARN.clear()
    try:
        from ig_downloader import download_instagram, IGNoCookie
    except Exception:  # 模块缺失不影响其他平台
        download_instagram = None

        class IGNoCookie(RuntimeError):
            pass
    url = (item.get("url") or "").strip()
    if not url.startswith("http"):
        item["status"] = "failed"
        item["retries"] = _get_retries(item)
        item["message"] = "无效链接；下一步：请核对并提交有效链接"
        return
    # 主页任务走单独流程
    if item.get("type") == "profile":
        process_profile(item)
        return
    # 短链可能指向作者主页（不是单条视频）：展开后分流，别直接判死
    if is_short_url(url):
        try:
            real = expand_short_url(url)
        except XhsRiskBlocked as e:
            if item.get("path"):
                _apply_failure(
                    item,
                    url,
                    e,
                    stage="expand",
                    landed_path=item.get("path"),
                    ig_no_cookie_cls=IGNoCookie,
                    xhs_fatal_cls=XhsFatal,
                )
            else:
                _handle_xhs_cooldown(item, url, e)
            return
        except Exception as e:
            _apply_failure(
                item,
                url,
                e,
                stage="expand",
                landed_path=item.get("path") or None,
                ig_no_cookie_cls=IGNoCookie,
                xhs_fatal_cls=XhsFatal,
            )
            return
        if real and is_profile_url(real):
            item["type"] = "profile"
            item["url"] = canonical_profile_url(real) or real
            log.info(f"短链识别为作者主页 → 主页流程: {_safe_task_ref(item, url)}")
            process_profile(item)
            return
    # 直接贴的主页地址（iesdouyin/share/user、xiaohongshu/user/profile 等）也走主页流程
    if item.get("type") != "profile" and (_sec_uid_of(url) or _xhs_uid_of(url)):
        item["type"] = "profile"
        item["url"] = canonical_profile_url(url)
        log.info(f"识别为作者主页 → 主页流程: {_safe_task_ref(item, url)}")
        process_profile(item)
        return
    # 已收藏过（按平台原生 ID 预判；短链/换 token 也能命中）→ 不再重复下载
    try:
        from db import get_item_by_content_key
        ck = content_key_from_url(url)
        if ck:
            dup = get_item_by_content_key(ck)
            if dup:
                item["status"] = "done"
                item["retries"] = _get_retries(item)
                item["message"] = f"已收藏过（id={dup['id']}），跳过下载"
                log.info(f"已收藏过（id={dup['id']}），跳过下载: {_safe_task_ref(item, url)}")
                return
    except Exception:
        pass
    stage = "download"
    landed_path = item.get("path") or None
    try:
        author = None
        avatar = None
        if "douyin" in url or "iesdouyin" in url:
            rel, title, plat, author = download_douyin(url)
        elif "xhslink" in url or "xiaohongshu" in url:
            rel, title, plat, avatar, author = download_xiaohongshu(url, include_author=True)
        elif "x.com" in url or "twitter.com" in url:
            rel, title, plat, author = download_x(url)
        elif "weibo.com" in url or "m.weibo.cn" in url or "t.cn" in url:
            rel, title, plat, author = download_weibo(url)
        elif "tiktok.com" in url:
            rel, title, plat, author = download_tiktok(url)
        elif "instagram.com" in url:
            if download_instagram is None:
                raise RuntimeError("Instagram下载模块未安装或不可用")
            rel, title, plat, author = download_instagram(url)
        else:
            item["status"] = "failed"
            item["retries"] = _get_retries(item)
            item["message"] = "不支持的平台(支持抖音/小红书/X/微博/TikTok/Instagram)"
            return
        if rel:
            landed_path = rel
            item["path"] = rel
        if title:
            item["title"] = title
        stage = "post_download"
        ensure_browser_audio(rel)
        stage = "ingest"
        ingest(rel, title, item.get("original_url") or url, plat,
               author=author or None, avatar=avatar if plat == "小红书" else None,
               src_tag=SRC_TAG)
        stage = "post_ingest"
        # 兜底：入库时目录可能还没写完（缩略图/原图后到），仅补当前这一条的封面（不扫全表）
        if rel:
            try:
                _fc_res = subprocess.run(
                    [
                        sys.executable,
                        os.path.join(os.path.dirname(os.path.abspath(__file__)), "fix_covers.py"),
                        "--path",
                        rel,
                    ],
                    capture_output=True,
                    timeout=30,
                )
                if getattr(_fc_res, "returncode", 0) != 0:
                    log.warning(
                        f"封面回填返回异常退出码({_fc_res.returncode}) [{_safe_task_ref(item, url)}]"
                    )
            except Exception as _e:
                log.warning(f"封面回填失败: {_sanitize_error_text(_e)}")
        # 疑似水印（小红书视频）→ 后台异步重下原片替换，不阻塞主队列
        if plat == "小红书" and any("水印" in str(w) for w in WARN):
            try:
                _iid = None
                try:
                    from db import get_item_by_url, get_conn
                    _it = get_item_by_url(item.get("original_url") or url)
                    if _it:
                        _iid = _it.get("id")
                    if not _iid:
                        _c = get_conn()
                        try:
                            _r0 = _c.execute("SELECT id FROM items WHERE local_path=? ORDER BY id DESC LIMIT 1", (rel,)).fetchone()
                            if _r0:
                                _iid = _r0[0]
                        finally:
                            _c.close()
                except Exception:
                    _iid = None
                if _iid:
                    # 移除水印告警以免在队列残留，替换交由后台线程静默执行
                    WARN[:] = [w for w in WARN if "水印" not in str(w)]
                    _schedule_wm_autofix(_iid, _safe_task_ref(item, url))
            except Exception as _e:
                log.warning(f"提交后台水印重下异常: {_sanitize_error_text(_e)}")
        bump_scan_counter()
        item["status"] = "done"
        item["title"] = title
        item["path"] = rel
        # 重置重试计数（成功后清零）
        item["retries"] = 0
        if WARN:
            item["message"] = "⚠️ " + "; ".join(WARN)
            WARN.clear()
        else:
            item["message"] = "完成"
    except XhsRiskBlocked as e:
        if stage in ("post_download", "ingest", "post_ingest") or landed_path:
            _apply_failure(
                item,
                url,
                e,
                stage=stage,
                landed_path=landed_path,
                ig_no_cookie_cls=IGNoCookie,
                xhs_fatal_cls=XhsFatal,
            )
        else:
            _handle_xhs_cooldown(item, url, e)
    except NoMediaSkip as e:
        item["status"] = "done"
        item["message"] = "无图/视频（纯文字帖），已跳过"
        log.info(f"跳过无媒体 [{_safe_task_ref(item, url)}]: {str(e)[:60]}")
    except Exception as e:
        _apply_failure(
            item,
            url,
            e,
            stage=stage,
            landed_path=landed_path,
            ig_no_cookie_cls=IGNoCookie,
            xhs_fatal_cls=XhsFatal,
        )



NOTIFY_DEDUPE_SECONDS = 1800
_NOTIFY_STATE_LOCK = threading.Lock()
_RE_NOTIFY_TAG = re.compile(r"\[已脱敏(?:链接|凭据|参数)\]")
_RE_NOTIFY_DURATION = re.compile(
    r"\d+(?:\.\d+)?\s*(?:(?:ms|secs?|seconds?|mins?|minutes?|hrs?|hours?|s|h)(?![A-Za-z0-9_])|毫秒|秒钟|秒|分钟|小时)",
    re.IGNORECASE,
)
_RE_NOTIFY_HEX = re.compile(
    r"\b(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{16,})\b",
    re.IGNORECASE,
)
_RE_NOTIFY_NUMBER = re.compile(r"\d+(?:\.\d+)*")


def _notify_failure_signature(reason: str) -> str:
    """将失败原因归一成稳定签名（去 URL、时长、长十六进制 ID、数字序列，截断 60 字）。"""
    text = str(reason or "").strip()
    if not text:
        return "unknown"
    text = _strip_urls(text)
    text = _RE_NOTIFY_TAG.sub(" ", text)
    text = _RE_NOTIFY_DURATION.sub("#", text)
    text = _RE_NOTIFY_HEX.sub("#", text)
    text = _RE_NOTIFY_NUMBER.sub("#", text)
    text = _RE_WHITESPACE.sub(" ", text).strip().lower()
    return text[:60].strip() or "unknown"


def _notify_state_path() -> str:
    """返回失败通知节流状态文件路径（支持 SGJ_NOTIFY_STATE 覆盖，默认与队列同目录）。"""
    env_path = (os.environ.get("SGJ_NOTIFY_STATE") or "").strip()
    if env_path:
        if env_path.endswith(os.sep) or os.path.isdir(env_path):
            return os.path.join(env_path, ".notify_failure_state.json")
        return env_path
    return os.path.join(os.path.dirname(os.path.abspath(QUEUE)), ".notify_failure_state.json")


def _load_notify_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        out = {}
        for k, v in data.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = float(v)
        return out
    except Exception:
        return {}


def _save_notify_state(path: str, state: dict) -> None:
    tmp = ""
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
        os.replace(tmp, path)
        tmp = ""
    except Exception:
        if tmp:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def _notify_failure(url: str, reason: str):
    """失败超过重试次数后推送 Bark 通知（同因在 NOTIFY_DEDUPE_SECONDS 内只推 1 条）"""
    if not BARK_URL:
        return
    sig = _notify_failure_signature(reason)
    state_path = _notify_state_path()
    now = time.time()
    dedupe_s = NOTIFY_DEDUPE_SECONDS
    with _NOTIFY_STATE_LOCK:
        state = _load_notify_state(state_path)
        last_ts = state.get(sig)
        if last_ts is not None and dedupe_s > 0 and 0 <= (now - last_ts) < dedupe_s:
            log.info(f"失败通知已节流（同类原因 {int(dedupe_s)} 秒内已推送）: {sig}")
            return
    try:
        import urllib.parse as up
        title = "❌ 拾光集下载失败"
        body = f"任务: {str(url or '')[:60]}\n原因: {reason}"
        u = f"{BARK_URL.rstrip('/')}/{up.quote(title)}/{up.quote(body)}"
        _OPENER.open(urllib.request.Request(u), timeout=8).read()
    except Exception:
        return
    with _NOTIFY_STATE_LOCK:
        state = _load_notify_state(state_path)
        if dedupe_s > 0:
            state = {
                k: v for k, v in state.items()
                if 0 <= (now - v) < dedupe_s
            }
        state[sig] = now
        _save_notify_state(state_path, state)


def drain():
    from queue_manager import (
        cleanup_queue,
        claim_next_pending,
        update_item,
        remove_items,
        resolve_drain_gap,
    )
    q = load_queue()
    if not q:
        return
    # 清理过期条目
    cleanup_queue()
    q = load_queue()
    if not q:
        return

    def _is_xhs(it):
        u = it.get("url") or ""
        return "xhslink" in u or "xiaohongshu" in u
    now = time.time()
    xhs_wait = max(0.0, _xhs_cooldown_until() - now, XHS_MIN_GAP - (now - _xhs_last_ts()))
    target = claim_next_pending(
        lambda it: not (_is_xhs(it) and xhs_wait > 0)
    )
    if not target:
        q = load_queue()
        if not q:
            return
        if any(it.get("status") == "processing" for it in q):
            return
        if xhs_wait > 0 and any(it.get("status") == "pending" and _is_xhs(it) for it in q):
            return
        # 队列安静时，独立处理疑似水印的隔离重下/验收；不并行用户下载。
        try:
            from wm_worker import run_once as _wm_tick
            _wm_tick()
        except Exception as e:
            log.warning(f"水印重下任务异常: {_sanitize_error_text(e)}")
        return
    if _is_xhs(target):
        try:
            with open(_xhs_state_file(".xhs_last"), "w") as f:
                f.write(str(time.time()))
        except Exception:
            pass
    process_one(target)
    if target.get("status") == "done" and not str(target.get("message", "")).startswith("⚠️"):
        remove_items([target["id"]])
    else:
        update_item(target["id"], {k: target.get(k) for k in (
            "status", "message", "retries", "type", "url", "title", "path")})
    # 任务间隔（防平台风控）：子任务 pace_sec（无则按 parent_id 用 get_subtask_pace 兜底），
    # 单条链接不等待；同时兼容全局 SGJ_TASK_GAP（取较大值）
    try:
        _gap = resolve_drain_gap(target)
        if _gap > 0:
            time.sleep(_gap)
    except Exception:
        pass


def _worker_lock_path():
    import config as _cfg
    raw_q = getattr(_cfg, "QUEUE_LOCK", None)
    queue_lock = os.path.abspath(raw_q) if raw_q else ""
    raw_w = getattr(_cfg, "WORKER_LOCK", None)
    worker_lock = os.path.abspath(raw_w) if raw_w else ""
    if not worker_lock or (queue_lock and worker_lock == queue_lock):
        base = queue_lock or os.path.abspath(getattr(_cfg, "QUEUE_FILE", "queue.json"))
        worker_lock = base + ".worker"
    return worker_lock


def _acquire_worker_lock():
    import errno
    import sys
    lock_path = _worker_lock_path()
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    lock_fd = open(lock_path, "a+", encoding="utf-8")
    try:
        if sys.platform == "win32":
            import msvcrt
            lock_fd.seek(0)
            msvcrt.locking(lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lock_fd.close()
        if isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        raise
    try:
        lock_fd.seek(0)
        lock_fd.truncate()
        lock_fd.write(f"{os.getpid()}\n")
        lock_fd.flush()
    except Exception:
        pass
    return lock_fd


def _release_worker_lock(lock_fd):
    if lock_fd is None:
        return
    import sys
    try:
        if sys.platform == "win32":
            import msvcrt
            lock_fd.seek(0)
            msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    finally:
        try:
            lock_fd.close()
        except Exception:
            pass


def main():
    lock_fd = _acquire_worker_lock()
    if lock_fd is None:
        return
    try:
        from queue_manager import recover_stale_processing
        recover_stale_processing()
        drain()
    finally:
        _release_worker_lock(lock_fd)


if __name__ == "__main__":
    main()
