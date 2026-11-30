#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_promo (no network): uv run tools/test_bili_promo.py"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_promo as bp  # noqa: E402
from bili_common import BiliError  # noqa: E402


class FakeClient:
    def __init__(self, top=None, fail_pin=None, risk=False, jump=None, folded=False):
        self.cookies = {"bili_jct": "x"}
        self.top, self.fail_pin, self.risk = top, fail_pin, risk
        self.jump, self.folded = jump or {}, folded
        self.posts = []

    def get_json(self, url, params=None, **kw):
        if url == bp.VIEW:
            return {"data": {"aid": 11, "title": "t", "desc": "old"}}
        if url == bp.REPLIES:
            return {"data": {"upper": {"top": {"rpid": self.top, "folder": {"is_folded": self.folded},
                                               "content": {"message": "old pin", "jump_url": self.jump}} if self.top else None}}}
        raise AssertionError(url)

    def post_form(self, url, form, **kw):
        self.posts.append((url, dict(form)))
        if url == bp.REPLY_ADD:
            if self.risk:
                raise BiliError("风控校验失败")
            return {"data": {"rpid": 99}}
        if url == bp.REPLY_TOP and form["action"] == 1 and form["rpid"] == self.fail_pin:
            raise BiliError("置顶失败")
        return {"data": {}}


def items_file(items):
    p = Path(tempfile.mkdtemp()) / "promo.json"
    p.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    return p


class TestPin(unittest.TestCase):
    def test_posts_and_pins_replacing_old(self):
        c = FakeClient(top=5)
        r = bp.do_pin(c, {"bvid": "BVa", "text": " 下载见这里 "}, "x")
        self.assertEqual(r, {"rpid": 99, "unpinned": 5})
        add, unpin, pin = c.posts
        self.assertEqual((add[1]["oid"], add[1]["type"], add[1]["message"]), (11, 1, "下载见这里"))
        self.assertNotIn("root", add[1])
        self.assertEqual((unpin[1]["rpid"], unpin[1]["action"]), (5, 0))
        self.assertEqual((pin[1]["rpid"], pin[1]["action"]), (99, 1))

    def test_failed_pin_restores_old(self):
        c = FakeClient(top=5, fail_pin=99)
        with self.assertRaisesRegex(BiliError, "rpid 99"):
            bp.do_pin(c, {"bvid": "BVa", "text": "x"}, "x")
        self.assertEqual((c.posts[-1][1]["rpid"], c.posts[-1][1]["action"]), (5, 1))


class TestApply(unittest.TestCase):
    def test_only_approved_and_records(self):
        p = items_file([{"kind": "pin", "bvid": "BVa", "text": "a", "status": "approved"},
                        {"kind": "pin", "bvid": "BVb", "text": "b", "status": "draft"},
                        {"kind": "pin", "bvid": "BVc", "text": "", "status": "approved"}])
        c = FakeClient()
        out = bp.cmd_apply(c, p, sleep=lambda s: None, now=lambda: 0)
        self.assertIn("完成 1 项，失败 1 项", out)
        items = json.loads(p.read_text(encoding="utf-8"))["items"]
        self.assertEqual([i["status"] for i in items], ["done", "draft", "failed"])
        self.assertEqual(items[0]["result"]["rpid"], 99)
        self.assertEqual(sum(1 for u, _ in c.posts if u == bp.REPLY_ADD), 1)

    def test_risk_control_stops(self):
        p = items_file([{"kind": "pin", "bvid": "BVa", "text": "a", "status": "approved"},
                        {"kind": "pin", "bvid": "BVb", "text": "b", "status": "approved"}])
        out = bp.cmd_apply(FakeClient(risk=True), p, sleep=lambda s: None, now=lambda: 0)
        self.assertIn("风控", out)
        self.assertEqual([i["status"] for i in json.loads(p.read_text(encoding="utf-8"))["items"]], ["approved", "approved"])

    def test_link_pin_checked_as_visitor(self):
        p = items_file([{"kind": "pin", "bvid": "BVa", "status": "approved",
                         "text": "下载 https://pan.quark.cn/s/x\n上一期 BV1qx4j6CEsQ\n下一期 BV1n81JzWESo"}])
        guest = FakeClient(top=99, jump={"BV1qx4j6CEsQ": {}}, folded=True)
        out = bp.cmd_apply(FakeClient(), p, sleep=lambda s: None, now=lambda: 0, guest=guest)
        self.assertIn("未登录查看 折叠", out)
        self.assertIn("没变成链接：BV1n81JzWESo", out)
        v = json.loads(p.read_text(encoding="utf-8"))["items"][0]["visibility"]
        self.assertEqual((v["bv_links"], v["bv_plain"]), (["BV1qx4j6CEsQ"], ["BV1n81JzWESo"]))
        self.assertIn("看不到", bp.cmd_verify(p, guest=FakeClient(top=5), now=lambda: 0))

    def test_full_video_link_counts_as_link(self):
        p = items_file([{"kind": "pin", "bvid": "BVa", "status": "approved",
                         "text": "下载 https://pan.quark.cn/s/x\n下一期 https://www.bilibili.com/video/BV1n81JzWESo"}])
        guest = FakeClient(top=99, jump={"https://www.bilibili.com/video/BV1n81JzWESo": {}})
        bp.cmd_apply(FakeClient(), p, sleep=lambda s: None, now=lambda: 0, guest=guest)
        v = json.loads(p.read_text(encoding="utf-8"))["items"][0]["visibility"]
        self.assertEqual((v["bv_links"], v["bv_plain"]), (["BV1n81JzWESo"], []))

    def test_check_item(self):
        self.assertIsNone(bp.check_item({"kind": "pin", "bvid": "BVa", "text": "x"}))
        self.assertIn("bili_edit", bp.check_item({"kind": "desc", "bvid": "BVa", "text": "x"}))
        self.assertIn("bvid", bp.check_item({"kind": "pin", "bvid": "av1", "text": "x"}))


if __name__ == "__main__":
    unittest.main()
