#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_interact (no network, no browser): uv run tools/test_bili_interact.py"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import types
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_interact as bi  # noqa: E402
from bili_common import BiliError  # noqa: E402

AID, CID, ME = 100000000000001, 20000000001, 10001
OTHER_AID, OTHER_CID = 1, 2
RISK = "api.bilibili.com 触发风控（-352），过几分钟再试"
HTTP412 = "api.bilibili.com 拒绝了请求（HTTP 412，风控），过几分钟再试"
# Shapes as the endpoints answered on 2026-12-02 (trimmed).
PANEL = {"panels": [
    {"type": 2, "extra": "{\"duration\":5000,\"limit\":5}"},
    {"type": 5, "extra": "{\"duration\":5000,\"limit\":1}"},
    {"type": 9, "extra": "{\"duration\":7000,\"limit\":1}"},
    {"type": 11, "extra": "{\"duration\":5000,\"limit\":20}"},
]}
EXISTING = [
    {"id": 1000000000000000001, "idStr": "1000000000000000001", "type": 5, "command": "#ATTENTION#", "content": "关注弹幕",
     "progress": 75000, "extra": "{\"duration\":5000,\"type\":2}"},
    {"id": 1000000000000000002, "idStr": "1000000000000000002", "type": 2, "command": "#LINK#", "content": "视频同款特效",
     "progress": 214000, "extra": "{\"bvid\":\"BV1LNK000004\",\"duration\":5000}"},
]
OWNERS = {"BV1VID000001": ME, "BV1LNK000002": ME, "BV1LNK000003": ME, "BV1LNK000004": ME, "BV1xxxxxxxxx": 1,
          "BV2222222222": ME}


def page_template(kind: str, item: dict, aid=AID, cid=CID) -> dict:
    """What the page builds (as captured on 2026-12-02), with a csrf."""
    t = bi.KINDS[kind]
    data = dict(bi.TEMPLATES.get(t, {"duration": 5000, "type": 2, "auto_create": True, "count_down": 10}))
    data.update(bi.fields(item))
    return {"type": str(t), "aid": str(aid), "cid": str(cid), "progress": str(bi.parse_time(item["start"]) * 1000),
            "plat": "8", "data": json.dumps(data, ensure_ascii=False, separators=(",", ":")), "csrf": "PAGE"}


class FakeClient:
    """view / nav / panel / list / post for two of the user's videos.
    fail: {url: message} raised on that GET (after `after_posts` posts)."""

    def __init__(self, fail_post=None, drop_existing=False, fail=None, after_posts=0, cookies=None, nav_mid=ME,
                 fail_post_on=None):
        self.cookies = {"bili_jct": "tok", "DedeUserID": str(ME)} if cookies is None else cookies
        self.lists = {CID: copy.deepcopy(EXISTING), OTHER_CID: []}
        self.posts: list[dict] = []
        self.gets: list[str] = []
        self.fail_post = fail_post
        self.fail_post_on = fail_post_on  # post number (1-based) that fails
        self.drop_existing = drop_existing
        self.fail = fail or {}
        self.after_posts = after_posts
        self.nav_mid = nav_mid
        self.n = 0

    def get_json(self, url, params=None, **kw):
        self.gets.append(url)
        key = (url, (params or {}).get("bvid"))
        msg = self.fail.get(key) or self.fail.get(url)
        if msg and len(self.posts) >= self.after_posts:
            raise BiliError(msg)
        if url == bi.NAV:
            return {"data": {"isLogin": self.nav_mid is not None, "mid": self.nav_mid}}
        if url == bi.VIEW:
            bv = params["bvid"]
            if bv not in OWNERS:
                raise BiliError("找不到")
            aid, cid = (OTHER_AID, OTHER_CID) if bv == "BV2222222222" else (AID, CID)
            return {"data": {"aid": aid, "title": "t", "duration": 272, "owner": {"mid": OWNERS[bv]},
                             "pages": [{"cid": cid, "duration": 272}]}}
        assert params["plat"] == 8
        if url == bi.PANEL:
            return {"data": PANEL}
        if url == bi.LIST:
            return {"data": copy.deepcopy(self.lists[params["oid"]])}
        raise AssertionError(url)

    def post_form(self, url, form, **kw):
        assert url == bi.POST
        if self.fail_post and (self.fail_post_on is None or self.fail_post_on == len(self.posts) + 1):
            if self.fail_post_on is not None:
                self.fail_post_on = -1  # fail once
            raise BiliError(self.fail_post)
        self.posts.append(form)
        self.n += 1
        data = json.loads(form["data"])
        t = int(form["type"])
        extra = {"bvid": data.get("oid")} if t == 2 else ({"question": data["question"], "options": [
            {"desc": data[k]} for k in ("optionA", "optionB", "optionC", "optionD") if k in data]} if t == 9 else {})
        new = {"id": self.n, "idStr": f"new{self.n}", "type": t, "content": data.get("msg", data.get("question", "")),
               "progress": int(form["progress"]), "extra": json.dumps(extra, ensure_ascii=False)}
        cid = int(form["cid"])
        self.lists[cid].append(new)
        if self.drop_existing:
            self.lists[cid] = [c for c in self.lists[cid] if c["type"] != 5]
        return {"code": 0, "data": {"idStr": new["idStr"]}}


VOTE = {"kind": "vote", "bvid": "BV1VID000001", "start": "0:48", "question": "想用它做哪种游戏？", "options": ["肉鸽", "战棋"]}
LINK = {"kind": "link", "bvid": "BV1VID000001", "start": "3:43", "target": "BV1LNK000002", "msg": "244 种像素特效"}
RATING = {"kind": "rating", "bvid": "BV1VID000001", "start": "4:22", "msg": "这期打几分"}
GUIDE = {"kind": "guide", "bvid": "BV1VID000001", "start": "2:00"}


def state(client=None, bvid="BV1VID000001"):
    return bi.video_state(client or FakeClient(), bvid)


def default_grab(calls):
    def grab(bvid, todo, cookies):
        calls.append([i["kind"] for i in todo])
        st_aid, st_cid = (OTHER_AID, OTHER_CID) if bvid == "BV2222222222" else (AID, CID)
        return [page_template(i["kind"], i, st_aid, st_cid) for i in todo]
    return grab


def write(items) -> Path:
    d = Path(tempfile.mkdtemp())
    p = d / "f-interact.json"
    p.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    return p


def run(client, items, direct=False, grab=None, path=None):
    p = path or write(items)
    calls: list = []
    out = bi.cmd_apply(client, p, grab=grab or default_grab(calls), direct=direct, sleep=lambda s: None,
                       now=lambda: 0, folder=p.parent / "interact")
    return out, json.loads(p.read_text(encoding="utf-8"))["items"], calls, p.parent


class TestTimesAndFields(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(bi.parse_time("0:48"), 48)
        self.assertEqual(bi.parse_time("00:04:17"), 257)
        self.assertEqual(bi.parse_time(75), 75)
        self.assertIsNone(bi.parse_time("1:xx"))
        self.assertIsNone(bi.parse_time(True))
        self.assertEqual(bi.fmt(257), "04:17")

    def test_limits(self):
        self.assertEqual(bi.check_fields(VOTE), [])
        bad = dict(VOTE, question="一二三四五六七八九十一二三", options=["一二三四五六七", "战棋"])
        errs = " ".join(bi.check_fields(bad))
        self.assertIn("13 字，超过 12 字", errs)
        self.assertIn("7 字，超过 6 字", errs)
        self.assertIn("2–4", " ".join(bi.check_fields(dict(VOTE, options=["肉鸽"]))))
        self.assertIn("不能相同", " ".join(bi.check_fields(dict(VOTE, options=["肉鸽", "肉鸽"]))))
        self.assertIn("分号", " ".join(bi.check_fields(dict(VOTE, options=["a;b", "c"]))))
        self.assertIn("自己", " ".join(bi.check_fields(dict(LINK, target="BV1VID000001"))))
        self.assertIn("描述为空", " ".join(bi.check_fields(dict(LINK, msg=""))))
        self.assertIn("skin", " ".join(bi.check_fields(dict(RATING, skin=4))))
        self.assertIn("kind", " ".join(bi.check_fields({"kind": "preview"})))

    def test_template_durations_match_panel(self):
        rules = bi.panel_rules(PANEL)
        self.assertEqual(bi.TEMPLATES[9]["duration"] / 1000, rules[9]["duration"])   # vote 7 s
        self.assertEqual(bi.TEMPLATES[11]["duration"] / 1000, rules[11]["duration"])  # rating 5 s
        self.assertEqual(bi.type_duration(2, rules), 10)  # link: the request's 10 s, not the panel's 5
        self.assertEqual(bi.type_duration(5, rules), 5)


class TestState(unittest.TestCase):
    def test_list_reads_existing(self):
        out = bi.cmd_list(FakeClient(), "BV1VID000001")
        self.assertIn("互动引导 01:15–01:20 关注弹幕", out)
        # an existing component's own extra.duration (5 s) wins
        self.assertIn("关联视频 03:34–03:39 → BV1LNK000004「视频同款特效」", out)

    def test_me_from_nav_without_cookie(self):
        c = FakeClient(cookies={"bili_jct": "tok"})
        self.assertEqual(state(c)["me"], ME)
        self.assertIn(bi.NAV, c.gets)

    def test_plan(self):
        st = state()
        items = [VOTE,
                 {"kind": "guide", "bvid": "BV1VID000001", "start": "1:15"},
                 dict(LINK, end="3:55"),
                 {"kind": "guide", "bvid": "BV1VID000001", "start": "4:17"},
                 dict(RATING, start="4:30"),
                 dict(LINK, start="3:25"),
                 dict(LINK, start="2:00", target="BV1xxxxxxxxx"),
                 dict(RATING, start="0:50")]
        r = bi.plan(items, st, {"BV1LNK000002": ME, "BV1xxxxxxxxx": 1})
        self.assertEqual(r[0]["errors"], [])
        self.assertEqual((r[0]["start"], r[0]["end"]), (48, 55))
        self.assertIsNotNone(r[1]["exists"])
        self.assertEqual(r[2]["errors"], [])
        self.assertEqual(r[2]["end"], 233)  # 03:43 + 10 s
        self.assertIn("固定时长 10 秒", r[2]["warnings"][0])
        self.assertIn("最多 1 个，已有 01:15", r[3]["errors"][0])
        self.assertIn("超出视频长度", r[4]["errors"][0])
        # 03:25 + 10 s reaches into the existing link at 03:34
        self.assertIn("已有的关联视频 03:34–03:39", " ".join(r[5]["errors"]))
        self.assertIn("不是你的稿件", " ".join(r[6]["errors"]))
        self.assertIn("本文件里的投票弹幕 00:48–00:55", " ".join(r[7]["errors"]))

    def test_link_ten_seconds_past_end(self):
        st = state()
        r = bi.plan([dict(LINK, start="4:25")], st, {"BV1LNK000002": ME})  # 5 s would fit (04:30), 10 s does not
        self.assertIn("04:25–04:35 超出视频长度 04:32", r[0]["errors"][0])
        r = bi.plan([dict(LINK, start="3:39")], st, {"BV1LNK000002": ME})  # right after the existing 5 s link
        self.assertEqual(r[0]["errors"], [])

    def test_owner_unknown_or_other_refused(self):
        st = state()
        r = bi.plan([LINK], st, {"BV1LNK000002": None})
        self.assertIn("查不到 BV1LNK000002 的作者", r[0]["errors"][0])
        r = bi.plan([LINK], st, {})
        self.assertIn("查不到", r[0]["errors"][0])
        r = bi.plan([LINK], dict(st, me=999), {"BV1LNK000002": ME})
        self.assertIn("不是当前登录账号的稿件", r[0]["errors"][0])
        r = bi.plan([VOTE], dict(st, me=None))
        self.assertIn("读不到当前登录的账号", r[0]["errors"][0])

    def test_owners_for_unknown_and_risk(self):
        c = FakeClient(fail={(bi.VIEW, "BV1LNK000002"): "B 站返回错误 -404：啥都木有"})
        self.assertEqual(bi.owners_for(c, [LINK]), {"BV1LNK000002": None})
        for msg in (RISK, HTTP412):
            with self.assertRaises(BiliError):
                bi.owners_for(FakeClient(fail={(bi.VIEW, "BV1LNK000002"): msg}), [LINK])

    def test_show_is_read_only(self):
        c = FakeClient()
        p = write([dict(VOTE, status="approved"), dict(RATING, status="done")])
        out = bi.cmd_show(c, p)
        self.assertIn("可以加（00:48–00:55）", out)
        self.assertIn("[done] 评分弹幕", out)
        self.assertEqual(c.posts, [])


class TestBody(unittest.TestCase):
    def test_only_item_fields_and_progress_change(self):
        st = state()
        tpl = page_template("vote", dict(VOTE, question="别的", options=["a", "b", "c"]))
        body = bi.build_body(tpl, VOTE, st)
        self.assertEqual(set(body), bi.TOP_KEYS)
        self.assertEqual(body["progress"], "48000")
        data = json.loads(body["data"])
        self.assertEqual(data, {**bi.TEMPLATES[9], "question": "想用它做哪种游戏？", "optionA": "肉鸽", "optionB": "战棋"})

    def test_top_level_whitelist(self):
        st = state()
        with self.assertRaisesRegex(BiliError, "dmid"):
            bi.build_body(dict(page_template("link", LINK), dmid="1000000000000000002"), LINK, st)
        with self.assertRaisesRegex(BiliError, "顶层字段不对"):
            bi.build_body(dict(page_template("link", LINK), foo="1"), LINK, st)
        missing = page_template("link", LINK)
        del missing["plat"]
        with self.assertRaisesRegex(BiliError, "少了"):
            bi.build_body(missing, LINK, st)
        # csrf-named keys are dropped, not refused
        body = bi.build_body(dict(page_template("link", LINK), csrf_token="x"), LINK, st)
        self.assertEqual(set(body), bi.TOP_KEYS)

    def test_refuses_other_video_shape_or_duration(self):
        st = state()
        with self.assertRaisesRegex(BiliError, "对不上"):
            bi.build_body(dict(page_template("link", LINK), aid="1"), LINK, st)
        tpl = page_template("link", LINK)
        tpl["data"] = json.dumps({**json.loads(tpl["data"]), "new_key": 1})
        with self.assertRaisesRegex(BiliError, "形状变了"):
            bi.build_body(tpl, LINK, st)
        tpl = page_template("link", LINK)
        tpl["data"] = json.dumps({**json.loads(tpl["data"]), "duration": 5000})
        with self.assertRaisesRegex(BiliError, "时长"):
            bi.build_body(tpl, LINK, st)

    def test_direct_matches_page_and_passes_whitelist(self):
        st = state()
        for item in (VOTE, LINK, RATING):
            direct = bi.build_body(bi.direct_body(item, st), item, st)
            self.assertEqual(set(direct), bi.TOP_KEYS)
            self.assertEqual(direct, bi.build_body(page_template(item["kind"], item), item, st))
        with self.assertRaisesRegex(BiliError, "--direct"):
            bi.direct_body(GUIDE, st)


class FakeRoute:
    def __init__(self, method, url, body=None):
        self.request = types.SimpleNamespace(method=method, url=url, post_data=body)
        self.done = None

    def abort(self):
        self.done = "abort"

    def continue_(self):
        self.done = "continue"


class TestGuard(unittest.TestCase):
    def test_every_non_get_aborted_on_any_host(self):
        hosts = ["https://api.bilibili.com/x/v2/dm/command/creative/list", "https://member.bilibili.com/x/web/archives",
                 "https://data.bilibili.com/log/web", "https://example.com/collect", "https://s1.hdslb.com/x.js"]
        for url in hosts:
            for method in ("POST", "PUT", "DELETE", "OPTIONS"):
                cur: dict = {}
                r = FakeRoute(method, url, "a=1")
                bi.guard_for(cur)(r)
                self.assertEqual(r.done, "abort", (method, url))
                self.assertEqual(cur, {})
            r = FakeRoute("GET", url)
            bi.guard_for({})(r)
            self.assertEqual(r.done, "continue", url)

    def test_add_request_kept_and_aborted(self):
        cur: dict = {}
        r = FakeRoute("POST", "https://api.bilibili.com/x/v2/dm/command/post", "type=9&csrf=x")
        bi.guard_for(cur)(r)
        self.assertEqual((r.done, cur["body"]), ("abort", "type=9&csrf=x"))


def fake_playwright(goto_error=None, launch_error=None, seen=None):
    """A stand-in for playwright.sync_api whose page fails as told."""
    seen = seen if seen is not None else {}

    class Page:
        frames: list = []

        def goto(self, *a, **k):
            raise goto_error

        def wait_for_timeout(self, ms):
            pass

    class Ctx:
        def add_cookies(self, c):
            pass

        def route(self, pattern, handler):
            seen["route"] = pattern

        def new_page(self):
            return Page()

    class Browser:
        def new_context(self, **kw):
            seen["context"] = kw
            return Ctx()

        def close(self):
            seen["closed"] = True

    class Chromium:
        def launch(self, **kw):
            if launch_error:
                raise launch_error
            return Browser()

    class PW:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    mod = types.ModuleType("playwright.sync_api")
    mod.sync_playwright = lambda: PW()
    return mod


class TestCapture(unittest.TestCase):
    def with_module(self, mod):
        pkg = types.ModuleType("playwright")
        old = {k: sys.modules.get(k) for k in ("playwright", "playwright.sync_api")}
        sys.modules["playwright"], sys.modules["playwright.sync_api"] = pkg, mod
        self.addCleanup(lambda: [sys.modules.__setitem__(k, v) if v else sys.modules.pop(k, None) for k, v in old.items()])

    def test_page_errors_become_per_item_errors(self):
        class TimeoutError_(Exception):
            pass
        TimeoutError_.__name__ = "TimeoutError"
        seen: dict = {}
        self.with_module(fake_playwright(goto_error=TimeoutError_("Timeout 60000ms exceeded.\nCall log: …"), seen=seen))
        got = bi.capture("BV1VID000001", [VOTE, RATING], {"SESSDATA": "s"})
        self.assertEqual(len(got), 2)
        self.assertTrue(all(isinstance(g, BiliError) for g in got))
        self.assertIn("TimeoutError", str(got[0]))
        self.assertEqual(seen["context"]["service_workers"], "block")
        self.assertEqual(seen["route"], "**/*")
        self.assertTrue(seen["closed"])

    def test_launch_failure_fails_every_item(self):
        self.with_module(fake_playwright(launch_error=RuntimeError("no browser")))
        got = bi.capture("BV1VID000001", [VOTE, RATING], {})
        self.assertEqual([type(g) for g in got], [BiliError, BiliError])


class TestApply(unittest.TestCase):
    def test_only_approved_sent_and_read_back(self):
        c = FakeClient()
        out, items, calls, d = run(c, [dict(VOTE, status="approved"), dict(LINK, status="draft"),
                                       dict(RATING, status="approved"),
                                       {"kind": "guide", "bvid": "BV1VID000001", "start": "1:15", "status": "approved"}])
        self.assertEqual(calls, [["vote", "rating"]])
        self.assertEqual([p["type"] for p in c.posts], ["9", "11"])
        self.assertTrue(all(p["csrf"] == "tok" for p in c.posts))
        self.assertEqual([i["status"] for i in items], ["done", "draft", "done", "done"])
        self.assertTrue(items[0]["result"]["verified"] and items[2]["result"]["verified"])
        self.assertEqual(items[3]["result"]["note"], "本来就有")
        self.assertIn("读回看到了", out)

    def test_templates_saved_without_csrf(self):
        def grab(bvid, todo, cookies):
            return [dict(page_template(i["kind"], i), csrf_token="T", X_CSRF="U") for i in todo]
        c = FakeClient()
        out, items, _, d = run(c, [dict(VOTE, status="approved")], grab=grab)
        self.assertEqual(items[0]["status"], "done")
        saved = json.loads((d / "interact" / "BV1VID000001-1-template.json").read_text(encoding="utf-8"))
        self.assertFalse([k for k in saved if "csrf" in k.lower()])
        self.assertEqual(set(c.posts[0]), bi.TOP_KEYS | {"csrf"})

    def test_dmid_in_captured_request_not_sent(self):
        def grab(bvid, todo, cookies):
            return [dict(page_template(i["kind"], i), dmid="1000000000000000002") for i in todo]
        c = FakeClient()
        out, items, _, _ = run(c, [dict(LINK, status="approved")], grab=grab)
        self.assertEqual(c.posts, [])
        self.assertEqual(items[0]["status"], "failed")
        self.assertIn("dmid", items[0]["error"])

    def test_invalid_item_fails_without_sending(self):
        c = FakeClient()
        out, items, calls, _ = run(c, [dict(LINK, start="3:36", status="approved")])
        self.assertEqual(c.posts, [])
        self.assertEqual(calls, [])
        self.assertEqual(items[0]["status"], "failed")
        self.assertIn("重叠", out)

    def test_post_risk_stops_and_keeps_approved(self):
        for msg in (RISK, HTTP412):
            c = FakeClient(fail_post=msg)
            out, items, _, _ = run(c, [dict(VOTE, status="approved"), dict(RATING, status="approved"),
                                       dict(VOTE, bvid="BV2222222222", status="approved")])
            self.assertIn("遇到风控停下", out)
            self.assertEqual([i["status"] for i in items], ["approved"] * 3)
            self.assertNotIn(bi.VIEW, c.gets[c.gets.index(bi.LIST) + 1:])  # the second video not even read

    def test_video_state_risk_stops(self):
        for msg in (RISK, HTTP412):
            c = FakeClient(fail={(bi.VIEW, "BV1VID000001"): msg})
            out, items, calls, _ = run(c, [dict(VOTE, status="approved"), dict(VOTE, bvid="BV2222222222", status="approved")])
            self.assertIn("遇到风控停下", out)
            self.assertEqual([i["status"] for i in items], ["approved", "approved"])
            self.assertEqual((c.posts, calls), ([], []))

    def test_owners_for_risk_stops(self):
        c = FakeClient(fail={(bi.VIEW, "BV1LNK000002"): HTTP412})
        out, items, calls, _ = run(c, [dict(LINK, status="approved")])
        self.assertIn("遇到风控停下", out)
        self.assertEqual(items[0]["status"], "approved")
        self.assertEqual(c.posts, [])

    def test_owner_unreadable_link_fails(self):
        c = FakeClient(fail={(bi.VIEW, "BV1LNK000002"): "B 站返回错误 -404：啥都木有"})
        out, items, _, _ = run(c, [dict(LINK, status="approved"), dict(VOTE, status="approved")])
        self.assertEqual([i["status"] for i in items], ["failed", "done"])
        self.assertIn("查不到", items[0]["error"])

    def test_read_back_risk_stops_later_videos(self):
        for msg in (RISK, HTTP412):
            c = FakeClient(fail={bi.LIST: msg}, after_posts=1)
            out, items, calls, _ = run(c, [dict(VOTE, status="approved"), dict(VOTE, bvid="BV2222222222", status="approved")])
            self.assertIn("读回失败", out)
            self.assertIn("遇到风控停下", out)
            self.assertEqual(len(c.posts), 1)
            self.assertEqual([i["status"] for i in items], ["done", "approved"])
            self.assertEqual(calls, [["vote"]])

    def test_done_then_failure_then_rerun_sends_nothing_twice(self):
        c = FakeClient(fail_post="B 站返回错误 36703：内容不合规", fail_post_on=2)
        p = write([dict(VOTE, status="approved"), dict(RATING, status="approved")])
        out, items, _, _ = run(c, None, path=p)
        self.assertEqual([i["status"] for i in items], ["done", "failed"])
        self.assertEqual(len(c.posts), 1)
        out2, items2, calls2, _ = run(c, None, path=p)
        self.assertEqual(len(c.posts), 1)
        self.assertEqual(calls2, [])
        self.assertEqual(out2, "没有已批准的互动组件")

    def test_direct_skips_browser_and_guide_fails_alone(self):
        c = FakeClient()
        c.lists[CID] = [x for x in c.lists[CID] if x["type"] != 5]  # no guide yet, so the guide passes the checks
        out, items, calls, _ = run(c, [dict(LINK, status="approved"), dict(GUIDE, status="approved"),
                                       dict(VOTE, status="approved")], direct=True)
        self.assertEqual(calls, [])
        self.assertEqual([i["status"] for i in items], ["done", "failed", "done"])
        self.assertIn("--direct", items[1]["error"])
        self.assertEqual([p["type"] for p in c.posts], ["2", "9"])

    def test_capture_failure_fails_only_its_item(self):
        def partly(bvid, todo, cookies):
            return [BiliError("没截到投票弹幕的提交请求"), page_template("rating", todo[1])]
        c = FakeClient()
        out, items, _, _ = run(c, [dict(VOTE, status="approved"), dict(RATING, status="approved")], grab=partly)
        self.assertEqual([i["status"] for i in items], ["failed", "done"])
        self.assertEqual([p["type"] for p in c.posts], ["11"])

    def test_grab_crash_fails_group_without_raising(self):
        def crash(bvid, todo, cookies):
            raise RuntimeError("browser gone")
        c = FakeClient()
        out, items, _, _ = run(c, [dict(VOTE, status="approved")], grab=crash)
        self.assertEqual(items[0]["status"], "failed")
        self.assertEqual(c.posts, [])

    def test_reports_lost_component(self):
        c = FakeClient(drop_existing=True)
        out, items, _, _ = run(c, [dict(VOTE, status="approved")])
        self.assertIn("原有的组件少了 1 个", out)

    def test_form_round_trip(self):
        tpl = page_template("vote", VOTE)
        self.assertEqual(dict(urllib.parse.parse_qsl(urllib.parse.urlencode(tpl))), tpl)


if __name__ == "__main__":
    unittest.main()
