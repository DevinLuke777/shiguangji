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
import threading
import uuid
import shutil
import urllib.request
from datetime import datetime
from urllib.parse import quote
from flask import (
    Flask, render_template, request, abort, url_for,
    Response, redirect, jsonify, send_file
)
from config import (
    DB_PATH, MEDIA_ROOT, COMPAT_CACHE_DIR, STATIC_DIR, ITEMS_PER_PAGE, VIDEO_EXT, IMAGE_EXT
)
from db import (
    init_db, migrate_db, ensure_indexes, query_items, get_item, get_item_by_url,
    delete_items_tx as db_delete_items_tx,
    get_platforms, get_authors, get_stats,
    toggle_favorite, is_favorite, favorite_ids,
    record_view, get_history, get_random_item_id, get_conn,
)
from queue_manager import (
    load_queue, add_to_queue, retry_queue_item,
    clear_queue, clear_failed_items, cleanup_queue
)
from utils import (
    list_item_files, safe_media_path, platform_label, AvatarCache,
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


# ─── 全局缓存控制 ──────────────────────────────────────
@app.after_request
def no_cache(resp):
    """页面禁缓存；头像/缩略图 1 小时缓存，其余媒体/静态文件 10 分钟缓存"""
    p = request.path
    if p.startswith("/avatar/") or (p.startswith("/media/") and p.endswith("_thumb.jpg")):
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

    total_pages = (total + per_page - 1) // per_page

    return render_template("index.html",
        items=card_items,
        columns=[card_items[0::2], card_items[1::2]],
        platforms=platforms, q=q, platform=plat,
        total=total, author=author, sort=sort, mode=mode, fav=fav,
        page=page, per_page=per_page, total_pages=total_pages,
        state=state, index_url=index_url,
        url_no_plat=index_url(platform=""),
        url_created=index_url(sort="created"),
        url_posted=index_url(sort="posted"),
        url_fav_toggle=index_url(fav="" if fav else "1"),
        url_prev=index_url(page=page - 1) if page > 1 else "",
        url_next=index_url(page=page + 1) if page < total_pages else "",
        url_cancel_search=index_url(q=""),
        url_exit_manage=index_url(mode="", page=page),
        active_tab="manage" if mode == "manage" else "index",
    )


# ─── 详情页 ──────────────────────────────────────────
@app.route("/item/<int:item_id>")
def detail(item_id):
    it = get_item(item_id)
    if not it:
        abort(404)
    files = list_item_files(it.get("local_path", ""))
    html = render_template("detail.html", it=it, files=files, fav=is_favorite(item_id))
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
    """按 detail 页同规则构建媒体列表：先独立视频（带 /compat/ 回退地址）再图片，排除同名 Live 图短片"""
    files = list_item_files(it.get("local_path") or "")
    imgs = []
    img_stems = set()
    for f in files:
        if f.lower().endswith(IMAGE_EXT):
            imgs.append(f)
            img_stems.add(f.rsplit(".", 1)[0])

    vids = []
    for f in files:
        if f.lower().endswith(VIDEO_EXT) and f.rsplit(".", 1)[0] not in img_stems:
            vids.append(f)

    media_list = []
    for f in vids:
        media_list.append({
            "type": "video",
            "url": url_for("media", relpath=f),
            "compat_url": url_for("compat", relpath=f),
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
    """沉浸式整屏浏览页：从 ?start=<item_id> 开始，缺省或无效回退最新一条，空库安全"""
    start_raw = request.args.get("start", "").strip()
    start_id = _parse_strict_int(start_raw) if start_raw else None
    target = get_item(start_id) if (start_id is not None and start_id > 0) else None
    if target is None:
        target = _get_latest_item()
    initial_items = _serialize_immersive_items([target]) if target else []
    initial_item = initial_items[0] if initial_items else None
    return render_template(
        "immersive.html",
        initial_item=initial_item,
        initial_items=initial_items,
    )


@app.route("/api/immersive/items")
def api_immersive_items():
    """沉浸浏览相邻条目流：按 id 倒序时间线，next 取更旧(id<anchor)，prev 取更新(id>anchor)"""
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

    if "anchor" not in request.args:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM items ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        return jsonify({"items": _serialize_immersive_items(rows)})

    anchor_id = _parse_strict_int(request.args.get("anchor"))
    if anchor_id is None or anchor_id <= 0:
        return jsonify({"ok": False, "msg": "anchor 参数非法", "items": []}), 400

    conn = get_conn()
    try:
        exists = conn.execute("SELECT 1 FROM items WHERE id=?", (anchor_id,)).fetchone()
        if not exists:
            return jsonify({"ok": False, "msg": "anchor 不存在", "items": []}), 404
        if direction == "next":
            rows = conn.execute(
                "SELECT * FROM items WHERE id < ? ORDER BY id DESC LIMIT ?",
                (anchor_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM items WHERE id > ? ORDER BY id ASC LIMIT ?",
                (anchor_id, limit),
            ).fetchall()
    finally:
        conn.close()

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
