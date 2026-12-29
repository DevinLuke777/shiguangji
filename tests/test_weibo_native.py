"""微博原生详情、媒体校验及 worker 归档的离线回归。"""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import download_worker as dw
import refetch_weibo_gif as refetch
import weibo_live
import weibo_parse as wb


MID = '5378230484734045'
BID = 'RwP8cjRxz'
URL = 'https://weibo.com/6001863056/' + MID
STILL = {'pid': 'pic1', 'url': '//img.test/small.jpg', 'large': {'url': '//img.test/big.jpg'}}
LIVE = dict(STILL, type='livephoto', videoSrc='//video.test/play')
GIF = b'GIF89a' + bytes(1500)
JPG = b'\xff\xd8\xff' + bytes(1500)
MP4 = b'\x00\x00\x00\x20ftypisom' + bytes(1500)


def response(blob, length=None):
    r = io.BytesIO(blob)
    r.headers = {'Content-Length': str(len(blob) if length is None else length)}
    return r


def detail(**fields):
    data = dict(mid=MID, bid=BID, text='<b>测试</b>&amp;图集',
                user={'screen_name': '博主', 'avatar_hd': 'avatar'})
    data.update(fields)
    return response(json.dumps({'ok': 1, 'data': data}).encode())


def redirect(location):
    return HTTPError('https://t.cn/unit', 302, 'redirect', {'Location': location}, io.BytesIO())


class TestParse(unittest.TestCase):
    def test_status_links(self):
        for url in (URL, MID, 'https://m.weibo.cn/detail/' + MID + '?x=1',
                    'https://m.weibo.cn/status/' + MID + '/#test', 'https://weibo.com/?mid=' + MID):
            self.assertEqual(wb.resolve_id(url), MID)
        self.assertEqual(wb.resolve_id('https://www.weibo.com/123/' + BID), BID)
        self.assertEqual(wb.resolve_id('https://weibo.com/' + BID), BID)
        self.assertEqual(wb.resolve_id('https://m.weibo.cn/statuses/show?id=' + MID), MID)
        with self.assertRaises(RuntimeError):
            wb.resolve_id('https://weibo.com/u/123')

    def test_short_to_bid(self):
        with (patch.object(wb._SHORT, 'open', side_effect=redirect('https://m.weibo.cn/status/' + BID)),
              patch.object(wb._OPENER, 'open', return_value=detail()) as op):
            wb.parse('https://t.cn/unit')
        req = op.call_args.args[0]
        self.assertEqual(req.full_url, 'https://m.weibo.cn/statuses/show?id=' + BID)
        self.assertEqual(req.get_header('X-requested-with'), 'XMLHttpRequest')
        self.assertFalse(req.has_header('Cookie'))

    def test_short_video_object_is_not_mid(self):
        with (patch.object(wb._SHORT, 'open', side_effect=redirect('https://video.weibo.com/show?fid=1034%3A987')),
              patch.object(wb, '_json', return_value={'data': {'Component_Play_Playinfo': {'mid': MID}}}) as api):
            self.assertEqual(wb.resolve_id('https://t.cn/unit'), MID)
        self.assertIn('1034:987', api.call_args.args[0])

    def test_short_external_rejected(self):
        with (patch.object(wb._SHORT, 'open', side_effect=redirect('https://example.org/1/2')) as op,
              self.assertRaises(RuntimeError)):
            wb.resolve_id('https://t.cn/unit')
        op.assert_called_once()

    def test_pics_and_author(self):
        with patch.object(wb._OPENER, 'open', return_value=detail(pics=[STILL, LIVE])):
            d = wb.parse(URL)
        self.assertEqual(d['title'], '测试&图集')
        self.assertEqual(d['author'], {'name': '博主', 'avatar': 'avatar'})
        self.assertFalse(d['video_url'])
        image, live = d['images']
        self.assertEqual(image['url'], 'https://img.test/big.jpg')
        self.assertIn('https://wx1.sinaimg.cn/original/pic1.jpg', image['fallback_urls'])
        self.assertEqual(live['live_photo_url'], 'https://video.test/play')

    def test_video_priority_and_cover(self):
        page = {'type': 'video', 'media_info': {'stream_url': '//v/sd', 'stream_url_hd': '//v/hd'},
                'urls': {'mp4_hd_mp4': '//v/hd', 'mp4_ld_mp4': '//v/ld'}}
        cover = dict(LIVE, type='video')
        with patch.object(wb._OPENER, 'open', return_value=detail(page_info=page, pics=[cover])):
            data = wb.parse(URL)
        self.assertEqual(data['video_url'], 'https://v/hd')
        self.assertEqual(data['video_fallbacks'], ['https://v/sd', 'https://v/ld'])
        self.assertFalse(data['images'])
        with patch.object(wb._OPENER, 'open', return_value=detail(pics=[cover])):
            self.assertEqual(wb.parse(URL)['video_url'], 'https://video.test/play')

    def test_retweet_mix_and_legacy(self):
        pic = {'pic_id': 'ab', 'largest': {'url': '//img.test/big'}, 'video': {'url': '//v/live'}}
        for source in ({'mix_media_info': {'items': [{'type': 'pic', 'data': pic}]}},
                       {'pic_infos': {'ab': pic}, 'pic_ids': ['ab']}):
            with patch.object(wb._OPENER, 'open', return_value=detail(retweeted_status=dict(source, mid='123'))):
                data = wb.parse(URL)
            self.assertEqual(data['mid'], '123')
            self.assertEqual(data['images'][0]['live_photo_url'], 'https://v/live')

    def test_only_text_skips(self):
        with patch.object(wb._OPENER, 'open', return_value=detail()), self.assertRaises(dw.NoMediaSkip):
            dw.download_weibo(URL)
        for bad in (response(b'<html>'), response(b'{"ok":0}'), response(b'{"ok":1,"data":{}}'),
                    detail(mid='123'), detail(deleted=1), detail(pic_num=2), detail(page_info={'type':'video'})):
            with patch.object(wb._OPENER, 'open', return_value=bad), self.assertRaises(RuntimeError) as ctx:
                dw.download_weibo(URL)
            self.assertNotIsInstance(ctx.exception, dw.NoMediaSkip)

    def test_http_classification(self):
        for code, retry in ((503, True), (403, False)):
            exc = HTTPError(URL, code, 'error', {}, io.BytesIO())
            with patch.object(wb._OPENER, 'open', side_effect=exc), self.assertRaises(HTTPError) as ctx:
                wb.parse(URL)
            self.assertEqual(dw.classify_failure(ctx.exception).retryable, retry)

    def test_media_validation(self):
        for blob, ext in ((JPG, '.jpg'), (GIF, '.gif'), (b'\x89PNG\r\n\x1a\n', '.png'),
                          (b'RIFF1234WEBP', '.webp'), (b'<html>', '')):
            self.assertEqual(wb.image_ext(blob), ext)
        self.assertFalse(weibo_live._is_media(JPG))
        for bad in (response(JPG), response(MP4, len(MP4)+1)):
            with patch.object(wb._OPENER, 'open', return_value=bad), self.assertRaises(RuntimeError):
                wb.fetch_media('https://v/test', video=True)
        with patch.object(wb._OPENER, 'open', side_effect=[response(JPG), response(GIF)]):
            self.assertEqual(wb.fetch_image(wb._image(dict(STILL, type='gif'))), (GIF, '.gif'))


class TestArchive(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(dw, 'MEDIA', str(self.root)))
        self.enterContext(patch.object(dw, 'WARN', []))
        self.thumb = self.enterContext(patch.object(dw, 'gen_thumb'))

    def test_video_fallback(self):
        page = {'media_info': {'stream_url_hd': '//v/hd', 'stream_url': '//v/sd'}}
        with patch.object(wb._OPENER, 'open', side_effect=[detail(page_info=page), response(JPG), response(MP4)]):
            rel, title, plat, author = dw.download_weibo(URL)
        self.assertEqual((plat, author), ('微博', '博主'))
        self.assertEqual((self.root / rel / (title + '.mp4')).read_bytes(), MP4)
        self.assertTrue(self.thumb.call_args.kwargs['is_video'])

    def test_gif_and_live_retry_by_pid(self):
        with (patch.object(wb._OPENER, 'open', side_effect=[detail(pics=[STILL, LIVE]), response(GIF), response(JPG)]),
              patch.object(weibo_live, 'download_video', return_value=False),
              patch.object(weibo_live, 'download_pic', return_value=True) as refresh,
              patch('utils.make_live_photo') as pair):
            rel, title, _, _ = dw.download_weibo(URL)
        self.assertEqual((self.root / rel / (title + '_1.gif')).read_bytes(), GIF)
        self.assertEqual(refresh.call_args.kwargs['pid'], 'pic1')
        pair.assert_called_once_with(str(self.root / rel / (title + '_2.jpg')), str(self.root / rel / '.live_2.mov'))
        self.assertFalse(self.thumb.call_args.kwargs['is_video'])

    def test_refetch_preserves_original_on_failure_and_backs_up(self):
        folder = self.root / 'archive'
        folder.mkdir()
        old = folder / 'old_1.jpg'
        old.write_bytes(JPG)
        with (patch.object(refetch, 'MEDIA_ROOT', self.root), patch.object(refetch, 'BACKUP', self.root / 'backup'),
              patch.object(refetch, 'parse', return_value={'images': [STILL]}),
              patch.object(refetch, 'fetch_image', side_effect=[(None, ''), (GIF, '.gif')])):
            refetch.refetch(1, 'changed', URL, 'archive')
            self.assertEqual(old.read_bytes(), JPG)
            refetch.refetch(1, 'changed', URL, 'archive')
        self.assertFalse(old.exists())
        self.assertEqual(old.with_suffix('.gif').read_bytes(), GIF)
        self.assertEqual(next((self.root / 'backup').glob('*/old_1.jpg')).read_bytes(), JPG)
