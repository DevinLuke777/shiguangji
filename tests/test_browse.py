#!/usr/bin/env python3
"""拾光集浏览体验优化自检与单元测试（AST / HTML / CSS / 路由与交互契约）"""
import ast
import importlib
import os
import re
import sys
import tempfile
import types
import unittest
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(ROOT, "app.py")):
    ROOT = os.path.dirname(ROOT)
APP_PY = os.path.join(ROOT, "app.py")
CONFIG_PY = os.path.join(ROOT, "config.py")
INDEX_HTML = os.path.join(ROOT, "templates", "index.html")
DETAIL_HTML = os.path.join(ROOT, "templates", "detail.html")
BASE_HTML = os.path.join(ROOT, "templates", "base.html")
IMMERSIVE_HTML = os.path.join(ROOT, "templates", "immersive.html")
DOUYIN_HTML = os.path.join(ROOT, "templates", "douyin.html")
FOLLOWS_HTML = os.path.join(ROOT, "templates", "follows.html")
MAIN_CSS = os.path.join(ROOT, "static", "css", "main.css")

VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class _TagBalanceParser(HTMLParser):
    """检查 HTML 标签闭合及 script 块合法性（忽略 Jinja 控制块内的条件分支重叠）"""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []
        self.errors = []
        self.imgs = []
        self.scripts = []
        self._in_script = False
        self._script_buf = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        attr_map = dict(attrs)
        if t == "img":
            self.imgs.append(attr_map)
        if t == "script":
            self._in_script = True
            self._script_buf = []
        if t not in VOID_ELEMENTS:
            self.stack.append((t, self.getpos()))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script" and self._in_script:
            self._in_script = False
            self.scripts.append("".join(self._script_buf))
            self._script_buf = []
        if t in VOID_ELEMENTS:
            return
        if not self.stack:
            self.errors.append(f"多余的闭合标签 </{t}> at {self.getpos()}")
            return
        if self.stack[-1][0] == t:
            self.stack.pop()
            return
        # 查找最近匹配的未闭合标签
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == t:
                unclosed = self.stack[i + 1:]
                self.errors.append(f"标签嵌套不匹配: </{t}> 之前未闭合 {unclosed}")
                del self.stack[i:]
                return
        self.errors.append(f"未找到匹配的起始标签 </{t}> at {self.getpos()}")

    def handle_data(self, data):
        if self._in_script:
            self._script_buf.append(data)


def _strip_jinja_for_html_check(src, manage=False):
    """按指定分支展开 Jinja 模板再清除剩余指令，保证 HTML 标签树完整"""
    s = re.sub(r"\{#.*?#\}", "", src, flags=re.S)
    out = []
    stack = []
    pos = 0
    for m in re.finditer(r"\{%-?\s*(.*?)\s*-?%\}", s, flags=re.S):
        if all(active for _, active in stack):
            out.append(s[pos:m.start()])
        tag = m.group(1).strip()
        if tag.startswith("if "):
            cond = tag[3:].strip()
            if cond == "mode == 'manage'":
                stack.append(("branch", manage))
            elif cond == "mode != 'manage'" or cond.startswith("mode != 'manage' "):
                stack.append(("branch", not manage))
            else:
                stack.append(("other", True))
        elif tag.startswith("elif "):
            if stack and stack[-1][0] == "branch":
                stack[-1] = ("branch", False)
        elif tag == "else":
            if stack and stack[-1][0] == "branch":
                stack[-1] = ("branch", not stack[-1][1])
        elif tag == "endif":
            if stack:
                stack.pop()
        pos = m.end()
    if all(active for _, active in stack):
        out.append(s[pos:])
    cleaned = "".join(out)
    cleaned = re.sub(r"\{\{.*?\}\}", "VAL", cleaned, flags=re.S)
    return cleaned


def _check_jinja_blocks(src):
    """检查 Jinja2 block/if/for 标签成对平衡"""
    tokens = re.findall(r"\{%-?\s*(\w+)", src)
    stack = []
    openers = {"if": "endif", "for": "endfor", "block": "endblock"}
    closers = {"endif", "endfor", "endblock"}
    for tok in tokens:
        if tok in openers:
            stack.append(openers[tok])
        elif tok in closers:
            if not stack or stack[-1] != tok:
                return f"Jinja 块不匹配: 遇到 {tok}, 期望 {stack[-1] if stack else None}"
            stack.pop()
    if stack:
        return f"Jinja 块未闭合: {stack}"
    return None


def _check_braces_balanced(code):
    """轻量检查 JS/CSS 的 () {} [] 括号平衡（忽略字符串与注释）"""
    stack = []
    pairs = {")": "(", "}": "{", "]": "["}
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        # 行注释
        if ch == "/" and nxt == "/":
            i = code.find("\n", i)
            if i == -1:
                break
            i += 1
            continue
        # 块注释
        if ch == "/" and nxt == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                return "未闭合的块注释 /*"
            i = end + 2
            continue
        # 字符串
        if ch in ("'", '"', "`"):
            q = ch
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == q:
                    i += 1
                    break
                i += 1
            else:
                return f"未闭合的字符串 {q}"
            continue
        if ch in "({[":
            stack.append(ch)
        elif ch in ")}]":
            if not stack or stack[-1] != pairs[ch]:
                return f"括号不匹配: 遇到 {ch} at offset {i}"
            stack.pop()
        i += 1
    if stack:
        return f"未闭合的括号: {stack}"
    return None


class SyntaxAndStructureTest(unittest.TestCase):
    def test_python_ast_valid(self):
        for path in (APP_PY, CONFIG_PY, os.path.abspath(__file__)):
            tree = ast.parse(_read(path), filename=path)
            self.assertIsInstance(tree, ast.Module)

    def test_templates_jinja_and_html_valid(self):
        for path in (BASE_HTML, INDEX_HTML, DETAIL_HTML, IMMERSIVE_HTML, DOUYIN_HTML, FOLLOWS_HTML):
            raw = _read(path)
            jerr = _check_jinja_blocks(raw)
            self.assertIsNone(jerr, f"{path}: {jerr}")

            modes = (False, True) if path == INDEX_HTML else (False,)
            for manage_flag in modes:
                cleaned = _strip_jinja_for_html_check(raw, manage=manage_flag)
                parser = _TagBalanceParser()
                parser.feed(cleaned)
                parser.close()
                self.assertEqual(parser.errors, [], f"{path} (manage={manage_flag}) HTML 解析错误: {parser.errors}")
                self.assertEqual(parser.stack, [], f"{path} (manage={manage_flag}) 存在未闭合标签: {parser.stack}")

                for idx, script in enumerate(parser.scripts):
                    berr = _check_braces_balanced(script)
                    self.assertIsNone(berr, f"{path} (manage={manage_flag}) script#{idx}: {berr}")

    def test_css_braces_and_rules(self):
        css = _read(MAIN_CSS)
        self.assertIsNone(_check_braces_balanced(css))
        for token in (
            ".load-more",
            ".lm-loading",
            ".lm-done",
            ".lm-retry",
            "touch-action:none",
            ".lb img.interacting",
            ".lb img.zoomed",
            ".imm-pause-ic",
            ".imm-progress",
            ".imm-progress-bar",
            ".detail-nav",
            ".detail-nav-link",
            ".filter-sep",
        ):
            self.assertIn(token, css)

        # 全站去红约束：--danger 为中性灰，告警用 --warn 橙色，无硬编码红色
        self.assertIn("--danger:#6e6e73;", css)
        self.assertIn("--danger:#48484a;", css)
        self.assertIn("--warn:#ff9f0a;", css)
        css_lower = css.lower()
        for red_token in (
            "#ff3b30",
            "#ff453a",
            "255,59,48",
            "255,69,58",
            "#fff6f5",
            "#ffd5d0",
            "#fffaf9",
            "#fff0ee",
        ):
            self.assertNotIn(red_token, css_lower)


class FeatureContractTest(unittest.TestCase):
    def test_index_infinite_scroll_and_scroll_restore_contract(self):
        html = _read(INDEX_HTML)
        self.assertIn("window.__sgjRelayout", html)
        self.assertIn(".masonry > .col > .entry > a.card", html)
        self.assertIn("加载中…", html)
        self.assertIn("没有更多了", html)
        self.assertIn("重试", html)
        self.assertIn("sessionStorage", html)
        self.assertIn("location.pathname+location.search", html)
        self.assertIn("pageshow", html)
        self.assertIn("popstate", html)
        self.assertIn("/item/", html)
        self.assertIn("removeItem", html)
        self.assertIn('decoding="async"', html)
        self.assertIn('loading="eager" fetchpriority="high"', html)
        self.assertIn('id="pagination"', html)

    def test_detail_lightbox_touch_and_decoding_contract(self):
        html = _read(DETAIL_HTML)
        for token in (
            "touchstart",
            "touchmove",
            "touchend",
            "touchcancel",
            "dblclick",
            "wheel",
            "SWIPE_THRESHOLD=50",
            "translate3d(",
            "rotate(",
            "lbSuppressClickUntil",
            "forceCloseLb",
            "lbRotate()",
            "lbZoom(1.25)",
            "lbZoom(0.8)",
            "lbReset()",
            'id="lbDl"',
            'decoding="async"',
        ):
            self.assertIn(token, html)

    def test_app_global_idx_and_cache_control_ast(self):
        src = _read(APP_PY)
        self.assertIn("public, max-age=3600", src)
        self.assertIn("_thumb.jpg", src)
        self.assertIn('(page - 1) * per_page', src)

    def test_detail_live_lazy_load_vp_cap_and_nav_contract(self):
        html = _read(DETAIL_HTML)
        self.assertNotIn("v.preload='auto';\n    v.playsInline=true;", html)
        self.assertIn("v.preload='none'", html)
        self.assertIn("ensureLoaded", html)
        self.assertIn("VP_MAX_ENTRIES=200", html)
        self.assertIn("pruneVpCache", html)
        self.assertIn("readVpTime", html)
        self.assertIn("writeVpTime", html)
        self.assertIn('class="detail-nav"', html)
        self.assertIn("← 上一条", html)
        self.assertIn("下一条 →", html)


class FlaskRouteIntegrationTest(unittest.TestCase):
    """在 Flask 可用时对 app.py 路由、全局 data-idx 与 Cache-Control 做真实请求验证"""

    @classmethod
    def setUpClass(cls):
        try:
            import flask  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("当前环境未安装 Flask，跳过路由集成测试")

        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._media_root = os.path.join(cls._tmpdir.name, "media")
        cls._db_dir = os.path.join(cls._tmpdir.name, "data")
        os.makedirs(os.path.join(cls._media_root, "xhs", "2026-01-01", "p1"), exist_ok=True)
        os.makedirs(os.path.join(cls._db_dir, "avatars"), exist_ok=True)

        cls._thumb_file = os.path.join(cls._media_root, "xhs", "2026-01-01", "p1", "_thumb.jpg")
        cls._photo_file = os.path.join(cls._media_root, "xhs", "2026-01-01", "p1", "01.jpg")
        cls._avatar_file = os.path.join(cls._db_dir, "avatars", "1.jpg")
        for fpath in (cls._thumb_file, cls._photo_file, cls._avatar_file):
            with open(fpath, "wb") as fh:
                fh.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")

        cls._total_items = 60
        cls._per_page = 40
        cls._saved_modules = {}
        cls._stubbed_names = []

        def _make_items(page, per_page):
            start = (page - 1) * per_page
            end = min(start + per_page, cls._total_items)
            out = []
            for i in range(start, end):
                out.append({
                    "id": i + 1,
                    "title": f"测试作品 {i + 1}",
                    "platform": "xhs",
                    "author_name": "测试作者",
                    "author_avatar": "",
                    "media_type": "image",
                    "cover_path": "xhs/2026-01-01/p1/_thumb.jpg",
                    "local_path": "xhs/2026-01-01/p1",
                    "created_at": "2026-01-01 12:00:00",
                    "post_date": "2026-01-01 10:00:00",
                    "content": "正文内容",
                    "original_url": "https://example.com/1",
                })
            return out, cls._total_items

        # 仅在依赖模块缺失时注入最小桩模块，避免依赖外部环境
        stub_specs = {}
        if not os.path.isfile(os.path.join(ROOT, "config.py")):
            m = types.ModuleType("config")
            m.DB_PATH = os.path.join(cls._db_dir, "sgj.db")
            m.MEDIA_ROOT = cls._media_root
            m.STATIC_DIR = os.path.join(ROOT, "static")
            m.ITEMS_PER_PAGE = cls._per_page
            stub_specs["config"] = m

        if not os.path.isfile(os.path.join(ROOT, "db.py")):
            m = types.ModuleType("db")
            m.init_db = lambda: None
            m.migrate_db = lambda: None
            m.ensure_indexes = lambda: None
            m.query_items = lambda q="", platform="", author="", media="", sort="created", page=1, per_page=40, fav_only=False: _make_items(page, per_page)
            m.get_item = lambda item_id: _make_items(1, cls._total_items)[0][item_id - 1] if 1 <= item_id <= cls._total_items else None
            m.get_item_by_url = lambda url: None
            m.delete_items_tx = lambda ids, root: None
            m.get_platforms = lambda: ["xhs", "douyin"]
            m.get_authors = lambda: []
            m.get_stats = lambda: {"platforms": [], "authors": [], "trend": [], "total": cls._total_items}
            stub_specs["db"] = m

        if not os.path.isfile(os.path.join(ROOT, "queue_manager.py")):
            m = types.ModuleType("queue_manager")
            m.load_queue = lambda: []
            m.add_to_queue = lambda link: {"ok": True}
            m.retry_queue_item = lambda qid: None
            m.clear_queue = lambda: None
            m.clear_failed_items = lambda: None
            m.cleanup_queue = lambda: None
            stub_specs["queue_manager"] = m

        if not os.path.isfile(os.path.join(ROOT, "utils.py")):
            m = types.ModuleType("utils")
            m.list_item_files = lambda lp: ["xhs/2026-01-01/p1/01.jpg", "xhs/2026-01-01/p1/02.jpg"]
            def _safe_media_path(relpath):
                root_real = os.path.realpath(cls._media_root)
                norm = os.path.realpath(os.path.join(root_real, relpath))
                if not norm.startswith(root_real + os.sep):
                    raise ValueError("unsafe")
                return norm
            m.safe_media_path = _safe_media_path
            m.platform_label = lambda p: p
            class _AvatarCache:
                def __init__(self, max_size=200, ttl=3600):
                    self._d = {}
                def get(self, k):
                    return self._d.get(k)
                def set(self, k, v):
                    self._d[k] = v
            m.AvatarCache = _AvatarCache
            m.compat_cache_key = lambda *a: "k"
            m.compat_cache_path = lambda k: os.path.join(cls._tmpdir.name, "missing.mp4")
            m.compat_relpath = lambda full: full
            stub_specs["utils"] = m

        if not os.path.isfile(os.path.join(ROOT, "logger.py")):
            m = types.ModuleType("logger")
            class _Log:
                def info(self, *a, **kw): pass
                def warning(self, *a, **kw): pass
                def error(self, *a, **kw): pass
            m.log = _Log()
            stub_specs["logger"] = m

        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        for name, mod in stub_specs.items():
            if name in sys.modules:
                cls._saved_modules[name] = sys.modules[name]
            sys.modules[name] = mod
            cls._stubbed_names.append(name)

        if "app" in sys.modules:
            cls._saved_modules["app"] = sys.modules["app"]
            del sys.modules["app"]
        cls._app_mod = importlib.import_module("app")

        # 无论是否运行在完整仓库，统一覆盖为隔离测试夹具，避免触碰真实库/磁盘
        def _safe_media_path_live(relpath):
            root_real = os.path.realpath(cls._media_root)
            norm = os.path.realpath(os.path.join(root_real, relpath))
            if not norm.startswith(root_real + os.sep):
                raise ValueError("unsafe")
            return norm

        # 隔离真实 db 模块的 DB_PATH（detail 等路由会通过 db.get_conn 查询收藏表）
        import importlib as _il
        cls._db_mod = _il.import_module("db")
        cls._orig_db_path = getattr(cls._db_mod, "DB_PATH", None)
        cls._db_mod.DB_PATH = os.path.join(cls._db_dir, "sgj.db")
        cls._orig_attrs = {}
        patches = {
            "DB_PATH": os.path.join(cls._db_dir, "sgj.db"),
            "MEDIA_ROOT": cls._media_root,
            "ITEMS_PER_PAGE": cls._per_page,
            "query_items": lambda q="", platform="", author="", media="", sort="created", page=1, per_page=40, fav_only=False: _make_items(page, per_page),
            "get_item": lambda item_id: _make_items(1, cls._total_items)[0][item_id - 1] if 1 <= item_id <= cls._total_items else None,
            "get_platforms": lambda: ["xhs", "douyin"],
            "list_item_files": lambda lp: ["xhs/2026-01-01/p1/01.jpg", "xhs/2026-01-01/p1/02.jpg"],
            "safe_media_path": _safe_media_path_live,
        }
        for attr, val in patches.items():
            cls._orig_attrs[attr] = getattr(cls._app_mod, attr)
            setattr(cls._app_mod, attr, val)

        cls._app_mod.app.config["TESTING"] = True
        cls.client = cls._app_mod.app.test_client()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_db_mod", None) is not None and getattr(cls, "_orig_db_path", None) is not None:
            cls._db_mod.DB_PATH = cls._orig_db_path
        if hasattr(cls, "_app_mod") and hasattr(cls, "_orig_attrs"):
            for attr, val in cls._orig_attrs.items():
                setattr(cls._app_mod, attr, val)
        for name in ["app"] + getattr(cls, "_stubbed_names", []):
            if name in cls._saved_modules:
                sys.modules[name] = cls._saved_modules[name]
            else:
                sys.modules.pop(name, None)
        if hasattr(cls, "_tmpdir"):
            cls._tmpdir.cleanup()

    def test_index_page1_and_page2_global_idx_and_priority(self):
        r1 = self.client.get("/")
        self.assertEqual(r1.status_code, 200)
        self.assertIn("no-store", r1.headers.get("Cache-Control", ""))
        body1 = r1.get_data(as_text=True)
        self.assertIn('data-idx="0"', body1)
        self.assertIn('data-idx="39"', body1)
        self.assertIn('data-next-url="/?sort=created&amp;page=2"', body1)
        self.assertIn('id="loadMore"', body1)
        self.assertEqual(body1.count('loading="eager" fetchpriority="high"'), 12)
        self.assertIn('decoding="async"', body1)

        r2 = self.client.get("/?page=2")
        self.assertEqual(r2.status_code, 200)
        body2 = r2.get_data(as_text=True)
        self.assertIn('data-idx="40"', body2)
        self.assertIn('data-idx="59"', body2)
        self.assertNotIn('data-idx="0"', body2)
        self.assertEqual(body2.count('loading="eager" fetchpriority="high"'), 0)
        self.assertIn('data-next-url=""', body2)

    def test_index_manage_mode_keeps_pagination_no_infinite_scroll(self):
        rm = self.client.get("/?mode=manage&page=1")
        self.assertEqual(rm.status_code, 200)
        body = rm.get_data(as_text=True)
        self.assertNotIn('id="loadMore"', body)
        self.assertIn('id="pagination"', body)
        self.assertIn("var isManage=true;", body)

    def test_detail_renders_lightbox_and_decoding_async(self):
        rd = self.client.get("/item/1")
        self.assertEqual(rd.status_code, 200)
        self.assertIn("no-store", rd.headers.get("Cache-Control", ""))
        body = rd.get_data(as_text=True)
        self.assertIn('id="lb"', body)
        self.assertIn('decoding="async"', body)
        self.assertIn("touchstart", body)

    def test_cache_control_headers_avatar_thumb_and_existing_routes(self):
        r_av = self.client.get("/avatar/1")
        self.assertEqual(r_av.status_code, 200)
        self.assertEqual(r_av.headers.get("Cache-Control"), "public, max-age=3600")

        r_thumb = self.client.get("/media/xhs/2026-01-01/p1/_thumb.jpg")
        self.assertEqual(r_thumb.status_code, 200)
        self.assertEqual(r_thumb.headers.get("Cache-Control"), "public, max-age=3600")

        r_photo = self.client.get("/media/xhs/2026-01-01/p1/01.jpg")
        self.assertEqual(r_photo.status_code, 200)
        self.assertEqual(r_photo.headers.get("Cache-Control"), "public, max-age=600")

        r_css = self.client.get("/static/css/main.css")
        self.assertEqual(r_css.status_code, 200)
        self.assertEqual(r_css.headers.get("Cache-Control"), "public, max-age=600")

        r_ver = self.client.get("/api/version")
        self.assertEqual(r_ver.status_code, 200)
        self.assertIn("no-store", r_ver.headers.get("Cache-Control", ""))

        r_flt = self.client.get("/?platform=xhs&sort=posted")
        self.assertEqual(r_flt.status_code, 200)
        self.assertIn("no-store", r_flt.headers.get("Cache-Control", ""))
        flt_body = r_flt.get_data(as_text=True)
        self.assertIn("platform=xhs", flt_body)
        self.assertIn("sort=posted", flt_body)
        self.assertIn("page=2", flt_body)


class DetailAdjacentNavTest(unittest.TestCase):
    """验证详情页按 id 相邻的上一条/下一条链接渲染与边界隐藏"""

    def setUp(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("当前环境未安装 Flask，跳过详情页相邻导航测试")

        from unittest import mock
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        import config as cfg_mod
        import db as db_mod
        import utils as utils_mod
        import app as app_mod

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_path = os.path.join(self.tmp.name, "detail_nav.db")
        media_root = os.path.join(self.tmp.name, "media")
        os.makedirs(media_root, exist_ok=True)

        for p in (
            mock.patch.object(cfg_mod, "DB_PATH", db_path),
            mock.patch.object(cfg_mod, "MEDIA_ROOT", media_root),
            mock.patch.object(db_mod, "DB_PATH", db_path),
            mock.patch.object(utils_mod, "DB_PATH", db_path),
            mock.patch.object(utils_mod, "MEDIA_ROOT", media_root),
            mock.patch.object(app_mod, "DB_PATH", db_path),
            mock.patch.object(app_mod, "MEDIA_ROOT", media_root),
            mock.patch.dict(app_mod.app.config, {"TESTING": True}),
        ):
            p.start()
            self.addCleanup(p.stop)

        db_mod.init_db()
        self.db = db_mod
        self.client = app_mod.app.test_client()

    def _insert(self, item_id, title):
        conn = self.db.get_conn()
        try:
            conn.execute(
                "INSERT INTO items (id, platform, title, original_url, local_path, media_type) "
                "VALUES (?, 'xhs', ?, ?, '', 'image')",
                (item_id, title, f"https://example.com/item/{item_id}"),
            )
            conn.commit()
        finally:
            conn.close()

    def test_detail_prev_next_links_and_edges(self):
        # 仅一条时隐藏导航块
        self._insert(10, "唯一条目")
        body_only = self.client.get("/item/10").get_data(as_text=True)
        self.assertNotIn('class="detail-nav"', body_only)

        # 三条：10（最旧）< 20（中间）< 30（最新）
        self._insert(20, "中间条目")
        self._insert(30, "最新条目")

        # 最新条目 30：无上一条，有下一条 -> 20
        body_newest = self.client.get("/item/30").get_data(as_text=True)
        self.assertIn('class="detail-nav"', body_newest)
        self.assertNotIn("← 上一条", body_newest)
        self.assertIn('class="detail-nav-link next" href="/item/20"', body_newest)
        self.assertIn("中间条目", body_newest)

        # 中间条目 20：上一条 -> 30，下一条 -> 10
        body_mid = self.client.get("/item/20").get_data(as_text=True)
        self.assertIn('class="detail-nav-link prev" href="/item/30"', body_mid)
        self.assertIn("最新条目", body_mid)
        self.assertIn('class="detail-nav-link next" href="/item/10"', body_mid)
        self.assertIn("唯一条目", body_mid)

        # 最旧条目 10：有上一条 -> 20，无下一条
        body_oldest = self.client.get("/item/10").get_data(as_text=True)
        self.assertIn('class="detail-nav-link prev" href="/item/20"', body_oldest)
        self.assertNotIn("下一条 →", body_oldest)


if __name__ == "__main__":
    unittest.main()
