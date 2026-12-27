#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小红书官方签名接口下载器（图文原图 + 实况 Live 图 + 视频）

用法（必须用 xhs-downloader 的 venv python 执行）：
    <venv>/bin/python xhs_api.py "<笔记URL>" <输出目录>

成功：把下载到的文件移进 <输出目录>，最后一行打印 JSON：
  图文/图集：
    {
      "ok": true,
      "nid": "<作品ID>",
      "items": [{"index": 1, "file": "xxx_1.png", "source_url": "https://..."}],
      "live_items": [{"index": 1, "file": "xxx_1.mp4", "source_url": "https://..."}],
      "files": ["xxx_1.png", ...],
      "live": ["xxx_1.mp4", ...]
    }
  视频笔记（保留兼容）：
    {"ok": true, "nid": "<作品ID>", "files": ["xxx.mp4"], "live": []}
失败：打印 {"ok": false, "msg": "..."} 并退出非 0
"""
import asyncio
import glob
import json
import os
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
from urllib.parse import urlparse

REPO = os.environ.get("XHS_DIR") or "/home/16675244747/.hermes/workspace/xhs-downloader"
if REPO and REPO not in sys.path:
    sys.path.insert(0, REPO)
os.environ.pop("PYTHONPATH", None)

try:
    from source import XHS  # noqa: E402
except ImportError:
    XHS = None  # 允许无依赖环境导入本模块并进行 mock 单测

COOKIE_FILE = os.environ.get("XHS_COOKIE_FILE", "")

_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "webp", "gif", "heic", "avif"})
_VIDEO_EXTS = frozenset({"mp4", "mov"})
_VIDEO_TYPES = frozenset({"视频", "video"})
_IMAGE_TYPES = frozenset({"图文", "图集", "image", "images", "album", "normal"})

_URL_NID_RE = re.compile(
    r"https?://(?:www\.)?(?:xiaohongshu|rednote)\.com/"
    r"(?:explore|discovery/item|user/profile/[^/?#\s]+)/([^/?#\s]+)",
    re.IGNORECASE,
)
_IDX_ONLY_RE = re.compile(r"^([1-9]\d*)$")
_LIVE_TAIL_PATTERNS = (
    re.compile(r"^([1-9]\d*)$"),
    re.compile(r"^live_?([1-9]\d*)$", re.IGNORECASE),
    re.compile(r"^([1-9]\d*)_live$", re.IGNORECASE),
)
_IMG_SUFFIX_RE = re.compile(r"_([1-9]\d*)$")
_LIVE_SUFFIX_PATTERNS = (
    re.compile(r"_([1-9]\d*)_live$", re.IGNORECASE),
    re.compile(r"(?:^|_)live_?([1-9]\d*)$", re.IGNORECASE),
    re.compile(r"_([1-9]\d*)$"),
)

_LAST_CAPTURE = {}


class ManifestError(ValueError):
    """作品元数据或下载产物缺失、错配或无法建立 1..N 映射时抛出。"""


def _unesc(u):
    return (u or "").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")


def _norm_xhs_url(url):
    if not isinstance(url, str):
        return ""
    s = _unesc(url).strip()
    if not s or any(ch.isspace() for ch in s):
        return ""
    if s.startswith("//"):
        s = "https:" + s
    low = s.lower()
    if not (low.startswith("https://") or low.startswith("http://")):
        return ""
    rest = s.split("://", 1)[1]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host:
        return ""
    parsed = urlparse(s)
    if parsed.netloc.lower() == "ci.xiaohongshu.com" and not parsed.path.strip("/"):
        return ""
    return s


def _extract_nid_from_url(url):
    if not isinstance(url, str) or not url.strip():
        return ""
    m = _URL_NID_RE.search(url.strip())
    return m.group(1).strip() if m else ""


def _to_plain(obj):
    if isinstance(obj, SimpleNamespace):
        return {k: _to_plain(v) for k, v in vars(obj).items()}
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    data = getattr(obj, "data", None)
    if isinstance(data, SimpleNamespace):
        return _to_plain(data)
    return obj


def _xhs_entry_sources(im):
    """与 worker 端 _xhs_entry_sources 对齐，提取 (fid, orig, primary_url, ordered, live)。"""
    if not isinstance(im, dict):
        return ("", "", "", [], "")
    raw_fid = im.get("fileId")
    fid = ""
    if isinstance(raw_fid, str):
        cand_fid = raw_fid.strip()
        if (
            cand_fid
            and not any(ch.isspace() for ch in cand_fid)
            and not cand_fid.startswith("/")
            and "?" not in cand_fid
            and "#" not in cand_fid
            and ".." not in cand_fid
        ):
            fid = cand_fid
    orig = f"https://ci.xiaohongshu.com/{fid}?imageView2/format/png" if fid else ""

    primary_url = ""
    for key in ("urlDefault", "urlPre", "url"):
        cand = _norm_xhs_url(im.get(key))
        if cand:
            primary_url = cand
            break
    info_list = im.get("infoList") if isinstance(im.get("infoList"), list) else []
    if not primary_url:
        for info in info_list:
            if isinstance(info, dict) and info.get("imageScene") == "WB_DFT":
                cand = _norm_xhs_url(info.get("url"))
                if cand:
                    primary_url = cand
                    break
    if not primary_url:
        for info in info_list:
            if isinstance(info, dict):
                cand = _norm_xhs_url(info.get("url"))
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
    for key in ("urlDefault", "urlPre", "url"):
        _add(_norm_xhs_url(im.get(key)))
    for info in info_list:
        if isinstance(info, dict) and info.get("imageScene") == "WB_DFT":
            _add(_norm_xhs_url(info.get("url")))
    for info in info_list:
        if isinstance(info, dict):
            _add(_norm_xhs_url(info.get("url")))

    live = ""
    stream = im.get("stream")
    if isinstance(stream, dict):
        for arr in stream.values():
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                live = _norm_xhs_url(arr[0].get("masterUrl") or arr[0].get("url") or "")
                if live:
                    break
    lp = im.get("livePhoto")
    if isinstance(lp, str):
        lp_url = _norm_xhs_url(lp)
        if lp_url:
            live = lp_url
    return (fid, orig, primary_url, ordered, live)


def _select_record(extract_result):
    if isinstance(extract_result, dict):
        record = extract_result
    elif isinstance(extract_result, (list, tuple)):
        if len(extract_result) != 1:
            raise ManifestError(f"期望返回 1 条作品记录，实际为 {len(extract_result)} 条")
        record = extract_result[0]
    else:
        raise ManifestError("extract 未返回有效的作品记录")
    if not isinstance(record, dict) or not record:
        raise ManifestError("作品记录为空或结构非法")
    return record


def _extract_nid(record, raw_note=None):
    candidates = [
        record.get("作品ID"),
        record.get("noteId"),
        record.get("note_id"),
    ]
    if isinstance(raw_note, dict):
        candidates.append(raw_note.get("noteId"))
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if (
            val
            and not any(ch.isspace() for ch in val)
            and "/" not in val
            and "\\" not in val
            and "?" not in val
            and "#" not in val
            and ".." not in val
        ):
            return val
    return ""


def _parse_media_file(filename, expected_prefix=""):
    """解析图文/图集下载文件，返回 ('image' | 'live', 1-based index)。"""
    if not isinstance(filename, str) or not filename or os.path.basename(filename) != filename:
        raise ManifestError(f"非法文件名: {filename!r}")
    stem, dot, ext = filename.rpartition(".")
    if not dot or not stem or not ext:
        raise ManifestError(f"文件名缺少扩展名: {filename}")
    ext_low = ext.lower()
    if ext_low in _IMAGE_EXTS:
        kind = "image"
    elif ext_low in _VIDEO_EXTS:
        kind = "live"
    else:
        raise ManifestError(f"无法识别的媒体文件类型: {filename}")

    if expected_prefix:
        prefix_with_sep = expected_prefix + "_"
        if not stem.startswith(prefix_with_sep):
            raise ManifestError(f"文件 {filename} 与下载前缀 {expected_prefix} 不匹配")
        tail = stem[len(prefix_with_sep):]
        if kind == "image":
            m = _IDX_ONLY_RE.match(tail)
            if m:
                return kind, int(m.group(1))
        else:
            for pat in _LIVE_TAIL_PATTERNS:
                m = pat.match(tail)
                if m:
                    return kind, int(m.group(1))
        raise ManifestError(f"文件 {filename} 无法提取有效序号")

    if kind == "image":
        m = _IMG_SUFFIX_RE.search(stem)
        if m:
            return kind, int(m.group(1))
    else:
        for pat in _LIVE_SUFFIX_PATTERNS:
            m = pat.search(stem)
            if m:
                return kind, int(m.group(1))
    raise ManifestError(f"文件 {filename} 无法提取有效序号")


def build_manifest(extract_result, filenames, *, url="", raw_note=None, download_meta=None):
    """根据 extract 返回值与下载文件构建 worker 可校验清单；缺字段或错配直接抛 ManifestError。"""
    if not isinstance(filenames, (list, tuple)) or not filenames:
        raise ManifestError("没有下载到任何文件")
    clean_names = []
    seen_names = set()
    for name in filenames:
        if not isinstance(name, str) or not name or os.path.basename(name) != name:
            raise ManifestError(f"非法文件名: {name!r}")
        if name in seen_names:
            raise ManifestError(f"存在重复文件名: {name}")
        seen_names.add(name)
        clean_names.append(name)

    record = _select_record(extract_result)
    plain_note = _to_plain(raw_note) if raw_note is not None else None
    if plain_note is not None and not isinstance(plain_note, dict):
        plain_note = None

    raw_type = record.get("作品类型")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise ManifestError("缺少作品类型字段")
    work_type = raw_type.strip().lower()

    nid = _extract_nid(record, plain_note)
    url_nid = _extract_nid_from_url(url)
    if nid and url_nid and nid.lower() != url_nid.lower():
        raise ManifestError(f"作品ID与目标链接不匹配: expected={url_nid}, actual={nid}")

    if work_type in _VIDEO_TYPES:
        files, lives = [], []
        for name in clean_names:
            (lives if "_live" in name.lower() else files).append(name)
        if not files:
            raise ManifestError("视频笔记未下载到主视频文件")
        payload = {"ok": True, "files": files, "live": lives}
        if nid:
            payload["nid"] = nid
        return payload

    if work_type not in _IMAGE_TYPES:
        raise ManifestError(f"不支持或未知的作品类型: {raw_type}")

    if not nid:
        raise ManifestError("图文笔记缺少有效的作品ID(nid)")

    raw_dl_urls = record.get("下载地址")
    if not isinstance(raw_dl_urls, (list, tuple)) or not raw_dl_urls:
        raise ManifestError("图文笔记缺少有效的下载地址列表")
    expected_count = len(raw_dl_urls)

    raw_image_list = None
    if isinstance(plain_note, dict) and "imageList" in plain_note:
        il = plain_note.get("imageList")
        if not isinstance(il, list) or len(il) != expected_count:
            raise ManifestError("原始 imageList 长度与下载地址不一致")
        if not all(isinstance(im, dict) for im in il):
            raise ManifestError("原始 imageList 存在非对象条目")
        raw_image_list = il

    raw_live_urls = record.get("动图地址")
    if raw_live_urls is None:
        live_urls_list = [None] * expected_count
    elif isinstance(raw_live_urls, (list, tuple)):
        if len(raw_live_urls) != expected_count:
            raise ManifestError(
                f"动图地址长度与下载地址不一致: lives={len(raw_live_urls)}, urls={expected_count}"
            )
        live_urls_list = list(raw_live_urls)
    else:
        raise ManifestError("动图地址字段类型非法")

    image_source_urls = []
    live_source_urls = []
    for i in range(expected_count):
        dl_url = _norm_xhs_url(raw_dl_urls[i])
        if not dl_url:
            raise ManifestError(f"第 {i + 1} 张图片缺少有效的下载地址")
        live_dl_url = _norm_xhs_url(live_urls_list[i])
        if raw_image_list is not None:
            _fid, orig, primary_url, cand_urls, canonical_live = _xhs_entry_sources(raw_image_list[i])
            if dl_url in cand_urls:
                img_url = dl_url
            elif orig:
                img_url = orig
            elif primary_url:
                img_url = primary_url
            else:
                img_url = ""
            live_url = canonical_live or live_dl_url
        else:
            img_url = dl_url
            live_url = live_dl_url
        if not img_url:
            raise ManifestError(f"第 {i + 1} 张图片缺少有效的 source_url")
        image_source_urls.append(img_url)
        live_source_urls.append(live_url)

    expected_prefix = ""
    if isinstance(download_meta, dict) and isinstance(download_meta.get("filename"), str):
        expected_prefix = download_meta["filename"]

    image_files_by_idx = {}
    live_files_by_idx = {}
    for name in clean_names:
        kind, idx = _parse_media_file(name, expected_prefix=expected_prefix)
        if idx < 1 or idx > expected_count:
            raise ManifestError(f"文件 {name} 的序号 {idx} 超出图集范围 1..{expected_count}")
        if kind == "image":
            if idx in image_files_by_idx:
                raise ManifestError(f"图片序号 {idx} 存在重复文件: {image_files_by_idx[idx]}, {name}")
            image_files_by_idx[idx] = name
        else:
            if idx in live_files_by_idx:
                raise ManifestError(f"实况序号 {idx} 存在重复文件: {live_files_by_idx[idx]}, {name}")
            live_files_by_idx[idx] = name

    missing_indices = [i for i in range(1, expected_count + 1) if i not in image_files_by_idx]
    if missing_indices:
        raise ManifestError(f"图片下载不完整，缺失序号: {missing_indices} (期望 1..{expected_count})")

    items = [
        {
            "index": i,
            "file": image_files_by_idx[i],
            "source_url": image_source_urls[i - 1],
        }
        for i in range(1, expected_count + 1)
    ]

    live_items = []
    for i in sorted(live_files_by_idx):
        lurl = live_source_urls[i - 1]
        if not lurl:
            raise ManifestError(f"第 {i} 张实况文件 {live_files_by_idx[i]} 缺少有效的 source_url")
        live_items.append(
            {
                "index": i,
                "file": live_files_by_idx[i],
                "source_url": lurl,
            }
        )

    return {
        "ok": True,
        "nid": nid,
        "items": items,
        "live_items": live_items,
        "files": [item["file"] for item in items],
        "live": [litem["file"] for litem in live_items],
    }


def _get_xhs_cls():
    if XHS is not None:
        return XHS
    repo = os.environ.get("XHS_DIR") or REPO
    if repo and repo not in sys.path:
        sys.path.insert(0, repo)
    from source import XHS as xhs_cls  # noqa: E402

    return xhs_cls


async def _run(url, work):
    _LAST_CAPTURE.clear()
    cookie = ""
    cookie_file = COOKIE_FILE or os.environ.get("XHS_COOKIE_FILE", "")
    if cookie_file and os.path.isfile(cookie_file):
        with open(cookie_file, encoding="utf-8") as f:
            cookie = f.read().strip()
    xhs_cls = _get_xhs_cls()
    async with xhs_cls(
        work_path=work,
        folder_name="Download",
        name_format="作品ID",
        image_format="PNG",
        cookie=cookie,
        folder_mode=False,
        author_archive=False,
        download_record=False,
        record_data=False,
        note_format="",
        image_download=True,
        video_download=True,
        video_cover_download=False,
        live_download=True,          # 关键：实况图
        write_mtime=False,
        timeout=20,
        max_retry=3,
    ) as xhs:
        captured_notes = []
        captured_downloads = []

        explore_obj = getattr(xhs, "explore", None)
        orig_explore_run = getattr(explore_obj, "run", None) if explore_obj is not None else None
        if callable(orig_explore_run):
            def _wrapped_explore_run(namespace, *args, **kwargs):
                captured_notes.append(_to_plain(namespace))
                return orig_explore_run(namespace, *args, **kwargs)

            explore_obj.run = _wrapped_explore_run

        dl_obj = getattr(xhs, "downloader", None)
        orig_dl_run = getattr(dl_obj, "run", None) if dl_obj is not None else None
        if callable(orig_dl_run):
            async def _wrapped_dl_run(urls, lives, index, path, filename, type_, *args, **kwargs):
                result = await orig_dl_run(urls, lives, index, path, filename, type_, *args, **kwargs)
                captured_downloads.append(
                    {
                        "urls": list(urls) if isinstance(urls, (list, tuple)) else [],
                        "lives": list(lives) if isinstance(lives, (list, tuple)) else [],
                        "path": str(path) if path is not None else "",
                        "filename": filename if isinstance(filename, str) else "",
                        "type": type_,
                        "results": list(result) if isinstance(result, (list, tuple)) else [],
                    }
                )
                return result

            dl_obj.run = _wrapped_dl_run

        try:
            return await xhs.extract(url, download=True)
        finally:
            if callable(orig_explore_run):
                explore_obj.run = orig_explore_run
            if callable(orig_dl_run):
                dl_obj.run = orig_dl_run
            if len(captured_notes) == 1:
                _LAST_CAPTURE["raw_note"] = captured_notes[0]
            if len(captured_downloads) == 1:
                _LAST_CAPTURE["download_meta"] = captured_downloads[0]


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) < 2:
        print(json.dumps({"ok": False, "msg": "用法: xhs_api.py <url> <outdir>"}, ensure_ascii=False))
        return 2
    url, outdir = args[0], args[1]
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="xhs_api_")
    try:
        _LAST_CAPTURE.clear()
        data = asyncio.run(_run(url, work))
        raw_note = _LAST_CAPTURE.get("raw_note")
        download_meta = _LAST_CAPTURE.get("download_meta")
        src_files = sorted(
            p
            for p in glob.glob(os.path.join(work, "Download", "**", "*"), recursive=True)
            if os.path.isfile(p) and not p.endswith(".db")
        )
        if not src_files:
            print(
                json.dumps(
                    {"ok": False, "msg": f"没有下载到文件 data={str(data)[:120]}"},
                    ensure_ascii=False,
                )
            )
            return 3
        name_to_path = {}
        for p in src_files:
            name = os.path.basename(p)
            if name in name_to_path:
                raise ManifestError(f"下载目录存在重名文件: {name}")
            name_to_path[name] = p

        manifest = build_manifest(
            data,
            list(name_to_path.keys()),
            url=url,
            raw_note=raw_note,
            download_meta=download_meta,
        )
        for name in manifest["files"] + manifest["live"]:
            shutil.move(name_to_path[name], os.path.join(outdir, name))
        print(json.dumps(manifest, ensure_ascii=False))
        return 0
    except ManifestError as e:
        print(json.dumps({"ok": False, "msg": str(e)[:240]}, ensure_ascii=False))
        return 3
    except Exception as e:
        print(json.dumps({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:160]}"}, ensure_ascii=False))
        return 4
    finally:
        _LAST_CAPTURE.clear()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
