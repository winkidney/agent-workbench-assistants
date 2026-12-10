#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "pillow"]
# ///
"""Tests for video_gfx (no network, no font files): uv run tools/test_video_gfx.py

Text uses Pillow's built-in font (ASCII only). The video parts need
ffmpeg and are skipped without it.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_common as vc  # noqa: E402
import video_gfx as vg  # noqa: E402

FFMPEG = vc.have_ffmpeg()
COL = {k: vg.rgb(v) for k, v in vg.COLORS.items()}


def size(p: Path) -> tuple[int, int]:
    with Image.open(p) as im:
        return im.size


def quiet(fn, *a):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = fn(*a)
    return code, buf.getvalue()


class TestAudit(unittest.TestCase):
    def test_audit(self):
        font = vc.load_font(None, 12)
        self.assertEqual(vg.cmd_audit(font, ["Hello"])[0], True)
        ok, msg = vg.cmd_audit(font, ["Hello", "你好"])
        self.assertFalse(ok)
        self.assertIn("你好", msg)

    def test_strings_in_json(self):
        p = Path(tempfile.mkdtemp()) / "n.json"
        p.write_text(json.dumps([{"id": "a", "text": "一", "n": 3}, {"x": ["二", {"y": "三"}]}], ensure_ascii=False),
                     encoding="utf-8")
        self.assertEqual(vg.strings_in(p), ["a", "一", "二", "三"])

    def test_cli_exit_codes(self):
        self.assertEqual(quiet(vg.main, ["audit", "--text", "abc", "--config", "/nonexistent.toml"])[0], 0)
        code, log = quiet(vg.main, ["audit", "--text", "abc中", "--config", "/nonexistent.toml"])
        self.assertEqual(code, 1)
        self.assertIn("中", log)


class TestUpscale(unittest.TestCase):
    def test_image(self):
        d = Path(tempfile.mkdtemp())
        im = Image.new("RGB", (4, 3), (0, 0, 0))
        im.putpixel((1, 1), (255, 0, 0))
        im.save(d / "a.png")
        vg.cmd_upscale(d / "a.png", d / "b.png", 5, None)
        with Image.open(d / "b.png") as f:
            b = f.convert("RGB")
        self.assertEqual(b.size, (20, 15))
        self.assertEqual(b.getpixel((5, 5)), (255, 0, 0))
        self.assertEqual(b.getpixel((9, 9)), (255, 0, 0))
        self.assertEqual(b.getpixel((10, 10)), (0, 0, 0))  # no blur at the edge
        vg.cmd_upscale(d / "a.png", d / "c.png", None, (12, 9))
        self.assertEqual(size(d / "c.png"), (12, 9))
        with self.assertRaisesRegex(vg.VideoError, "整数倍"):
            vg.cmd_upscale(d / "a.png", d / "c.png", None, (10, 9))

    @unittest.skipUnless(FFMPEG, "ffmpeg 不可用")
    def test_video(self):
        d = Path(tempfile.mkdtemp())
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x36:rate=10", "-t", "0.5",
                        "-pix_fmt", "yuv420p", str(d / "a.mp4")], check=True)
        vg.cmd_upscale(d / "a.mp4", d / "b.mp4", 3, None)
        v = vc.stream(vc.probe(d / "b.mp4"), "video")
        self.assertEqual((v["width"], v["height"]), (192, 108))


class TestCardAndCover(unittest.TestCase):
    def test_card_still_and_blink_states(self):
        font = vc.load_font(None, 12)
        d = Path(tempfile.mkdtemp())
        self.assertIn("静帧", vg.cmd_card(d / "c.png", (480, 270), 30, 1.0, font, "Later", "about 5 min", COL, None))
        self.assertEqual(size(d / "c.png"), (480, 270))
        self.assertEqual(len(vg.card_frames((480, 270), font, "Later", "", COL, None)), 1)
        if not vc.missing_glyphs(font, ["…"]):
            self.assertEqual(len(vg.card_frames((480, 270), font, "Later…", "", COL, None)), 2)
        with self.assertRaisesRegex(vg.VideoError, "缺字"):
            vg.cmd_card(d / "x.png", (480, 270), 30, 1.0, font, "数分钟后", "", COL, None)

    @unittest.skipUnless(FFMPEG, "ffmpeg 不可用")
    def test_card_clip(self):
        font = vc.load_font(None, 12)
        d = Path(tempfile.mkdtemp())
        vg.cmd_card(d / "c.mp4", (320, 180), 20, 1.6, font, "Later", "", COL, 2)
        self.assertEqual(vc.count_frames(d / "c.mp4"), 32)
        self.assertIsNone(vc.stream(vc.probe(d / "c.mp4"), "audio"))

    def test_cover_sizes_and_safe_area(self):
        font = vc.load_font(None, 12)
        d = Path(tempfile.mkdtemp())
        bg = Image.new("RGB", (300, 300), (200, 30, 30))
        bg.save(d / "bg.png")
        msg = vg.cmd_cover(d / "cover.png", [(640, 360), (480, 360)], font, "BIG", "small line", "P3", d / "bg.png", COL)
        self.assertIn("cover-640x360.png", msg)
        with Image.open(d / "cover-640x360.png") as f:
            wide = f.convert("RGB")
        self.assertEqual(wide.size, (640, 360))
        self.assertEqual(size(d / "cover-480x360.png"), (480, 360))
        self.assertEqual(size(d / "cover-thumb.png"), (320, 180))
        # Text and badge stay in the centre 4:3 area: the side bands are background only.
        side = wide.crop((0, 0, 80, 360))
        self.assertEqual(side.getcolors(), [(80 * 360, (200, 30, 30))])
        with self.assertRaisesRegex(vg.VideoError, "背景图"):
            vg.cmd_cover(d / "x.png", [(640, 360)], font, "A", "", "", d / "none.png", COL)

    def test_cover_without_outline(self):
        font = vc.load_font(None, 12)
        d = Path(tempfile.mkdtemp())
        Image.new("RGB", (64, 36), (200, 30, 30)).save(d / "bg.png")

        def shade_pixels(outline):
            im = vg.cover_image((640, 360), font, "BIG", "", "", d / "bg.png", COL, outline)
            return dict((c, n) for n, c in im.getcolors(640 * 360)).get(COL["shade"], 0)
        ring, plain = shade_pixels(True), shade_pixels(False)
        self.assertGreater(plain, 0)  # the drop shadow is still there
        self.assertGreater(ring, plain)
        self.assertEqual(quiet(vg.main, ["cover", "--out", str(d / "c.png"), "--title", "A", "--sizes", "160x90",
                                         "--no-outline", "--config", "/nonexistent.toml"])[0], 0)

    def test_dither_uses_few_colours(self):
        im = vg.dither_bg(200, 100, (0, 0, 0), (70, 70, 70), levels=7)
        self.assertLessEqual(len(im.getcolors()), 7)


if __name__ == "__main__":
    unittest.main()
