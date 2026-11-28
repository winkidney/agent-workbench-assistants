#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_stats (no network): uv run tools/test_bili_stats.py"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_stats as bs  # noqa: E402
from bili_common import BiliError  # noqa: E402

DAY = 86400
NOW = 1_800_000_000


def arc(bvid, title, ptime, view=None):
    item = {"Archive": {"bvid": bvid, "title": title, "ptime": ptime}}
    if view is not None:
        item["stat"] = {"view": view, "like": 1, "coin": 2, "favorite": 3, "share": 4, "reply": 5, "danmaku": 6}
    return item


class FakeClient:
    """Answers get_json by URL suffix."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get_json(self, url, params=None, **kw):
        self.calls.append((url, params))
        for suffix, ans in self.answers.items():
            if url.endswith(suffix):
                if isinstance(ans, Exception):
                    raise ans
                return ans(params) if callable(ans) else ans
        raise AssertionError(f"unexpected {url}")


def answers(pages, view_stat=None, compare=None, totals=None):
    def archives(params):
        return {"code": 0, "data": {"page": {"count": sum(len(p) for p in pages)}, "arc_audits": pages[params["pn"] - 1] if params["pn"] <= len(pages) else []}}

    return {
        "/nav": {"data": {"isLogin": True, "mid": 7, "uname": "me"}},
        "/relation/stat": {"data": {"follower": 100}},
        "/x/web/archives": archives,
        "/web-interface/view": {"data": {"stat": view_stat or {"view": 9}}},
        "/index/stat": totals if totals is not None else BiliError("x"),
        "/archive_diagnose/compare": compare if compare is not None else BiliError("x"),
    }


class TestSnapshot(unittest.TestCase):
    def test_keeps_every_video_and_stops_paging(self):
        page1 = [arc(f"BV{i:010d}", f"t{i}", NOW - i * DAY, view=10 * i) for i in range(20)]
        page2 = [arc("BVold0000000", "old", NOW - 40 * DAY, view=1)]
        c = FakeClient(answers([page1, page2]))
        snap = bs.snapshot(c, 30, NOW)
        self.assertEqual(len(snap["videos"]), 21)
        self.assertEqual(snap["recent_days"], 30)
        self.assertEqual(snap["account"], {"mid": 7, "uname": "me", "follower": 100})
        self.assertIsNone(snap["totals"])
        self.assertEqual(sum(1 for u, _ in c.calls if u.endswith("/x/web/archives")), 2)

    def test_missing_stat_falls_back_to_view(self):
        c = FakeClient(answers([[arc("BVaaaaaaaaaa", "a", NOW - DAY)]], view_stat={"view": 42}))
        snap = bs.snapshot(c, 30, NOW)
        self.assertEqual(snap["videos"][0]["stat"]["view"], 42)

    def test_click_rate_percent(self):
        comp = {"data": {"list": [
            {"bvid": "BVaaaaaaaaaa", "stat": {"not_ready_field": [], "tm_rate": 222, "tm_rate_med": 231, "full_play_ratio": 2490, "total_new_attention_cnt": 171}},
            {"bvid": "BVbbbbbbbbbb", "stat": {"not_ready_field": ["tm_rate", "full_play_ratio"], "tm_rate": 0, "full_play_ratio": 0}},
        ]}}
        c = FakeClient(answers([[arc("BVaaaaaaaaaa", "a", NOW - DAY, view=5), arc("BVbbbbbbbbbb", "b", NOW - DAY, view=1)]], compare=comp))
        a, b = bs.snapshot(c, 30, NOW)["videos"]
        self.assertEqual((a["rates"]["tm_rate"], a["rates"]["tm_rate_med"], a["rates"]["full_play_ratio"]), (2.22, 2.31, 24.9))
        self.assertIn("封标点击率 2.22%（同类中位 2.31%", bs.rates_line(a["rates"]))
        self.assertIn("带来关注 171", bs.rates_line(a["rates"]))
        self.assertIsNone(b["rates"]["tm_rate"])
        self.assertIn("还未生成", bs.rates_line(b["rates"]))

    def test_signed_out(self):
        c = FakeClient({"/nav": {"data": {"isLogin": False}}})
        with self.assertRaisesRegex(BiliError, "登录已失效"):
            bs.account(c)


class TestReport(unittest.TestCase):
    def vid(self, bvid, view, ptime=NOW - 2 * DAY):
        return {"bvid": bvid, "title": bvid, "ptime": ptime, "stat": {"view": view, "like": 1, "coin": 0, "favorite": 0, "share": 0, "reply": 0, "danmaku": 0}}

    def test_first_run(self):
        cur = {"time": NOW, "account": {"mid": 7, "uname": "me", "follower": 100}, "totals": None, "videos": [self.vid("BVa", 10)]}
        out = bs.report(cur, None)
        self.assertIn("首次运行", out)
        self.assertIn("粉丝 100（基线）", out)

    def test_deltas_and_order(self):
        prev = {"time": NOW - DAY, "account": {"follower": 90}, "videos": [self.vid("BVa", 10), self.vid("BVb", 10)]}
        cur = {"time": NOW, "account": {"mid": 7, "uname": "me", "follower": 100}, "totals": {"incr_fans": 3, "total_fans": 100},
               "videos": [self.vid("BVa", 15), self.vid("BVb", 110), self.vid("BVc", 7, NOW - 3600)]}
        out = bs.report(cur, prev)
        self.assertIn("粉丝 100（+10）", out)
        self.assertLess(out.index("BVb"), out.index("BVa"))
        self.assertIn("播放 110（+100）", out)
        self.assertIn("上次快照之后才进入统计", out)
        self.assertIn("合计增量：播放 +105", out)
        self.assertIn("创作中心（昨日增量", out)

    def test_lists_recent_and_older_risers(self):
        old_t = NOW - 60 * DAY
        prev = {"time": NOW - DAY, "account": {"follower": 90},
                "videos": [self.vid("BVa", 10), self.vid("BVold1", 100, old_t), self.vid("BVold2", 50, old_t), self.vid("BVold3", 70, old_t)]}
        cur = {"time": NOW, "recent_days": 30, "account": {"mid": 7, "uname": "me", "follower": 100}, "totals": None,
               "videos": [self.vid("BVa", 15), self.vid("BVold1", 100, old_t), self.vid("BVold2", 90, old_t), self.vid("BVold3", 75, old_t)]}
        out = bs.report(cur, prev)
        self.assertIn("近 30 天发布的视频 1 个", out)
        self.assertNotIn("「BVold1」", out)
        self.assertIn("更早发布的视频（共 3 个）中播放增量最多的", out)
        self.assertLess(out.index("BVold2"), out.index("BVold3"))
        self.assertIn("播放 90（+40）", out)
        self.assertIn("合计增量：播放 +5", out)

    def test_older_videos_new_to_snapshots(self):
        prev = {"time": NOW - DAY, "account": {"follower": 90}, "videos": [self.vid("BVa", 10)]}
        cur = {"time": NOW, "recent_days": 30, "account": {"mid": 7, "uname": "me", "follower": 100}, "totals": None,
               "videos": [self.vid("BVa", 15), self.vid("BVold1", 100, NOW - 60 * DAY)]}
        out = bs.report(cur, prev)
        self.assertIn("更早发布的视频 1 个：上次快照没有它们", out)
        self.assertNotIn("BVold1", out)

    def test_previous_picks_latest_earlier(self):
        d = Path(tempfile.mkdtemp())
        for name, t in (("2026-11-25", 1), ("2026-11-26", 2), ("2026-11-27", 3)):
            (d / f"{name}.json").write_text(json.dumps({"time": t}))
        self.assertEqual(bs.previous("2026-11-27", d)["time"], 2)
        self.assertIsNone(bs.previous("2026-11-25", d))


if __name__ == "__main__":
    unittest.main()
