#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for video_bgm (no network, no real music): uv run tools/test_video_bgm.py

The mixing test makes a few seconds of synthetic picture, voice and music
with ffmpeg; it is skipped when ffmpeg is not installed.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_bgm as vbg  # noqa: E402
import video_common as vc  # noqa: E402

FFMPEG = vc.have_ffmpeg()


class TestPlan(unittest.TestCase):
    def test_tail_silence(self):
        log = "[silencedetect] silence_start: 1.2\n[silencedetect] silence_end: 1.9 | silence_duration: 0.7\n"
        self.assertIsNone(vbg.tail_silence(log, 10.0))  # silence in the middle only
        self.assertEqual(vbg.tail_silence(log + "[silencedetect] silence_start: 8.25\n", 10.0), 8.25)
        self.assertEqual(vbg.tail_silence(log + "silence_start: 8.25\nsilence_end: 10 | silence_duration: 1.75\n", 10.0), 8.25)
        self.assertIsNone(vbg.tail_silence("", 10.0))
        soft = "silence_start: 170.2\nsilence_end: 175.39 | silence_duration: 5.19\n"  # ends 0.51 s early
        self.assertIsNone(vbg.tail_silence(soft, 175.9))
        self.assertEqual(vbg.tail_silence(soft, 175.9, slack=1.0), 170.2)

    def test_loops_cover_the_video(self):
        n, xf = vbg.plan_loops(100.0, 30.0, 3.0)
        self.assertEqual((n, xf), (4, 3.0))
        self.assertGreaterEqual(n * 30.0 - (n - 1) * xf, 100.0)
        self.assertEqual(vbg.plan_loops(10.0, 30.0, 3.0)[0], 1)
        self.assertEqual(vbg.plan_loops(10.0, 2.0, 3.0)[1], 0.5)  # crossfade at most a quarter of the music
        with self.assertRaises(vbg.VideoError):
            vbg.plan_loops(10.0, 0.0, 3.0)

    def test_graph(self):
        g = vbg.mix_graph(3, 20.0, 2.0, 50.0, -12.5, 1.2, 3.5, -1.5, voice_mono=True)
        self.assertIn("asplit=3[b0][b1][b2]", g)
        self.assertEqual(g.count("acrossfade=d=2.000:c1=tri:c2=tri"), 2)
        self.assertIn("pan=stereo|c0=0.707107*c0|c1=0.707107*c0", g)
        self.assertIn("volume=-12.50dB", g)
        self.assertIn("afade=t=out:st=46.500:d=3.50", g)
        self.assertIn("normalize=0", g)
        self.assertIn("alimiter=limit=0.841395", g)
        g1 = vbg.mix_graph(1, 20.0, 2.0, 10.0, 0.0, 1, 1, -1, voice_mono=False)
        self.assertNotIn("acrossfade", g1)
        self.assertNotIn("pan=", g1)


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def video_md5(path: Path) -> str:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-f", "md5", "-"],
                          capture_output=True, text=True, check=True).stdout.strip()


@unittest.skipUnless(FFMPEG, "ffmpeg 不可用，跳过实际混音")
class TestMix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = cls.d = Path(tempfile.mkdtemp())
        meta = d / "meta.txt"
        meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=A\n"
                        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=3000\nEND=6000\ntitle=B\n", encoding="utf-8")
        ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "6",
           "-af", "loudnorm=I=-16:TP=-1.5", "-ar", "48000", "-ac", "1", str(d / "voice.wav"))
        ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10", "-i", str(d / "voice.wav"), "-i", str(meta),
           "-map", "0:v", "-map", "1:a", "-map_chapters", "2", "-t", "6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ac", "1", str(d / "video.mp4"))
        # 2 s of music, then 1.5 s of silence the mix should cut off.
        ff("-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100", "-af", "atrim=0:2,apad=pad_dur=1.5",
           "-ac", "2", str(d / "music.wav"))

    def mix(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = vbg.main([str(self.d / "video.mp4"), "--bgm", str(self.d / "music.wav"),
                             "--config", str(self.d / "none.toml"), *args])
        return code, buf.getvalue()

    def test_mix_keeps_picture_and_chapters(self):
        out = self.d / "out.mp4"
        code, log = self.mix("--voice", str(self.d / "voice.wav"), "--out", str(out), "--crossfade", "0.5")
        self.assertEqual(code, 0, log)
        self.assertIn("去掉尾部静音", log)
        self.assertIn("循环 4 次", log)  # 2 s pieces overlapping 0.5 s cover 6 s
        self.assertEqual(video_md5(out), video_md5(self.d / "video.mp4"))
        info = vc.probe(out)
        a = vc.stream(info, "audio")
        self.assertEqual((int(a["sample_rate"]), int(a["channels"])), (48000, 2))
        self.assertAlmostEqual(float(a["duration"]), 6.0, delta=0.1)
        self.assertEqual([c["tags"]["title"] for c in info["chapters"]], ["A", "B"])
        # A bed 19 LU under the voice barely moves the integrated loudness.
        self.assertAlmostEqual(vc.loudness(out)["lufs"], -16.0, delta=1.0)

    def test_voice_from_the_video_and_absolute_level(self):
        out = self.d / "out2.mp4"
        code, log = self.mix("--out", str(out), "--bgm-lufs", "-30", "--no-trim")
        self.assertEqual(code, 0, log)
        self.assertIn("→ -30.0 LUFS", log)
        self.assertIn("未裁剪", log)

    def test_refuses_to_overwrite_input(self):
        code, log = self.mix("--out", str(self.d / "video.mp4"))
        self.assertEqual(code, 1)
        self.assertIn("不能覆盖", log)


if __name__ == "__main__":
    unittest.main()
