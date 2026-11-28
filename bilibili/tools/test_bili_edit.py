#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_edit (no network, no browser): uv run tools/test_bili_edit.py"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_edit as be  # noqa: E402

SETTINGS = {"archive": {"aid": 1, "title": "t", "desc": "old", "tag": "a,b", "state": 0, "state_desc": "开放浏览",
                        "creation_statement": {"id": 1, "content": "含AI生成内容"}, "chapter": {"can_edit": True}},
            "in_season": True}


class FakeClient:
    def __init__(self, change=None):
        self.cookies = {"bili_jct": "x"}
        self.cur = copy.deepcopy(SETTINGS)
        self.change = change or (lambda s: None)
        self.posts = []

    def get_json(self, url, params=None, **kw):
        assert url == be.VIEW
        return {"data": copy.deepcopy(self.cur)}

    def post_json(self, url, params, body, **kw):
        self.posts.append(body)
        self.cur["archive"].update(desc=body["desc"], state=-6, state_desc="修改内容待审核…")
        self.cur["archive"]["chapter"]["can_edit"] = False
        self.change(self.cur)
        return {"code": 0}


def grab(bvid, cookies):
    return {"url": "https://member.bilibili.com/x/vu/web/edit", "body": {"aid": 1, "desc": "old", "tag": "a,b", "creation_statement": {"id": 1}}}


def run(client, items, g=grab):
    d = Path(tempfile.mkdtemp())
    p = d / "f.json"
    p.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    out = be.cmd_apply(client, p, grab=g, sleep=lambda s: None, now=lambda: 0, folder=d / "edit")
    return out, json.loads(p.read_text(encoding="utf-8"))["items"], d


class TestApply(unittest.TestCase):
    def test_only_desc_replaced_in_site_template(self):
        c = FakeClient()
        out, items, d = run(c, [{"kind": "desc", "bvid": "BVa", "text": " new ", "status": "approved"},
                                {"kind": "pin", "bvid": "BVb", "text": "x", "status": "approved"},
                                {"kind": "desc", "bvid": "BVc", "text": "y", "status": "draft"}])
        self.assertEqual(c.posts, [{"aid": 1, "desc": "new", "tag": "a,b", "creation_statement": {"id": 1}}])
        self.assertIn("已提交，修改内容待审核", out)
        self.assertNotIn("别的设置", out)
        self.assertEqual([i["status"] for i in items], ["done", "approved", "draft"])
        self.assertTrue((d / "edit" / "BVa-before.json").exists() and (d / "edit" / "BVa-after.json").exists())

    def test_reports_other_changed_settings(self):
        c = FakeClient(change=lambda s: s["archive"].update(creation_statement={"id": -1}))
        out, items, _ = run(c, [{"kind": "desc", "bvid": "BVa", "text": "new", "status": "approved"}])
        self.assertIn("还有别的设置变了", out)
        self.assertIn("creation_statement.id", out)

    def test_refuses_mismatched_template(self):
        c = FakeClient()
        out, items, _ = run(c, [{"kind": "desc", "bvid": "BVa", "text": "new", "status": "approved"}],
                            g=lambda b, ck: {"url": "u", "body": {"aid": 1, "desc": "stale"}})
        self.assertEqual(c.posts, [])
        self.assertEqual(items[0]["status"], "failed")
        self.assertIn("对不上", out)

    def test_same_text_not_submitted(self):
        c = FakeClient()
        out, items, _ = run(c, [{"kind": "desc", "bvid": "BVa", "text": "old", "status": "approved"}])
        self.assertEqual(c.posts, [])
        self.assertIn("没有提交", out)

    def test_unexpected_ignores_review_state(self):
        a = copy.deepcopy(SETTINGS)
        a["archive"].update(desc="n", state=-6, state_desc="x")
        a["archive"]["chapter"]["can_edit"] = False
        self.assertEqual(be.unexpected(SETTINGS, a), [])
        a["in_season"] = False
        self.assertEqual(len(be.unexpected(SETTINGS, a)), 1)


if __name__ == "__main__":
    unittest.main()
