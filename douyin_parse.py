"""抖音单作品解析。仅对固定的网页详情接口发送登录信息。"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from typing import Optional

import douyin_sync
from config import UA_MOBILE


# 与主页 aweme/post 共用已验证的网页参数。
WEB_BASE_PARAMS = {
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
_ORIGIN = 'https://www.douyin.com'
_DETAIL = '/aweme/v1/web/aweme/detail/'
_COOKIE_PATH = '~/.hermes/workspace/douyin_cookie.txt'
_ID_PATTERNS = (
    re.compile(r'/(?:share/)?(?:video|note|slides)/([0-9]{19})(?!\d)'),
    re.compile(r'\\?"aweme_?[iI]d\\?"\s*:\s*\\?"?([0-9]{19})(?!\d)'),
    re.compile(r'\\?/(?:share\\?/)?(?:video|note|slides)\\?/([0-9]{19})(?!\d)'),
    re.compile(r'[?&](?:modal_id|aweme_id|item_ids|vid)=([0-9]{19})(?!\d)'),
)


class CookieError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_PUBLIC = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SIGNED = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def read_cookie() -> str:
    try:
        with open(os.path.expanduser(_COOKIE_PATH), encoding='utf-8') as f:
            raw = ''.join(f.read().splitlines()).strip()
    except (OSError, UnicodeError):
        raise CookieError(f'抖音 Cookie 文件缺失或不可读，请检查 {_COOKIE_PATH}') from None
    if not raw.isascii() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise CookieError(f'抖音 Cookie 格式异常，请更新 {_COOKIE_PATH}')
    if not douyin_sync.has_sessionid(raw):
        raise CookieError(f'抖音 Cookie 缺少有效登录态，请更新 {_COOKIE_PATH}')
    return raw


def extract_douyin_id_from_text(text: str) -> Optional[str]:
    if isinstance(text, str):
        for pattern in _ID_PATTERNS:
            match = pattern.search(text)
            if match:
                return match[1]
    return None


def resolve_id(url: str) -> str:
    """短链只展开一次，优先从最终地址取 ID，必要时再读页面。"""
    if not isinstance(url, str) or not url:
        raise ValueError('抖音作品链接为空')
    short = re.search(r'(?:https?:)?//v\.douyin\.com/([A-Za-z0-9_-]+)/?', url)
    if short:
        req = urllib.request.Request(f'https://v.douyin.com/{short[1]}/', headers={'User-Agent': UA_MOBILE})
        try:
            resp = _PUBLIC.open(req, timeout=15)
        except urllib.error.HTTPError as exc:
            resp = exc
        with closing(resp):
            item_id = extract_douyin_id_from_text(urllib.parse.unquote(resp.geturl()))
            if not item_id:
                item_id = extract_douyin_id_from_text(resp.read(1024 * 1024).decode('utf-8', 'ignore'))
            if not item_id and isinstance(resp, urllib.error.HTTPError):
                raise resp
    else:
        item_id = extract_douyin_id_from_text(url)
    if not item_id:
        raise ValueError('无法提取抖音作品 ID')
    return item_id


def _urls(addr):
    urls = addr.get('url_list') if isinstance(addr, dict) else None
    if not isinstance(urls, list):
        return []
    out = []
    for u in urls:
        if not isinstance(u, str):
            continue
        u = u.strip()
        if u.startswith('//'):
            u = 'https:' + u
        if u.startswith(('https://', 'http://')) and u not in out:
            out.append(u)
    return out


def _play_url(video):
    urls = _urls(video.get('play_addr')) if isinstance(video, dict) else []
    return urls[0] if urls else ''


def parse_detail(body: bytes, item_id: str) -> dict:
    if not body.strip() or body.strip() == b'blocked' or b'ArgusSecurityPlugin' in body:
        raise RuntimeError('抖音详情为空或被拦截，请检查登录态')
    try:
        data = json.loads(body)
    except ValueError:
        raise RuntimeError('抖音详情响应不是有效 JSON') from None
    if not isinstance(data, dict) or data.get('status_code') != 0:
        raise RuntimeError('抖音详情接口返回异常状态')
    item = data.get('aweme_detail')
    if not isinstance(item, dict) or not item:
        filtered = data.get('filter_detail')
        if isinstance(filtered, dict) and filtered.get('filter_reason') == 'status_deleted':
            raise RuntimeError('抖音作品已删除 (status_deleted)')
        raise RuntimeError('抖音详情缺少作品数据')
    if str(item.get('aweme_id')) != item_id:
        raise RuntimeError('抖音详情作品 ID 不匹配')
    author = item.get('author') or {}
    avatar = next((u for k in ('avatar_thumb', 'avatar_medium', 'avatar_larger')
                   for u in _urls(author.get(k))), None)
    # 图文也有顶层 video.play_addr，不能用它替代原图或逐图实况。
    raw_images = item.get('images') or []
    if not isinstance(raw_images, list) or (item.get('aweme_type') == 68 and not raw_images):
        raise RuntimeError('抖音图文详情缺少有效图片列表')
    images = []
    for img in raw_images:
        urls = _urls(img)
        images.append({
            'url': urls[0] if urls else '', 'fallback_urls': urls[1:],
            'live_photo_url': _play_url(img.get('video')) if isinstance(img, dict) else '',
        })
    return {
        'title': item.get('desc'), 'author': {'name': author.get('nickname'), 'avatar': avatar},
        'video_url': '' if images else _play_url(item.get('video')), 'images': images,
    }


def get_detail(item_id: str) -> dict:
    if not re.fullmatch(r'[0-9]{19}', item_id):
        raise ValueError('抖音作品 ID 无效')
    query, headers = douyin_sync.signed(
        _DETAIL, dict(WEB_BASE_PARAMS, aweme_id=item_id), f'{_ORIGIN}/video/{item_id}', read_cookie())
    if 'x-secsdk-web-signature' not in headers:
        raise CookieError('抖音 Cookie 缺少网页签名所需字段，请更新登录态')
    req = urllib.request.Request(f'{_ORIGIN}{_DETAIL}?{query}', headers=headers)
    try:
        with _SIGNED.open(req, timeout=25) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(f'抖音详情 HTTP {exc.code}') from None
    except ValueError:
        raise CookieError('抖音 Cookie 格式异常，请更新登录态') from None
    return parse_detail(body, item_id)
