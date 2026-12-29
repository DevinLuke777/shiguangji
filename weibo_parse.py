"""微博分享链接、移动端帖子详情和媒体候选。默认直连，无需登录。"""
import html
import json
import os
import re
import urllib.error
import urllib.parse as urlparse
import urllib.request as request

from weibo_live import UA


class _NoRedirect(request.HTTPRedirectHandler):
    # 短链只读取 Location，校验目标后再决定是否需要下一跳。
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener(*handlers):
    proxy = os.getenv('WEIBO_PROXY_URL')
    proxies = {'http': proxy, 'https': proxy} if proxy else {}
    return request.build_opener(request.ProxyHandler(proxies), *handlers)


_SHORT = _opener(_NoRedirect())
_OPENER = _opener()
_HEADERS = {'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest',
            'Referer': 'https://m.weibo.cn/'}
_HOSTS = {'weibo.com', 'www.weibo.com', 'm.weibo.cn', 'weibo.cn',
          'video.weibo.com', 'h5.video.weibo.com', 't.cn'}


def _json(url, data=None, **headers):
    req = request.Request(url, data=data, headers={**_HEADERS, **headers})
    with _OPENER.open(req, timeout=25) as response:
        try:
            payload = json.load(response)
        except ValueError as exc:
            raise RuntimeError('微博接口未返回有效 JSON') from exc
    if not isinstance(payload, dict):
        raise RuntimeError('微博接口返回结构异常')
    return payload


def _video_mid(fid):
    # 分享页中的视频对象 ID 并非帖子 ID。
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', fid):
        raise RuntimeError('微博视频链接缺少有效 fid')
    key = 'Component_Play_Playinfo'
    body = urlparse.urlencode({'data': json.dumps({key: {'oid': fid}})}).encode()
    payload = _json('https://h5.video.weibo.com/api/component?page=/show/' + fid,
                    body, Referer='https://weibo.com/tv/show/' + fid)
    info = ((payload.get('data') or {}).get(key) or {})
    mid = str(info.get('mid') or '')
    if not mid.isdigit():
        raise RuntimeError('微博视频页未返回帖子 mid')
    return mid


def resolve_id(url):
    value = str(url or '').strip()
    if re.fullmatch('[0-9A-Za-z]+', value):
        return value
    for _ in range(4):
        if '://' not in value:
            value = 'https://' + value.lstrip('/')
        p = urlparse.urlsplit(value)
        if p.scheme not in ('https', 'http') or p.netloc.lower() not in _HOSTS:
            break
        path = p.path.rstrip('/')
        if p.hostname != 't.cn' and not path.startswith('/short/'):
            match = re.fullmatch(r'/(?:\d+|status|detail|statuses)/([0-9A-Za-z]+)', path)
            if match and path != '/statuses/show':
                return match[1]
            query = urlparse.parse_qs(p.query)
            for key in ('mid', 'id'):
                sid = query.get(key, [''])[0]
                if re.fullmatch('[0-9A-Za-z]+', sid):
                    return sid
            if path.startswith(('/tv/show/', '/show/')):
                return _video_mid(urlparse.unquote(path.split('/')[-1]))
            if 'fid' in query:
                return _video_mid(query['fid'][0])
            if re.fullmatch(r'/[0-9A-Za-z]{8,}', path):
                return path[1:]
            break
        try:
            with _SHORT.open(request.Request(value, headers={'User-Agent': UA}), timeout=15):
                break
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code not in (301, 302, 303, 307, 308) or not exc.headers.get('Location'):
                    raise
                value = urlparse.urljoin(value, exc.headers['Location'])
    raise RuntimeError('无法识别微博帖子链接或短链跳转目标')


def get_status(url):
    sid = resolve_id(url)
    payload = _json('https://m.weibo.cn/statuses/show?id=' + sid)
    status = payload.get('data')
    if payload.get('ok') != 1 or not isinstance(status, dict) or not status:
        raise RuntimeError('微博详情获取失败，帖子不可用或访问受限')
    fields = ('text', 'pics', 'page_info', 'mix_media_info', 'retweeted_status', 'pic_infos')
    if status.get('deleted') or not any(k in status for k in fields):
        raise RuntimeError('微博详情不可用或缺少正文')
    actual = (status.get('mid') or status.get('id')) if sid.isdigit() else status.get('bid')
    if actual and str(actual) != sid:
        raise RuntimeError('微博详情与目标帖子 ID 不符')
    return status


def text_of(status):
    return html.unescape(re.sub(r'<[^>]+>', '', status.get('text') or '')).strip()


def _url(value):
    if isinstance(value, dict):
        value = value.get('url') or value.get('src')
    if not isinstance(value, str):
        return ''
    if value.startswith('//'):
        return 'https:' + value
    return value if value.startswith(('https://', 'http://')) else ''


def _urls(values):
    return list(dict.fromkeys(filter(None, map(_url, values))))


def _video_urls(page):
    info = page.get('media_info') or page
    urls = page.get('urls') or {}
    values = [info.get(k) for k in ('stream_url_hd', 'stream_url', 'mp4_hd_url', 'mp4_sd_url')]
    values.extend(urls.get(k) for k in ('mp4_1080p_mp4', 'mp4_720p_mp4', 'mp4_hd_mp4', 'mp4_hd', 'mp4_ld_mp4', 'mp4_ld'))
    if page.get('media_info') or page.get('type') == 'video':
        values.append(info.get('url'))
    return _urls(values)


def _image(p):
    values = [p.get(k) for k in ('large', 'largest', 'original')]
    pid = p.get('pid') or p.get('pic_id')
    if pid and re.fullmatch('[a-zA-Z0-9]+', pid):
        suffix = 'gif' if p.get('type') == 'gif' else 'jpg'
        values.append(f'https://wx1.sinaimg.cn/original/{pid}.{suffix}')
    values += [p.get('url'), p.get('bmiddle')]
    urls = _urls(values)
    if not urls:
        raise RuntimeError('微博图片缺少地址')
    return {'pid': pid, 'url': urls[0], 'fallback_urls': urls[1:],
            'live_photo_url': _url(p.get('videoSrc') or p.get('video')),
            'type': p.get('type')}


def parse(url):
    status = get_status(url)
    user = status.get('user') or {}
    source = status
    if not (status.get('pics') or status.get('mix_media_info') or status.get('pic_infos')
            or _video_urls(status.get('page_info') or {})):
        source = status.get('retweeted_status') or status
    page = source.get('page_info') or {}
    videos = _video_urls(page)
    images = []
    pics = source.get('pics') or []
    items = (source.get('mix_media_info') or {}).get('items') or []
    if not pics:
        for item in items:
            data = item.get('data') or {}
            if item.get('type') == 'video':
                videos.extend(_video_urls(data))
            elif item.get('type') in ('pic', None):
                images.append(_image(data))
        if not items and source.get('pic_infos'):
            infos = source['pic_infos']
            pics = [dict(infos[pid], pid=pid) for pid in source.get('pic_ids') or infos]
    for p in pics:
        if p.get('type') == 'video':
            # 独立视频的缩略图不能配成实况图。保持原有单主视频归档契约。
            if not videos:
                videos = _urls([p.get('videoSrc')]) or _video_urls(p)
        else:
            images.append(_image(p))
    if not videos and not images and (pics or items or source.get('pic_ids') or int(source.get('pic_num') or 0)
                                      or page.get('type') == 'video' or source.get('deleted')):
        raise RuntimeError('微博详情缺少可下载的媒体地址')
    return {'title': text_of(status), 'author': {'name': user.get('screen_name'),
            'avatar': user.get('avatar_hd') or user.get('avatar_large')},
            'video_url': videos[0] if videos else '', 'video_fallbacks': videos[1:],
            'images': images, 'mid': source.get('mid') or source.get('id') or url}


def image_ext(blob):
    if blob.startswith(b'GIF8'):
        return '.gif'
    if blob.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if blob[:4] == b'RIFF' and blob[8:12] == b'WEBP':
        return '.webp'
    if blob.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    return ''


def fetch_media(url, video=False):
    req = request.Request(url, headers={'User-Agent': UA, 'Referer': 'https://weibo.com/'})
    with _OPENER.open(req, timeout=120 if video else 60) as response:
        length = response.headers.get('Content-Length')
        blob = response.read()
    if len(blob) <= 1000 or (length and len(blob) != int(length)):
        raise RuntimeError('微博媒体长度异常')
    if video and blob[4:8] != b'ftyp':
        raise RuntimeError('微博视频容器异常')
    return blob


def fetch_image(image):
    for url in [image['url'], *image.get('fallback_urls', [])]:
        try:
            blob = fetch_media(url)
        except Exception:
            continue
        ext = image_ext(blob)
        if ext and (image.get('type') != 'gif' or ext == '.gif'):
            return blob, ext
    return None, ''
