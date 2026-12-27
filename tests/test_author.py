from datetime import datetime as _real_datetime
import json
import os
import sys
import types
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import download_worker
import ingest as ingest_mod
import utils


NID = "66a1b2c3d4e5f60718293a4b"
OTHER_NID = "66a1b2c3d4e5f60718293a4c"
COMMENTER_NAME = "前排评论者"
COMMENTER_AVATAR = "https://sns-avatar.example/commenter.jpg"
UNRELATED_AVATAR = "https://sns-avatar.example/unrelated.jpg"
AUTHOR_AVATAR = "https://sns-avatar.example/author.jpg"


class _DummyXhsFatal(Exception):
    pass


class _DummyXhsRiskBlocked(Exception):
    pass


def _build_xhs_html(state, *, title="示例笔记", prefix_html="", extra_html=""):
    state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    return (
        f"<html><head><title>{title} - 小红书</title></head><body>"
        f"{prefix_html}"
        f"<script>window.__INITIAL_STATE__={state_json};</script>"
        f"{extra_html}"
        f"</body></html>"
    )


class TestXhsAuthorResolution(unittest.TestCase):
    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def setUp(self):
        self.current_html = ""
        self.ingested = []
        self.warn_list = []

        self.XhsFatal = getattr(download_worker, "XhsFatal", _DummyXhsFatal)
        self.XhsRiskBlocked = getattr(
            download_worker, "XhsRiskBlocked", _DummyXhsRiskBlocked
        )

        self._patch(
            mock.patch.object(download_worker, "WARN", self.warn_list, create=True)
        )
        self._patch(mock.patch.object(download_worker, "SRC_TAG", "", create=True))
        self._patch(
            mock.patch.object(download_worker, "XhsFatal", self.XhsFatal, create=True)
        )
        self._patch(
            mock.patch.object(
                download_worker, "XhsRiskBlocked", self.XhsRiskBlocked, create=True
            )
        )
        self._patch(
            mock.patch.object(
                download_worker, "parse_xhs_meta", utils.parse_xhs_meta, create=True
            )
        )
        self._patch(
            mock.patch.object(
                download_worker,
                "clean_title",
                lambda s: " ".join((s or "").split()),
                create=True,
            )
        )

        self.log = self._patch(
            mock.patch.object(download_worker, "log", mock.MagicMock(), create=True)
        )
        self.xhs_expand = self._patch(
            mock.patch.object(download_worker, "xhs_expand", create=True)
        )
        self.xhs_get_page = self._patch(
            mock.patch.object(download_worker, "xhs_get_page", create=True)
        )
        self.xhs_stream_urls = self._patch(
            mock.patch.object(
                download_worker, "xhs_stream_urls", return_value=[], create=True
            )
        )
        self.xhs_download_video = self._patch(
            mock.patch.object(
                download_worker,
                "xhs_download_video",
                side_effect=lambda html, nid, title, author, real_url="": f"xhs/{nid}/video.mp4",
                create=True,
            )
        )
        self.xhs_download_images = self._patch(
            mock.patch.object(
                download_worker,
                "xhs_download_images",
                side_effect=lambda html, nid, title, author, real="": f"xhs/{nid}",
                create=True,
            )
        )

        self.is_short_url = self._patch(
            mock.patch.object(
                download_worker, "is_short_url", return_value=False, create=True
            )
        )
        self.expand_short_url = self._patch(
            mock.patch.object(
                download_worker,
                "expand_short_url",
                side_effect=lambda u: u,
                create=True,
            )
        )
        self.is_profile_url = self._patch(
            mock.patch.object(
                download_worker, "is_profile_url", return_value=False, create=True
            )
        )
        self.canonical_profile_url = self._patch(
            mock.patch.object(
                download_worker,
                "canonical_profile_url",
                side_effect=lambda u: u,
                create=True,
            )
        )
        self._sec_uid_of = self._patch(
            mock.patch.object(
                download_worker, "_sec_uid_of", return_value=None, create=True
            )
        )
        self._xhs_uid_of = self._patch(
            mock.patch.object(
                download_worker, "_xhs_uid_of", return_value=None, create=True
            )
        )
        self.process_profile = self._patch(
            mock.patch.object(
                download_worker,
                "process_profile",
                side_effect=AssertionError("unexpected process_profile"),
                create=True,
            )
        )

        self.download_douyin = self._patch(
            mock.patch.object(
                download_worker,
                "download_douyin",
                return_value=("douyin/1.mp4", "抖音标题", "抖音", "抖音作者"),
                create=True,
            )
        )
        self.download_x = self._patch(
            mock.patch.object(
                download_worker,
                "download_x",
                return_value=("x/1.mp4", "X标题", "X", "X作者"),
                create=True,
            )
        )
        self.download_weibo = self._patch(
            mock.patch.object(
                download_worker,
                "download_weibo",
                return_value=("weibo/1.mp4", "微博标题", "微博", "微博作者"),
                create=True,
            )
        )
        self.download_tiktok = self._patch(
            mock.patch.object(
                download_worker,
                "download_tiktok",
                return_value=("tiktok/1.mp4", "TT标题", "TikTok", "TT作者"),
                create=True,
            )
        )

        fake_ig = types.ModuleType("ig_downloader")
        fake_ig.IGNoCookie = type("IGNoCookie", (RuntimeError,), {})
        fake_ig.download_instagram = mock.MagicMock(
            return_value=("ig/1.mp4", "IG标题", "Instagram", "IG作者")
        )
        self.fake_ig = fake_ig
        self._patch(mock.patch.dict(sys.modules, {"ig_downloader": fake_ig}))

        self.ensure_browser_audio = self._patch(
            mock.patch.object(
                download_worker, "ensure_browser_audio", return_value=None, create=True
            )
        )
        self.bump_scan_counter = self._patch(
            mock.patch.object(
                download_worker, "bump_scan_counter", return_value=None, create=True
            )
        )
        self._xhs_trip_cooldown = self._patch(
            mock.patch.object(
                download_worker, "_xhs_trip_cooldown", return_value=None, create=True
            )
        )
        self._notify_failure = self._patch(
            mock.patch.object(
                download_worker, "_notify_failure", return_value=None, create=True
            )
        )
        self.subprocess_run = self._patch(
            mock.patch.object(
                download_worker.subprocess,
                "run",
                return_value=mock.MagicMock(returncode=0),
            )
        )

        self._patch(
            mock.patch.object(
                ingest_mod, "parse_xhs_meta", utils.parse_xhs_meta, create=True
            )
        )
        self.ingest_fetch = self._patch(
            mock.patch.object(
                ingest_mod,
                "fetch",
                side_effect=lambda url: self.current_html,
                create=True,
            )
        )

        def _fake_ingest(rel, title, url, plat, author=None, avatar=None, src_tag=""):
            resolved_author = author
            resolved_avatar = avatar
            if plat == "小红书" and not resolved_author:
                meta = ingest_mod.get_meta_xiaohongshu(url)
                resolved_author = meta["author_name"]
                if not resolved_avatar:
                    resolved_avatar = meta["author_avatar"]
            self.ingested.append(
                {
                    "rel": rel,
                    "title": title,
                    "url": url,
                    "plat": plat,
                    "author": author,
                    "avatar": avatar,
                    "resolved_author": resolved_author,
                    "resolved_avatar": resolved_avatar,
                    "src_tag": src_tag,
                }
            )

        self.ingest = self._patch(
            mock.patch.object(
                download_worker, "ingest", side_effect=_fake_ingest, create=True
            )
        )

    def _reset_calls(self):
        self.ingested.clear()
        self.warn_list.clear()
        for m in (
            self.xhs_expand,
            self.xhs_get_page,
            self.xhs_stream_urls,
            self.xhs_download_video,
            self.xhs_download_images,
            self.download_douyin,
            self.download_x,
            self.download_weibo,
            self.download_tiktok,
            self.fake_ig.download_instagram,
            self.ensure_browser_audio,
            self.bump_scan_counter,
            self._notify_failure,
            self.subprocess_run,
            self.ingest,
            self.ingest_fetch,
        ):
            m.reset_mock()

    def _setup_xhs_page(self, html, *, nid=NID, typ="normal", cands=None, real=None):
        self.current_html = html
        real_url = real or f"https://www.xiaohongshu.com/explore/{nid}"
        self.xhs_expand.return_value = (real_url, nid, "tok123", typ)
        self.xhs_get_page.return_value = (html, None)
        self.xhs_stream_urls.return_value = list(cands or [])

    def test_video_process_one_uses_bound_nickname_not_commenter(self):
        state = {
            "comments": [
                {
                    "user": {
                        "nickname": COMMENTER_NAME,
                        "avatar": COMMENTER_AVATAR,
                    }
                }
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "video",
                            "title": "视频标题",
                            "video": {
                                "media": {
                                    "stream": {
                                        "h264": [
                                            {
                                                "masterUrl": "https://cdn.example/v_259.mp4"
                                            }
                                        ]
                                    }
                                }
                            },
                            "user": {
                                "nickname": "  视频作者甲  ",
                                "avatar": AUTHOR_AVATAR,
                            },
                        }
                    }
                }
            },
        }
        html = _build_xhs_html(state, title="视频标题")
        self.assertEqual(utils.parse_xhs_meta(html)["author_name"], COMMENTER_NAME)
        self.assertEqual(utils.parse_xhs_meta(html)["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="video")
        item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_video.assert_called_once()
        self.xhs_download_images.assert_not_called()
        self.assertEqual(self.xhs_download_video.call_args.args[3], "视频作者甲")
        self.ingest_fetch.assert_not_called()
        self.assertEqual(len(self.ingested), 1)
        rec = self.ingested[0]
        self.assertEqual(rec["plat"], "小红书")
        self.assertEqual(rec["author"], "视频作者甲")
        self.assertEqual(rec["resolved_author"], "视频作者甲")
        self.assertEqual(rec["avatar"], AUTHOR_AVATAR)
        self.assertEqual(rec["resolved_avatar"], AUTHOR_AVATAR)
        self.ensure_browser_audio.assert_called_once_with(f"xhs/{NID}/video.mp4")
        self.subprocess_run.assert_called_once()
        self.bump_scan_counter.assert_called_once()

    def test_video_process_one_handles_empty_nickname_and_author_nickName(self):
        state = {
            "viewer": {"nickname": ""},
            "comments": [
                {
                    "user": {
                        "nickname": COMMENTER_NAME,
                        "avatar": COMMENTER_AVATAR,
                    }
                }
            ],
            "noteData": {
                "data": {
                    "noteData": {
                        "noteId": NID,
                        "type": "video",
                        "user": {
                            "nickname": "   ",
                            "nickName": "\t视频作者乙 \n",
                            "avatar": f"  {AUTHOR_AVATAR}  ",
                        },
                    }
                }
            },
        }
        html = _build_xhs_html(state, title="视频笔记乙")
        self.assertEqual(utils.parse_xhs_meta(html)["author_name"], "")
        self.assertEqual(utils.parse_xhs_meta(html)["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="video")
        item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_video.assert_called_once()
        self.xhs_download_images.assert_not_called()
        self.assertEqual(self.xhs_download_video.call_args.args[3], "视频作者乙")
        self.ingest_fetch.assert_not_called()
        self.assertEqual(len(self.ingested), 1)
        rec = self.ingested[0]
        self.assertEqual(rec["author"], "视频作者乙")
        self.assertEqual(rec["avatar"], AUTHOR_AVATAR)

    def test_gallery_process_one_uses_bound_nickName_over_commenter_and_empty_nickname(
        self,
    ):
        prefix = (
            '<!-- {"nickname":""} '
            f'{{"nickname":"{COMMENTER_NAME}","avatar":"{COMMENTER_AVATAR}"}} -->'
        )
        state = {
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "normal",
                            "user": {
                                "nickName": "  图集作者甲  ",
                                "avatar": AUTHOR_AVATAR,
                            },
                        }
                    }
                }
            }
        }
        html = _build_xhs_html(state, title="图集标题", prefix_html=prefix)
        self.assertEqual(utils.parse_xhs_meta(html)["author_name"], "")
        self.assertEqual(utils.parse_xhs_meta(html)["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="normal")
        item = {"url": "https://xhslink.com/o/demo123"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_images.assert_called_once()
        self.xhs_download_video.assert_not_called()
        self.assertEqual(self.xhs_download_images.call_args.args[3], "图集作者甲")
        self.ingest_fetch.assert_not_called()
        self.assertEqual(len(self.ingested), 1)
        rec = self.ingested[0]
        self.assertEqual(rec["plat"], "小红书")
        self.assertEqual(rec["author"], "图集作者甲")
        self.assertEqual(rec["avatar"], AUTHOR_AVATAR)

    def test_gallery_process_one_bound_user_without_avatar_never_borrows_unrelated_avatar(
        self,
    ):
        state = {
            "comments": [
                {"user": {"nickname": COMMENTER_NAME, "avatar": COMMENTER_AVATAR}}
            ],
            "note": {
                "noteDetailMap": {
                    OTHER_NID: {
                        "note": {
                            "noteId": OTHER_NID,
                            "type": "normal",
                            "user": {
                                "nickname": "无关作者",
                                "avatar": UNRELATED_AVATAR,
                            },
                        }
                    },
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "normal",
                            "user": {
                                "nickname": "  图集作者乙  ",
                                "avatar": "   ",
                            },
                        }
                    },
                }
            },
        }
        html = _build_xhs_html(state, title="无头像图集")
        self.assertEqual(utils.parse_xhs_meta(html)["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="normal")
        item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_images.assert_called_once()
        self.assertEqual(self.xhs_download_images.call_args.args[3], "图集作者乙")
        self.ingest_fetch.assert_not_called()
        self.assertEqual(len(self.ingested), 1)
        rec = self.ingested[0]
        self.assertEqual(rec["author"], "图集作者乙")
        self.assertIsNone(rec["avatar"])
        self.assertIsNone(rec["resolved_avatar"])

    def test_missing_or_blank_nickname_uses_placeholder_and_avoids_ingest_refetch(self):
        cases = [
            (
                "video_blank_names_with_bound_avatar",
                "video",
                {"nickname": " \t ", "nickName": "", "avatar": AUTHOR_AVATAR},
                AUTHOR_AVATAR,
            ),
            (
                "gallery_missing_names_without_avatar",
                "normal",
                {},
                None,
            ),
        ]
        for label, note_type, user_obj, expected_avatar in cases:
            with self.subTest(label=label):
                self._reset_calls()
                state = {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": NID,
                                    "type": note_type,
                                    "user": user_obj,
                                }
                            }
                        }
                    },
                }
                html = _build_xhs_html(state, title=f"标题-{label}")
                self._setup_xhs_page(html, typ=note_type)
                item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
                download_worker.process_one(item)

                self.assertEqual(item["status"], "done")
                self.ingest_fetch.assert_not_called()
                self.assertEqual(len(self.ingested), 1)
                rec = self.ingested[0]
                self.assertEqual(rec["author"], "小红书用户")
                self.assertEqual(rec["resolved_author"], "小红书用户")
                self.assertEqual(rec["avatar"], expected_avatar)
                if note_type == "video":
                    self.assertEqual(
                        self.xhs_download_video.call_args.args[3], "小红书用户"
                    )
                else:
                    self.assertEqual(
                        self.xhs_download_images.call_args.args[3], "小红书用户"
                    )

    def test_gallery_identity_conflict_never_mixes_commenter_or_unrelated_user(self):
        conflict_states = [
            (
                "embedded_noteId_mismatch",
                {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": OTHER_NID,
                                    "type": "normal",
                                    "user": {
                                        "nickname": "错绑作者",
                                        "avatar": UNRELATED_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                },
            ),
            (
                "conflicting_duplicate_notes",
                {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": NID,
                                    "type": "normal",
                                    "user": {
                                        "nickname": "冲突作者一",
                                        "avatar": UNRELATED_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                    "noteData": {
                        "data": {
                            "noteData": {
                                "noteId": NID,
                                "type": "normal",
                                "user": {
                                    "nickName": "冲突作者二",
                                    "avatar": AUTHOR_AVATAR,
                                },
                            }
                        }
                    },
                },
            ),
            (
                "only_other_note_present",
                {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            OTHER_NID: {
                                "note": {
                                    "noteId": OTHER_NID,
                                    "type": "normal",
                                    "user": {
                                        "nickname": "无关作者",
                                        "avatar": UNRELATED_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                },
            ),
        ]
        for label, state in conflict_states:
            with self.subTest(label=label):
                self._reset_calls()
                html = _build_xhs_html(state, title="冲突图集")
                self._setup_xhs_page(html, typ="normal")
                item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
                download_worker.process_one(item)

                self.assertEqual(item["status"], "done")
                self.xhs_download_images.assert_called_once()
                self.xhs_download_video.assert_not_called()
                self.assertEqual(
                    self.xhs_download_images.call_args.args[3], "小红书用户"
                )
                self.ingest_fetch.assert_not_called()
                self.assertEqual(len(self.ingested), 1)
                rec = self.ingested[0]
                self.assertEqual(rec["author"], "小红书用户")
                self.assertEqual(rec["resolved_author"], "小红书用户")
                self.assertIsNone(rec["avatar"])
                self.assertIsNone(rec["resolved_avatar"])

    def test_video_identity_conflict_raises_and_never_ingests_commenter(self):
        state = {
            "comments": [
                {"user": {"nickname": COMMENTER_NAME, "avatar": COMMENTER_AVATAR}}
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": OTHER_NID,
                            "type": "video",
                            "user": {
                                "nickname": "错绑视频作者",
                                "avatar": UNRELATED_AVATAR,
                            },
                        }
                    }
                }
            },
        }
        html = _build_xhs_html(
            state,
            title="冲突视频",
            extra_html='<script>var u={"masterUrl":"https://cdn.example/v_259.mp4"};</script>',
        )
        self._setup_xhs_page(html, typ="video")
        url = f"https://www.xiaohongshu.com/explore/{NID}"

        with self.assertRaises(RuntimeError):
            download_worker.download_xiaohongshu(url)

        self._reset_calls()
        item = {"url": url, "retries": 0}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["retries"], 1)
        self.xhs_download_video.assert_not_called()
        self.xhs_download_images.assert_not_called()
        self.ingest.assert_not_called()
        self.ingest_fetch.assert_not_called()
        self.assertEqual(self.ingested, [])

    def test_download_xiaohongshu_four_tuple_compat_and_include_author_kwarg(self):
        for note_type, expected_rel in (
            ("video", f"xhs/{NID}/video.mp4"),
            ("normal", f"xhs/{NID}"),
        ):
            with self.subTest(note_type=note_type):
                self._reset_calls()
                state = {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": NID,
                                    "type": note_type,
                                    "title": "",
                                    "desc": "正文兜底标题",
                                    "user": {
                                        "nickName": "  真实作者  ",
                                        "avatar": AUTHOR_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                }
                html = _build_xhs_html(state, title="小红书")
                self._setup_xhs_page(html, typ=note_type)
                url = f"https://www.xiaohongshu.com/explore/{NID}"

                res4 = download_worker.download_xiaohongshu(url)
                self.assertEqual(len(res4), 4)
                self.assertEqual(
                    res4, (expected_rel, "正文兜底标题", "小红书", AUTHOR_AVATAR)
                )

                res5 = download_worker.download_xiaohongshu(url, include_author=True)
                self.assertEqual(len(res5), 5)
                self.assertEqual(
                    res5,
                    (expected_rel, "正文兜底标题", "小红书", AUTHOR_AVATAR, "真实作者"),
                )

    def test_media_type_and_safety_checks_preserved(self):
        # 1. type="normal" with livePhoto + masterUrl still takes gallery path
        live_state = {
            "comments": [
                {"user": {"nickname": COMMENTER_NAME, "avatar": COMMENTER_AVATAR}}
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "normal",
                            "imageList": [
                                {
                                    "livePhoto": True,
                                    "masterUrl": "https://cdn.example/live_259.mp4",
                                }
                            ],
                            "user": {
                                "nickname": "实况作者",
                                "avatar": AUTHOR_AVATAR,
                            },
                        }
                    }
                }
            },
        }
        html_live = _build_xhs_html(live_state, title="实况笔记")
        self._setup_xhs_page(
            html_live, typ="normal", cands=["https://cdn.example/live_259.mp4"]
        )
        item_live = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item_live)
        self.assertEqual(item_live["status"], "done")
        self.xhs_download_images.assert_called_once()
        self.xhs_download_video.assert_not_called()
        self.assertEqual(self.ingested[0]["author"], "实况作者")
        self.assertEqual(self.ingested[0]["avatar"], AUTHOR_AVATAR)

        # 2. Missing state.type with video candidates and no livePhoto raises XhsFatal
        self._reset_calls()
        missing_type_state = {
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "user": {"nickname": "缺类型作者", "avatar": AUTHOR_AVATAR},
                        }
                    }
                }
            }
        }
        html_missing = _build_xhs_html(missing_type_state, title="缺类型笔记")
        self._setup_xhs_page(
            html_missing, typ="normal", cands=["https://cdn.example/v.mp4"]
        )
        item_missing = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item_missing)
        self.assertEqual(item_missing["status"], "failed")
        self.assertEqual(item_missing["retries"], 2)
        self._notify_failure.assert_called_once()
        self.ingest.assert_not_called()

    def test_other_platforms_unchanged(self):
        cases = [
            (
                "douyin",
                "https://www.douyin.com/video/7123456789",
                self.download_douyin,
                ("douyin/1.mp4", "抖音标题", "抖音", "抖音作者"),
            ),
            (
                "x",
                "https://x.com/alice/status/12345",
                self.download_x,
                ("x/1.mp4", "X标题", "X", "X作者"),
            ),
            (
                "weibo",
                "https://weibo.com/123456/AbCdEf",
                self.download_weibo,
                ("weibo/1.mp4", "微博标题", "微博", "微博作者"),
            ),
            (
                "tiktok",
                "https://www.tiktok.com/@bob/video/999",
                self.download_tiktok,
                ("tiktok/1.mp4", "TT标题", "TikTok", "TT作者"),
            ),
            (
                "instagram",
                "https://www.instagram.com/reel/xyz/",
                self.fake_ig.download_instagram,
                ("ig/1.mp4", "IG标题", "Instagram", "IG作者"),
            ),
        ]
        for label, url, downloader, expected in cases:
            with self.subTest(platform=label):
                self._reset_calls()
                item = {"url": url}
                download_worker.process_one(item)

                self.assertEqual(item["status"], "done")
                downloader.assert_called_once_with(url)
                self.xhs_expand.assert_not_called()
                self.ingest_fetch.assert_not_called()
                self.assertEqual(len(self.ingested), 1)
                rec = self.ingested[0]
                rel, title, plat, author = expected
                self.assertEqual(rec["rel"], rel)
                self.assertEqual(rec["title"], title)
                self.assertEqual(rec["plat"], plat)
                self.assertEqual(rec["author"], author)
                self.assertIsNone(rec["avatar"])

        # Unsupported platform remains failed without ingest
        self._reset_calls()
        bad_item = {"url": "https://example.com/unsupported"}
        download_worker.process_one(bad_item)
        self.assertEqual(bad_item["status"], "failed")
        self.ingest.assert_not_called()


NOTE_TS = 1700000000
EXPECTED_POST_TIME = _real_datetime.fromtimestamp(NOTE_TS).strftime(
    "%Y-%m-%d %H:%M:%S"
)
_CONTRACT_PATH = os.path.join(_HERE, "ingest_contract.txt")


class _FakeDatetime:
    @classmethod
    def now(cls):
        return _real_datetime(1999, 1, 1, 0, 0, 0)


def _load_contract_ingest(namespace):
    with open(_CONTRACT_PATH, "r", encoding="utf-8") as f:
        src = f.read()
    exec(compile(src, _CONTRACT_PATH, "exec"), namespace)
    return namespace["ingest"]


class TestRealIngestContract(unittest.TestCase):
    """End-to-end tests against the real ingest() contract in ingest_contract.txt."""

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def setUp(self):
        self.current_html = ""
        self.inserted_rows = []
        self.warn_list = []

        self.XhsFatal = getattr(download_worker, "XhsFatal", _DummyXhsFatal)
        self.XhsRiskBlocked = getattr(
            download_worker, "XhsRiskBlocked", _DummyXhsRiskBlocked
        )

        self._patch(
            mock.patch.object(download_worker, "WARN", self.warn_list, create=True)
        )
        self._patch(mock.patch.object(download_worker, "SRC_TAG", "", create=True))
        self._patch(
            mock.patch.object(download_worker, "XhsFatal", self.XhsFatal, create=True)
        )
        self._patch(
            mock.patch.object(
                download_worker, "XhsRiskBlocked", self.XhsRiskBlocked, create=True
            )
        )
        self._patch(
            mock.patch.object(
                download_worker, "parse_xhs_meta", utils.parse_xhs_meta, create=True
            )
        )
        self._patch(
            mock.patch.object(
                download_worker,
                "clean_title",
                lambda s: " ".join((s or "").split()),
                create=True,
            )
        )

        self.log = self._patch(
            mock.patch.object(download_worker, "log", mock.MagicMock(), create=True)
        )
        self.xhs_expand = self._patch(
            mock.patch.object(download_worker, "xhs_expand", create=True)
        )
        self.xhs_get_page = self._patch(
            mock.patch.object(download_worker, "xhs_get_page", create=True)
        )
        self.xhs_stream_urls = self._patch(
            mock.patch.object(
                download_worker, "xhs_stream_urls", return_value=[], create=True
            )
        )
        self.xhs_download_video = self._patch(
            mock.patch.object(
                download_worker,
                "xhs_download_video",
                side_effect=lambda html, nid, title, author, real_url="": f"小红书/2026-12-26/{nid}_video",
                create=True,
            )
        )
        self.xhs_download_images = self._patch(
            mock.patch.object(
                download_worker,
                "xhs_download_images",
                side_effect=lambda html, nid, title, author, real="": f"小红书/2026-12-26/{nid}_gallery",
                create=True,
            )
        )

        self.is_short_url = self._patch(
            mock.patch.object(
                download_worker, "is_short_url", return_value=False, create=True
            )
        )
        self.expand_short_url = self._patch(
            mock.patch.object(
                download_worker,
                "expand_short_url",
                side_effect=lambda u: u,
                create=True,
            )
        )
        self.is_profile_url = self._patch(
            mock.patch.object(
                download_worker, "is_profile_url", return_value=False, create=True
            )
        )
        self.canonical_profile_url = self._patch(
            mock.patch.object(
                download_worker,
                "canonical_profile_url",
                side_effect=lambda u: u,
                create=True,
            )
        )
        self._sec_uid_of = self._patch(
            mock.patch.object(
                download_worker, "_sec_uid_of", return_value=None, create=True
            )
        )
        self._xhs_uid_of = self._patch(
            mock.patch.object(
                download_worker, "_xhs_uid_of", return_value=None, create=True
            )
        )
        self.process_profile = self._patch(
            mock.patch.object(
                download_worker,
                "process_profile",
                side_effect=AssertionError("unexpected process_profile"),
                create=True,
            )
        )

        self.download_douyin = self._patch(
            mock.patch.object(
                download_worker,
                "download_douyin",
                return_value=("抖音/2026-12-26/douyin_1", "抖音标题", "抖音", "抖音作者"),
                create=True,
            )
        )
        self.download_x = self._patch(
            mock.patch.object(
                download_worker,
                "download_x",
                return_value=("X/2026-12-26/x_1", "X标题", "X", "X作者"),
                create=True,
            )
        )
        self.download_weibo = self._patch(
            mock.patch.object(
                download_worker,
                "download_weibo",
                return_value=("微博/2026-12-26/wb_1", "微博标题", "微博", "微博作者"),
                create=True,
            )
        )
        self.download_tiktok = self._patch(
            mock.patch.object(
                download_worker,
                "download_tiktok",
                return_value=("TikTok/2026-12-26/tt_1", "TT标题", "TikTok", "TT作者"),
                create=True,
            )
        )

        fake_ig = types.ModuleType("ig_downloader")
        fake_ig.IGNoCookie = type("IGNoCookie", (RuntimeError,), {})
        fake_ig.download_instagram = mock.MagicMock(
            return_value=("Instagram/2026-12-26/ig_1", "IG标题", "Instagram", "IG作者")
        )
        self.fake_ig = fake_ig

        fake_conn = mock.MagicMock()
        fake_conn.execute.return_value.fetchone.return_value = (42,)
        fake_db = types.ModuleType("db")
        fake_db.get_conn = mock.MagicMock(return_value=fake_conn)
        self.fake_db = fake_db
        self._patch(
            mock.patch.dict(
                sys.modules, {"ig_downloader": fake_ig, "db": fake_db}
            )
        )

        self.ensure_browser_audio = self._patch(
            mock.patch.object(
                download_worker, "ensure_browser_audio", return_value=None, create=True
            )
        )
        self.bump_scan_counter = self._patch(
            mock.patch.object(
                download_worker, "bump_scan_counter", return_value=None, create=True
            )
        )
        self._xhs_trip_cooldown = self._patch(
            mock.patch.object(
                download_worker, "_xhs_trip_cooldown", return_value=None, create=True
            )
        )
        self._notify_failure = self._patch(
            mock.patch.object(
                download_worker, "_notify_failure", return_value=None, create=True
            )
        )
        self.subprocess_run = self._patch(
            mock.patch.object(
                download_worker.subprocess,
                "run",
                return_value=mock.MagicMock(returncode=0),
            )
        )

        self._patch(
            mock.patch.object(
                ingest_mod, "parse_xhs_meta", utils.parse_xhs_meta, create=True
            )
        )
        self.ingest_fetch = self._patch(
            mock.patch.object(
                ingest_mod,
                "fetch",
                side_effect=lambda url: self.current_html,
                create=True,
            )
        )

        self.douyin_meta = mock.MagicMock(
            return_value={
                "title": "抖音meta标题",
                "author_name": "抖音meta作者",
                "author_avatar": "https://douyin.example/meta_avatar.jpg",
                "content": "抖音正文内容",
                "post_time": EXPECTED_POST_TIME,
            }
        )
        self.bark_notify = mock.MagicMock()
        self.download_avatar_local = mock.MagicMock()
        self.contract_log = mock.MagicMock()
        self.contract_print = mock.MagicMock()

        def _fake_insert(row):
            self.inserted_rows.append(dict(row))
            return True

        self.insert_item = mock.MagicMock(side_effect=_fake_insert)

        fake_os = types.SimpleNamespace(
            path=types.SimpleNamespace(
                join=os.path.join,
                basename=os.path.basename,
                dirname=os.path.dirname,
                isdir=lambda p: True,
            )
        )
        contract_ns = {
            "META_FUNCS": {
                "小红书": ingest_mod.get_meta_xiaohongshu,
                "抖音": self.douyin_meta,
            },
            "log": self.contract_log,
            "datetime": _FakeDatetime,
            "detect_cover_path": mock.MagicMock(return_value="cover.jpg"),
            "detect_media_type": mock.MagicMock(
                side_effect=lambda p: "video" if "video" in (p or "") else "image"
            ),
            "os": fake_os,
            "MEDIA_ROOT": "/virtual/media",
            "media_fingerprint": mock.MagicMock(return_value="fp_virtual"),
            "content_key_from_url": mock.MagicMock(return_value="ck_virtual"),
            "is_path_referenced": mock.MagicMock(return_value=False),
            "trash_duplicate": mock.MagicMock(return_value=None),
            "get_item_by_content_key": mock.MagicMock(return_value=None),
            "get_item_by_fingerprint": mock.MagicMock(return_value=None),
            "get_item_by_url": mock.MagicMock(return_value=None),
            "insert_item": self.insert_item,
            "bark_notify": self.bark_notify,
            "DB_PATH": "/virtual/db/shiguangji.db",
            "download_avatar_local": self.download_avatar_local,
            "print": self.contract_print,
        }
        self.contract_ingest = _load_contract_ingest(contract_ns)

        def _bridge_ingest(rel, title, url, plat, author=None, avatar=None, src_tag=""):
            return self.contract_ingest(
                platform=plat,
                url=url,
                local_path=rel,
                title=title,
                author=author,
                avatar=avatar,
                src_tag=src_tag,
            )

        self.ingest = self._patch(
            mock.patch.object(
                download_worker, "ingest", side_effect=_bridge_ingest, create=True
            )
        )

    def _reset_calls(self):
        self.inserted_rows.clear()
        self.warn_list.clear()
        for m in (
            self.xhs_expand,
            self.xhs_get_page,
            self.xhs_stream_urls,
            self.xhs_download_video,
            self.xhs_download_images,
            self.download_douyin,
            self.douyin_meta,
            self.ingest,
            self.ingest_fetch,
            self.insert_item,
            self.bark_notify,
            self.download_avatar_local,
            self.fake_db.get_conn,
            self.subprocess_run,
            self.ensure_browser_audio,
            self.bump_scan_counter,
        ):
            m.reset_mock()

    def _setup_xhs_page(self, html, *, nid=NID, typ="normal", cands=None, real=None):
        self.current_html = html
        real_url = real or f"https://www.xiaohongshu.com/explore/{nid}"
        self.xhs_expand.return_value = (real_url, nid, "tok123", typ)
        self.xhs_get_page.return_value = (html, None)
        self.xhs_stream_urls.return_value = list(cands or [])

    def test_video_missing_avatar_not_polluted_by_commenter_preserves_content_and_date(
        self,
    ):
        state = {
            "comments": [
                {
                    "user": {
                        "nickname": COMMENTER_NAME,
                        "avatar": COMMENTER_AVATAR,
                    }
                }
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "video",
                            "title": "视频合同标题",
                            "desc": "这是视频正文内容",
                            "time": NOTE_TS,
                            "user": {
                                "nickName": "  视频作者丙  ",
                                "avatar": "",
                            },
                        }
                    }
                }
            },
        }
        html = _build_xhs_html(state, title="视频合同标题")
        raw_meta = utils.parse_xhs_meta(html)
        self.assertEqual(raw_meta["author_name"], COMMENTER_NAME)
        self.assertEqual(raw_meta["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="video")
        item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_video.assert_called_once()
        self.xhs_download_images.assert_not_called()
        self.ingest_fetch.assert_called_once()
        self.assertEqual(len(self.inserted_rows), 1)
        row = self.inserted_rows[0]
        self.assertEqual(row["platform"], "小红书")
        self.assertEqual(row["author_name"], "视频作者丙")
        self.assertIsNone(row["author_avatar"])
        self.assertEqual(row["content"], "这是视频正文内容")
        self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
        self.download_avatar_local.assert_not_called()

    def test_gallery_missing_avatar_not_polluted_by_commenter_preserves_content_and_date(
        self,
    ):
        state = {
            "comments": [
                {
                    "user": {
                        "nickname": COMMENTER_NAME,
                        "avatar": COMMENTER_AVATAR,
                    }
                }
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "normal",
                            "title": "图集合同标题",
                            "desc": "这是图集正文内容",
                            "time": NOTE_TS,
                            "user": {
                                "nickname": "  图集作者丙  ",
                            },
                        }
                    }
                }
            },
        }
        html = _build_xhs_html(state, title="图集合同标题")
        raw_meta = utils.parse_xhs_meta(html)
        self.assertEqual(raw_meta["author_name"], COMMENTER_NAME)
        self.assertEqual(raw_meta["author_avatar"], COMMENTER_AVATAR)

        self._setup_xhs_page(html, typ="normal")
        item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.xhs_download_images.assert_called_once()
        self.xhs_download_video.assert_not_called()
        self.ingest_fetch.assert_called_once()
        self.assertEqual(len(self.inserted_rows), 1)
        row = self.inserted_rows[0]
        self.assertEqual(row["platform"], "小红书")
        self.assertEqual(row["author_name"], "图集作者丙")
        self.assertIsNone(row["author_avatar"])
        self.assertEqual(row["content"], "这是图集正文内容")
        self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
        self.download_avatar_local.assert_not_called()

    def test_video_and_gallery_with_bound_avatar_keep_target_avatar_content_and_date(
        self,
    ):
        for note_type, desc_text in (
            ("video", "有头像视频正文"),
            ("normal", "有头像图集正文"),
        ):
            with self.subTest(note_type=note_type):
                self._reset_calls()
                state = {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": NID,
                                    "type": note_type,
                                    "desc": desc_text,
                                    "time": NOTE_TS,
                                    "user": {
                                        "nickName": "  真实作者  ",
                                        "avatar": AUTHOR_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                }
                html = _build_xhs_html(state, title=f"有头像-{note_type}")
                self._setup_xhs_page(html, typ=note_type)
                item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
                download_worker.process_one(item)

                self.assertEqual(item["status"], "done")
                self.ingest_fetch.assert_called_once()
                self.assertEqual(len(self.inserted_rows), 1)
                row = self.inserted_rows[0]
                self.assertEqual(row["author_name"], "真实作者")
                self.assertEqual(row["author_avatar"], AUTHOR_AVATAR)
                self.assertEqual(row["content"], desc_text)
                self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
                self.download_avatar_local.assert_called_once_with(
                    AUTHOR_AVATAR, "/virtual/db/avatars/42.jpg"
                )

    def test_conflict_and_blank_author_safe_through_real_ingest_contract(self):
        cases = [
            (
                "gallery_identity_conflict",
                "normal",
                {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": OTHER_NID,
                                    "type": "normal",
                                    "desc": "冲突图集正文",
                                    "time": NOTE_TS,
                                    "user": {
                                        "nickname": "错绑作者",
                                        "avatar": UNRELATED_AVATAR,
                                    },
                                }
                            }
                        }
                    },
                },
                "冲突图集正文",
            ),
            (
                "video_blank_nickname_and_avatar",
                "video",
                {
                    "comments": [
                        {
                            "user": {
                                "nickname": COMMENTER_NAME,
                                "avatar": COMMENTER_AVATAR,
                            }
                        }
                    ],
                    "note": {
                        "noteDetailMap": {
                            NID: {
                                "note": {
                                    "noteId": NID,
                                    "type": "video",
                                    "desc": "空作者视频正文",
                                    "time": NOTE_TS,
                                    "user": {
                                        "nickname": "   ",
                                        "nickName": "",
                                        "avatar": "  ",
                                    },
                                }
                            }
                        }
                    },
                },
                "空作者视频正文",
            ),
        ]
        for label, typ, state, expected_desc in cases:
            with self.subTest(label=label):
                self._reset_calls()
                html = _build_xhs_html(state, title=f"安全-{label}")
                self._setup_xhs_page(html, typ=typ)
                item = {"url": f"https://www.xiaohongshu.com/explore/{NID}"}
                download_worker.process_one(item)

                self.assertEqual(item["status"], "done")
                self.ingest_fetch.assert_called_once()
                self.assertEqual(len(self.inserted_rows), 1)
                row = self.inserted_rows[0]
                self.assertEqual(row["author_name"], "小红书用户")
                self.assertIsNone(row["author_avatar"])
                self.assertEqual(row["content"], expected_desc)
                self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
                self.download_avatar_local.assert_not_called()

    def test_direct_xhs_ingest_without_author_or_avatar_never_leaks_commenter(self):
        state = {
            "comments": [
                {
                    "user": {
                        "nickname": COMMENTER_NAME,
                        "avatar": COMMENTER_AVATAR,
                    }
                }
            ],
            "note": {
                "noteDetailMap": {
                    NID: {
                        "note": {
                            "noteId": NID,
                            "type": "normal",
                            "desc": "直调入库正文",
                            "time": NOTE_TS,
                            "user": {"nickname": "目标作者", "avatar": AUTHOR_AVATAR},
                        }
                    }
                }
            },
        }
        self.current_html = _build_xhs_html(state, title="直调标题")
        ok = self.contract_ingest(
            platform="小红书",
            url=f"https://www.xiaohongshu.com/explore/{NID}",
            local_path=f"小红书/2026-12-26/{NID}_direct",
            title="直调标题",
            author=None,
            avatar=None,
        )
        self.assertTrue(ok)
        self.assertEqual(len(self.inserted_rows), 1)
        row = self.inserted_rows[0]
        self.assertIsNone(row["author_name"])
        self.assertIsNone(row["author_avatar"])
        self.assertEqual(row["content"], "直调入库正文")
        self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
        self.download_avatar_local.assert_not_called()

    def test_other_platform_real_ingest_contract_unchanged(self):
        item = {"url": "https://www.douyin.com/video/7123456789"}
        download_worker.process_one(item)

        self.assertEqual(item["status"], "done")
        self.douyin_meta.assert_called_once_with(item["url"])
        self.ingest_fetch.assert_not_called()
        self.assertEqual(len(self.inserted_rows), 1)
        row = self.inserted_rows[0]
        self.assertEqual(row["platform"], "抖音")
        self.assertEqual(row["author_name"], "抖音作者")
        self.assertEqual(row["author_avatar"], "https://douyin.example/meta_avatar.jpg")
        self.assertEqual(row["content"], "抖音正文内容")
        self.assertEqual(row["post_date"], EXPECTED_POST_TIME)
        self.download_avatar_local.assert_called_once_with(
            "https://douyin.example/meta_avatar.jpg", "/virtual/db/avatars/42.jpg"
        )

        # When non-XHS downloader returns empty author, meta author fallback still works
        self._reset_calls()
        self.download_douyin.return_value = (
            "抖音/2026-12-26/douyin_2",
            "抖音标题2",
            "抖音",
            "",
        )
        item2 = {"url": "https://www.douyin.com/video/7123456790"}
        download_worker.process_one(item2)
        self.assertEqual(item2["status"], "done")
        self.assertEqual(self.inserted_rows[0]["author_name"], "抖音meta作者")
        self.assertEqual(
            self.inserted_rows[0]["author_avatar"],
            "https://douyin.example/meta_avatar.jpg",
        )


if __name__ == "__main__":
    unittest.main()
