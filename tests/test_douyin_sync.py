"""抖音收藏、点赞同步回归测试。模拟接口响应，数据库和队列均使用临时目录。"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import call, patch

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import app as sgj_app
import config
import db
import douyin_sync as sync
import queue_manager


def page(ids, **cursors):
    return {
        'aweme_list': [{'aweme_id': str(i)} for i in ids],
        'has_more': 1,
        **cursors,
    }


class TestPagination(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch.object(sync.time, 'sleep'))
        self.uniform = self.enterContext(patch.object(sync.random, 'uniform', return_value=2.25))
        self.existing = set()
        self.deleted = set()
        self.enterContext(patch.object(db, 'get_item_by_content_key', side_effect=lambda key:
                                       {'id': 1} if key in self.existing else None))
        self.enterContext(patch.object(db, 'is_deleted_key', side_effect=self.deleted.__contains__))

    def test_19_known_then_new_resets_streak(self):
        self.existing.update(f'dy:{i}' for i in range(1, 41) if i not in (20, 40))
        pages = [page(range(1, 21), cursor=1), page(range(21, 41), cursor=2), page([41])]
        with patch.object(sync, 'collect_page', side_effect=pages) as fetch:
            items = sync.fetch_collect_all('test', max_pages=3)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(len(items), 41)
        self.assertEqual(self.uniform.call_args_list, [call(1.0, 3.0)] * 2)
        self.assertEqual(self.sleep.call_args_list, [call(2.25)] * 2)

    def test_twenty_known_stops_both_feeds_without_sleep(self):
        self.existing.update(f'dy:{i}' for i in range(1, 21))
        for name, fetch_all, args in (
            ('collect_page', sync.fetch_collect_all, ('test',)),
            ('favorite_page', sync.fetch_favorite_all, ('test', 'user')),
        ):
            with self.subTest(name=name), patch.object(sync, name, return_value=page(range(1, 21), cursor=1)) as fetch:
                self.assertEqual(len(fetch_all(*args)), 20)
                fetch.assert_called_once()
        self.sleep.assert_not_called()

    def test_streak_spans_pages_and_includes_deleted_without_counting_duplicates(self):
        self.existing.update(f'dy:{i}' for i in range(2, 21))
        self.deleted.add('dy:21')
        first = page(range(1, 21), max_cursor=10)
        second = page([20, 21], max_cursor=20)
        second['aweme_list'][:0] = [None, {}, {'aweme_id': ' '}]
        with patch.object(sync, 'favorite_page', side_effect=[first, second]) as fetch:
            items = sync.fetch_favorite_all('test', 'user')
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([it['aweme_id'] for it in items], [str(i) for i in range(1, 22)])

    def test_empty_library_reaches_max_pages_and_uses_favorite_cursors(self):
        pages = [page(range(1, 21), max_cursor=10, cursor=99),
                 page(range(21, 41), cursor=20), page(range(41, 61), max_cursor=30)]
        self.uniform.side_effect = [1.25, 2.75]
        with patch.object(sync, 'favorite_page', side_effect=pages) as fetch:
            items = sync.fetch_favorite_all('test', 'user', max_pages=3)
        self.assertEqual(len(items), 60)
        self.assertEqual([c.kwargs['cursor'] for c in fetch.call_args_list], ['0', '10', '20'])
        self.assertEqual(self.uniform.call_args_list, [call(1.0, 3.0)] * 2)
        self.assertEqual(self.sleep.call_args_list, [call(1.25), call(2.75)])

    def test_collect_cursor_cycle_and_duplicate_ids(self):
        pages = [page([1, 2], cursor=1, max_cursor=99), page([2, 3], cursor=0)]
        with patch.object(sync, 'collect_page', side_effect=pages) as fetch:
            items = sync.fetch_collect_all('test')
        self.assertEqual([c.kwargs['cursor'] for c in fetch.call_args_list], ['0', '1'])
        self.assertEqual([it['aweme_id'] for it in items], ['1', '2', '3'])


class TestSync(unittest.TestCase):
    def test_sync_skips_deleted_existing_and_queue_duplicates(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, 'DB_PATH', os.path.join(root, 'items.db')))
        self.enterContext(patch.object(sync, 'SYNC_STATE', os.path.join(root, 'state.json')))
        self.enterContext(patch.object(sync, '_cookie_raw', return_value='test'))
        self.enterContext(patch.object(sync, 'self_profile', return_value={'sec_uid': 'user'}))
        db.init_db()
        db.migrate_db()
        with db.db_cursor() as cur:
            cur.execute("INSERT INTO items (platform, content_key) VALUES ('抖音', 'dy:1')")
            deleted_id = cur.lastrowid
            cur.execute("INSERT INTO items (platform, content_key) VALUES ('抖音', 'dy:2')")
        db.delete_item(deleted_id)
        self.enterContext(patch.object(queue_manager, 'QUEUE_FILE', os.path.join(root, 'queue.json')))
        self.enterContext(patch.object(queue_manager, 'QUEUE_LOCK', os.path.join(root, 'queue.lock')))
        base = 'https://www.douyin.com/video/'
        for kind, name in [('collect', 'collect_page'), ('like', 'favorite_page')]:
            data = page([1, 2, 3, 3, 4, 5], has_more=0)
            with self.subTest(kind=kind), patch.object(sync, name, return_value=data):
                queue_manager.save_queue([
                    {'id': 4, 'url': base + '4', 'status': 'pending'},
                    {'id': 5, 'url': base + '5', 'status': 'failed'},
                ])
                with patch.object(queue_manager, 'add_to_queue', wraps=queue_manager.add_to_queue) as add:
                    result = sync.sync(kind)
                self.assertTrue(result['ok'], result['detail'])
                self.assertEqual((result['total'], result['added'], result['skipped']), (5, 1, 4))
                self.assertEqual(add.call_args_list, [call(base + str(i)) for i in (3, 4, 5)])
                queued = queue_manager.load_queue()
                self.assertEqual(len(queued), 3)
                self.assertEqual(queued[1]['status'], 'pending')


class TestDouyinWebPageAndApi(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.cookie_file = os.path.join(self.root, '.douyin_cookie.txt')
        self.cookie_state = os.path.join(self.root, '.douyin_cookie_state.json')
        self.cookie_trigger = os.path.join(self.root, '.douyin_cookie_export')
        self.sync_state = os.path.join(self.root, '.douyin_sync_state.json')

        self.enterContext(patch.object(sync, 'COOKIE_FILE', self.cookie_file))
        self.enterContext(patch.object(sync, 'SYNC_STATE', self.sync_state))
        self.enterContext(patch.object(sgj_app, 'COOKIE_STATE', self.cookie_state))
        self.enterContext(patch.object(sgj_app, 'COOKIE_EXPORT_TRIGGER', self.cookie_trigger))
        self.enterContext(patch.dict(sgj_app.app.config, {'TESTING': True}))
        self.client = sgj_app.app.test_client()

    def test_douyin_page_browser_url_and_plain_chinese(self):
        if 'DOUYIN_BROWSER_URL' not in os.environ:
            self.assertEqual(config.DOUYIN_BROWSER_URL, 'https://192.168.1.9:3001')

        resp = self.client.get('/douyin')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn(f'href="{sgj_app.DOUYIN_BROWSER_URL}"', html)
        self.assertIn('抖音登录管理', html)
        self.assertIn('登录状态', html)
        self.assertIn('我已扫码，保存登录', html)
        self.assertIn('打开浏览器扫码', html)
        self.assertIn('/api/douyin/status', html)
        self.assertNotIn('Cookie 状态', html)
        self.assertNotIn('抖音 Cookie 管理', html)
        self.assertNotIn('更新 Cookie', html)
        self.assertNotIn('sessionid', html)
        self.assertNotIn('宿主机', html)
        self.assertNotIn('抖音 App', html)

        custom_url = 'https://scan.example.com/browser'
        with patch.object(sgj_app, 'DOUYIN_BROWSER_URL', custom_url):
            resp_custom = self.client.get('/douyin')
            self.assertEqual(resp_custom.status_code, 200)
            html_custom = resp_custom.get_data(as_text=True)
            self.assertIn(f'href="{custom_url}"', html_custom)
            self.assertNotIn('192.168.1.9:3001', html_custom)

    def test_douyin_cookie_status_texts_and_friendly_details(self):
        # 1) 无文件 -> 未登录
        r0 = self.client.get('/api/douyin/status')
        self.assertEqual(r0.status_code, 200)
        d0 = r0.get_json()
        self.assertEqual(d0['cookie']['status'], 'missing')
        self.assertEqual(d0['cookie']['status_text'], '未登录')

        # 2) 无 sessionid + 含英文/术语的导出失败信息 -> 友好中文
        with open(self.cookie_file, 'w', encoding='utf-8') as f:
            f.write('foo=bar')
        with open(self.cookie_state, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'at': '2026-12-29 12:00:00',
                    'ok': False,
                    'detail': '导出结果缺少 sessionid，请先在浏览器扫码登录',
                },
                f,
                ensure_ascii=False,
            )

        r1 = self.client.get('/api/douyin/status')
        self.assertEqual(r1.status_code, 200)
        c1 = r1.get_json()['cookie']
        self.assertEqual(c1['status'], 'expired')
        self.assertEqual(c1['status_text'], '已过期，需要重新扫码')
        self.assertNotIn('sessionid', c1['status_text'].lower())
        self.assertNotIn('sessionid', c1['detail'].lower())
        self.assertNotIn('cookie', c1['detail'].lower())

        # 3) 原始英文异常信息不直接暴露给用户
        with open(self.cookie_state, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'at': '2026-12-29 12:01:00',
                    'ok': False,
                    'detail': '导出异常: TimeoutError: timed out',
                },
                f,
                ensure_ascii=False,
            )
        c2 = self.client.get('/api/douyin/status').get_json()['cookie']
        self.assertNotIn('TimeoutError', c2['detail'])
        self.assertNotIn('timed out', c2['detail'].lower())
        self.assertNotIn('导出异常', c2['detail'])

        # 4) 有效登录
        with open(self.cookie_file, 'w', encoding='utf-8') as f:
            f.write('sessionid=abc123; other=1')
        with open(self.cookie_state, 'w', encoding='utf-8') as f:
            json.dump({'at': '2026-12-29 12:02:00', 'ok': True, 'detail': '已更新'}, f, ensure_ascii=False)
        c3 = self.client.get('/api/douyin/status').get_json()['cookie']
        self.assertEqual(c3['status'], 'ok')
        self.assertEqual(c3['status_text'], '正常')
        self.assertEqual(c3['detail'], '已更新')

    def test_api_douyin_status_schema_and_sync_detail_sanitized(self):
        with open(self.sync_state, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'collect': {
                        'at': '2026-12-29 12:10:00',
                        'added': 3,
                        'total': 10,
                        'skipped': 7,
                        'ok': True,
                        'detail': '',
                    },
                    'like': {
                        'at': '2026-12-29 12:11:00',
                        'added': 0,
                        'total': 0,
                        'skipped': 0,
                        'ok': False,
                        'detail': 'cookie 无效/过期，请重新扫码',
                    },
                },
                f,
                ensure_ascii=False,
            )

        resp = self.client.get('/api/douyin/status')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()

        self.assertEqual(set(data.keys()), {'cookie', 'sync', 'syncing'})
        self.assertIsInstance(data['syncing'], bool)
        self.assertEqual(
            set(data['cookie'].keys()),
            {'exists', 'has_sessionid', 'status', 'status_text', 'at', 'ok', 'detail', 'export_pending'},
        )
        self.assertEqual(
            data['sync']['collect'],
            {
                'at': '2026-12-29 12:10:00',
                'added': 3,
                'total': 10,
                'skipped': 7,
                'ok': True,
                'detail': '',
            },
        )
        self.assertEqual(
            set(data['sync']['like'].keys()),
            {'at', 'added', 'total', 'skipped', 'ok', 'detail'},
        )
        self.assertFalse(data['sync']['like']['ok'])
        self.assertNotIn('cookie', data['sync']['like']['detail'].lower())

    def test_douyin_export_and_sync_posts_preserved(self):
        resp_exp = self.client.post('/douyin/export')
        self.assertEqual(resp_exp.status_code, 302)
        self.assertIn('/douyin?msg=cookie_requested', resp_exp.headers['Location'])
        self.assertTrue(os.path.exists(self.cookie_trigger))

        status = self.client.get('/api/douyin/status').get_json()
        self.assertTrue(status['cookie']['export_pending'])

        page_exp = self.client.get('/douyin?msg=cookie_requested')
        self.assertEqual(page_exp.status_code, 200)
        self.assertIn('id="dyCookieAlert"', page_exp.get_data(as_text=True))

        self.assertEqual(self.client.post('/douyin/sync/invalid').status_code, 404)

        with patch.object(sgj_app.threading, 'Thread') as thread_cls:
            resp_sync = self.client.post('/douyin/sync/collect')
            self.assertEqual(resp_sync.status_code, 302)
            self.assertIn('/douyin?msg=syncing', resp_sync.headers['Location'])
            thread_cls.assert_called_once()
            thread_cls.return_value.start.assert_called_once()

        page_sync = self.client.get('/douyin?msg=syncing')
        self.assertEqual(page_sync.status_code, 200)
        self.assertIn('id="dySyncAlert"', page_sync.get_data(as_text=True))
