#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_trends (no network): uv run tools/test_bili_trends.py"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_trends as bt  # noqa: E402

NOW = 1_800_000_000
DAY = 86400


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.buvid = 0
        self.params = []

    def ensure_buvid(self):
        self.buvid += 1

    def get_wbi(self, url, params, **kw):
        self.params.append(params)
        i = params["page"] - 1
        return {"data": {"result": self.pages[i] if i < len(self.pages) else []}}


def hit(bvid, play, age_days):
    return {"type": "video", "bvid": bvid, "title": f'<em class="keyword">Godot</em> {bvid}', "author": "up", "typename": "单机游戏", "play": play, "like": 1, "favorites": 2, "review": 3, "pubdate": NOW - age_days * DAY}


class TestTrends(unittest.TestCase):
    def test_video_row_popular_shape(self):
        r = bt.video_row({"bvid": "BV1", "title": "t", "owner": {"name": "o"}, "tnamev2": "游戏", "pubdate": 5, "stat": {"view": 10, "like": 2, "favorite": 1}, "rcmd_reason": {"content": "百万播放"}})
        self.assertEqual((r["up"], r["zone"], r["view"], r["reason"]), ("o", "游戏", 10, "百万播放"))

    def test_search_window_and_sort(self):
        c = FakeClient([[hit("BVa", 5, 1), hit("BVb", 50, 2), hit("BVc", 500, 10), hit("BVd", 999, 40)]])
        rows = bt.search(c, "Godot", 30, 10, NOW)
        self.assertEqual([r["bvid"] for r in rows], ["BVc", "BVb", "BVa"])
        self.assertEqual(rows[0]["title"], "Godot BVc")
        self.assertEqual(c.buvid, 1)
        p = c.params[0]
        self.assertEqual((p["order"], p["pubtime_begin_s"], p["pubtime_end_s"]), ("click", NOW - 30 * DAY, NOW))

    def test_search_client_falls_back_to_anonymous(self):
        import tempfile
        c = bt.search_client({"cookie_file": "missing.json"}, Path(tempfile.mkdtemp()))
        self.assertEqual(c.cookies, {})

    def test_rankings_default_to_overall(self):
        self.assertEqual(bt.rankings_to_read({}), {0: "全站"})
        self.assertEqual(bt.rankings_to_read({"rankings": {}}), {0: "全站"})

    def test_rankings_from_config(self):
        self.assertEqual(bt.rankings_to_read({"rankings": {"1008": "游戏", "1010": "知识"}}), {1008: "游戏", 1010: "知识"})

    def test_example_config_reads_overall_ranking(self):
        import tomllib
        with open(Path(__file__).resolve().parent.parent / "config.example.toml", "rb") as f:
            cfg = tomllib.load(f)
        self.assertNotIn("biliup", cfg)
        self.assertEqual(bt.rankings_to_read(cfg.get("trends", {})), {0: "全站"})

    def test_line(self):
        r = bt.video_row(hit("BVa", 12345, 3))
        self.assertIn("播放 1.2万", bt.line(r, NOW))
        self.assertIn("3 天前", bt.line(r, NOW))


if __name__ == "__main__":
    unittest.main()
