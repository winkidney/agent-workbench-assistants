#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Lay a steady, quiet music bed under a finished narrated video.

  uv run tools/video_bgm.py VIDEO --bgm MUSIC [--voice VOICE.wav] [--out OUT.mp4]
                            [--below 19 | --bgm-lufs -35] [--trim-end SEC | --no-trim]
                            [--crossfade 3] [--fade-in 1.2] [--fade-out 3.5] [--limit -1.5]

1. Measures the voice (VOICE, or the video's own sound) and the music with
   EBU R128, and sets the music `--below` LU under the voice (19 by
   default: -35 LUFS under a -16 LUFS voice), or at `--bgm-lufs`. One gain
   for the whole video, no ducking: the bed stays as loud everywhere.
2. Cuts the silence at the end of the music (found with silencedetect
   under `--silence-db`, and ending within `--tail-slack` seconds of the
   end), or at `--trim-end` seconds, so the loop has no gap. A soft
   fade-out may need a higher `--silence-db` (-40) and a larger
   `--tail-slack` (1), or the end set by hand with `--trim-end`.
3. Loops it with triangular crossfades as long as the video, fades it in
   and out, mixes it under the voice (a mono voice goes to both channels
   at -3.01 dB, constant power, so its loudness stays the same) and
   catches peaks with a limiter at `--limit` dBTP.
4. Copies the picture untouched (`-c:v copy`), and the chapters and
   metadata; the sound becomes 48 kHz stereo AAC. The input is not changed.

The output defaults to `<video>-bgm.mp4` beside the video. config.toml's
[video] table may set `bgm_below`.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_common import VideoError, load_video_config, loudness, pick, probe, run, stream  # noqa: E402

SR = 48000


def tail_silence(stderr: str, total: float, slack: float = 0.05) -> float | None:
    """Where the silence that runs to the end of the file starts (None: the
    file does not end in silence), from silencedetect's log."""
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", stderr)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", stderr)]
    if not starts:
        return None
    last = max(0.0, starts[-1])
    # silencedetect writes no silence_end when the silence lasts to the end;
    # when it does, that end is the file's end.
    if len(ends) < len(starts) or ends[-1] >= total - slack:
        return last
    return None


def plan_loops(video: float, music: float, crossfade: float) -> tuple[int, float]:
    """How many copies of the music cover the video when each joint
    overlaps by `crossfade` seconds (shortened for very short music)."""
    xf = max(0.0, min(crossfade, music * 0.25))
    if music <= xf:
        raise VideoError(f"音乐只有 {music:.2f} 秒，比交叉淡化还短")
    return max(1, math.ceil((video - xf) / (music - xf))), xf


def mix_graph(n: int, music: float, xf: float, video: float, gain_db: float, fade_in: float, fade_out: float,
              limit_db: float, voice_mono: bool) -> str:
    head = f"[2:a:0]aresample={SR},aformat=channel_layouts=stereo,atrim=0:{music:.3f},asetpts=PTS-STARTPTS"
    f = []
    if n == 1:
        f.append(head + "[bloop]")
    else:
        f.append(head + f",asplit={n}" + "".join(f"[b{i}]" for i in range(n)))
        prev = "[b0]"
        for i in range(1, n):
            nxt = "[bloop]" if i == n - 1 else f"[m{i}]"
            f.append(f"{prev}[b{i}]acrossfade=d={xf:.3f}:c1=tri:c2=tri{nxt}")
            prev = nxt
    f.append(f"[bloop]atrim=0:{video:.6f},asetpts=PTS-STARTPTS,volume={gain_db:.2f}dB,"
             f"afade=t=in:st=0:d={fade_in:.2f},afade=t=out:st={max(0.0, video - fade_out):.3f}:d={fade_out:.2f}[bgm]")
    # Constant power: a mono voice at 0.7071 in each channel keeps its integrated loudness.
    pan = "pan=stereo|c0=0.707107*c0|c1=0.707107*c0" if voice_mono else "aformat=channel_layouts=stereo"
    f.append(f"[1:a:0]aresample={SR},{pan}[vo]")
    f.append(f"[vo][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
             f"alimiter=limit={10 ** (limit_db / 20):.6f}:attack=5:release=50:level=false[aout]")
    return ";".join(f)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("--bgm", type=Path, required=True, help="music file")
    ap.add_argument("--voice", type=Path, help="voice track (default: the video's own sound)")
    ap.add_argument("--out", type=Path)
    level = ap.add_mutually_exclusive_group()
    level.add_argument("--below", type=float, help="music this many LU under the voice (default 19)")
    level.add_argument("--bgm-lufs", type=float, help="music at this integrated loudness instead")
    trim = ap.add_mutually_exclusive_group()
    trim.add_argument("--trim-end", type=float, help="cut the music here (seconds) instead of finding the silence")
    trim.add_argument("--no-trim", action="store_true", help="keep the music's end as it is")
    ap.add_argument("--silence-db", type=float, default=-50.0, help="what counts as silence (default -50 dB)")
    ap.add_argument("--tail-slack", type=float, default=0.05,
                    help="a silence ending this close to the end (s) still counts as the end (default 0.05)")
    ap.add_argument("--crossfade", type=float, default=3.0)
    ap.add_argument("--fade-in", type=float, default=1.2)
    ap.add_argument("--fade-out", type=float, default=3.5)
    ap.add_argument("--limit", type=float, default=-1.5, help="peak ceiling, dBTP")
    ap.add_argument("--config", type=Path)
    args = ap.parse_args(argv)
    try:
        cfg = load_video_config(args.config)
        for p in (args.video, args.bgm, args.voice):
            if p is not None and not p.is_file():
                raise VideoError(f"找不到 {p}")
        out = args.out or args.video.with_name(args.video.stem + "-bgm.mp4")
        if out.resolve() == args.video.resolve():
            raise VideoError("输出不能覆盖输入视频")
        vinfo = probe(args.video)
        if not stream(vinfo, "video"):
            raise VideoError(f"{args.video} 里没有画面")
        video_dur = float(vinfo["format"]["duration"])
        if args.voice:
            voice_src, vs = args.voice, stream(probe(args.voice), "audio")
        else:
            voice_src, vs = args.video, stream(vinfo, "audio")
        if not vs:
            raise VideoError(f"{voice_src} 里没有声音：用 --voice 给口播音轨")
        voice_mono = int(vs.get("channels", 1)) == 1

        music_full = float(probe(args.bgm)["format"]["duration"])
        music, note = music_full, "未裁剪"
        if args.trim_end:
            music, note = min(music_full, args.trim_end), f"裁到 {args.trim_end:.2f} 秒"
        elif not args.no_trim:
            p = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(args.bgm), "-af",
                     f"silencedetect=noise={args.silence_db}dB:d=0.5", "-f", "null", "-"])
            cut = tail_silence(p.stderr, music_full, args.tail_slack)
            if cut is not None and cut > 1.0:
                music, note = cut, f"去掉尾部静音 {music_full - cut:.2f} 秒"
            else:
                note = (f"没找到尾部静音（{args.silence_db:g} dB）：渐弱结尾可放宽 --silence-db/--tail-slack，"
                        f"或用 --trim-end 手动指定")
        n, xf = plan_loops(video_dur, music, args.crossfade)

        voice_l = loudness(voice_src, None if args.voice else "0:a:0")
        music_l = loudness(args.bgm, length=music)
        if not math.isfinite(music_l["lufs"]):
            raise VideoError("音乐是静音")
        if args.bgm_lufs is not None:
            target = args.bgm_lufs
        else:
            if not math.isfinite(voice_l["lufs"]):
                raise VideoError("口播是静音：用 --bgm-lufs 直接给音乐响度")
            target = voice_l["lufs"] - float(pick(args.below, cfg, "bgm_below", 19.0))
        gain = target - music_l["lufs"]

        graph = mix_graph(n, music, xf, video_dur, gain, args.fade_in, args.fade_out, args.limit, voice_mono)
        out.parent.mkdir(parents=True, exist_ok=True)
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(args.video),
             "-i", str(args.voice or args.video), "-i", str(args.bgm), "-filter_complex", graph,
             "-map", "0:v:0", "-map", "[aout]", "-map_metadata", "0", "-map_chapters", "0",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-ac", "2",
             "-movflags", "+faststart", str(out)])
        final = loudness(out)
        print(f"口播 {voice_l['lufs']:.1f} LUFS；音乐 {music_l['lufs']:.1f} → {target:.1f} LUFS"
              f"（{gain:+.2f} dB，{note}，循环 {n} 次，交叉淡化 {xf:.1f} 秒）\n"
              f"成片 {final['lufs']:.1f} LUFS，峰值 {final.get('tp', float('nan')):.1f} dBTP：{out}")
    except VideoError as e:
        print(f"video_bgm: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
