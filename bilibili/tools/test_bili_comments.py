#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_comments (no network): uv run tools/test_bili_comments.py"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_comments as bm  # noqa: E402
from bili_common import BiliError  # noqa: E402

NOW = 1_800_000_000


def up_item(rpid, t, mid=5, root=0, parent=0, text="怎么下载？", parent_mid=42):
    """One comment as the creator centre's list gives it (mid is a string there)."""
    info = lambda r, m, msg: {"rpid": r, "mid": m, "content": {"message": msg}}
    return {"rpid": rpid, "oid": 999, "type": 1, "root": root, "parent": parent or root, "ctime": t, "bvid": "BV1xx411c7mD",
            "title": "Godot 粒子重制", "member": {"mid": str(mid), "uname": f"u{mid}"}, "content": {"message": text},
            "root_info": info(root, 7, "楼主") if root else None,
            "parent_info": info(parent or root, parent_mid, "我的评论") if root else None}


def feed_item(rpid, t, mid=5, root=0, target=0, text="怎么下载？"):
    return up_item(rpid, t, mid, root, target, text)


class FakeClient:
    def __init__(self, pages=None, post=None, cookies=None, threads=None):
        self.pages = pages or []
        self.threads = threads or {}
        self.thread_calls = []
        self.post = post or (lambda form: {"code": 0, "data": {"rpid": 1}})
        self.cookies = cookies if cookies is not None else {"bili_jct": "csrf"}
        self.feed_calls = []
        self.posts = []

    def get_json(self, url, params=None, **kw):
        if url == bm.UP_LIST:
            self.feed_calls.append(params)
            i = params["pn"] - 1
            items = self.pages[i] if i < len(self.pages) else []
            if isinstance(items, Exception):
                raise items
            total = 10**6 if i < len(self.pages) - 1 else (params["pn"] - 1) * params["ps"] + len(items)
            return {"data": {"list": items, "page": {"num": params["pn"], "size": params["ps"], "total": total}}}
        if url == bm.THREAD:
            self.thread_calls.append(params)
            res = self.threads.get(params["root"])
            if isinstance(res, Exception):
                raise res
            replies = res or []
            ps, pn = params["ps"], params["pn"]
            return {"data": {"page": {"count": len(replies)}, "replies": replies[(pn - 1) * ps: pn * ps]}}
        return {"data": {"title": "Godot 粒子重制", "desc": "下载：见置顶"}}

    def post_form(self, url, form, **kw):
        self.posts.append(form)
        return self.post(form)


class TestParse(unittest.TestCase):
    def test_top_level_comment_targets_itself(self):
        c = bm.parse_item(feed_item(7, NOW))
        self.assertEqual((c["rpid"], c["oid"], c["type"], c["root"], c["parent"], c["bvid"]), (7, 999, 1, 7, 7, "BV1xx411c7mD"))

    def test_reply_in_thread_keeps_root(self):
        c = bm.parse_item(feed_item(8, NOW, root=3, target=4), me=42)
        self.assertEqual((c["root"], c["parent"], c["is_reply_to_me"], c["mid"]), (3, 8, True, 5))
        self.assertEqual((c["root_text"], c["target_text"], c["title"]), ("楼主", "我的评论", "Godot 粒子重制"))


class TestFetch(unittest.TestCase):
    def test_new_only_skips_own_and_seen_and_old(self):
        orig, bm.UP_PS = bm.UP_PS, 3
        try:
            page1 = [feed_item(5, NOW - 10), feed_item(4, NOW - 20, mid=42), feed_item(3, NOW - 30)]
            page2 = [feed_item(2, NOW - 40), feed_item(1, NOW - 5000), feed_item(0, NOW - 6000)]
            c = FakeClient([page1, page2, [feed_item(9, NOW - 7000)]])
            got, complete = bm.fetch_new(c, 42, NOW - 1000, {3})
        finally:
            bm.UP_PS = orig
        self.assertEqual([x["rpid"] for x in got], [2, 5])
        self.assertTrue(complete)

    def test_same_comment_on_two_pages_counts_once(self):
        orig, bm.UP_PS = bm.UP_PS, 2
        try:
            c = FakeClient([[feed_item(5, NOW - 10), feed_item(4, NOW - 20)], [feed_item(4, NOW - 20), feed_item(1, NOW - 5000)]])
            got, _ = bm.fetch_new(c, 42, NOW - 1000, set())
        finally:
            bm.UP_PS = orig
        self.assertEqual([x["rpid"] for x in got], [4, 5])
        self.assertEqual([p["pn"] for p in c.feed_calls], [1, 2])  # stops at the first old comment

    def test_cmd_fetch_says_when_the_list_was_cut_short(self):
        orig = bm.UP_PS, bm.MAX_PAGES
        bm.UP_PS, bm.MAX_PAGES = 1, 2
        try:
            out = bm.cmd_fetch(FakeClient([[feed_item(5, NOW - 10)], [feed_item(4, NOW - 20)], [feed_item(3, NOW - 30)]]), 42, NOW, Path(tempfile.mkdtemp()))
        finally:
            bm.UP_PS, bm.MAX_PAGES = orig
        self.assertIn("rpid 4", out)
        self.assertNotIn("rpid 3", out)
        self.assertIn("只取了最近 2 条", out)

    def test_cmd_fetch_records_index_and_is_silent_when_nothing_new(self):
        d = Path(tempfile.mkdtemp())
        c = FakeClient([[feed_item(5, NOW - 10)]])
        out = bm.cmd_fetch(c, 42, NOW, d)
        self.assertIn("rpid 5", out)
        self.assertIn("视频简介：下载：见置顶", out)
        self.assertIn("《Godot 粒子重制》", out)
        self.assertIn("外部数据", out)
        self.assertEqual(json.loads((d / "index.json").read_text())["5"]["oid"], 999)
        self.assertEqual(bm.cmd_fetch(FakeClient([[feed_item(5, NOW - 10)]]), 42, NOW + 60, d), "")


class TestInbox(unittest.TestCase):
    def setUp(self):
        self.d, self.r = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        self.orig, bm.HERE = bm.HERE, self.r.parent

    def tearDown(self):
        bm.HERE = self.orig

    def test_new_comments_go_to_a_file(self):
        out = bm.cmd_inbox(FakeClient([[feed_item(5, NOW - 10), feed_item(6, NOW - 20)]]), 42, NOW, self.d, self.r)
        files = list(self.d.glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn("rpid 5", files[0].read_text(encoding="utf-8"))
        self.assertIn("新评论 2 条", out)
        self.assertIn(files[0].name, out)
        self.assertNotIn("之前没处理完", out)

    def test_waiting_only_and_silent_when_nothing(self):
        self.assertEqual(bm.cmd_inbox(FakeClient([[]]), 42, NOW, self.d, self.r), "")
        (self.r / "2026-11-27.json").write_text(json.dumps({"items": [{"status": "later", "need_reply": True}]}))
        out = bm.cmd_inbox(FakeClient([[]]), 42, NOW, self.d, self.r)
        self.assertIn("没有新评论", out)
        self.assertIn("2026-11-27.json: 1 条待处理（1 条建议回复）", out)
        self.assertEqual(list(self.d.glob("*.md")), [])


class TestLinkVisibility(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.index = {"7": bm.parse_item(feed_item(7, NOW))}
        self.orig_voice, bm.VOICE = bm.VOICE, self.dir / "voice.md"

    def tearDown(self):
        bm.VOICE = self.orig_voice

    def test_has_link(self):
        self.assertTrue(bm.has_link("网盘 https://pan.quark.cn/s/x"))
        self.assertTrue(bm.has_link("GitHub 上 github.com/a/b"))
        self.assertFalse(bm.has_link("置顶有链接哈 BV1xx411c7mD"))

    def test_send_checks_link_replies_as_visitor(self):
        f = self.dir / "r.json"
        f.write_text(json.dumps({"items": [{"rpid": 7, "status": "approved", "reply": "网盘 https://pan.quark.cn/s/x"},
                                           {"rpid": 7, "status": "approved", "reply": "没链接"}]}))
        guest = FakeClient(threads={7: [{"rpid": 1, "folder": {"is_folded": True}}]})
        out = bm.cmd_send(FakeClient(), f, self.index, sleep=lambda s: None, now=lambda: NOW, guest=guest)
        self.assertIn("带外链的回复 1 条", out)
        self.assertIn("折叠", out)
        items = json.loads(f.read_text())["items"]
        self.assertEqual(items[0]["visibility"], "折叠")
        self.assertNotIn("visibility", items[1])

    def test_inbox_rechecks_next_day_once(self):
        comments, replies = self.dir / "c", self.dir / "r"
        comments.mkdir(), replies.mkdir()
        (comments / "index.json").write_text(json.dumps(self.index))
        sent = time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW - 86400))
        (replies / "a.json").write_text(json.dumps({"items": [{"rpid": 7, "status": "sent", "sent_rpid": 1, "sent_at": sent,
                                                              "reply": "https://pan.quark.cn/s/x", "visibility": "正常"}]}))
        orig, bm.HERE = bm.HERE, self.dir
        try:
            out = bm.cmd_inbox(FakeClient([[]]), 42, NOW, comments, replies, guest=FakeClient(threads={7: []}))
            again = bm.cmd_inbox(FakeClient([[]]), 42, NOW, comments, replies, guest=FakeClient(threads={7: []}))
        finally:
            bm.HERE = orig
        self.assertIn("未登录复查时不正常", out)
        self.assertIn("看不到", out)
        self.assertEqual(again, "")
        self.assertTrue(json.loads((replies / "a.json").read_text())["items"][0]["rechecked"])


class TestSend(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.file = self.dir / "r.json"
        self.index = {"7": bm.parse_item(feed_item(7, NOW)), "8": bm.parse_item(feed_item(8, NOW, root=3, target=4))}
        self.voice = self.dir / "voice.md"
        self.orig_voice = bm.VOICE
        bm.VOICE = self.voice

    def tearDown(self):
        bm.VOICE = self.orig_voice

    def write(self, items):
        self.file.write_text(json.dumps({"items": items}, ensure_ascii=False))

    def test_sends_only_approved(self):
        self.write([{"rpid": 7, "status": "approved", "reply": "置顶有链接哈"}, {"rpid": 8, "status": "pending", "reply": "x"},
                    {"rpid": 8, "status": "skipped", "reply": "y"}])
        c = FakeClient()
        out = bm.cmd_send(c, self.file, self.index, sleep=lambda s: None, now=lambda: NOW)
        self.assertEqual(len(c.posts), 1)
        self.assertEqual({k: c.posts[0][k] for k in ("oid", "type", "root", "parent", "message", "csrf")},
                         {"oid": 999, "type": 1, "root": 7, "parent": 7, "message": "置顶有链接哈", "csrf": "csrf"})
        items = json.loads(self.file.read_text())["items"]
        self.assertEqual([i["status"] for i in items], ["sent", "pending", "skipped"])
        self.assertIn("已发送 1 条", out)
        self.assertIn("置顶有链接哈", self.voice.read_text())

    def test_thread_reply_and_no_resend(self):
        self.write([{"rpid": 8, "status": "approved", "reply": "好"}])
        c = FakeClient()
        bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual((c.posts[0]["root"], c.posts[0]["parent"]), (3, 8))
        bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual(len(c.posts), 1)

    def test_bad_items_fail_without_posting(self):
        self.write([{"rpid": 7, "status": "approved", "reply": " "}, {"rpid": 99, "status": "approved", "reply": "x"}])
        c = FakeClient()
        out = bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual(c.posts, [])
        self.assertIn("失败 2 条", out)

    def test_risk_control_stops_and_keeps_rest_approved(self):
        self.write([{"rpid": 7, "status": "approved", "reply": "a"}, {"rpid": 8, "status": "approved", "reply": "b"}])

        def post(form):
            raise BiliError("api.bilibili.com 触发风控（-352），过几分钟再试")

        out = bm.cmd_send(FakeClient(post=post), self.file, self.index, sleep=lambda s: None)
        self.assertEqual([i["status"] for i in json.loads(self.file.read_text())["items"]], ["approved", "approved"])
        self.assertIn("中途停止", out)

    def test_likes_only_approved_after_replies(self):
        self.write([{"rpid": 7, "status": "approved", "reply": "置顶有", "like_status": "approved"},
                    {"rpid": 8, "status": "skipped", "like_status": "approved"},
                    {"rpid": 8, "status": "skipped", "like_status": ""},
                    {"rpid": 7, "status": "sent", "like_status": "liked"}])
        c = FakeClient()
        out = bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual([p.get("message") for p in c.posts], ["置顶有", None, None])
        self.assertEqual({k: c.posts[2][k] for k in ("oid", "type", "rpid", "action", "csrf")},
                         {"oid": 999, "type": 1, "rpid": 8, "action": 1, "csrf": "csrf"})
        items = json.loads(self.file.read_text())["items"]
        self.assertEqual([i["like_status"] for i in items], ["liked", "liked", "", "liked"])
        self.assertIn("点赞 2 条，失败 0 条", out)
        bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual(len(c.posts), 3)

    def test_like_errors_and_risk_control(self):
        self.write([{"rpid": 99, "status": "skipped", "like_status": "approved"},
                    {"rpid": 7, "status": "skipped", "like_status": "approved"},
                    {"rpid": 8, "status": "skipped", "like_status": "approved"}])

        def post(form):
            if form["rpid"] == 7:
                raise BiliError("B 站返回错误 12022：已经被删除了")
            raise BiliError("api.bilibili.com 触发风控（-352），过几分钟再试")

        out = bm.cmd_send(FakeClient(post=post), self.file, self.index, sleep=lambda s: None)
        self.assertEqual([i["like_status"] for i in json.loads(self.file.read_text())["items"]], ["failed", "failed", "approved"])
        self.assertIn("还有 1 条已批准未点赞", out)
        self.assertIn("中途停止", out)

    def test_reply_risk_control_skips_likes(self):
        self.write([{"rpid": 7, "status": "approved", "reply": "a", "like_status": "approved"}])

        def post(form):
            raise BiliError("api.bilibili.com 触发风控（-352），过几分钟再试")

        c = FakeClient(post=post)
        bm.cmd_send(c, self.file, self.index, sleep=lambda s: None)
        self.assertEqual(len(c.posts), 1)
        self.assertEqual(json.loads(self.file.read_text())["items"][0]["like_status"], "approved")

    def test_needs_csrf(self):
        self.write([{"rpid": 7, "status": "approved", "reply": "a"}])
        with self.assertRaisesRegex(BiliError, "bili_jct"):
            bm.cmd_send(FakeClient(cookies={}), self.file, self.index)

    def test_voice_keeps_latest(self):
        for i in range(bm.VOICE_KEEP + 5):
            bm.add_voice([(f"c{i}", f"r{i}")], self.voice)
        text = self.voice.read_text()
        self.assertEqual(text.count("\n- "), bm.VOICE_KEEP)
        self.assertIn(f"r{bm.VOICE_KEEP + 4}", text)
        self.assertNotIn("回复：r0\n", text)


def reply(rpid, parent, mid=42, text="回过了", ctime=NOW):
    return {"rpid": rpid, "parent": parent, "mid": mid, "ctime": ctime, "content": {"message": text}}


class TestCheck(unittest.TestCase):
    def setUp(self):
        self.file = Path(tempfile.mkdtemp()) / "r.json"
        self.index = {"7": bm.parse_item(feed_item(7, NOW)), "8": bm.parse_item(feed_item(8, NOW, root=3, target=4)),
                      "9": bm.parse_item(feed_item(9, NOW, root=3, target=4)), "6": bm.parse_item(feed_item(6, NOW))}

    def items(self):
        return json.loads(self.file.read_text())["items"]

    def test_marks_answered_and_skips_no_reply_items(self):
        self.file.write_text(json.dumps({"items": [
            {"rpid": 7, "user": "a", "text": "怎么下载", "need_reply": True, "status": "pending"},
            {"rpid": 8, "user": "b", "text": "能用吗", "need_reply": True, "status": "pending"},
            {"rpid": 9, "user": "c", "text": "追问", "need_reply": True, "status": "pending"},
            {"rpid": 6, "user": "d", "text": "牛", "need_reply": False, "status": "pending"}]}, ensure_ascii=False))
        # The user answered 7 and 8; another user answered 9; my reply to the root does not count for 9;
        # my reply to 6 is not looked at (6 needs no reply).
        c = FakeClient([[up_item(70, NOW + 9, mid=42, root=7, parent=7, text="置顶有"), up_item(80, NOW + 8, mid=42, root=3, parent=8, text="能用"),
                         up_item(90, NOW + 7, root=3, parent=9), up_item(31, NOW + 6, mid=42, root=3, parent=3),
                         up_item(60, NOW + 5, mid=42, root=6, parent=6), up_item(1, NOW - 10)]])
        out = bm.cmd_check(c, 42, self.file, self.index)
        self.assertEqual([i["status"] for i in self.items()], ["replied", "replied", "pending", "pending"])
        self.assertEqual(self.items()[1]["my_reply"], "能用")
        self.assertEqual(len(c.feed_calls), 1)
        self.assertIn("其中 2 条你已经回过", out)

    def test_pages_back_to_the_oldest_comment(self):
        self.file.write_text(json.dumps({"items": [{"rpid": 8, "need_reply": True, "status": "pending"}]}))
        orig, bm.UP_PS = bm.UP_PS, 2
        try:
            c = FakeClient([[up_item(101, NOW + 9), up_item(102, NOW + 8)], [up_item(80, NOW + 5, mid=42, root=3, parent=8), up_item(103, NOW + 4)]])
            bm.cmd_check(c, 42, self.file, self.index)
        finally:
            bm.UP_PS = orig
        self.assertEqual(len(c.feed_calls), 2)
        self.assertEqual(self.items()[0]["status"], "replied")

    def test_error_stops_and_keeps_found(self):
        self.file.write_text(json.dumps({"items": [{"rpid": 7, "need_reply": True, "status": "pending"},
                                                   {"rpid": 8, "need_reply": True, "status": "pending"}]}))
        orig, bm.UP_PS = bm.UP_PS, 1
        try:
            c = FakeClient([[up_item(70, NOW + 9, mid=42, root=7, parent=7)], BiliError("api.bilibili.com 触发风控（-352），过几分钟再试")])
            out = bm.cmd_check(c, 42, self.file, self.index)
        finally:
            bm.UP_PS = orig
        self.assertEqual([i["status"] for i in self.items()], ["replied", "pending"])
        self.assertIn("中途停止", out)

    def test_string_rpid_in_replies_file_still_matches(self):
        self.file.write_text(json.dumps({"items": [{"rpid": "8", "need_reply": True, "status": "pending"}]}))
        bm.cmd_check(FakeClient([[up_item(80, NOW + 1, mid=42, root=3, parent=8)]]), 42, self.file, self.index)
        self.assertEqual(self.items()[0]["status"], "replied")


class TestPending(unittest.TestCase):
    def test_counts(self):
        d = Path(tempfile.mkdtemp())
        orig = bm.HERE
        bm.HERE = d
        try:
            (d / "a.json").write_text(json.dumps({"items": [{"status": "pending", "need_reply": True}, {"status": "sent"}, {"status": "later"}, {"status": "replied", "need_reply": True}]}))
            (d / "b.json").write_text(json.dumps({"items": [{"status": "sent"}]}))
            (d / "c.json").write_text(json.dumps({"items": [{"status": "skipped", "like_status": "approved"}, {"status": "sent", "like_status": "liked"}]}))
            out = bm.cmd_pending(d)
        finally:
            bm.HERE = orig
        self.assertEqual(out, "a.json: 2 条待处理（1 条建议回复）\nc.json: 0 条待处理（0 条建议回复），1 条已批准待点赞")


if __name__ == "__main__":
    unittest.main()
