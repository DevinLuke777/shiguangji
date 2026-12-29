#!/usr/bin/env python3
"""
拾光集 · Web 展示应用（模块化重构版）
列表页：瀑布流卡片 + 分页 + 搜索/筛选/排序
详情页：标题 + 作者信息条 + 正文 + 视频播放 + 图片灯箱
队列页：粘贴链接自动入库状态管理
统计页：平台分布 / 作者Top / 收藏趋势
"""
import os
import re
import json
import time
import hashlib
import threading
import uuid
import shutil
import urllib.request
from datetime import datetime
from functools import lru_cache
from urllib.parse import quote
from flask import (
    Flask, render_template, request, abort, url_for,
    Response, redirect, jsonify, send_file
)
from config import (
    DB_PATH, MEDIA_ROOT, COMPAT_CACHE_DIR, STATIC_DIR, ITEMS_PER_PAGE,
    DOUYIN_BROWSER_URL,
)
from db import (
    init_db, migrate_db, ensure_indexes, query_items, get_item, get_item_by_url,
    query_immersive_items, get_immersive_start_item, get_adjacent_items,
    delete_items_tx as db_delete_items_tx,
    get_platforms, get_authors, get_stats,
    toggle_favorite, is_favorite, favorite_ids,
    record_view, get_history, get_random_item_id, get_conn,
)
from queue_manager import (
    load_queue, add_to_queue, retry_queue_item,
    clear_queue, clear_failed_items, cleanup_queue
)
from follows import (
    ensure_follows_table, add_follow, list_follows, get_follow,
    set_follow_enabled, set_follow_mode, delete_follow, check_follows, request_check,
    COOKIE_EXPORT_TRIGGER, COOKIE_STATE,
)
import douyin_sync
from compat_transcode import STATE_FILENAME, load_state
from utils import (
    list_item_files, split_item_media, safe_media_path, platform_label, AvatarCache,
    compat_cache_key, compat_cache_path, compat_relpath,
)
from health import compute_health
from storage import compute_storage, format_bytes
from logger import log

app = Flask(__name__)

APP_VERSION = "1.0.0"
try:
    _vf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    if os.path.isfile(_vf):
        APP_VERSION = open(_vf, encoding="utf-8").read().strip() or APP_VERSION
except Exception:
    pass


def _css_version():
    try:
        return str(int(os.path.getmtime(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "css", "main.css"))))
    except Exception:
        return APP_VERSION


@app.context_processor
def _inject_app_version():
    return {"app_version": APP_VERSION, "css_version": _css_version()}


@app.route("/api/version")
def api_version():
    return {"version": APP_VERSION}

app.config["TEMPLATES_AUTO_RELOAD"] = True

# ─── 缓存 ───────────────────────────────────────────
_avatar_cache = AvatarCache(max_size=200, ttl=3600)  # LRU + 1小时 TTL


# ─── 启动初始化 ──────────────────────────────────────
def ensure_db():
    """启动时自动建库 + 迁移"""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    init_db()       # 建表（若不存在）
    migrate_db()    # 旧库补列（必须在建新字段索引之前）
    ensure_indexes()  # 补建依赖新字段的索引
    ensure_follows_table()


# ─── 全局缓存控制 ──────────────────────────────────────
@app.after_request
def no_cache(resp):
    """页面禁缓存；头像/缩略图 1 小时缓存，其余媒体/静态文件 10 分钟缓存"""
    p = request.path
    if p.startswith("/avatar/") or p.startswith("/follow-avatar/") or (p.startswith("/media/") and p.endswith("_thumb.jpg")):
        resp.headers["Cache-Control"] = "public, max-age=3600"
    elif p.startswith("/media/") or p.startswith("/static/") or p.startswith("/download/"):
        resp.headers["Cache-Control"] = "public, max-age=600"
    else:
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


# ─── 静态文件路由 ──────────────────────────────────────
@app.route("/favicon.ico")
def favicon_ico():
    p = os.path.join(STATIC_DIR, "favicon.ico")
    if not os.path.exists(p):
        return Response(status=404)
    with open(p, "rb") as fh:
        return Response(fh.read(), mimetype="image/vnd.microsoft.icon")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    p = os.path.join(STATIC_DIR, "favicon.png")
    if not os.path.exists(p):
        return Response(status=404)
    with open(p, "rb") as fh:
        return Response(fh.read(), mimetype="image/png")


# ─── 列表页 ──────────────────────────────────────────
_INDEX_KEYS = ("q", "platform", "author", "media", "sort", "mode", "fav")
_IMMERSIVE_FILTER_KEYS = ("q", "platform", "author", "media", "sort", "fav")
_INDEX_SORTS = {"created": "created", "posted": "posted", "post": "posted"}  # post 为旧链接别名
_INDEX_MEDIA = ("image", "video")


def _index_state(args):
    """首页筛选状态（白名单）：只有这些参数会在页面链接间保持，其余一律不透传"""
    sort = args.get("sort", "created")
    media = args.get("media", "").strip()
    return {
        "q": args.get("q", "").strip(),
        "platform": args.get("platform", "").strip(),
        "author": args.get("author", "").strip(),
        "media": media if media in _INDEX_MEDIA else "",
        "sort": _INDEX_SORTS.get(sort, "created"),
        "mode": "manage" if args.get("mode", "") == "manage" else "",
        "fav": "1" if args.get("fav", "").strip() == "1" else "",
    }


def _index_url(state, **changes):
    """在当前筛选上改动若干参数生成首页链接；空值省略，未给 page 即回第一页"""
    merged = dict(state, **changes)
    params = {k: merged[k] for k in _INDEX_KEYS if merged.get(k)}
    if merged.get("page", 1) > 1:
        params["page"] = merged["page"]
    return url_for("index", **params)


def _immersive_filter_params(args):
    """提取沉浸浏览白名单筛选参数（沿用 _index_state 白名单，不透传无关参数）"""
    st = _index_state(args)
    raw_sort = args.get("sort", "").strip()
    params = {}
    for k in ("q", "platform", "author", "media", "fav"):
        if st[k]:
            params[k] = st[k]
    if raw_sort in _INDEX_SORTS:
        params["sort"] = _INDEX_SORTS[raw_sort]
    return params


def _immersive_url(state, start=None):
    """基于首页筛选状态构造沉浸浏览链接（仅透传白名单筛选参数）"""
    params = {}
    if start is not None:
        params["start"] = start
    for k in _IMMERSIVE_FILTER_KEYS:
        v = state.get(k)
        if v:
            params[k] = v
    return url_for("immersive_page", **params)


@app.route("/")
def index():
    state = _index_state(request.args)
    q, plat, author, media, sort, mode, fav = (state[k] for k in _INDEX_KEYS)
    page = max(1, request.args.get("page", 1, type=int))
    per_page = ITEMS_PER_PAGE

    items, total = query_items(
        q=q, platform=plat, author=author, media=media, sort=sort,
        page=page, per_page=per_page, fav_only=(fav == "1")
    )
    platforms = get_platforms()

    # 补充卡片数据（全局序号，支持无限加载追加后按序重排）
    base_idx = (page - 1) * per_page
    card_items = []
    for idx, it in enumerate(items):
        it["idx"] = base_idx + idx
        card_items.append(it)

    # URL 构建：统一走白名单状态，切换排序/平台/搜索回第一页
    def index_url(**changes):
        return _index_url(state, **changes)

    def immersive_url(start=None):
        return _immersive_url(state, start=start)

    total_pages = (total + per_page - 1) // per_page

    return render_template("index.html",
        items=card_items,
        columns=[card_items[0::2], card_items[1::2]],
        platforms=platforms, q=q, platform=plat, media=media,
        total=total, author=author, sort=sort, mode=mode, fav=fav,
        page=page, per_page=per_page, total_pages=total_pages,
        state=state, index_url=index_url, immersive_url=immersive_url,
        url_no_plat=index_url(platform=""),
        url_created=index_url(sort="created"),
        url_posted=index_url(sort="posted"),
        url_fav_toggle=index_url(fav="" if fav else "1"),
        url_media_video=index_url(media="" if media == "video" else "video"),
        url_media_image=index_url(media="" if media == "image" else "image"),
        url_prev=index_url(page=page - 1) if page > 1 else "",
        url_next=index_url(page=page + 1) if page < total_pages else "",
        url_cancel_search=index_url(q=""),
        url_exit_manage=index_url(mode="", page=page),
        active_tab="manage" if mode == "manage" else "index",
    )


@lru_cache(maxsize=1)
def _compat_probes(cache_dir, inode, mtime_ns, size):
    # 转码器原子替换 state.json，按文件版本复用解析结果，避免翻页时反复读整份状态。
    return load_state(cache_dir)["probes"]


def _is_hevc_source(relpath):
    """只认当前源文件的探测结果，页面请求不启动 ffprobe。"""
    try:
        full = safe_media_path(relpath)
        st = os.stat(full)
        key = compat_cache_key(compat_relpath(full), st.st_size, st.st_mtime_ns)
        cached = compat_cache_path(key)
        cache_dir = os.path.dirname(cached)
        try:
            meta = os.stat(os.path.join(cache_dir, STATE_FILENAME))
            probes = _compat_probes(cache_dir, meta.st_ino, meta.st_mtime_ns, meta.st_size)
            probe = probes.get(key)
            if isinstance(probe, dict) and probe.get("video_codec"):
                return str(probe["video_codec"]).lower() == "hevc"
        except OSError:
            pass
        # 只有 HEVC 会生成兼容文件，状态丢失时仍能使用同 key 的现有非空缓存。
        return os.path.isfile(cached) and os.path.getsize(cached) > 0
    except (OSError, ValueError, RuntimeError):
        return False


# ─── 详情页 ──────────────────────────────────────────
@app.route("/item/<int:item_id>")
def detail(item_id):
    it = get_item(item_id)
    if not it:
        abort(404)
    files = list_item_files(it.get("local_path", ""))
    images, videos, lives = split_item_media(files)
    hevc_files = {f for f in (*videos, *lives) if _is_hevc_source(f)}
    prev_item, next_item = get_adjacent_items(item_id)
    html = render_template(
        "detail.html", it=it, fav=is_favorite(item_id), hevc_files=hevc_files,
        images=images, videos=videos, lives=lives,
        live_by_image={image: video for video, image in lives.items()},
        prev_item=prev_item, next_item=next_item,
    )
    if request.method == "GET":
        try:
            record_view(item_id)
        except Exception as e:
            log.warning(f"记录浏览历史失败 {item_id}: {e}")
    return html


@app.route("/random")
def random_item():
    """随机播放：从 items 随机取一条重定向到详情页，空库回首页"""
    item_id = get_random_item_id()
    if item_id is None:
        return redirect(url_for("index"))
    return redirect(url_for("detail", item_id=item_id))


# ─── 沉浸式上下滑动浏览 ─────────────────────────────
_SQLITE_INT64_MAX = (1 << 63) - 1
_IMMERSIVE_DEFAULT_LIMIT = 4
_IMMERSIVE_MAX_LIMIT = 50


def _parse_strict_int(raw):
    """解析十进制整数，非法格式或超出 SQLite int64 范围返回 None"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or not re.fullmatch(r"[+-]?[0-9]+", s):
        return None
    val = int(s)
    if val < -_SQLITE_INT64_MAX or val > _SQLITE_INT64_MAX:
        return None
    return val


def _get_latest_item():
    """按 id 倒序取最新一条，空库返回 None"""
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM items ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _immersive_media_list(it):
    """首屏和相邻条目共用详情页的配对规则，只展示独立视频与图片。"""
    files = list_item_files(it.get("local_path") or "")
    imgs, vids, _ = split_item_media(files)

    media_list = []
    for f in vids:
        media_list.append({
            "type": "video",
            "url": url_for("media", relpath=f),
            "compat_url": url_for("compat", relpath=f),
            "is_hevc": _is_hevc_source(f),
        })
    for f in imgs:
        media_list.append({
            "type": "image",
            "url": url_for("media", relpath=f),
        })
    return media_list


def _serialize_immersive_items(rows):
    """将数据库行序列化为沉浸页 JSON 条目列表（批量拉取 favorites 状态）"""
    if not rows:
        return []
    items_raw = [dict(r) for r in rows]
    fav_set = favorite_ids([int(it["id"]) for it in items_raw])
    out = []
    for it in items_raw:
        item_id = int(it["id"])
        media_list = _immersive_media_list(it)
        mtype = (it.get("media_type") or "").strip()
        if not mtype:
            mtype = "video" if any(m["type"] == "video" for m in media_list) else "image"
        out.append({
            "id": item_id,
            "title": it.get("title") or "",
            "platform": it.get("platform") or "",
            "author_name": it.get("author_name") or "",
            "author_avatar": it.get("author_avatar") or "",
            "avatar_url": url_for("avatar", item_id=item_id),
            "post_date": it.get("post_date") or "",
            "media_type": mtype,
            "media": media_list,
            "fav": item_id in fav_set,
            "detail_url": url_for("detail", item_id=item_id),
            "original_url": it.get("original_url") or "",
            "content": it.get("content") or "",
        })
    return out


@app.route("/immersive")
def immersive_page():
    """沉浸式整屏浏览页：从 ?start=<item_id> 开始，支持沿首页筛选+排序流浏览，空库安全"""
    filters = _immersive_filter_params(request.args)
    start_raw = request.args.get("start", "").strip()
    start_id = _parse_strict_int(start_raw) if start_raw else None
    target = get_immersive_start_item(
        start_id=start_id,
        q=filters.get("q", ""),
        platform=filters.get("platform", ""),
        author=filters.get("author", ""),
        media=filters.get("media", ""),
        sort=filters.get("sort", ""),
        fav_only=(filters.get("fav") == "1"),
    )
    initial_items = _serialize_immersive_items([target]) if target else []
    initial_item = initial_items[0] if initial_items else None
    exit_url = url_for("index", **filters) if filters else "/"
    return render_template(
        "immersive.html",
        initial_item=initial_item,
        initial_items=initial_items,
        filter_params=filters,
        exit_url=exit_url,
    )


@app.route("/api/immersive/items")
def api_immersive_items():
    """沉浸浏览相邻条目流：支持沿首页筛选+排序流取相邻条目；无筛选排序参数时按 id 倒序"""
    dir_raw = request.args.get("dir")
    if dir_raw is None or not dir_raw.strip():
        direction = "next"
    else:
        direction = dir_raw.strip().lower()
        if direction not in ("next", "prev"):
            return jsonify({"ok": False, "msg": "dir 参数非法", "items": []}), 400

    limit_raw = request.args.get("limit")
    if limit_raw is None or not limit_raw.strip():
        limit = _IMMERSIVE_DEFAULT_LIMIT
    else:
        parsed_limit = _parse_strict_int(limit_raw)
        if parsed_limit is None or parsed_limit <= 0:
            return jsonify({"ok": False, "msg": "limit 参数非法", "items": []}), 400
        limit = min(parsed_limit, _IMMERSIVE_MAX_LIMIT)

    filters = _immersive_filter_params(request.args)
    filter_kwargs = dict(
        q=filters.get("q", ""),
        platform=filters.get("platform", ""),
        author=filters.get("author", ""),
        media=filters.get("media", ""),
        sort=filters.get("sort", ""),
        fav_only=(filters.get("fav") == "1"),
    )

    if "anchor" not in request.args:
        rows = query_immersive_items(
            anchor_id=None, direction="next", limit=limit, **filter_kwargs
        )
        return jsonify({"items": _serialize_immersive_items(rows or [])})

    anchor_id = _parse_strict_int(request.args.get("anchor"))
    if anchor_id is None or anchor_id <= 0:
        return jsonify({"ok": False, "msg": "anchor 参数非法", "items": []}), 400

    rows = query_immersive_items(
        anchor_id=anchor_id, direction=direction, limit=limit, **filter_kwargs
    )
    if rows is None:
        return jsonify({"ok": False, "msg": "anchor 不存在", "items": []}), 404

    return jsonify({"items": _serialize_immersive_items(rows)})


_HISTORY_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _history_thumb(it):
    """历史条目缩略图：优先封面，其次条目目录首图，均无返回空串"""
    cover = (it.get("cover_path") or "").strip()
    if cover:
        return cover
    rel = (it.get("local_path") or "").strip()
    if not rel:
        return ""
    for f in list_item_files(rel):
        if f.lower().endswith(_HISTORY_IMG_EXTS):
            return f
    return ""


@app.route("/history")
def history_page():
    """浏览历史页：按浏览时间倒序展示最近浏览条目"""
    items = get_history(limit=100)
    for it in items:
        it["thumb_path"] = _history_thumb(it)
    return render_template("history.html", items=items, active_tab="history")


@app.route("/api/view/<int:item_id>", methods=["POST"])
def api_view(item_id):
    """记录条目浏览历史（仅 POST，避免 GET 被浏览器预取）"""
    if not get_item(item_id):
        return jsonify({"ok": False, "msg": "条目不存在"}), 404
    try:
        record_view(item_id)
    except Exception as e:
        log.warning(f"记录浏览历史失败 {item_id}: {e}")
        return jsonify({"ok": False, "msg": "记录浏览历史失败"}), 500
    return jsonify({"ok": True})


@app.route("/api/fav/<int:item_id>", methods=["POST"])
def api_fav(item_id):
    """切换条目特别收藏状态"""
    if not get_item(item_id):
        return jsonify({"ok": False, "msg": "条目不存在"}), 404
    fav = toggle_favorite(item_id)
    return jsonify({"ok": True, "fav": fav})


# ─── 头像代理 ──────────────────────────────────────────
@app.route("/avatar/<int:item_id>")
def avatar(item_id):
    local_avatar = os.path.join(os.path.dirname(DB_PATH), "avatars", f"{item_id}.jpg")
    if os.path.isfile(local_avatar):
        return send_file(local_avatar)

    it = get_item(item_id)
    if not it or not it.get("author_avatar"):
        abort(404)

    url = it["author_avatar"]
    cached = _avatar_cache.get(url)
    if cached:
        return Response(cached, content_type="image/jpeg")

    referer = "https://weibo.com/"
    if "xhscdn" in url:
        referer = "https://www.xiaohongshu.com/"
    elif "douyinpic" in url or "douyin" in url:
        referer = "https://www.douyin.com/"
    elif "twimg" in url:
        referer = "https://x.com/"
    elif "tiktokcdn" in url:
        referer = "https://www.tiktok.com/"

    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148 Safari/604.1",
            "Referer": referer,
        })
        data = urllib.request.urlopen(req, timeout=10).read()
        if len(data) > 2000000:
            abort(404)
        _avatar_cache.set(url, data)
        return Response(data, content_type="image/jpeg")
    except Exception:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = urllib.request.urlopen(req, timeout=10).read()
            if len(data) > 2000000:
                abort(404)
            _avatar_cache.set(url, data)
            return Response(data, content_type="image/jpeg")
        except Exception:
            abort(404)


def _write_follow_avatar_atomic(
    avatars_dir: str,
    target_path: str,
    data: bytes,
    cleanup_prefix: str = "",
) -> bool:
    """将关注头像原子写入磁盘，成功后清理同一 fid 的旧 URL 哈希文件；写盘失败只忽略返回 False。"""
    tmp_path = ""
    try:
        os.makedirs(avatars_dir, exist_ok=True)
        target_name = os.path.basename(target_path)
        tmp_path = os.path.join(
            avatars_dir,
            f".{target_name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp",
        )
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, target_path)
        tmp_path = ""
        if cleanup_prefix:
            try:
                for name in os.listdir(avatars_dir):
                    if (
                        name != target_name
                        and name.startswith(cleanup_prefix)
                        and name.endswith(".jpg")
                    ):
                        try:
                            os.remove(os.path.join(avatars_dir, name))
                        except OSError:
                            pass
            except OSError:
                pass
        return True
    except OSError as e:
        log.warning(f"关注头像落盘失败 {target_path}: {e}")
        if tmp_path:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
        return False


@app.route("/follow-avatar/<int:fid>")
def follow_avatar(fid):
    f = get_follow(fid)
    url = (f.get("avatar") or "").strip() if f else ""
    if url.startswith("//"):
        url = "https:" + url
    if not url or not url.startswith(("http://", "https://")):
        abort(404)

    avatars_dir = os.path.join(os.path.dirname(os.path.abspath(str(DB_PATH))), "avatars")
    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    local_avatar = os.path.join(avatars_dir, f"follow_{fid}_{url_hash}.jpg")
    try:
        if os.path.isfile(local_avatar) and os.path.getsize(local_avatar) > 0:
            return send_file(local_avatar)
    except OSError:
        pass

    cached = _avatar_cache.get(url)
    if cached:
        _write_follow_avatar_atomic(
            avatars_dir, local_avatar, cached, cleanup_prefix=f"follow_{fid}_"
        )
        return Response(cached, content_type="image/jpeg")

    referer = "https://weibo.com/"
    if "xhscdn" in url:
        referer = "https://www.xiaohongshu.com/"
    elif "douyinpic" in url or "douyin" in url:
        referer = "https://www.douyin.com/"
    elif "twimg" in url:
        referer = "https://x.com/"
    elif "tiktokcdn" in url:
        referer = "https://www.tiktok.com/"

    data = None
    for headers in (
        {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148 Safari/604.1",
            "Referer": referer,
        },
        {"User-Agent": "Mozilla/5.0"},
    ):
        try:
            req = urllib.request.Request(url, headers=headers)
            raw = urllib.request.urlopen(req, timeout=10).read()
            if raw and len(raw) <= 2000000:
                data = raw
                break
        except Exception:
            continue

    if not data:
        abort(404)

    if not _write_follow_avatar_atomic(
        avatars_dir, local_avatar, data, cleanup_prefix=f"follow_{fid}_"
    ):
        _avatar_cache.set(url, data)
    return Response(data, content_type="image/jpeg")


# ─── 媒体文件服务 ──────────────────────────────────────
@app.route("/media/<path:relpath>")
def media(relpath):
    try:
        full = safe_media_path(relpath)
    except ValueError:
        abort(403)
    if not os.path.isfile(full):
        abort(404)
    return send_file(full)


@app.route("/compat/<path:relpath>")
def compat(relpath):
    """H.264 兼容转码缓存文件服务（未命中或源文件变更均返回 404）"""
    try:
        full = safe_media_path(relpath)
    except ValueError:
        return Response(status=403)
    if not os.path.isfile(full):
        return Response(status=404)
    try:
        st = os.stat(full)
        canon = compat_relpath(full)
    except (OSError, ValueError):
        return Response(status=404)
    key = compat_cache_key(canon, st.st_size, st.st_mtime_ns)
    cached = compat_cache_path(key)
    if not os.path.isfile(cached) or os.path.getsize(cached) <= 0:
        return Response(status=404)
    return send_file(cached, mimetype="video/mp4", conditional=True, max_age=0)


# ─── 下载（同源附件，浏览器直接存文件）─────────────────
_DL_NAME_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')


def _dl_filename(item_id, relpath):
    """生成下载文件名：标题_序号.扩展名，去掉文件系统非法字符"""
    it = get_item(item_id) or {}
    title = _DL_NAME_BAD.sub("_", (it.get("title") or "").strip()).strip(" .")[:40] or f"item{item_id}"
    base = os.path.basename(relpath)
    ext = os.path.splitext(base)[1].lower() or ".bin"
    files = [f for f in list_item_files(it.get("local_path", "")) if os.path.splitext(f)[1].lower() == ext]
    suffix = ""
    if len(files) > 1:
        n = [i for i, f in enumerate(files) if os.path.basename(f) == base]
        suffix = f"_{n[0] + 1}" if n else ""
    return f"{title}{suffix}{ext}"


@app.route("/download/<int:item_id>")
def download(item_id):
    """?f=相对媒体根的路径（只允许该条目目录下的文件）"""
    it = get_item(item_id)
    if not it:
        abort(404)
    relpath = request.args.get("f", "").strip()
    if not relpath:
        abort(404)
    lp = (it.get("local_path") or "").replace("\\", "/").strip("/")
    norm = relpath.replace("\\", "/").lstrip("/")
    if lp and not norm.startswith(lp + "/"):
        abort(403)
    try:
        full = safe_media_path(norm)
    except ValueError:
        abort(403)
    if not os.path.isfile(full) or os.path.basename(norm) == "_thumb.jpg":
        abort(404)
    fname = _dl_filename(item_id, norm)
    resp = send_file(full, as_attachment=True, download_name=fname,
                     conditional=True, max_age=0)
    # 兜底 ASCII filename（不认 filename*= 的老客户端也不乱码）
    ext = os.path.splitext(norm)[1].lower() or ".bin"
    stem = _DL_NAME_BAD.sub("_", os.path.splitext(os.path.basename(norm))[0]).encode("ascii", "ignore").decode().strip(" ._")
    fallback = (stem or f"item{item_id}") + ext
    resp.headers["Content-Disposition"] = f'attachment; filename="{fallback}"; filename*=UTF-8''' + "''" + quote(fname, safe="")
    return resp


# ─── 删除 ──────────────────────────────────────────
class MediaCleanupError(OSError):
    """条目已从库中删除，但媒体目录清理失败"""


_STAGE_PREFIX = ".sgj.deleting-"  # 待删目录名 = 固定短前缀 + uuid，不拼原名（防超长）


def _entry_dir(local_path):
    """把 local_path 解析为可删除的条目目录（媒体根/平台/日期/作品）。
    根目录、平台/日期等父目录、更深的子路径、含 .. 的路径、媒体根之外的路径、
    路径上任何一段是符号链接 —— 一律返回 None（不删）。
    按本平台真实路径解析：不去首尾空白；POSIX 上反斜杠是普通字符，不当分隔符。
    """
    if not MEDIA_ROOT or not local_path:
        return None
    raw = str(local_path)
    if os.altsep:
        raw = raw.replace(os.altsep, os.sep)
    if ".." in raw.split(os.sep):
        return None
    rel = os.path.normpath(raw)
    if os.path.isabs(rel):
        for base in {os.path.abspath(MEDIA_ROOT), os.path.realpath(MEDIA_ROOT)}:
            base = base.rstrip(os.sep) + os.sep
            if rel.startswith(base):
                rel = rel[len(base):]
                break
        else:
            return None
    parts = rel.split(os.sep)
    if len(parts) != 3 or "." in parts or not all(parts):
        return None
    root = os.path.realpath(MEDIA_ROOT)
    full = os.path.join(root, *parts)
    if os.path.realpath(full) != full:
        return None
    return full


def _stage_entry_dir(local_path):
    """把孤立的条目目录原子改名为同级隐藏的待删目录，返回 (原路径, 待删路径)；无需清理返回 None"""
    full = _entry_dir(local_path)
    if full is None:
        if local_path:
            log.warning(f"跳过清理非条目目录: {local_path!r}")
        return None
    if not os.path.isdir(full):  # 不存在，或同一目录已被本次其他等价记录暂存
        return None
    staged = os.path.join(os.path.dirname(full), _STAGE_PREFIX + uuid.uuid4().hex)
    os.rename(full, staged)
    return full, staged


def delete_items_with_media(item_ids):
    """单删/批删共用：事务内删库并把不再被引用的目录移开，提交后再真正删除。
    数据库或移动目录出错 → 回滚并把目录移回原处；清理出错 → 抛 MediaCleanupError。
    """
    staged = []
    try:
        with db_delete_items_tx(item_ids, MEDIA_ROOT) as orphans:
            for rel in orphans:
                moved = _stage_entry_dir(rel)
                if moved:
                    staged.append(moved)
    except BaseException:
        for full, tmp in reversed(staged):
            try:
                os.rename(tmp, full)
            except OSError as e:
                log.error(f"恢复目录失败 {tmp} -> {full}: {e}")
        raise

    errors = []
    for full, tmp in staged:
        try:
            shutil.rmtree(tmp)
        except OSError as e:
            log.error(f"删除文件失败 {full}: {e}")
            errors.append(f"{full}: {e}")
    if errors:
        raise MediaCleanupError("媒体目录清理失败: " + "; ".join(errors))
    return [full for full, _ in staged]


@app.route("/delete/<int:item_id>", methods=["POST"])
def delete_item(item_id):
    delete_items_with_media([item_id])
    return redirect(url_for("index"))


@app.route("/delete-batch", methods=["POST"])
def delete_batch():
    try:
        ids = [int(i) for i in request.form.getlist("ids")]
    except ValueError:
        abort(400)
    delete_items_with_media(ids)
    return redirect(url_for("index"))


# ─── 队列 ──────────────────────────────────────────
@app.route("/add", methods=["POST"])
def add_link():
    raw = request.form.get("links", "").strip()
    links = [l.strip() for l in re.split(r"[\s,]+", raw) if l.strip().startswith("http")]
    if not links:
        return redirect(url_for("index", msg="no_link"))
    added = 0
    for link in links:
        result = add_to_queue(link)
        if result.get("ok"):
            added += 1
    return redirect(url_for("index", msg="added" if added else "dup"))


@app.route("/api/add", methods=["GET", "POST"])
def api_add():
    """iOS 快捷指令 / 自动化接口"""
    raw = " ".join(x for x in (
        request.values.get("url"),
        request.values.get("links"),
        request.values.get("text"),
    ) if x)
    if not raw:
        raw = request.get_data(as_text=True)[:4000]

    links, seen_links = [], set()
    for cand in re.findall(r"https?://[^\s一-鿿,，、；;：:）)】\]]+", raw):
        cand = cand.rstrip(".,;:!?，。；：！？\"'}])>»\\")
        if cand and cand not in seen_links:
            seen_links.add(cand)
            links.append(cand)

    if not links:
        return _api_reply({"ok": False, "added": 0, "dup": 0, "msg": "没找到链接"})

    added, dup = [], []
    for link in links:
        result = add_to_queue(link)
        if result.get("ok"):
            added.append(link)
        else:
            dup.append(link)

    msg = f"已加入队列 {len(added)} 条" if added else "已在队列中(跳过)"
    if dup and added:
        msg += f"，{len(dup)} 条重复"
    return _api_reply({"ok": True, "added": len(added), "dup": len(dup), "msg": msg})


def _api_reply(payload, raw=""):
    if (request.values.get("fmt") or "").lower() == "json":
        return jsonify(payload)
    return Response(payload["msg"] + "\n", mimetype="text/plain; charset=utf-8")


@app.route("/api/live-photo/<int:item_id>")
def api_live_photo(item_id):
    """返回某条目的 Live 图文件 URL 对（jpg + mov）。
    供 iOS 快捷指令调用：下载 jpg+mov → 创建 Live Photo → 存相册。"""
    it = get_item(item_id)
    if not it:
        return jsonify({"ok": False, "msg": "条目不存在"}), 404
    rel = it.get("local_path", "")
    if not rel:
        return jsonify({"ok": False, "msg": "无本地路径"})
    try:
        d = safe_media_path(rel)
    except ValueError:
        return jsonify({"ok": False, "msg": "路径非法"}), 403
    if not os.path.isdir(d):
        return jsonify({"ok": False, "msg": "目录不存在"})

    # 收集图片和视频，按 basename 配对
    images = {}  # basename -> rel_path
    videos = {}  # basename -> rel_path
    for f in sorted(os.listdir(d)):
        if f.startswith(".") or f == "_thumb.jpg":
            continue
        low = f.lower()
        bname = f.rsplit(".", 1)[0]
        rel_f = os.path.join(rel, f).replace("\\", "/")
        if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
            images[bname] = rel_f
        elif low.endswith((".mov", ".mp4")):
            videos[bname] = rel_f

    # 配对：basename 相同的 jpg+mov = Live Photo
    pairs = []
    for bname, img_rel in images.items():
        if bname in videos:
            pairs.append({
                "image": url_for("media", relpath=img_rel, _external=True),
                "video": url_for("media", relpath=videos[bname], _external=True),
                "basename": bname,
            })

    return jsonify({
        "ok": True,
        "item_id": item_id,
        "title": it.get("title", ""),
        "platform": it.get("platform", ""),
        "live_photos": pairs,
        "count": len(pairs),
    })


@app.route("/queue-clear-failed", methods=["POST"])
def queue_clear_failed():
    clear_failed_items()
    return redirect(url_for("queue_status"))


@app.route("/queue-clear-all", methods=["POST"])
def queue_clear_all():
    clear_queue()
    return redirect(url_for("queue_status"))


@app.route("/queue-retry", methods=["POST"])
def queue_retry():
    qid = request.form.get("id", type=int)
    if qid is not None:
        retry_queue_item(qid)
    else:
        # 不带 id = 一键重试全部失败条目
        for it in load_queue():
            if it.get("status") == "failed":
                try:
                    retry_queue_item(it["id"])
                except Exception:
                    pass
    return redirect(url_for("queue_status"))


@app.route("/queue")
def queue_status():
    q = load_queue()
    fail_count = sum(1 for it in q if it.get("status") == "failed")
    _, total = query_items(per_page=1)
    return render_template("queue.html", q=q, total=total, fail_count=fail_count, active_tab="queue")


# ─── 关注 ──────────────────────────────────────────
@app.route("/follows")
def follows_page():
    return render_template("follows.html", follows=list_follows(), active_tab="follows")


@app.route("/follows/add", methods=["POST"])
def follows_add():
    raw_url = request.form.get("url", "").strip()
    mode = request.form.get("mode", "recent20").strip() or "recent20"
    try:
        add_follow(raw_url, mode=mode)
    except ValueError as e:
        return redirect(url_for("follows_page", err=str(e)))
    except Exception as e:
        log.warning(f"添加关注失败: {e}")
        return redirect(url_for("follows_page", err=f"添加失败: {e}"))
    return redirect(url_for("follows_page"))


@app.route("/follows/<int:fid>/mode", methods=["POST"])
def follows_set_mode(fid):
    mode = (request.form.get("mode") or "").strip()
    try:
        ok = set_follow_mode(fid, mode)
    except ValueError as e:
        return redirect(url_for("follows_page", err=str(e)))
    except Exception as e:
        log.warning(f"修改关注模式失败: {e}")
        return redirect(url_for("follows_page", err=f"修改失败: {e}"))
    if not ok:
        return redirect(url_for("follows_page", err="关注记录不存在"))
    return redirect(url_for("follows_page"))


@app.route("/follows/<int:fid>/toggle", methods=["POST"])
def follows_toggle(fid):
    item = get_follow(fid)
    if item is not None:
        set_follow_enabled(fid, not bool(item["enabled"]))
    return redirect(url_for("follows_page"))


@app.route("/follows/<int:fid>/delete", methods=["POST"])
def follows_delete(fid):
    delete_follow(fid)
    return redirect(url_for("follows_page"))


@app.route("/follows/check-now", methods=["POST"])
def follows_check_now():
    # 网页跑在容器里（没有 playwright），只写触发文件；宿主机每 5 分钟的 timer 读到后强制检查
    request_check()
    return redirect(url_for("follows_page", msg="requested"))


@app.route("/api/follows")
def api_follows():
    return jsonify(list_follows())


# ─── 抖音同步 ──────────────────────────────────────────
_douyin_sync_lock = threading.Lock()
_DOUYIN_DEV_WORD_RE = re.compile(
    r"(?:cookie|sessionid|token|traceback|exception|error|timeout|timed\s*out|status_code|http|url|errno|ssl|json|playwright|[a-z]{3,})",
    re.IGNORECASE,
)


def _friendly_douyin_detail(raw, *, ok=None, kind="cookie"):
    """将内部状态说明转为非技术用户可读的友好中文，过滤英文与开发术语。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    if "超时" in text or "timeout" in low or "timed out" in low:
        return "处理超时，请稍后再试" if kind == "cookie" else "连接超时，请稍后再试"
    if "sessionid" in low or "扫码" in text or "登录" in text:
        if "缺少" in text or "未检测" in text or "missing" in low:
            return "未检测到登录信息，请先在浏览器扫码登录"
        if "过期" in text or "无效" in text or "失效" in text or "expired" in low or "invalid" in low:
            return "登录已过期，请重新扫码"
    if "cookie" in low:
        if "过期" in text or "无效" in text or "失效" in text or "空响应" in text or "expired" in low or "invalid" in low:
            return "登录已过期，请重新扫码"
        return "登录状态异常，请重新扫码"
    if (
        ok is False
        and (
            "导出失败" in text
            or "导出异常" in text
            or "退出码" in text
            or "接口错误" in text
            or "接口返回" in text
            or _DOUYIN_DEV_WORD_RE.search(text)
        )
    ):
        return "保存登录失败，请重新扫码后再试" if kind == "cookie" else "同步失败，请稍后重试或重新扫码"
    if _DOUYIN_DEV_WORD_RE.search(text) or "导出" in text or "宿主机" in text:
        if ok is True:
            return "已完成"
        return "保存登录失败，请重新扫码后再试" if kind == "cookie" else "同步失败，请稍后重试或重新扫码"
    return text


def _get_douyin_cookie_status():
    """读取抖音登录凭证文件与导出状态（仅读本地文件，不发起网络请求）"""
    state = {}
    try:
        if os.path.isfile(COOKIE_STATE):
            with open(COOKIE_STATE, "r", encoding="utf-8") as f:
                parsed = json.load(f)
                if isinstance(parsed, dict):
                    state = parsed
    except Exception:
        state = {}

    cookie_path = douyin_sync._resolve_cookie_file()
    exists = os.path.isfile(cookie_path)
    raw = ""
    if exists:
        try:
            with open(cookie_path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read().replace("\r", "").replace("\n", "").strip()
        except OSError:
            raw = ""
    has_sid = douyin_sync.has_sessionid(raw) if raw else False

    if not exists or not raw:
        status = "missing"
        status_text = "未登录"
    elif not has_sid:
        status = "expired"
        status_text = "已过期，需要重新扫码"
    else:
        status = "ok"
        status_text = "正常"

    detail = _friendly_douyin_detail(
        state.get("detail") or "",
        ok=state.get("ok"),
        kind="cookie",
    )

    return {
        "exists": exists,
        "has_sessionid": has_sid,
        "status": status,
        "status_text": status_text,
        "at": state.get("at") or "",
        "ok": state.get("ok"),
        "detail": detail,
        "export_pending": os.path.exists(COOKIE_EXPORT_TRIGGER),
    }


def _get_douyin_sync_state():
    """读取抖音同步状态并转为友好中文说明（不改变接口字段结构）"""
    raw_state = douyin_sync.read_state()
    out = {}
    for kind, entry in raw_state.items():
        if isinstance(entry, dict):
            item = dict(entry)
            item["detail"] = _friendly_douyin_detail(
                item.get("detail") or "",
                ok=item.get("ok"),
                kind="sync",
            )
            out[kind] = item
        else:
            out[kind] = entry
    return out


def _run_douyin_sync_bg(kind):
    if not _douyin_sync_lock.acquire(blocking=False):
        return
    try:
        douyin_sync.sync(kind)
    except Exception as e:
        log.warning(f"抖音同步后台任务异常 [{kind}]: {e}")
    finally:
        _douyin_sync_lock.release()


@app.route("/douyin")
def douyin_page():
    cookie = _get_douyin_cookie_status()
    sync_state = _get_douyin_sync_state()
    msg = request.args.get("msg", "").strip()
    return render_template(
        "douyin.html",
        cookie=cookie,
        sync_state=sync_state,
        sync_running=_douyin_sync_lock.locked(),
        msg=msg,
        douyin_browser_url=DOUYIN_BROWSER_URL,
        active_tab="follows",
    )


@app.route("/douyin/export", methods=["POST"])
def douyin_export():
    try:
        with open(COOKIE_EXPORT_TRIGGER, "w", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except OSError as e:
        log.warning(f"写入抖音 Cookie 导出触发文件失败: {e}")
    return redirect(url_for("douyin_page", msg="cookie_requested"))


@app.route("/douyin/sync/<kind>", methods=["POST"])
def douyin_sync_trigger(kind):
    if kind not in ("collect", "like"):
        abort(404)
    if not _douyin_sync_lock.locked():
        t = threading.Thread(target=_run_douyin_sync_bg, args=(kind,), daemon=True)
        t.start()
    return redirect(url_for("douyin_page", msg="syncing"))


@app.route("/api/douyin/status")
def api_douyin_status():
    return jsonify({
        "cookie": _get_douyin_cookie_status(),
        "sync": _get_douyin_sync_state(),
        "syncing": _douyin_sync_lock.locked(),
    })


# ─── 统计 ──────────────────────────────────────────
@app.route("/stats")
def stats():
    data = get_stats()
    platforms = data["platforms"]
    authors = data["authors"]
    trend = data["trend"]
    total = data["total"]
    max_p = max((r["c"] for r in platforms), default=1)
    max_a = max((r["c"] for r in authors), default=1)
    return render_template("stats.html",
        platforms=platforms, authors=authors, trend=trend,
        total=total, max_p=max_p, max_a=max_a, active_tab="stats",
    )


# ─── 收藏健康检查中心 ──────────────────────────────────
_HEALTH_CACHE_TTL = 600
_health_cache = {"key": None, "ts": 0.0, "data": None}
_health_cache_lock = threading.Lock()


def _get_health_report(fresh: bool = False):
    """获取收藏健康检查结果（内存缓存 120 秒，fresh=True 强制重算）"""
    key = (str(DB_PATH), str(MEDIA_ROOT))
    now = time.monotonic()
    if not fresh:
        with _health_cache_lock:
            if (
                _health_cache["data"] is not None
                and _health_cache["key"] == key
                and (now - _health_cache["ts"]) < _HEALTH_CACHE_TTL
            ):
                return _health_cache["data"]
    data = compute_health(DB_PATH, MEDIA_ROOT)
    with _health_cache_lock:
        _health_cache["key"] = key
        _health_cache["ts"] = time.monotonic()
        _health_cache["data"] = data
    return data


@app.route("/health")
def health_page():
    """收藏健康检查中心页面"""
    fresh = request.args.get("fresh", "").strip() == "1"
    report = _get_health_report(fresh=fresh)
    return render_template("health.html", report=report, active_tab="")


# ─── 存储统计 ──────────────────────────────────────────
_STORAGE_CACHE_TTL = 600
_storage_cache = {"key": None, "ts": 0.0, "data": None}
_storage_cache_lock = threading.Lock()
_INIT_COMPAT_CACHE_DIR = COMPAT_CACHE_DIR


def _resolve_storage_cache_dirs():
    """解析额外缓存目录列表（compat_cache、avatars 等），随当前 DB_PATH 动态定位"""
    db_dir = os.path.dirname(os.path.abspath(str(DB_PATH)))
    dirs = [
        os.path.join(db_dir, "compat_cache"),
        os.path.join(db_dir, "avatars"),
    ]
    if COMPAT_CACHE_DIR != _INIT_COMPAT_CACHE_DIR or os.environ.get("COMPAT_CACHE_DIR"):
        if COMPAT_CACHE_DIR and COMPAT_CACHE_DIR not in dirs:
            dirs.insert(0, COMPAT_CACHE_DIR)
    return dirs


def _get_storage_report(fresh: bool = False):
    """获取存储统计结果（内存缓存 600 秒，fresh=True 强制重算）"""
    cache_dirs = tuple(_resolve_storage_cache_dirs())
    key = (str(DB_PATH), str(MEDIA_ROOT), cache_dirs)
    now = time.monotonic()
    if not fresh:
        with _storage_cache_lock:
            if (
                _storage_cache["data"] is not None
                and _storage_cache["key"] == key
                and (now - _storage_cache["ts"]) < _STORAGE_CACHE_TTL
            ):
                return _storage_cache["data"]
    data = compute_storage(DB_PATH, MEDIA_ROOT, cache_dirs=cache_dirs)
    with _storage_cache_lock:
        _storage_cache["key"] = key
        _storage_cache["ts"] = time.monotonic()
        _storage_cache["data"] = data
    return data


@app.route("/storage")
def storage_page():
    """存储统计页面"""
    fresh = request.args.get("fresh", "").strip() == "1"
    report = _get_storage_report(fresh=fresh)
    return render_template(
        "storage.html",
        report=report,
        fmt_bytes=format_bytes,
        active_tab="",
    )


# ─── 错误页 ──────────────────────────────────────────
@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="页面不存在"), 404


@app.errorhandler(500)
def server_error(e):
    log.error(f"500 错误: {e}")
    return render_template("error.html", code=500, message="服务器内部错误"), 500


# ─── 启动 ──────────────────────────────────────────
if __name__ == "__main__":
    ensure_db()
    log.info("拾光集启动: http://0.0.0.0:8090")
    app.run(host="0.0.0.0", port=8090)
