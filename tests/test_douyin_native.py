"""抖音单作品解析回归，网络和登录态均为模拟数据。"""
import io
import json
import os
import unittest
import urllib.error
from unittest.mock import mock_open, patch
from urllib.parse import parse_qs, urlsplit

import douyin_parse as dy
import download_worker as worker
import ingest


ID = '7644928103496623522'
URL = 'https://www.douyin.com/video/' + ID
VIDEO = {'play_addr': {'url_list': ['https://cdn.example/clip']}}


def payload(**extra):
    item = {'aweme_id': ID, 'desc': '样本', 'video': VIDEO,
            'author': {'nickname': '作者', 'avatar_thumb': {'url_list': ['//cdn.example/avatar']}}}
    item.update(extra)
    return json.dumps({'status_code': 0, 'aweme_detail': item}).encode()


class TestNativeDetail(unittest.TestCase):
    def test_signed_video(self):
        with (patch.object(dy, 'read_cookie', return_value='sessionid=test; uifid=test'),
              patch.object(dy._SIGNED, 'open', return_value=io.BytesIO(payload())) as call):
            data = dy.get_detail(ID)
        req = call.call_args.args[0]
        url = urlsplit(req.full_url)
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ('https', 'www.douyin.com', '/aweme/v1/web/aweme/detail/'))
        args = parse_qs(url.query)
        self.assertEqual(args['aweme_id'], [ID])
        self.assertEqual(args['x-secsdk-web-signature'], [req.get_header('X-secsdk-web-signature')])
        self.assertTrue(req.has_header('Cookie'))
        self.assertEqual(data['video_url'], 'https://cdn.example/clip')
        self.assertEqual(data['author'], {'name': '作者', 'avatar': 'https://cdn.example/avatar'})
        self.assertEqual(data['title'], '样本')

    def test_gallery_with_top_level_video_and_live(self):
        images = [{'url_list': [None, '', '//cdn.example/a', 'https://cdn.example/a', 'https://cdn.example/b']},
                  {}, {'url_list': ['https://cdn.example/c'], 'video': VIDEO}]
        data = dy.parse_detail(payload(images=images, aweme_type=68), ID)
        self.assertFalse(data['video_url'])
        self.assertEqual([im['url'] for im in data['images']], ['https://cdn.example/a', '', 'https://cdn.example/c'])
        self.assertEqual(data['images'][0]['fallback_urls'], ['https://cdn.example/b'])
        self.assertEqual(data['images'][2]['live_photo_url'], 'https://cdn.example/clip')

    def test_unavailable_or_mismatched(self):
        for body in (b'', b'blocked', b'ArgusSecurityPlugin', b'<html>', b'[]', b'{"status_code":1}',
                     b'{"status_code":0}', payload(aweme_id='1'), payload(aweme_type=68, images=[])):
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                dy.parse_detail(body, ID)
        with self.assertRaisesRegex(RuntimeError, '已删除'):
            dy.parse_detail(b'{"status_code":0,"filter_detail":{"filter_reason":"status_deleted"}}', ID)

    def test_cookie_missing_no_secondary_source(self):
        for read in (worker._dy_web_cookie_raw, worker._douyin_pw_cookies):
            with patch('builtins.open', side_effect=FileNotFoundError) as op, self.assertRaises(dy.CookieError):
                read()
            op.assert_called_once_with(os.path.expanduser('~/.hermes/workspace/douyin_cookie.txt'), encoding='utf-8')
        with patch('builtins.open', mock_open(read_data='sessionid=')), self.assertRaises(dy.CookieError):
            dy.read_cookie()
        with (patch.object(dy, 'read_cookie', return_value='sessionid=test'),
              patch.object(dy._SIGNED, 'open') as op, self.assertRaises(dy.CookieError)):
            dy.get_detail(ID)
        op.assert_not_called()

    def test_http_error_is_safe_and_preserves_retry_classification(self):
        for status, retry in ((503, True), (403, False)):
            error = urllib.error.HTTPError('https://example.test/?private', status, 'private', {}, io.BytesIO())
            with (patch.object(dy, 'read_cookie', return_value='sessionid=test; uifid=test'),
                  patch.object(dy._SIGNED, 'open', side_effect=error), self.assertRaises(RuntimeError) as caught):
                dy.get_detail(ID)
            self.assertNotIn('private', str(caught.exception))
            decision = worker.classify_failure(caught.exception)
            self.assertEqual(decision.http_status, status)
            self.assertEqual(decision.retryable, retry)

    def test_short_redirect_without_cookie_and_ingest_retains_time(self):
        response = io.BytesIO()
        response.geturl = lambda: 'https://www.iesdouyin.com/share/slides/' + ID + '/'
        with (patch.object(dy._PUBLIC, 'open', return_value=response) as op,
              patch.object(dy, 'get_detail', side_effect=dy.CookieError('缺少登录态')) as detail,
              patch.object(ingest.log, 'warning') as warning):
            meta = ingest.get_meta_douyin('https://v.douyin.com/A-b_1/')
        op.assert_called_once()
        self.assertFalse(op.call_args.args[0].has_header('Cookie'))
        detail.assert_called_once_with(ID)
        warning.assert_called_once()
        self.assertEqual(meta, {'post_time': ingest.douyin_time_from_id(ID)})
