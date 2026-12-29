#!/usr/bin/env python3
"""
拾光集 · 入库脚本（模块化重构版）
用法:
  python3 ingest.py --platform 抖音 --url <原链接> --path <本地相对路径>
  python3 ingest.py --scan   # 扫描媒体目录，按目录结构补录
自动从 URL 抓取元数据（作者/标题/内容/日期），失败可用 --title/--author 等覆盖。
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional
from config import DB_PATH, MEDIA_ROOT, LITE_PARSER_URL, BARK_URL, UA_MOBILE, UA_DESKTOP, PROXY_URL
from db import (get_conn, insert_item, get_item_by_url, get_item_by_fingerprint,
                get_item_by_content_key, item_exists_by_path, is_path_referenced)
from utils import (parse_xhs_meta, download_avatar_local, media_fingerprint,
                   trash_duplicate, content_key_from_url, list_item_names, split_item_media)
from logger import log


def fetch(url: str, timeout: int = 20, referer: str = None, extra_headers: dict = None) -> str:
    """HTTP GET 请求（返回文本）"""
    headers = {"User-Agent": UA_MOBILE}
    if referer:
        headers["Referer"] = referer
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


# ─── 时间解析纯函数 ──────────────────────────────────

TZ_BEIJING = timezone(timedelta(hours=8))
_DOUYIN_MIN_DT = datetime(2018, 1, 1, 0, 0, 0, tzinfo=TZ_BEIJING)

_EN_WEEKDAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
_EN_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

_DY_URL_ID_RE = re.compile(r"/(?:share/)?(?:video|note)/(\d{15,})")
_DY_19_PATTERNS = (
    re.compile(r"/(?:share/)?(?:video|note|slides)/(\d{19})(?!\d)"),
    re.compile(r'\\?"aweme_?[iI]d\\?"\s*:\s*\\?"?(\d{19})(?!\d)'),
    re.compile(r"\\?/(?:share\\?/)?(?:video|note|slides)\\?/(\d{19})(?!\d)"),
    re.compile(r"[?&](?:modal_id|aweme_id|item_ids|vid)=(\d{19})(?!\d)"),
)


def ts_to_beijing(ts) -> Optional[str]:
    """Unix 秒时间戳(UTC) → 北京时间 '%Y-%m-%d %H:%M:%S'；非法输入返回 None"""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        if isinstance(ts, int):
            sec = ts
        elif isinstance(ts, float):
            if math.isnan(ts) or math.isinf(ts):
                return None
            sec = int(ts)
        elif isinstance(ts, str):
            s = ts.strip()
            if not s:
                return None
            val = float(s)
            if math.isnan(val) or math.isinf(val):
                return None
            sec = int(val)
        else:
            return None
        return datetime.fromtimestamp(sec, tz=TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def douyin_time_from_id(aweme_id) -> Optional[str]:
    """抖音 19 位作品 ID（id>>32 为 UTC 秒）→ 北京时间 '%Y-%m-%d %H:%M:%S'；越界或非法返回 None"""
    if aweme_id is None or isinstance(aweme_id, bool):
        return None
    if isinstance(aweme_id, int):
        if aweme_id <= 0:
            return None
        s = str(aweme_id)
    elif isinstance(aweme_id, str):
        s = aweme_id.strip()
    else:
        return None
    if len(s) != 19 or not s.isdigit():
        return None
    ts = int(s) >> 32
    try:
        dt = datetime.fromtimestamp(ts, tz=TZ_BEIJING)
    except (ValueError, OverflowError, OSError):
        return None
    if dt < _DOUYIN_MIN_DT or dt > datetime.now(TZ_BEIJING) + timedelta(days=1):
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def extract_douyin_id_from_text(text: str) -> Optional[str]:
    """从重定向最终 URL 或响应 HTML 中提取 19 位 aweme_id"""
    if not text or not isinstance(text, str):
        return None
    for rx in _DY_19_PATTERNS:
        m = rx.search(text)
        if m:
            return m.group(1)
    return None


def parse_fxtwitter_time(created_at) -> Optional[str]:
    """解析 fxtwitter created_at（如 'Mon Dec 07 14:15:31 +0000 2026'）→ 北京时间 '%Y-%m-%d %H:%M:%S'"""
    if not created_at or not isinstance(created_at, str):
        return None
    s = created_at.strip()
    if not s:
        return None
    parts = s.split()
    if len(parts) == 6:
        wk, mon_s, day_s, time_s, tz_s, year_s = parts
        if (
            wk.rstrip(",") in _EN_WEEKDAYS
            and mon_s in _EN_MONTHS
            and day_s.isdigit()
            and year_s.isdigit()
            and len(year_s) == 4
        ):
            try:
                num_str = f"{year_s}-{_EN_MONTHS[mon_s]:02d}-{int(day_s):02d} {time_s} {tz_s}"
                dt = datetime.strptime(num_str, "%Y-%m-%d %H:%M:%S %z")
                return dt.astimezone(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    try:
        iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        if "T" in iso or (" " in iso and ("+" in iso[10:] or "-" in iso[10:])):
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                return dt.astimezone(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    return None


def parse_yt_timestamp(ts_or_meta) -> Optional[str]:
    """解析 yt-dlp JSON 的 timestamp（秒，支持秒数或含 timestamp 的 dict）→ 北京时间 '%Y-%m-%d %H:%M:%S'"""
    ts = ts_or_meta.get("timestamp") if isinstance(ts_or_meta, dict) else ts_or_meta
    if ts is None or isinstance(ts, bool):
        return None
    try:
        if isinstance(ts, str):
            s = ts.strip()
            if not s:
                return None
            val = float(s)
        elif isinstance(ts, (int, float)):
            val = float(ts)
        else:
            return None
        if math.isnan(val) or math.isinf(val) or val <= 0:
            return None
        return ts_to_beijing(int(val))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


# ─── 元数据抓取 ──────────────────────────────────────

def get_meta_xiaohongshu(url: str) -> dict:
    """小红书：页面 JSON 抓 title/desc/time（复用 utils.parse_xhs_meta；不回填无绑定作者/头像）"""
    html = fetch(url)
    meta = parse_xhs_meta(html)
    return {
        "title": meta["title"][:100] if meta["title"] else None,
        "author_name": None,
        "author_avatar": None,
        "content": meta["content"],
        "post_time": meta["post_time"],
    }


def _resolve_douyin_post_time(url: str) -> Optional[str]:
    """从抖音链接（或 v.douyin.com 短链重定向目标/HTML）提取 aweme_id 并解算 post_time"""
    if not url or not isinstance(url, str):
        return None
    try:
        m = _DY_URL_ID_RE.search(url)
        if m:
            return douyin_time_from_id(m.group(1))

        u = ("https:" + url) if url.startswith("//") else url
        host = (urllib.parse.urlparse(u).hostname or "").lower()
        if host != "v.douyin.com":
            return None

        req = urllib.request.Request(u, headers={"User-Agent": UA_MOBILE or UA_DESKTOP})
        final_url = ""
        html = ""
        try:
            resp = urllib.request.urlopen(req, timeout=10)
            try:
                final_url = resp.geturl() if hasattr(resp, "geturl") else getattr(resp, "url", "")
                aweme_id = (
                    extract_douyin_id_from_text(final_url)
                    or extract_douyin_id_from_text(urllib.parse.unquote(final_url or ""))
                )
                if aweme_id:
                    return douyin_time_from_id(aweme_id)
                raw = resp.read()
                if isinstance(raw, (bytes, bytearray)):
                    html = raw.decode("utf-8", "ignore")
                elif isinstance(raw, str):
                    html = raw
            finally:
                if hasattr(resp, "close"):
                    resp.close()
        except urllib.error.HTTPError as e:
            final_url = e.geturl() or ""
            aweme_id = (
                extract_douyin_id_from_text(final_url)
                or extract_douyin_id_from_text(urllib.parse.unquote(final_url))
            )
            if aweme_id:
                return douyin_time_from_id(aweme_id)
            try:
                html = e.read().decode("utf-8", "ignore")
            except Exception:
                html = ""

        aweme_id = extract_douyin_id_from_text(html)
        return douyin_time_from_id(aweme_id) if aweme_id else None
    except Exception:
        return None


def get_meta_douyin(url: str) -> dict:
    """抖音：走轻解析 API 拿 title/author，并从作品 ID 解算 post_time"""
    res = {}
    try:
        enc = urllib.parse.quote(url, safe="")
        api = f"{LITE_PARSER_URL}/video/share/url/parse?url={enc}"
        d = json.loads(fetch(api, timeout=30))
        data = d.get("data") or {}
        author = (data.get("author") or {}).get("name")
        avatar = (data.get("author") or {}).get("avatar")
        res = {"title": data.get("title"), "author_name": author, "author_avatar": avatar}
    except Exception:
        res = {}

    post_time = _resolve_douyin_post_time(url)
    if post_time:
        res["post_time"] = post_time
    return res


def get_meta_weibo(url: str) -> dict:
    """微博：m.weibo.cn API"""
    m = re.search(r"weibo\.com/\d+/(\w+)", url)
    if not m:
        return {}
    try:
        api = f"https://m.weibo.cn/statuses/show?id={m.group(1)}"
        txt = fetch(api, timeout=20, referer="https://m.weibo.cn/",
                    extra_headers={"X-Requested-With": "XMLHttpRequest"})
        d = json.loads(txt)
        data = d.get("data") or {}
        user = data.get("user") or {}
        text = re.sub(r"<[^>]+>", "", data.get("text", ""))[:500]
        post_time = None
        ca = data.get("created_at")
        if ca:
            try:
                post_time = datetime.strptime(ca, "%a %b %d %H:%M:%S %z %Y").strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass
        return {"title": text[:50], "content": text,
                "author_name": user.get("screen_name"), "author_avatar": user.get("avatar_hd") or user.get("avatar_large"),
                "post_time": post_time}
    except Exception:
        return {}


def get_meta_tiktok(url: str) -> dict:
    """TikTok：yt-dlp JSON 元数据"""
    if not url or not isinstance(url, str):
        return {}
    try:
        r = subprocess.run(
            [
                sys.executable, "-m", "yt_dlp",
                "--no-warnings", "--skip-download", "-J",
                "--proxy", PROXY_URL, url,
            ],
            env={
                **os.environ,
                "PYTHONPATH": os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
                + os.pathsep + os.environ.get("PYTHONPATH", ""),
            },
            capture_output=True,
            timeout=90,
        )
        rc = getattr(r, "returncode", 0)
        if isinstance(rc, int) and rc != 0:
            return {}
        raw = r.stdout
        if not raw:
            return {}
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "ignore")
        d = json.loads(raw)
        if not isinstance(d, dict):
            return {}
        return {
            "title": d.get("title"),
            "author_name": d.get("uploader"),
            "post_time": parse_yt_timestamp(d),
        }
    except Exception:
        return {}


def _extract_x_user_status(url: str) -> Optional[tuple]:
    """从 X/Twitter URL 提取 (user, status_id)"""
    if not url or not isinstance(url, str):
        return None
    u = ("https:" + url) if url.startswith("//") else url
    path = urllib.parse.urlparse(u).path or ""
    m = re.search(r"/(?:i/web|([^/]+))/status/(\d+)", path)
    if not m:
        return None
    return (m.group(1) or "i"), m.group(2)


def get_meta_x(url: str) -> dict:
    """X/Twitter：fxtwitter API 元数据"""
    pair = _extract_x_user_status(url)
    if not pair:
        return {}
    user, status_id = pair
    try:
        api = f"https://api.fxtwitter.com/{user}/status/{status_id}"
        d = json.loads(fetch(api, timeout=20))
        if not isinstance(d, dict) or d.get("code") not in (None, 200):
            return {}
        tweet = d.get("tweet")
        if not isinstance(tweet, dict) or not tweet:
            return {}
        raw_text = tweet.get("text")
        content = raw_text[:500] if isinstance(raw_text, str) else None
        author = tweet.get("author")
        author_name = author.get("name") if isinstance(author, dict) else None
        return {
            "content": content,
            "author_name": author_name,
            "post_time": parse_fxtwitter_time(tweet.get("created_at")),
        }
    except Exception:
        return {}


META_FUNCS = {
    "小红书": get_meta_xiaohongshu,
    "抖音": get_meta_douyin,
    "微博": get_meta_weibo,
    "TikTok": get_meta_tiktok,
    "X": get_meta_x,
    "Twitter": get_meta_x,
}


def bark_notify(row: dict) -> None:
    """新收藏通知（Bark）"""
    if not BARK_URL:
        return
    title = f"📥 新收藏 [{row['platform']}]"
    body = row.get("title") or "无标题"
    if row.get("author_name"):
        body += f"\n👤 {row['author_name']}"
    if row.get("post_date"):
        body += f"\n🕐 {row['post_date']}"
    try:
        u = f"{BARK_URL.rstrip('/')}/{urllib.parse.quote(title)}/{urllib.parse.quote(body)}"
        urllib.request.urlopen(urllib.request.Request(u), timeout=8).read()
    except Exception as e:
        log.warning(f"Bark 推送失败: {e}")


def detect_media_type(local_path: str) -> str:
    """Live 配对短片归图集，独立视频优先，纯音频沿用 video 类别。"""
    full = os.path.normpath(os.path.join(MEDIA_ROOT, local_path))
    if not os.path.isdir(full):
        return "image"
    files = [f for f in list_item_names(full, MEDIA_ROOT) if os.path.isfile(os.path.join(full, f))]
    images, videos, _ = split_item_media(files)
    audio_exts = (".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma")
    if videos or (not images and any(f.lower().endswith(audio_exts) for f in files)):
        return "video"
    return "image"


def detect_cover_path(local_path: str) -> str:
    """检测封面路径（_thumb.jpg 优先，否则第一张图）"""
    full = os.path.join(MEDIA_ROOT, local_path)
    if not os.path.isdir(full):
        return ""
    thumb = os.path.join(local_path, "_thumb.jpg").replace("\\", "/")
    if os.path.isfile(os.path.join(full, "_thumb.jpg")):
        return thumb
    for f in sorted(os.listdir(full)):
        if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")) and f != "_thumb.jpg":
            return os.path.join(local_path, f).replace("\\", "/")
    return ""


def ingest(platform: str, url: str, local_path: str,
           title: str = None, author: str = None, avatar: str = None,
           content: str = None, post_date: str = None, force: bool = False,
           src_tag: str = "") -> bool:
    """入库主函数"""
    meta = {}
    fn = META_FUNCS.get(platform)
    if fn:
        try:
            meta = fn(url) or {}
        except Exception as e:
            log.warning(f"元数据抓取失败 [{platform}] {url}: {e}")

    row = {
        "platform": platform,
        "title": title or meta.get("title"),
        "content": content or meta.get("content"),
        "author_name": author or meta.get("author_name"),
        "author_avatar": avatar or meta.get("author_avatar"),
        "post_date": post_date or meta.get("post_time") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "original_url": url,
        "local_path": local_path,
        "cover_path": detect_cover_path(local_path),
        "media_type": detect_media_type(local_path),
        "src_tag": src_tag or "",
        "wm_flag": (("suspect" if src_tag in ("259", "render", "wm", "unk") else "")
                    if platform == "小红书" else
                    ("ok" if src_tag in ("309", "258") else ("suspect" if src_tag == "259" else ""))),
    }
    if not row["title"] and local_path:
        row["title"] = os.path.basename(local_path.rstrip("/"))[:100]

    # 内容指纹（兜底去重：短链/重新分享/标题不同都绕不过）
    full_dir = os.path.join(MEDIA_ROOT, local_path) if local_path else ""
    row["fingerprint"] = media_fingerprint(full_dir)
    # 平台原生 ID（首选去重键：换短链、换 xsec_token 都命中）
    row["content_key"] = content_key_from_url(url)

    # 路径体检：必须 平台/日期/条目 三段，指向日期目录=下载没落到条目目录
    # （空标题会让目录名变空直接落进日期目录 → 页面显示"有标题没视频"的假条目）
    parts = [p for p in (local_path or "").replace("\\", "/").split("/") if p]
    if len(parts) < 3:
        log.error(f"❌ 路径非法（{local_path!r}，应形如 平台/日期/标题），拒绝入库")
        print("BADPATH 入库路径不是条目目录")
        return False
    if not os.path.isdir(full_dir):
        log.error(f"❌ 条目目录不存在（{local_path!r}），拒绝入库")
        print("BADPATH 条目目录不存在")
        return False

    # ── 去重保护 ①：平台原生 ID 命中（最稳：换短链/换 xsec_token 也绕不过）──
    def _handle_dup(dup_row, reason: str) -> None:
        """命中重复：按需把新目录移进回收站（绝不 rm），打印 DUP 标记给 worker"""
        same_dir = (dup_row.get("local_path") or "").rstrip("/") == (local_path or "").rstrip("/")
        if full_dir and os.path.isdir(full_dir) and not same_dir:
            try:
                if not is_path_referenced(local_path):
                    dst = trash_duplicate(full_dir, platform, tag=f"dup_of_{dup_row['id']}")
                    if dst:
                        log.info(f"   重复目录已移入回收站: {dst}")
            except Exception as e:
                log.warning(f"   重复目录移动失败: {e}")
        print(f"DUP {reason} id={dup_row['id']}")

    if row["content_key"] and not force:
        ck_dup = get_item_by_content_key(row["content_key"])
        if ck_dup:
            log.info(f"♻️ 同一条内容已收藏过（content_key={row['content_key']} 命中 id={ck_dup['id']}"
                     f"「{ck_dup.get('title') or '无标题'}」），不入库")
            _handle_dup(ck_dup, "同一条内容")
            return False

    # ── 去重保护 ②：内容指纹命中 ──────────────────
    if row["fingerprint"] and not force:
        fp_dup = get_item_by_fingerprint(row["fingerprint"])
        if fp_dup:
            log.info(f"♻️ 内容重复（指纹 {row['fingerprint'][:18]}… 命中 id={fp_dup['id']}「{fp_dup.get('title') or '无标题'}」），不入库")
            _handle_dup(fp_dup, "内容重复")
            return False

    # ── 去重保护 ③：同一原链接 ──────────────────
    if url and not force:
        dup = get_item_by_url(url)
        if dup:
            log.info(f"⚠️ 已收藏过 (id={dup['id']})「{dup.get('title') or '无标题'}」，跳过")
            print(f"DUP 已收藏过 id={dup['id']}")
            return False

    ok = insert_item(row)
    if ok:
        log.info(f"✅ 入库: [{platform}] {row['title'] or '无标题'} 作者:{row['author_name'] or '?'}")
        bark_notify(row)
        # 头像本地化（让 avatar 路由命中本地文件，减少外链依赖）
        avatar_url = row.get("author_avatar")
        if avatar_url:
            try:
                from db import get_conn
                conn = get_conn()
                item_id = conn.execute("SELECT id FROM items WHERE original_url=?", (url,)).fetchone()
                conn.close()
                if item_id:
                    avatars_dir = os.path.join(os.path.dirname(DB_PATH), "avatars")
                    download_avatar_local(avatar_url, os.path.join(avatars_dir, f"{item_id[0]}.jpg"))
            except Exception as e:
                log.warning(f"头像本地化失败: {e}")
    else:
        log.error(f"❌ 入库失败: [{platform}] {row['title']}")
    return ok


def scan_and_ingest() -> None:
    """扫描媒体目录：平台/日期/标题/文件 → 入库"""
    if not os.path.isdir(MEDIA_ROOT):
        log.error(f"媒体目录不存在: {MEDIA_ROOT}")
        return
    for platform in os.listdir(MEDIA_ROOT):
        pdir = os.path.join(MEDIA_ROOT, platform)
        if not os.path.isdir(pdir) or platform.startswith("."):
            continue
        for date_dir in os.listdir(pdir):
            ddir = os.path.join(pdir, date_dir)
            if not os.path.isdir(ddir):
                continue
            for item_dir in os.listdir(ddir):
                idir = os.path.join(ddir, item_dir)
                if not os.path.isdir(idir):
                    continue
                files = [f for f in os.listdir(idir) if not f.startswith(".")]
                if not files:
                    continue
                rel = f"{platform}/{date_dir}/{item_dir}"
                if item_exists_by_path(rel):
                    continue
                row = {
                    "platform": platform,
                    "title": item_dir,
                    "author_name": None,
                    "post_date": date_dir,
                    "local_path": rel,
                    "original_url": f"scan://{rel}",
                    "cover_path": detect_cover_path(rel),
                    "media_type": detect_media_type(rel),
                    "fingerprint": media_fingerprint(idir),
                    "content_key": "",
                }
                ok = insert_item(row)
                if ok:
                    log.info(f"  ✅ 入库: [{platform}] {item_dir}")
    log.info("扫描完成")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform")
    ap.add_argument("--url")
    ap.add_argument("--path")
    ap.add_argument("--title")
    ap.add_argument("--author")
    ap.add_argument("--avatar")
    ap.add_argument("--content")
    ap.add_argument("--date")
    ap.add_argument("--src-tag", default="")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--force", action="store_true", help="重复链接时强制覆盖更新")
    args = ap.parse_args()
    if args.scan:
        scan_and_ingest()
    elif args.platform and args.url:
        ingest(args.platform, args.url, args.path, args.title, args.author, args.avatar, args.content, args.date, args.force, args.src_tag)
    else:
        print("用法: python3 ingest.py --platform 抖音 --url <链接> --path <相对路径> [--title ...]")
        print("      python3 ingest.py --scan")
        print("      python3 ingest.py --platform 小红书 --url <链接> --path <路径> --force   # 强制更新重复项")
