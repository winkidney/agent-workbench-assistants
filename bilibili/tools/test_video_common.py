#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Tests for video_common (no media, no network): uv run tools/test_video_common.py"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_common as vc  # noqa: E402

EBUR128 = """[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -16.2 LUFS
    Threshold: -26.4 LUFS

  Loudness range:
    LRA:         3.1 LU
    Threshold: -36.5 LUFS
    LRA low:   -18.0 LUFS
    LRA high:  -14.9 LUFS

  True peak:
    Peak:       -1.7 dBFS
"""


class TestPunct(unittest.TestCase):
    def test_pauses_become_spaces(self):
        self.assertEqual(vc.strip_punct("大家好，今天演示一下。下期见！"), "大家好 今天演示一下 下期见")
        self.assertEqual(vc.strip_punct("点击「开始」——然后……等待"), "点击 开始 然后 等待")
        self.assertEqual(vc.strip_punct("ok, then (maybe) yes!"), "ok then maybe yes")

    def test_keeps_domains_files_versions(self):
        self.assertEqual(vc.strip_punct("打开 example.com，下载 v1.2.3 版本。"), "打开 example.com 下载 v1.2.3 版本")
        self.assertEqual(vc.strip_punct("把 file-name.mp4 拖进来."), "把 file-name.mp4 拖进来")
        self.assertEqual(vc.strip_punct("地址 https://example.com/a-b/c.html 。"), "地址 https://example.com/a-b/c.html")
        self.assertEqual(vc.strip_punct("导出 .png，响度 -16 LUFS"), "导出 .png 响度 -16 LUFS")
        self.assertEqual(vc.strip_punct("10:30 开始：注意"), "10:30 开始 注意")

    def test_drops_stray_dots_and_dashes(self):
        self.assertEqual(vc.strip_punct("好的.下一步 - 结束."), "好的 下一步 结束")
        self.assertEqual(vc.strip_punct("wait... then"), "wait then")

    def test_punct_left_agrees(self):
        for s in ("大家好，example.com 的 v2.0-rc1。", "a-b.c, d; e: f", "——……「」"):
            self.assertEqual(vc.punct_left(vc.strip_punct(s)), [])
        self.assertEqual(vc.punct_left("你好，世界。"), ["，", "。"])
        self.assertEqual(vc.punct_left("v1.2.3 example.com"), [])


class TestWrap(unittest.TestCase):
    def test_short_stays(self):
        self.assertEqual(vc.wrap("短句", 10), ["短句"])

    def test_rows_fit_and_break_at_pauses(self):
        text = "第一段说明比较长 第二段继续说明内容 第三段还有一些话要讲完才算结束"
        rows = vc.wrap(text, 12)
        self.assertGreater(len(rows), 1)
        self.assertEqual("".join(rows).replace(" ", ""), text.replace(" ", ""))
        for r in rows:
            self.assertLessEqual(vc.width_units(r), 12 + 3)
        self.assertEqual(rows[0], "第一段说明比较长")

    def test_ascii_counts_half(self):
        self.assertAlmostEqual(vc.width_units("ab中"), 2.1)

    def test_orphan_tail_merged(self):
        rows = vc.wrap("一二三四五六七八九十 好", 10)
        self.assertEqual(rows, ["一二三四五六七八九十 好"])  # broken at a space: the space comes back

    def test_orphan_after_hard_break_gets_no_space(self):
        self.assertEqual(vc.wrap("一二三四五六七八九十好", 10), ["一二三四五六七八九十好"])
        self.assertEqual(vc.wrap("一二三四五六七八九十，好", 10), ["一二三四五六七八九十，好"])
        rows = vc.wrap("一二三四五六七八九十一二三四五六七八九十好", 10)
        self.assertEqual("".join(rows), "一二三四五六七八九十一二三四五六七八九十好")
        self.assertNotIn(" ", "".join(rows))


class TestParsing(unittest.TestCase):
    def test_ebur128(self):
        m = vc.parse_ebur128("noise\n" + EBUR128)
        self.assertEqual((m["lufs"], m["lra"], m["tp"]), (-16.2, 3.1, -1.7))
        m = vc.parse_ebur128("Summary:\n    I:         -inf LUFS\n    Peak:       -inf dBFS\n")
        self.assertTrue(math.isinf(m["lufs"]))
        with self.assertRaises(vc.VideoError):
            vc.parse_ebur128("nothing here")

    def test_rate(self):
        self.assertEqual(vc.rate("60/1"), 60.0)
        self.assertAlmostEqual(vc.rate("30000/1001"), 29.97, places=2)
        self.assertEqual(vc.rate("0/0"), 0.0)
        self.assertEqual(vc.rate(None), 0.0)

    def test_subtitle_texts(self):
        d = Path(tempfile.mkdtemp())
        (d / "a.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n第一行\n第二行\n\n2\n00:00:01,000 --> 00:00:02,000\n三\n",
                                 encoding="utf-8")
        self.assertEqual(vc.subtitle_texts(d / "a.srt"), ["第一行", "第二行", "三"])
        (d / "a.ass").write_text("[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Bottom,,0,0,0,,{\\b1}上, 行\\N下行\n",
                                 encoding="utf-8")
        self.assertEqual(vc.subtitle_texts(d / "a.ass"), ["上, 行", "下行"])


class TestConfig(unittest.TestCase):
    def test_missing_config_is_empty(self):
        self.assertEqual(vc.load_video_config(Path(tempfile.mkdtemp()) / "none.toml"), {})

    def test_video_table_and_precedence(self):
        p = Path(tempfile.mkdtemp()) / "config.toml"
        p.write_text('cookie_file = "x"\n[video]\npixel_font = "~/f.ttf"\nloudness = -14\n', encoding="utf-8")
        cfg = vc.load_video_config(p)
        self.assertEqual(cfg["loudness"], -14)
        self.assertEqual(vc.pick(-18, cfg, "loudness", -16), -18)
        self.assertEqual(vc.pick(None, cfg, "loudness", -16), -14)
        self.assertEqual(vc.pick(None, cfg, "crf", 17), 17)
        self.assertEqual(vc.expand(cfg["pixel_font"]), Path.home() / "f.ttf")
        self.assertIsNone(vc.expand(""))


class TestFindUv(unittest.TestCase):
    def test_local_bin_fallback(self):
        home = Path(tempfile.mkdtemp())
        with mock.patch.object(vc.shutil, "which", return_value=None):
            self.assertIsNone(vc.find_uv(home))
            uv = home / ".local" / "bin" / "uv"
            uv.parent.mkdir(parents=True)
            uv.write_text("#!/bin/sh\n")
            uv.chmod(0o755)
            self.assertEqual(vc.find_uv(home), str(uv))
        with mock.patch.object(vc.shutil, "which", return_value="/usr/bin/uv"):
            self.assertEqual(vc.find_uv(home), "/usr/bin/uv")


class TestPixelFont(unittest.TestCase):
    def test_missing_glyphs_and_scaling(self):
        font = vc.load_font(None, 12)  # Pillow's built-in font has no CJK
        self.assertEqual(vc.missing_glyphs(font, ["Hello 中文"]), ["中", "文"])
        self.assertEqual(vc.missing_glyphs(font, ["Hello world"]), [])
        one, three = vc.pixel_mask(font, "Hi", 1), vc.pixel_mask(font, "Hi", 3)
        self.assertEqual((three.width, three.height), (one.width * 3, one.height * 3))
        self.assertLessEqual({i for i, n in enumerate(three.histogram()) if n}, {0, 255})  # crisp: no grey edge

    def test_missing_font_file(self):
        with self.assertRaises(vc.VideoError):
            vc.load_font(Path("/nonexistent/font.ttf"), 12)


if __name__ == "__main__":
    unittest.main()
