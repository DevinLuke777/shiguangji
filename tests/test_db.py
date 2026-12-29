#!/usr/bin/env python3
"""拾光集 · 数据库层测试"""
import os
import tempfile
import unittest
from unittest import mock

import db


class TestDB(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = mock.patch.object(db, 'DB_PATH', os.path.join(tmp.name, 'items.db'))
        path.start()
        self.addCleanup(path.stop)
        db.init_db()
        db.migrate_db()
        db.ensure_indexes()

    def insert(self, key, platform='抖音', title='测试标题'):
        row = {
            'platform': platform, 'title': title, 'content': '正文',
            'author_name': '作者', 'author_avatar': '', 'post_date': '2026-10-30',
            'original_url': f'https://example.com/{key}',
            'local_path': f'{platform}/2026-10-30/{key}', 'cover_path': '',
            'media_type': 'video',
        }
        self.assertTrue(db.insert_item(row))
        return row['original_url']

    def test_insert_and_get(self):
        item = db.get_item_by_url(self.insert('test1'))
        self.assertIsNotNone(item)
        self.assertEqual(item['title'], '测试标题')

    def test_query_pagination(self):
        urls = {self.insert(i, '小红书', f'标题{i}') for i in range(6)}
        first, total = db.query_items(per_page=3, page=1)
        second, total2 = db.query_items(per_page=3, page=2)
        self.assertEqual((total, total2), (6, 6))
        self.assertEqual((len(first), len(second)), (3, 3))
        self.assertEqual({r['original_url'] for r in first + second}, urls)

    def test_search(self):
        match = self.insert('match')
        self.insert('other', title='不匹配')
        items, total = db.query_items(q='测试')
        self.assertEqual(total, 1)
        self.assertEqual([r['original_url'] for r in items], [match])

    def test_filter_platform(self):
        self.insert('dy')
        self.insert('wb', '微博')
        items, total = db.query_items(platform='抖音')
        self.assertEqual(total, 1)
        self.assertEqual([r['platform'] for r in items], ['抖音'])

    def test_delete(self):
        url = self.insert('待删除', '微博')
        item = db.get_item_by_url(url)
        self.assertIsNotNone(item)
        self.assertEqual(db.delete_item(item['id']), '微博/2026-10-30/待删除')
        self.assertIsNone(db.get_item_by_url(url))

    def test_migrate_existing_library_creates_deleted_keys_idempotently(self):
        with db.db_cursor() as cur:
            cur.execute('DROP TABLE deleted_keys')
        db.migrate_db()
        with db.db_cursor() as cur:
            cur.execute("INSERT INTO deleted_keys (content_key) VALUES ('dy:42')")
        db.migrate_db()
        db.init_db()
        self.assertTrue(db.is_deleted_key('dy:42'))

    def test_batch_delete_remembers_keys_and_infers_missing_ones(self):
        nid = '6ac1d414000000001500ee79'
        with db.db_cursor() as cur:
            cur.executemany(
                'INSERT INTO items (platform, title, original_url, content_key) VALUES (?, ?, ?, ?)',
                [
                    ('抖音', '已有键', 'https://www.douyin.com/video/9999999', 'dy:1234567'),
                    ('小红书', '旧记录', f'https://www.xiaohongshu.com/explore/{nid}', ''),
                    ('本地', '无键', 'scan://local', ''),
                ],
            )
            ids = [r[0] for r in cur.execute('SELECT id FROM items')]
        with db.delete_items_tx(ids + [ids[0], -1]):
            pass
        with db.db_cursor() as cur:
            self.assertEqual(cur.execute('SELECT count(*) FROM items').fetchone()[0], 0)
            rows = cur.execute('SELECT * FROM deleted_keys ORDER BY content_key').fetchall()
        self.assertEqual([(r['content_key'], r['platform'], r['title']) for r in rows], [
            ('dy:1234567', '抖音', '已有键'), (f'xhs:{nid}', '小红书', '旧记录'),
        ])
        self.assertTrue(all(r['deleted_at'] for r in rows))
        self.assertTrue(db.is_deleted_key('dy:1234567'))
        self.assertTrue(db.is_deleted_key('1234567'))
        self.assertTrue(db.is_deleted_key(nid))
        for miss in ('', '234567', '123456_', '123%', 'tt:1234567', 'dy:9999999'):
            self.assertFalse(db.is_deleted_key(miss), miss)

    def test_delete_item_short_link_and_manual_reimport(self):
        url = 'https://v.douyin.com/example/'
        with mock.patch('utils.resolve_short_url', return_value='https://www.douyin.com/note/7654321'):
            for key in ('', 'dy:7654321'):
                self.assertTrue(db.insert_item({
                    'platform': '抖音', 'title': '旧短链', 'author_name': '作者', 'post_date': '',
                    'original_url': url, 'local_path': 'dir', 'content_key': key,
                }))
                item_id = db.get_item_by_url(url)['id']
                self.assertEqual(db.delete_item(item_id), 'dir')
                self.assertTrue(db.is_deleted_key('dy:7654321'))
                self.assertIsNone(db.get_item(item_id))
        with db.db_cursor() as cur:
            self.assertEqual(cur.execute('SELECT count(*) FROM deleted_keys').fetchone()[0], 1)

    def test_manual_profile_still_expands_deleted_work(self):
        import download_worker as worker

        url = 'https://www.douyin.com/video/7123456789'
        task = {'id': 7, 'url': 'https://www.douyin.com/user/SEC_MANUAL'}
        with db.db_cursor() as cur:
            cur.execute("INSERT INTO deleted_keys (content_key) VALUES ('dy:7123456789')")
        with (mock.patch.object(worker, 'expand_short_url', return_value=task['url']),
              mock.patch.dict(worker.PROFILE_PARSERS, {'douyin': lambda _: [url]}),
              mock.patch('queue_manager.add_sub_tasks', return_value=1) as enqueue):
            worker.process_profile(task)
        enqueue.assert_called_once_with(7, [url], 'douyin')
        self.assertEqual(task['status'], 'done')

    def test_delete_rollback_restores_item_without_blacklisting(self):
        with db.db_cursor() as cur:
            cur.execute("INSERT INTO items (platform, content_key, local_path) VALUES ('抖音', 'dy:42', 'dir')")
            item_id = cur.lastrowid
        with self.assertRaisesRegex(RuntimeError, 'move failed'):
            with db.delete_items_tx([item_id]) as orphans:
                self.assertEqual(orphans, ['dir'])
                raise RuntimeError('move failed')
        self.assertIsNotNone(db.get_item(item_id))
        self.assertFalse(db.is_deleted_key('dy:42'))


if __name__ == '__main__':
    unittest.main()
