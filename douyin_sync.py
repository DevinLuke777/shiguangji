#!/usr/bin/env python3
"""
拾光集 · 抖音收藏/点赞同步模块
使用已验证的抖音网页签名接口拉取自己的收藏/点赞列表，去重后加入下载队列。
"""
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Tuple

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_LOCAL_COOKIE_FILE = os.path.join(_BASE_DIR, ".douyin_cookie.txt")
_HOST_COOKIE_FILE = os.path.expanduser("~/.hermes/workspace/douyin_cookie.txt")

COOKIE_FILE = _LOCAL_COOKIE_FILE
SYNC_STATE = os.path.join(_BASE_DIR, ".douyin_sync_state.json")
VALID_KINDS = ("collect", "like")
KNOWN_STREAK_LIMIT = 20

SALT = "A96D855A08C0A9707F8BEF0D9A527E4E"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

BASE = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "pc_client_type": "1",
    "pc_libra_divert": "Windows",
    "cookie_enabled": "true",
    "browser_language": "zh-CN",
    "browser_platform": "Win32",
    "browser_name": "Chrome",
    "browser_online": "true",
    "engine_name": "Blink",
    "os_name": "Windows",
    "os_version": "10",
    "device_memory": "8",
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": "0",
    "update_version_code": "170400",
    "whale_cut_token": "",
    "version_code": "290100",
    "version_name": "29.1.0",
    "screen_width": "1920",
    "screen_height": "1080",
    "browser_version": "130.0.0.0",
    "engine_version": "130.0.0.0",
    "cpu_core_num": "12",
    "from_user_page": "1",
    "locate_query": "false",
    "need_time_list": "1",
    "show_live_replay_strategy": "1",
    "time_list_query": "0",
}

_state_lock = threading.Lock()


def has_sessionid(cookie: str) -> bool:
    """判断 Cookie 字符串中是否包含非空的 sessionid。"""
    if not cookie:
        return False
    for part in cookie.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip().lower() == "sessionid" and v.strip():
                return True
    return False


def _resolve_cookie_file() -> str:
    """优先使用项目目录 .douyin_cookie.txt，其次回退到宿主机 ~/.hermes/workspace/douyin_cookie.txt。"""
    if os.path.isfile(COOKIE_FILE):
        return COOKIE_FILE
    if COOKIE_FILE == _LOCAL_COOKIE_FILE and os.path.isfile(_HOST_COOKIE_FILE):
        return _HOST_COOKIE_FILE
    return COOKIE_FILE


def _cookie_raw() -> str:
    """读取本地 Cookie 字符串（去换行）；文件不存在、为空或无 sessionid 时返回空串。"""
    path = _resolve_cookie_file()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read().replace("\r", "").replace("\n", "").strip()
    except OSError:
        return ""
    if not raw or not has_sessionid(raw):
        return ""
    return raw


def enc(s: Any) -> str:
    return urllib.parse.quote(str(s), safe="-._~*")


def _cookie_ctx(cookie: str) -> Tuple[str, str]:
    cm: Dict[str, str] = {}
    for part in cookie.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k and k not in cm:
                cm[k] = v.strip()
    uifid = next((v for k, v in cm.items() if k.lower() in ("uifid", "uifid_temp", "uifidtemp")), "")
    return uifid, cm.get("s_v_web_id", "")


def signed(path: str, params: Dict[str, Any], referer: str, cookie: str) -> Tuple[str, Dict[str, str]]:
    """返回 (query_str, headers)；GET 用 query；POST 时 query 拼在 URL，表单 body 单独传。"""
    uifid, sv = _cookie_ctx(cookie)
    pairs = list(params.items())
    ts = ""
    if uifid:
        if sv:
            pairs += [("verifyFp", sv), ("fp", sv)]
        ts = str(int(time.time()))
        pairs += [("uifid", uifid), ("timestamp", ts)]
    q = "&".join(enc(k) + "=" + enc(v) for k, v in pairs)
    h = {
        "User-Agent": UA,
        "Referer": referer,
        "Origin": "https://www.douyin.com",
        "Accept": "application/json, text/plain, */*",
        "Cookie": cookie,
    }
    if uifid:
        sig = hashlib.md5(f"{uifid}_{ts}_{SALT}_{q}".encode()).hexdigest()
        q += "&x-secsdk-web-signature=" + sig
        h.update({"uifid": uifid, "x-secsdk-web-signature": sig, "x-secsdk-web-expire": ts})
    return q, h


def _read_json(req: urllib.request.Request, timeout: int = 25) -> Dict[str, Any]:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "ignore")
    if not body.strip():
        raise RuntimeError("抖音接口返回空响应，可能 Cookie 已过期")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise RuntimeError("抖音接口返回格式异常")
    return data


def self_profile(cookie: str) -> Dict[str, Any]:
    q, h = signed("/aweme/v1/web/user/profile/self/", dict(BASE), "https://www.douyin.com/", cookie)
    req = urllib.request.Request("https://www.douyin.com/aweme/v1/web/user/profile/self/?" + q, headers=h)
    data = _read_json(req, timeout=25)
    user = data.get("user")
    return user if isinstance(user, dict) else {}


def collect_page(cookie: str, cursor: str = "0", count: str = "20") -> Dict[str, Any]:
    """收藏（favorite_collection）一页：POST，count/cursor 放表单 body，csrf DOWNGRADE。"""
    q, h = signed(
        "/aweme/v1/web/aweme/listcollection/",
        dict(BASE),
        "https://www.douyin.com/user/self?from_tab_name=main&showTab=favorite_collection",
        cookie,
    )
    h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    h["x-secsdk-csrf-token"] = "DOWNGRADE"
    data = f"count={enc(count)}&cursor={enc(cursor)}".encode()
    req = urllib.request.Request(
        "https://www.douyin.com/aweme/v1/web/aweme/listcollection/?" + q,
        data=data,
        headers=h,
        method="POST",
    )
    return _read_json(req, timeout=25)


def favorite_page(cookie: str, sec_uid: str, cursor: str = "0", count: str = "20") -> Dict[str, Any]:
    """点赞（喜欢）一页：GET，需当前账号 sec_user_id。"""
    params = dict(BASE)
    params.update({"sec_user_id": sec_uid, "max_cursor": str(cursor), "count": str(count)})
    params["version_code"] = "170400"
    params["version_name"] = "17.4.0"
    q, h = signed("/aweme/v1/web/aweme/favorite", params, "https://www.douyin.com/user/self?showTab=like", cookie)
    req = urllib.request.Request("https://www.douyin.com/aweme/v1/web/aweme/favorite?" + q, headers=h)
    return _read_json(req, timeout=25)


def _has_more(val: Any) -> bool:
    if val is None or val is False:
        return False
    if isinstance(val, (int, float)):
        return val != 0
    return str(val).strip().lower() not in ("", "0", "false", "none")


def _is_known(vid: str) -> bool:
    import db

    key = f"dy:{vid}"
    return bool(db.get_item_by_content_key(key)) or db.is_deleted_key(key)


def fetch_collect_all(cookie: str, max_pages: int = 20) -> List[Dict[str, Any]]:
    return _fetch_all(cookie, max_pages)


def fetch_favorite_all(cookie: str, sec_uid: str, max_pages: int = 30) -> List[Dict[str, Any]]:
    return _fetch_all(cookie, max_pages, sec_uid)


def _fetch_all(cookie: str, max_pages: int, sec_uid: str | None = None) -> List[Dict[str, Any]]:
    """收藏与点赞共用翻页逻辑。连续命中数跨页累计，只统计去重后的有效 ID。"""
    cursor = "0"
    items: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_cursors = set()
    known_streak = 0
    for page in range(max(0, int(max_pages))):
        if page > 0:
            time.sleep(random.uniform(1.0, 3.0))
        if sec_uid is None:
            data = collect_page(cookie, cursor=cursor, count="20")
        else:
            data = favorite_page(cookie, sec_uid, cursor=cursor, count="20")
        if data.get("status_code") not in (None, 0):
            msg = data.get("status_msg") or f"接口错误 status_code={data.get('status_code')}"
            raise RuntimeError(str(msg))
        aweme_list = data.get("aweme_list") or []
        for it in aweme_list:
            if not isinstance(it, dict):
                continue
            vid = str(it.get("aweme_id") or "").strip()
            if not vid or vid in seen_ids:
                continue
            seen_ids.add(vid)
            items.append(it)
            known_streak = known_streak + 1 if _is_known(vid) else 0
            if known_streak >= KNOWN_STREAK_LIMIT:
                return items
        if not _has_more(data.get("has_more")):
            break
        next_cursor = data.get("max_cursor") if sec_uid is not None else None
        if next_cursor is None:
            next_cursor = data.get("cursor")
        if next_cursor is None:
            break
        next_cursor_str = str(next_cursor).strip()
        if not next_cursor_str or next_cursor_str == cursor or next_cursor_str in seen_cursors:
            break
        seen_cursors.add(cursor)
        cursor = next_cursor_str
    return items


def read_state() -> Dict[str, Any]:
    """读取 .douyin_sync_state.json；不存在或损坏时返回空字典。"""
    try:
        if not os.path.isfile(SYNC_STATE):
            return {}
        with open(SYNC_STATE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(d: Dict[str, Any]) -> None:
    """原子写入 .douyin_sync_state.json。"""
    parent = os.path.dirname(os.path.abspath(SYNC_STATE))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{SYNC_STATE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SYNC_STATE)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        with open(SYNC_STATE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)


def _update_kind_state(
    kind: str,
    *,
    added: int,
    total: int,
    skipped: int,
    ok: bool,
    detail: str,
) -> Dict[str, Any]:
    entry = {
        "at": (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S"),
        "added": int(added),
        "total": int(total),
        "skipped": int(skipped),
        "ok": bool(ok),
        "detail": str(detail or ""),
    }
    with _state_lock:
        state = read_state()
        state[kind] = entry
        write_state(state)
    return entry


def sync(kind: str) -> Dict[str, Any]:
    """同步抖音我的收藏（collect）或我的点赞（like）到下载队列。"""
    if kind not in VALID_KINDS:
        raise ValueError(f"不支持的同步类型: {kind}（可选: collect / like）")

    cookie = _cookie_raw()
    if not cookie:
        return _update_kind_state(
            kind,
            added=0,
            total=0,
            skipped=0,
            ok=False,
            detail="cookie 无效/过期，请重新扫码",
        )

    added = 0
    total = 0
    skipped = 0
    try:
        profile = self_profile(cookie)
        sec_uid = str(profile.get("sec_uid") or "").strip()
        uid = str(profile.get("uid") or "").strip()
        if (not sec_uid and not uid) or (kind == "like" and not sec_uid):
            return _update_kind_state(
                kind,
                added=0,
                total=0,
                skipped=0,
                ok=False,
                detail="cookie 无效/过期，请重新扫码",
            )

        if kind == "collect":
            aweme_list = fetch_collect_all(cookie)
        else:
            aweme_list = fetch_favorite_all(cookie, sec_uid)

        import queue_manager

        seen_vids = set()
        vids: List[str] = []
        for it in aweme_list:
            if not isinstance(it, dict):
                continue
            vid = str(it.get("aweme_id") or "").strip()
            if vid and vid not in seen_vids:
                seen_vids.add(vid)
                vids.append(vid)

        total = len(vids)
        for vid in vids:
            # 翻页期间用户可能刚删除了作品，入队前再查一次。
            if _is_known(vid):
                skipped += 1
                continue
            res = queue_manager.add_to_queue(f"https://www.douyin.com/video/{vid}")
            # add_to_queue 重置旧失败任务也会返回 ok，只有新建队列记录才算新增。
            if (isinstance(res, dict) and res.get("ok")
                    and res.get("msg") != "已重新入队（重置原失败记录）"):
                added += 1
            else:
                skipped += 1

        return _update_kind_state(
            kind,
            added=added,
            total=total,
            skipped=skipped,
            ok=True,
            detail="",
        )
    except Exception as e:
        detail = (str(e).strip() or type(e).__name__)[:300]
        return _update_kind_state(
            kind,
            added=added,
            total=total,
            skipped=skipped,
            ok=False,
            detail=detail,
        )


def main(argv: List[str]) -> int:
    if len(argv) < 2 or argv[1] not in VALID_KINDS:
        print(f"Usage: {argv[0]} <collect|like>", file=sys.stderr)
        return 2
    res = sync(argv[1])
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
