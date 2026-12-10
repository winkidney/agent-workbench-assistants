#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check a finished video before it is uploaded, in one command.

  uv run tools/video_verify.py VIDEO [--timeline build/timeline.resolved.json]
         [--size 1920x1080] [--fps 60] [--duration SEC] [--duration-tol 0.1]
         [--lufs -16] [--lufs-tol 1] [--max-tp -1] [--audio-rate 48000] [--channels 2]
         [--subs build/subtitles.srt] [--no-punct]
         [--qr TIME=TEXT …] [--frames TIME,TIME,…] [--black] [--evidence DIR]

Checks, each PASS or FAIL with what was found:

- picture: size, frame rate, duration (`--timeline` gives all three from
  video_build.py's resolved timeline), and picture and sound ending
  together (0.1 s);
- sound: sample rate, channels, integrated loudness (EBU R128) and true
  peak;
- subtitles (`--subs`, .srt or .ass): with `--no-punct`, any punctuation
  left (dots and dashes inside domains, file names and versions are fine);
- QR codes: `--qr 95.5=https://…` takes the frame at 95.5 s (a negative
  time counts from the end) and decodes it at full and half size; both
  must give the text. OpenCV is needed only for this, as video_qr.py
  explains;
- `--frames` saves stills to look at, `--black` lists black stretches
  (blackdetect) as a failure.

Stills and `verify-report.json` go to `--evidence` (default
`<video>-verify/` beside it). Exit code 1 when anything failed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_common import (VideoError, decode_qr, loudness, need_cv2, probe, punct_left, rate, run, stream,  # noqa: E402
                          subtitle_texts)


class Report:
    def __init__(self):
        self.items: list[dict] = []

    def add(self, name: str, ok: bool, detail: str, **data) -> None:
        self.items.append({"check": name, "pass": bool(ok), "detail": detail, **data})

    @property
    def ok(self) -> bool:
        return all(i["pass"] for i in self.items)

    def text(self) -> str:
        return "\n".join(f"{'PASS' if i['pass'] else 'FAIL'}  {i['check']}: {i['detail']}" for i in self.items)


def parse_qr(spec: str) -> tuple[float, str]:
    t, _, text = spec.partition("=")
    try:
        return float(t), text
    except ValueError:
        raise VideoError(f"--qr 要写成 时间=内容：{spec}") from None


def grab(video: Path, t: float, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, t):.3f}", "-i", str(video),
         "-frames:v", "1", str(dst)])
    if not dst.is_file():
        raise VideoError(f"{t:.2f} 秒处取不到画面")
    return dst


def check_stream(rep: Report, info: dict, a: argparse.Namespace) -> None:
    v, au = stream(info, "video"), stream(info, "audio")
    if not v:
        rep.add("画面", False, "没有视频流")
        return
    size = f"{v['width']}x{v['height']}"
    if a.size:
        rep.add("分辨率", size == a.size, f"{size}（应为 {a.size}）")
    fps = rate(v.get("avg_frame_rate")) or rate(v.get("r_frame_rate"))
    if a.fps:
        rep.add("帧率", abs(fps - a.fps) < 0.01, f"{fps:.3f}（应为 {a.fps:g}）")
    vdur = float(v.get("duration") or info["format"]["duration"])
    if a.duration:
        rep.add("时长", abs(vdur - a.duration) <= a.duration_tol, f"{vdur:.3f} 秒（应为 {a.duration:.3f}±{a.duration_tol:g}）")
    else:
        rep.add("时长", vdur > 0, f"{vdur:.3f} 秒")
    if not au:
        rep.add("声音", False, "没有音频流")
        return
    adur = float(au.get("duration") or info["format"]["duration"])
    rep.add("音画同长", abs(vdur - adur) <= 0.1, f"画面 {vdur:.3f} / 声音 {adur:.3f} 秒")
    if a.audio_rate:
        rep.add("采样率", int(au["sample_rate"]) == a.audio_rate, f"{au['sample_rate']} Hz（应为 {a.audio_rate}）")
    if a.channels:
        rep.add("声道", int(au["channels"]) == a.channels, f"{au['channels']}（应为 {a.channels}）")


def check_loudness(rep: Report, video: Path, a: argparse.Namespace) -> None:
    m = loudness(video)
    rep.add("响度", abs(m["lufs"] - a.lufs) <= a.lufs_tol, f"{m['lufs']:.1f} LUFS（应为 {a.lufs:g}±{a.lufs_tol:g}）",
            lufs=m["lufs"])
    if "tp" in m:
        rep.add("峰值", m["tp"] <= a.max_tp, f"{m['tp']:.1f} dBTP（不超过 {a.max_tp:g}）", tp=m["tp"])


def check_subs(rep: Report, path: Path, no_punct: bool) -> None:
    rows = subtitle_texts(path)
    if not rows:
        rep.add("字幕", False, f"{path.name} 里没有字幕")
        return
    if not no_punct:
        rep.add("字幕", True, f"{len(rows)} 行")
        return
    bad = [(r, punct_left(r)) for r in rows]
    bad = [(r, p) for r, p in bad if p]
    sample = "；".join(f"「{r[:24]}」含 {''.join(dict.fromkeys(p))}" for r, p in bad[:3])
    rep.add("字幕标点", not bad, f"{len(rows)} 行，{len(bad)} 行有标点" + (f"：{sample}" if bad else ""))


def check_black(rep: Report, video: Path) -> None:
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-vf", "blackdetect=d=0.1:pix_th=0.05",
             "-an", "-f", "null", "-"])
    spans = re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)", p.stderr)
    rep.add("黑场", not spans, "无" if not spans else "；".join(f"{float(s):.2f}–{float(e):.2f}" for s, e in spans[:5]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("--timeline", type=Path, help="timeline.resolved.json: expected size, fps and duration")
    ap.add_argument("--size", help="WIDTHxHEIGHT")
    ap.add_argument("--fps", type=float)
    ap.add_argument("--duration", type=float)
    ap.add_argument("--duration-tol", type=float, default=0.1)
    ap.add_argument("--lufs", type=float, default=-16.0)
    ap.add_argument("--lufs-tol", type=float, default=1.0)
    ap.add_argument("--max-tp", type=float, default=-1.0)
    ap.add_argument("--audio-rate", type=int, default=48000)
    ap.add_argument("--channels", type=int, help="1 or 2")
    ap.add_argument("--subs", type=Path, help=".srt or .ass to scan")
    ap.add_argument("--no-punct", action="store_true", help="subtitles must have no punctuation left")
    ap.add_argument("--qr", action="append", default=[], metavar="TIME=TEXT")
    ap.add_argument("--frames", help="comma-separated times to save as stills")
    ap.add_argument("--black", action="store_true", help="fail on black stretches")
    ap.add_argument("--evidence", type=Path)
    a = ap.parse_args(argv)
    try:
        if not a.video.is_file():
            raise VideoError(f"找不到 {a.video}")
        qrs = [parse_qr(s) for s in a.qr]
        cv2 = need_cv2() if qrs else None
        if a.timeline:
            tl = json.loads(a.timeline.read_text(encoding="utf-8"))
            a.size = a.size or "x".join(str(v) for v in tl["size"])
            a.fps = a.fps or tl["fps"]
            a.duration = a.duration or tl["total"]
        ev = a.evidence or a.video.with_name(a.video.stem + "-verify")
        rep = Report()
        info = probe(a.video)
        total = float(info["format"]["duration"])
        check_stream(rep, info, a)
        if stream(info, "audio"):
            check_loudness(rep, a.video, a)
        if a.subs:
            check_subs(rep, a.subs, a.no_punct)
        for t, text in qrs:
            at = total + t if t < 0 else t
            img = grab(a.video, at, ev / f"qr-{at:.2f}.png")
            got = decode_qr(cv2, img)
            ok = got["full"] == got["half"] == text if text else bool(got["full"] and got["half"])
            detail = f"原尺寸 {got['full']!r}，半尺寸 {got['half']!r}" + (f"（应为 {text!r}）" if text else "")
            rep.add(f"二维码 @{at:.2f}s", ok, detail, frame=str(img))
        if a.frames:
            stills = [str(grab(a.video, float(t), ev / f"frame-{float(t):.2f}.png")) for t in a.frames.split(",") if t.strip()]
            rep.add("截图", True, f"{len(stills)} 张在 {ev}", stills=stills)
        if a.black:
            check_black(rep, a.video)
        ev.mkdir(parents=True, exist_ok=True)
        (ev / "verify-report.json").write_text(
            json.dumps({"video": str(a.video), "pass": rep.ok, "checks": rep.items}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        print(rep.text())
        print(("全部通过" if rep.ok else "有未通过的检查") + f"（报告：{ev / 'verify-report.json'}）")
        return 0 if rep.ok else 1
    except (VideoError, json.JSONDecodeError, KeyError) as e:
        print(f"video_verify: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
