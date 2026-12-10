#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "pillow"]
# ///
"""Tests for video_build (no network, no real footage): uv run tools/test_video_build.py

The build tests make a few seconds of synthetic picture and tone with
ffmpeg; they are skipped when ffmpeg is not installed.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_build as vb  # noqa: E402
import video_common as vc  # noqa: E402

FFMPEG = vc.have_ffmpeg()


def lines(**durations) -> dict:
    return {k: {"text": f"{k} 的字幕，第二部分。", "wav": f"/x/{k}.wav", "duration": d} for k, d in durations.items()}


def spec(**over) -> dict:
    s = {"name": "t", "fps": 10, "size": [320, 180], "timing": {"pre": 0.2, "gap": 0.3, "post": 0.5},
         "chapters": [{"id": "c1", "short": "One", "title": "第一章", "shots": [
             {"id": "s1", "src": "a.mp4", "lines": ["a", "b"]},
             {"id": "s2", "src": "b.png", "hold": 1.0, "lines": []}]},
             {"id": "c2", "title": "Two", "shots": [{"id": "s3", "src": "a.mp4", "mode": "loop", "lines": ["c"], "post": 0.05}]}]}
    s.update(over)
    return s


class TestResolve(unittest.TestCase):
    def test_places_lines_and_whole_frames(self):
        tl = vb.resolve(spec(), lines(a=1.0, b=0.52, c=0.4), Path("/base"))
        s1, s2 = tl["chapters"][0]["shots"]
        self.assertEqual([(ln["start"], ln["end"]) for ln in s1["lines"]], [(0.2, 1.2), (1.5, 2.02)])
        self.assertEqual(s1["frames"], 26)  # 0.2 + 1 + 0.3 + 0.52 + 0.5 = 2.52 s -> 26 frames
        self.assertEqual((s2["start"], s2["frames"]), (2.6, 10))
        self.assertEqual(s1["clips"][0]["src"], "/base/a.mp4")
        c2 = tl["chapters"][1]
        self.assertEqual((c2["start"], c2["short"], c2["shots"][0]["clips"][0]["mode"]), (3.6, "Two", "loop"))
        self.assertEqual(tl["total_frames"], 36 + c2["frames"])
        self.assertAlmostEqual(tl["total"], tl["total_frames"] / 10)

    def test_unused_lines_reported(self):
        tl = vb.resolve(spec(), lines(a=1, b=1, c=1, extra=1), Path("/"))
        self.assertEqual(tl["unused_lines"], ["extra"])

    def test_errors(self):
        with self.assertRaisesRegex(vb.VideoError, "没有的 b"):
            vb.resolve(spec(), lines(a=1, c=1), Path("/"))
        bad = spec()
        bad["chapters"][0]["shots"][1]["hold"] = 0
        with self.assertRaisesRegex(vb.VideoError, "时长为 0"):
            vb.resolve(bad, lines(a=1, b=1, c=1), Path("/"))
        bad = spec()
        bad["chapters"][0]["shots"][0]["mode"] = "zoomy"
        with self.assertRaisesRegex(vb.VideoError, "mode"):
            vb.resolve(bad, lines(a=1, b=1, c=1), Path("/"))

    def test_clips_inherit_and_split(self):
        s = spec()
        s["chapters"][0]["shots"][0] = {"id": "s1", "mode": "exact_fit", "zoom": [2, 0.2, 0.8], "lines": ["a"],
                                        "clips": [{"src": "a.mp4", "t0": 1, "t1": 2, "weight": 3},
                                                  {"src": "b.png", "mode": "hold"}]}
        clips = vb.resolve(s, lines(a=1, b=1, c=1), Path("/r"))["chapters"][0]["shots"][0]["clips"]
        self.assertEqual([(c["mode"], c["zoom"][0], c["weight"]) for c in clips], [("exact_fit", 2.0, 3.0), ("hold", 2.0, 1.0)])
        self.assertEqual(vb.split_frames(17, [3, 1]), [13, 4])
        self.assertEqual(sum(vb.split_frames(5, [1, 1, 1, 1, 1, 1])), 5)


class TestSubtitles(unittest.TestCase):
    def test_cues_without_punctuation(self):
        lns = lines(a=2.0, b=1.0, c=1.0)
        lns["a"]["text"] = "第一句很长很长，需要断开来显示；还要再长一点才会超过两行的限制，好的。访问 example.com 看 v1.2 版本。"
        tl = vb.resolve(spec(), lns, Path("/"))
        cues = vb.make_cues(tl, 10, no_punct=True)
        texts = "".join(r for c in cues for r in c["rows"])
        self.assertNotIn("，", texts)
        self.assertIn("example.com", texts)
        self.assertIn("v1.2", texts)
        a_cues = [c for c in cues if c["start"] < 2.3]
        self.assertGreater(len(a_cues), 1)
        self.assertTrue(all(len(c["rows"]) <= 2 for c in cues))
        for x, y in zip(cues, cues[1:]):
            self.assertLessEqual(x["end"], y["start"])
        self.assertAlmostEqual(a_cues[0]["start"], 0.2)

    def test_punctuation_kept_by_default(self):
        tl = vb.resolve(spec(), lines(a=1, b=1, c=1), Path("/"))
        self.assertIn("，", "".join(vb.make_cues(tl, 30, no_punct=False)[0]["rows"]))

    def test_files(self):
        out = Path(tempfile.mkdtemp())
        lns = lines(a=1, b=1, c=1)
        lns["a"]["text"] = "括号{不能}进 ASS\\"
        tl = vb.resolve(spec(title="标题=一"), lns, Path("/"))
        sub = {"font": "Some Font", "size": 20, "outline": 1, "shadow": 1, "margin_lr": 10, "margin_v": 30}
        paths = vb.write_subtitles(tl, vb.make_cues(tl, 30, False), out, sub)
        ass = paths["ass"].read_text(encoding="utf-8")
        self.assertIn("Style: Bottom,Some Font,20,", ass)
        self.assertIn("括号｛不能｝进 ASS＼", ass)
        self.assertIn("00:00:00,200 --> ", paths["srt"].read_text(encoding="utf-8"))
        self.assertEqual(paths["chapters"].read_text(encoding="utf-8"), "00:00 第一章\n00:04 Two\n")
        meta = paths["ffmeta"].read_text(encoding="utf-8")
        self.assertIn("title=标题\\=一", meta)
        self.assertIn("START=4000", meta)

    def test_time_formats(self):
        self.assertEqual(vb.ass_time(3725.456), "1:02:05.46")
        self.assertEqual(vb.srt_time(3725.456), "01:02:05,456")
        self.assertEqual(vb.stamp(65), "01:05")
        self.assertEqual(vb.stamp(3725), "1:02:05")


class TestBar(unittest.TestCase):
    def test_images(self):
        from PIL import Image
        tl = vb.resolve(spec(size=[400, 200]), lines(a=1, b=1, c=1), Path("/"))
        out = Path(tempfile.mkdtemp())
        font = vc.load_font(None, 12)
        base, fill, actives = vb.build_bar(tl, out, vb.BAR_COLORS, 30, font, 10)
        with Image.open(base) as b, Image.open(fill) as f, Image.open(actives[0][0]) as a:
            self.assertEqual(b.size, (400, 30))
            self.assertEqual(f.size[0], 400)
            self.assertIsNotNone(a.getbbox())
        self.assertEqual([round(a[1], 2) for a in actives], [0.0, 4.0])
        _, _, again = vb.build_bar(tl, out, vb.BAR_COLORS, 30, None, 12)  # no font: no names, still a bar
        self.assertEqual(len(again), 2)

    def test_colours(self):
        self.assertEqual(vb.rgba("#102030"), (16, 32, 48, 255))
        self.assertEqual(vb.rgba("10203040"), (16, 32, 48, 64))
        with self.assertRaises(vb.VideoError):
            vb.rgba("#123")


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@unittest.skipUnless(FFMPEG, "ffmpeg 不可用，跳过实际渲染")
class TestBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Path(tempfile.mkdtemp())
        src = cls.d / "src"
        src.mkdir()
        ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", "2", "-pix_fmt", "yuv420p", str(src / "a.mp4"))
        ff("-f", "lavfi", "-i", "color=c=0x225588:size=160x90", "-frames:v", "1", str(src / "b.png"))
        for i, dur in enumerate((0.8, 0.6, 0.7)):
            ff("-f", "lavfi", "-i", f"sine=frequency={300 + 100 * i}:sample_rate=22050", "-t", str(dur),
               "-af", "volume=0.2", str(src / f"l{i}.wav"))
        cls.narr = cls.d / "narration.json"
        cls.narr.write_text(json.dumps([
            {"id": "a", "text": "第一句，打开 example.com。", "wav": "src/l0.wav"},
            {"id": "b", "text": "第二句：拖入 clip-1.mp4！", "wav": "src/l1.wav"},
            {"id": "c", "text": "第三句。", "wav": "src/l2.wav"}], ensure_ascii=False), encoding="utf-8")
        s = spec()
        s["chapters"][0]["shots"][0].update(src="src/a.mp4", t0=0.5, t1=1.5, zoom=[1.5, 0.3, 0.3])
        s["chapters"][0]["shots"][1].update(src="src/b.png")
        s["chapters"][1]["shots"][0].update(src="src/a.mp4", t0=0, t1=0.4)
        cls.tl = cls.d / "timeline.json"
        cls.tl.write_text(json.dumps(s), encoding="utf-8")
        cls.out = cls.d / "build"

    def build(self, *extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = vb.main([str(self.tl), str(self.narr), "--out", str(self.out), "--config", str(self.d / "none.toml"),
                            *extra])
        return code, buf.getvalue()

    def test_build_then_reuse_then_recomposite(self):
        code, log = self.build("--no-punct")
        self.assertEqual(code, 0, log)
        tl = json.loads((self.out / "timeline.resolved.json").read_text(encoding="utf-8"))
        mp4, wav = self.out / "t-voice.mp4", self.out / "t-voice-48k.wav"
        info = vc.probe(mp4)
        v, a = vc.stream(info, "video"), vc.stream(info, "audio")
        self.assertEqual((v["width"], v["height"], v["r_frame_rate"]), (320, 180, "10/1"))
        self.assertEqual(vc.count_frames(mp4), tl["total_frames"])
        self.assertEqual((int(a["sample_rate"]), int(a["channels"])), (48000, 1))
        self.assertEqual([c["tags"]["title"] for c in info["chapters"]], ["第一章", "Two"])
        import wave
        with wave.open(str(wav)) as w:
            self.assertEqual(w.getnframes(), round(tl["total_frames"] / 10 * 48000))
        self.assertAlmostEqual(vc.loudness(wav)["lufs"], -16.0, delta=1.0)
        srt = (self.out / "subtitles.srt").read_text(encoding="utf-8")
        self.assertIn("example.com", srt)
        self.assertIn("clip-1.mp4", srt)
        self.assertNotIn("，", srt)

        chunk = self.out / "chunks" / "c1.mp4"
        before = chunk.stat().st_mtime_ns
        code, log = self.build()
        self.assertEqual(code, 0, log)
        self.assertIn("c1 没变，沿用", log)
        self.assertIn("口播音轨没变", log)
        self.assertEqual(chunk.stat().st_mtime_ns, before)

        s = json.loads(self.tl.read_text(encoding="utf-8"))
        s["chapters"][0]["short"] = "New"  # a bar change only
        self.tl.write_text(json.dumps(s), encoding="utf-8")
        code, log = self.build("--recomposite")
        self.assertEqual(code, 0, log)
        self.assertEqual(chunk.stat().st_mtime_ns, before)

        s["chapters"][0]["shots"][1]["hold"] = 2.0  # a length change: chunks must be rendered again
        self.tl.write_text(json.dumps(s), encoding="utf-8")
        code, log = self.build("--recomposite")
        self.assertEqual(code, 1)
        self.assertIn("c1", log)
        code, log = self.build()
        self.assertEqual(code, 0, log)
        self.assertIn("渲染 c1", log)
        self.assertNotIn("渲染 c2", log)

    def test_loop_piece_follows_the_source_file(self):
        d = Path(tempfile.mkdtemp())
        src = d / "loop.mp4"
        clip = {"src": str(src), "t0": 0.0, "t1": 0.5, "mode": "loop", "zoom": [1.0, 0.5, 0.5], "weight": 1.0,
                "min_rate": 0.72}

        def piece():
            args, _ = vb.clip_inputs(clip, 10, 10, [160, 90], 0, d, vb.media_info())
            return Path(args[args.index("-i") + 1])
        ff("-f", "lavfi", "-i", "color=c=red:size=160x90:rate=10", "-t", "1", "-pix_fmt", "yuv420p", str(src))
        first = piece()
        self.assertTrue(first.is_file())
        self.assertEqual(piece(), first)  # same file: cut once
        ff("-f", "lavfi", "-i", "color=c=blue:size=160x90:rate=10", "-t", "2", "-pix_fmt", "yuv420p", str(src))
        os.utime(src, (first.stat().st_mtime + 10,) * 2)
        second = piece()
        self.assertNotEqual(second, first)  # replaced in place: cut again
        self.assertTrue(second.is_file())

    def test_dry_run_and_missing_source(self):
        out = self.d / "dry"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = vb.main([str(self.tl), str(self.narr), "--out", str(out), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue((out / "subtitles.srt").is_file())
        self.assertFalse((out / "chunks").exists())
        bad = json.loads(self.tl.read_text(encoding="utf-8"))
        bad["chapters"][1]["shots"][0]["src"] = "src/none.mp4"
        p = self.d / "bad.json"
        p.write_text(json.dumps(bad), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = vb.main([str(p), str(self.narr), "--out", str(self.d / "bad"), "--no-bar"])
        self.assertEqual(code, 1)
        self.assertIn("找不到素材", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
