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


if __name__ == '__main__':
    unittest.main()
