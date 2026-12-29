#!/usr/bin/env python3
"""拾光集 v1.0.1 第二项回归测试：首页筛选在翻页/排序/平台/搜索/管理模式间的保持。

只 mock 查询函数（query_items / get_platforms），不碰真实库。
运行：python -m unittest test_filters -v
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from unittest import mock
from urllib.parse import parse_qs, urlsplit

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_IMPORT_TMP = tempfile.mkdtemp(prefix="sgj_filters_import_")
with mock.patch.dict(os.environ, {
    "DB_PATH": os.path.join(_IMPORT_TMP, "import.db"),
    "MEDIA_ROOT": os.path.join(_IMPORT_TMP, "media"),
}):
    import db  # noqa: E402
    import app as app_module  # noqa: E402


def tearDownModule():
    shutil.rmtree(_IMPORT_TMP, ignore_errors=True)


FULL = {"q": "猫", "platform": "抖音", "author": "张三",
        "media": "video", "sort": "posted", "mode": "manage"}
WEIRD = "a'b\"<c>&d"


class _PageParser(HTMLParser):
    """收集 <a>、平台 chip（button.chip）及其文本，以及表单和其中的 input"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.forms = [], []
        self._open, self._form = [], None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._form = {"attrs": a, "inputs": []}
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None:
            self._form["inputs"].append(a)
        if tag == "a" or (tag == "button" and "chip" in a.get("class", "").split()):
            rec = {"tag": tag, "attrs": a, "text": ""}
            self.links.append(rec)
            self._open.append(rec)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        if self._open and self._open[-1]["tag"] == tag:
            self._open.pop()

    def handle_data(self, data):
        for rec in self._open:
            rec["text"] += data


def canon(params):
    """去掉默认值（page=1、sort=created），让断言不依赖默认值是否显式写出"""
    d = dict(params)
    if d.get("page") == "1":
        del d["page"]
    if d.get("sort") == "created":
        del d["sort"]
    return d


def without(d, *keys):
    return {k: v for k, v in d.items() if k not in keys}


class IndexFilterLinksTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_filters_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.per_page = app_module.ITEMS_PER_PAGE
        self.platforms = ["抖音", "小红书", "X", WEIRD]
        self.query = mock.Mock(return_value=([], 0))
        for p in (
            mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "never.db")),
            mock.patch.object(app_module, "query_items", self.query),
            mock.patch.object(app_module, "get_platforms", return_value=self.platforms),
            mock.patch.dict(app_module.app.config, {"TESTING": True}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = app_module.app.test_client()

    # ─── 辅助 ───────────────────────────────────────
    def get(self, query, total_pages=5):
        items = [{"id": i, "platform": "抖音", "title": f"t{i}", "cover_path": "",
                  "media_type": "video", "created_at": "2026-12-01 10:00:00",
                  "local_path": ""} for i in (1, 2)]
        self.query.return_value = (items, self.per_page * total_pages)
        resp = self.client.get("/", query_string=query)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        page = _PageParser()
        page.feed(html)
        return page, html

    def params(self, url):
        parts = urlsplit(url)
        self.assertEqual(parts.path, "/", url)
        raw = parse_qs(parts.query, keep_blank_values=True)
        for k, v in raw.items():
            self.assertEqual(len(v), 1, f"参数 {k} 重复: {url}")
        return {k: v[0] for k, v in raw.items()}

    def find(self, page, text, cls=None):
        found = [r for r in page.links if r["text"].strip() == text
                 and (cls is None or cls in r["attrs"].get("class", "").split())]
        self.assertEqual(len(found), 1, f"找不到唯一的链接: {text!r}")
        return found[0]

    def url_of(self, page, text, cls=None):
        rec = self.find(page, text, cls)
        return self.params(rec["attrs"].get("href") or rec["attrs"].get("data-href"))

    def search_form(self, page):
        forms = [f for f in page.forms if any(i.get("name") == "q" for i in f["inputs"])]
        self.assertEqual(len(forms), 1)
        return forms[0]

    def index_urls(self, page):
        """index.html 自己生成的筛选链接（chip / 排序 / 翻页 / 取消搜索 / 退出管理），不含 base.html 导航"""
        for r in page.links:
            cls = r["attrs"].get("class", "").split()
            if not (r["tag"] == "button" or "seg-btn" in cls or "scancel" in cls
                    or r["text"].strip() in ("← 上一页", "下一页 →", "退出")):
                continue
            yield r["attrs"].get("href") or r["attrs"].get("data-href")

    # ─── 翻页 ───────────────────────────────────────
    def test_reported_bug_next_page_keeps_platform_and_media(self):
        page, _ = self.get({"platform": "抖音", "media": "video"}, total_pages=3)
        self.assertEqual(canon(self.url_of(page, "下一页 →")),
                         {"platform": "抖音", "media": "video", "page": "2"})

    def test_pagination_keeps_all_filters_and_drops_unknown_params(self):
        page, _ = self.get(list(FULL.items()) + [("page", "2"), ("evil", "1"), ("msg", "added")])
        self.assertEqual(canon(self.url_of(page, "下一页 →")), dict(FULL, page="3"))
        self.assertEqual(canon(self.url_of(page, "← 上一页")), canon(FULL))
        for u in self.index_urls(page):
            self.assertNotIn("evil", self.params(u))
            self.assertNotIn("msg", self.params(u))
        kw = self.query.call_args.kwargs
        self.assertEqual({k: kw[k] for k in ("q", "platform", "author", "media", "sort", "page")},
                         {"q": "猫", "platform": "抖音", "author": "张三",
                          "media": "video", "sort": "posted", "page": 2})

    # ─── 排序 / 平台 ────────────────────────────────
    def test_sort_switch_changes_only_sort_and_resets_page(self):
        page, _ = self.get(dict(FULL, page="3"))
        self.assertEqual(canon(self.url_of(page, "最新采集", "seg-btn")),
                         canon(dict(FULL, sort="created")))
        self.assertEqual(canon(self.url_of(page, "最新发布", "seg-btn")),
                         canon(dict(FULL, sort="posted")))

    def test_platform_switch_changes_only_platform_and_resets_page(self):
        page, _ = self.get(dict(FULL, page="3"))
        self.assertEqual(canon(self.url_of(page, "小红书", "chip")), dict(FULL, platform="小红书"))
        self.assertEqual(canon(self.url_of(page, "推特", "chip")), dict(FULL, platform="X"))
        self.assertEqual(canon(self.url_of(page, "抖音", "chip")), FULL)
        self.assertEqual(canon(self.url_of(page, "全部", "chip")), without(FULL, "platform"))
        for r in page.links:
            if r["tag"] == "button":
                self.assertEqual(r["attrs"].get("type"), "button")
                self.assertTrue(r["attrs"].get("data-href"))
                self.assertEqual(r["attrs"].get("onclick"), "location.href=this.dataset.href")

    # ─── 搜索 ───────────────────────────────────────
    def test_search_form_keeps_other_filters(self):
        page, _ = self.get(list(dict(FULL, page="3").items()) + [("evil", "1")])
        form = self.search_form(page)
        self.assertEqual(form["attrs"].get("method", "").lower(), "get")
        named = [i for i in form["inputs"] if i.get("name")]
        self.assertEqual([i["value"] for i in named if i["name"] == "q"], ["猫"])
        hidden = {i["name"]: i["value"] for i in named if i.get("type") == "hidden"}
        self.assertEqual(len(hidden), len([i for i in named if i.get("type") == "hidden"]))
        self.assertEqual(canon(hidden), without(FULL, "q"))

    def test_cancel_search_only_clears_q(self):
        page, _ = self.get(dict(FULL, page="3"))
        self.assertEqual(canon(self.url_of(page, "取消", "scancel")), without(FULL, "q"))

    # ─── 管理模式 ───────────────────────────────────
    def test_exit_manage_keeps_other_filters(self):
        page, _ = self.get(dict(FULL, page="3"))
        self.assertEqual(canon(self.url_of(page, "退出")), dict(without(FULL, "mode"), page="3"))

    def test_non_manage_mode_and_invalid_values_are_not_propagated(self):
        page, _ = self.get({"platform": "抖音", "mode": "edit", "media": "audio",
                            "sort": "evil", "page": "2"})
        self.assertEqual(canon(self.url_of(page, "下一页 →")), {"platform": "抖音", "page": "3"})
        self.assertFalse([r for r in page.links if r["text"].strip() == "退出"])
        for u in self.index_urls(page):
            p = self.params(u)
            self.assertNotIn("mode", p)
            self.assertNotIn("media", p)
            self.assertIn(p.get("sort", "created"), ("created", "posted"))

    # ─── 安全编码 ───────────────────────────────────
    def test_special_characters_are_safely_encoded(self):
        evil_q = '"><script>alert(1)</script>'
        page, html = self.get({"q": evil_q, "platform": WEIRD, "author": "a&b=c", "mode": "manage"})
        self.assertNotIn("<script>alert(1)</script>", html)
        expect = {"q": evil_q, "platform": WEIRD, "author": "a&b=c", "mode": "manage"}
        self.assertEqual(canon(self.url_of(page, "下一页 →")), dict(expect, page="2"))
        self.assertEqual(canon(self.url_of(page, WEIRD, "chip")), expect)
        self.assertEqual(canon(self.url_of(page, "小红书", "chip")), dict(expect, platform="小红书"))
        form = self.search_form(page)
        self.assertEqual([i["value"] for i in form["inputs"] if i.get("name") == "q"], [evil_q])
        hidden = {i["name"]: i["value"] for i in form["inputs"] if i.get("type") == "hidden"}
        self.assertEqual(canon(hidden), without(expect, "q"))

    # ─── 视频 / 图文筛选胶囊 ────────────────────────
    def test_media_chips_toggle_active_and_keep_filters(self):
        # 未选 media：两个胶囊均非 active，点击带入 media=video / media=image 并保留其他筛选且重置 page
        page, _ = self.get({"platform": "抖音", "sort": "posted", "fav": "1", "page": "3"})
        vid = self.find(page, "视频", "media-chip")
        img = self.find(page, "图文", "media-chip")
        self.assertNotIn("active", vid["attrs"].get("class", "").split())
        self.assertNotIn("active", img["attrs"].get("class", "").split())
        self.assertEqual(canon(self.params(vid["attrs"]["href"])),
                         {"platform": "抖音", "media": "video", "sort": "posted", "fav": "1"})
        self.assertEqual(canon(self.params(img["attrs"]["href"])),
                         {"platform": "抖音", "media": "image", "sort": "posted", "fav": "1"})
        # 平台胶囊 active 逻辑不受影响
        self.assertIn("active", self.find(page, "抖音", "chip")["attrs"].get("class", "").split())
        self.assertNotIn("active", self.find(page, "全部", "chip")["attrs"].get("class", "").split())

        # 已选 media=video：视频胶囊 active 且再点一次取消回全部；图文切换为 image；平台胶囊 active 不变
        page_v, _ = self.get({"platform": "抖音", "media": "video", "sort": "posted"})
        vid_on = self.find(page_v, "视频", "media-chip")
        img_off = self.find(page_v, "图文", "media-chip")
        self.assertIn("active", vid_on["attrs"].get("class", "").split())
        self.assertNotIn("active", img_off["attrs"].get("class", "").split())
        self.assertEqual(canon(self.params(vid_on["attrs"]["href"])),
                         {"platform": "抖音", "sort": "posted"})
        self.assertEqual(canon(self.params(img_off["attrs"]["href"])),
                         {"platform": "抖音", "media": "image", "sort": "posted"})
        self.assertIn("active", self.find(page_v, "抖音", "chip")["attrs"].get("class", "").split())

        # 已选 media=image：图文胶囊 active 且再点一次取消；未选平台时「全部」保持 active
        page_i, _ = self.get({"media": "image"})
        img_on = self.find(page_i, "图文", "media-chip")
        self.assertIn("active", img_on["attrs"].get("class", "").split())
        self.assertEqual(canon(self.params(img_on["attrs"]["href"])), {})
        self.assertIn("active", self.find(page_i, "全部", "chip")["attrs"].get("class", "").split())

    # ─── 首页沉浸入口透传白名单筛选参数 ──────────────
    def test_immersive_entries_carry_whitelisted_filters_only(self):
        query = list({
            "q": "猫", "platform": "抖音", "author": "张三",
            "media": "video", "sort": "posted", "fav": "1",
        }.items()) + [("evil", "1"), ("msg", "added"), ("page", "2")]
        page, _ = self.get(query)
        expected = {
            "q": "猫", "platform": "抖音", "author": "张三",
            "media": "video", "sort": "posted", "fav": "1",
        }

        top_btns = [r for r in page.links if "imm-btn" in r["attrs"].get("class", "").split()]
        self.assertEqual(len(top_btns), 1)
        top_parts = urlsplit(top_btns[0]["attrs"]["href"])
        self.assertEqual(top_parts.path, "/immersive")
        top_params = {k: v[0] for k, v in parse_qs(top_parts.query).items()}
        self.assertEqual(top_params, expected)

        card_btns = [r for r in page.links if "imm-go" in r["attrs"].get("class", "").split()]
        self.assertEqual(len(card_btns), 2)
        for btn in card_btns:
            parts = urlsplit(btn["attrs"]["href"])
            self.assertEqual(parts.path, "/immersive")
            params = {k: v[0] for k, v in parse_qs(parts.query).items()}
            self.assertEqual(params.get("start"), btn["attrs"].get("data-imm"))
            self.assertEqual(without(params, "start"), expected)

        # 管理模式下顶栏沉浸入口也不透传 mode=manage
        page_m, _ = self.get({"mode": "manage", "platform": "抖音", "media": "video"})
        top_m = [r for r in page_m.links if "imm-btn" in r["attrs"].get("class", "").split()][0]
        top_m_params = {k: v[0] for k, v in parse_qs(urlsplit(top_m["attrs"]["href"]).query).items()}
        self.assertNotIn("mode", top_m_params)
        self.assertEqual(canon(top_m_params), {"platform": "抖音", "media": "video"})


# ─── 排序：真实临时 SQLite，不 mock query_items ──────────
# (id, post_date, created_at)：1-3 发布与采集顺序相反；4/5 发布日期为空串/NULL；6-8 两种时间都相同
SORT_ROWS = [
    (1, "2026-12-20", "2026-12-01 10:00:00"),
    (2, "2026-12-15", "2026-12-02 10:00:00"),
    (3, "2026-12-10", "2026-12-03 10:00:00"),
    (4, "", "2026-12-04 10:00:00"),
    (5, None, "2026-12-05 10:00:00"),
    (6, "2026-12-12", "2026-12-06 10:00:00"),
    (7, "2026-12-12", "2026-12-06 10:00:00"),
    (8, "2026-12-12", "2026-12-06 10:00:00"),
]
POSTED_HEAD = [1, 2, 8, 7, 6, 3]      # 有发布日期的部分：新→旧，同时间 id 大的在前
EMPTY_POST = {4, 5}                   # 发布日期为空，排最后
CREATED_ORDER = [8, 7, 6, 5, 4, 3, 2, 1]


class QueryItemsSortTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sgj_sort_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db_path = os.path.join(self.tmp, "sort.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("""CREATE TABLE items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, title TEXT,
            content TEXT, author_name TEXT, author_avatar TEXT, post_date TEXT,
            original_url TEXT, local_path TEXT, cover_path TEXT DEFAULT '',
            media_type TEXT DEFAULT 'image', created_at TEXT)""")
        conn.executemany(
            "INSERT INTO items(id, platform, title, post_date, created_at, cover_path, media_type, local_path) "
            "VALUES (?, '抖音', ?, ?, ?, '', 'image', '')",
            [(i, f"t{i}", post, created) for i, post, created in SORT_ROWS])
        conn.commit()
        conn.close()
        for p in (
            mock.patch.object(db, "DB_PATH", self.db_path),
            mock.patch.dict(app_module.app.config, {"TESTING": True}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.assertIs(app_module.query_items, db.query_items)  # 确认走真实查询

    def ids(self, sort, page=1, per_page=100):
        items, total = db.query_items(sort=sort, page=page, per_page=per_page)
        self.assertEqual(total, len(SORT_ROWS))
        return [it["id"] for it in items]

    def assert_posted_order(self, ids):
        self.assertEqual(ids[:len(POSTED_HEAD)], POSTED_HEAD)
        self.assertEqual(set(ids[len(POSTED_HEAD):]), EMPTY_POST)

    def test_posted_sorts_by_post_date_with_empty_dates_last(self):
        posted = self.ids("posted")
        self.assert_posted_order(posted)
        self.assertNotEqual(posted, self.ids("created"))

    def test_post_and_posted_are_synonyms(self):
        self.assertEqual(self.ids("post"), self.ids("posted"))
        self.assert_posted_order(self.ids("post"))

    def test_created_order_breaks_ties_by_id(self):
        self.assertEqual(self.ids("created"), CREATED_ORDER)

    def test_pagination_is_stable_across_ties(self):
        full = {s: self.ids(s) for s in ("posted", "created")}
        for sort in ("posted", "created"):
            for per_page in (1, 2, 3):
                with self.subTest(sort=sort, per_page=per_page):
                    seen, page = [], 1
                    while True:
                        chunk = self.ids(sort, page=page, per_page=per_page)
                        if not chunk:
                            break
                        seen.extend(chunk)
                        page += 1
                    self.assertEqual(seen, full[sort])
                    self.assertEqual(len(set(seen)), len(SORT_ROWS))

    def test_legacy_post_link_highlights_posted_on_index(self):
        client = app_module.app.test_client()
        for sort in ("post", "posted"):
            with self.subTest(sort=sort):
                resp = client.get("/", query_string={"sort": sort})
                self.assertEqual(resp.status_code, 200)
                page = _PageParser()
                page.feed(resp.get_data(as_text=True))
                seg = {r["text"].strip(): r for r in page.links
                       if "seg-btn" in r["attrs"].get("class", "").split()}
                self.assertIn("on", seg["最新发布"]["attrs"]["class"].split())
                self.assertNotIn("on", seg["最新采集"]["attrs"]["class"].split())
                chips = [r for r in page.links if r["tag"] == "button"]
                self.assertTrue(chips)
                for r in chips:
                    q = parse_qs(urlsplit(r["attrs"]["data-href"]).query)
                    self.assertEqual(q.get("sort"), ["posted"])
                cards = sorted((r for r in page.links if "card" in r["attrs"].get("class", "").split()),
                               key=lambda r: int(r["attrs"]["data-idx"]))
                self.assert_posted_order([int(r["attrs"]["href"].rsplit("/", 1)[1]) for r in cards])


if __name__ == "__main__":
    unittest.main()
