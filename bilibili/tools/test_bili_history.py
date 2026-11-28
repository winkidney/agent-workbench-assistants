#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_history (no network): uv run tools/test_bili_history.py"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_history as bh  # noqa: E402

DAY = 86400
T0 = 1_800_000_000


def vid(bvid, view, fav=0, rates=None):
    v = {"bvid": bvid, "title": f"t-{bvid}", "ptime": T0 - 10 * DAY, "duration": 60,
         "stat": {"view": view, "like": 1, "coin": 0, "favorite": fav, "share": 0, "reply": 0, "danmaku": 0}}
    if rates is not None:
        v["rates"] = rates
    return v


def write_snaps(folder: Path):
    snaps = {
        "2026-11-27": {"time": T0, "account": {"follower": 100}, "totals": {"total_fans": 100, "total_click": 1000, "incr_fans": 5},
                       "videos": [vid("BVa", 10, rates={"tm_rate": 2.5, "total_new_attention_cnt": 3})]},
        "2026-11-28": {"time": T0 + DAY, "account": {"follower": 104}, "totals": None,
                       "videos": [vid("BVa", 30, fav=2), vid("BVb", 5)]},
        "2026-11-29": {"time": T0 + 2 * DAY, "account": {"follower": 101}, "totals": {"total_fans": 101, "total_click": 1100},
                       "videos": [vid("BVa", 35, fav=2, rates={"tm_rate": 2.1, "total_new_attention_cnt": 6}), vid("BVb", 9)]},
    }
    for name, s in snaps.items():
        (folder / f"{name}.json").write_text(json.dumps(s), encoding="utf-8")
    (folder / "broken.json").write_text("{", encoding="utf-8")


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        write_snaps(self.dir)
        self.snaps = bh.load(self.dir)

    def test_load_sorted_skips_broken(self):
        self.assertEqual([s["date"] for s in self.snaps], ["2026-11-27", "2026-11-28", "2026-11-29"])

    def test_account_series(self):
        out = bh.show_account(self.snaps)
        self.assertIn("3 天，2026-11-27 至 2026-11-29", out)
        self.assertIn("104（+4）", out)
        self.assertIn("101（-3）", out)
        # Totals missing one day: the change is taken from the last day that had them.
        self.assertIn("1100（+100）", out)

    def test_video_series_and_late_video(self):
        out = bh.show_video(self.snaps, "BVa")
        self.assertIn("「t-BVa」", out)
        self.assertIn("30（+20）", out)
        self.assertIn("35（+5）", out)
        self.assertIn("6（+3）", out)
        b = bh.show_video(self.snaps, "BVb")
        self.assertIn("2 天数据", b)
        self.assertIn("9（+4）", b)
        self.assertIn("快照里没有", bh.show_video(self.snaps, "BVzz"))

    def test_csv_export(self):
        out = self.dir / "out"
        msg = bh.export(self.snaps, out)
        self.assertIn("videos.csv（5 行）", msg)
        with open(out / "videos.csv", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 5)
        self.assertIn("tm_rate", rows[0])
        self.assertEqual(rows[0]["tm_rate"], "2.5")
        self.assertEqual(rows[1]["tm_rate"], "")
        with open(out / "account.csv", encoding="utf-8-sig", newline="") as f:
            acc = list(csv.DictReader(f))
        self.assertEqual([r["follower"] for r in acc], ["100", "104", "101"])

    def test_main_days_and_empty(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(bh.main(["--days", "2"], folder=self.dir), 0)
        self.assertIn("2 天，2026-11-28 至 2026-11-29", buf.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bh.main([], folder=Path(tempfile.mkdtemp())), 1)


if __name__ == "__main__":
    unittest.main()
