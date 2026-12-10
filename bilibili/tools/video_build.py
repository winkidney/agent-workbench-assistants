#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "pillow"]
# ///
"""Cut a narrated video from a timeline and a list of voice lines.

  uv run tools/video_build.py TIMELINE.json NARRATION.json [--out DIR] [--no-punct]
                              [--recomposite | --force] [--dry-run]

NARRATION.json: the voice lines, recorded or synthesised beforehand (any
format ffmpeg reads; paths relative to the file). `duration` is measured
when left out; `text` is what the subtitles show.

  [{"id": "l1", "text": "大家好，今天……", "wav": "audio/l1.wav"}, …]

TIMELINE.json: chapters of shots. A shot shows a source (video or image,
paths relative to the file) while its lines play; it lasts
pre + lines + gaps + post, or `hold` seconds when that is longer.

  {"name": "ep01", "size": [1920, 1080], "fps": 60, "title": "…",
   "timing": {"pre": 0.2, "gap": 0.28, "post": 0.35},
   "style": {"bar": {"accent": "#f0c26c"}, "subtitle": {"font": "…", "size": 44}},
   "chapters": [
     {"id": "c1", "short": "开场", "title": "开场与演示", "shots": [
       {"id": "s1", "src": "cap/demo.mp4", "t0": 0, "t1": 18, "mode": "fit",
        "zoom": [1.3, 0.5, 0.45], "lines": ["l1", "l2"], "post": 0.5},
       {"id": "s2", "clips": [{"src": "cap/a.mp4", "t0": 2, "t1": 5, "weight": 2, "mode": "exact_fit"},
                              {"src": "cap/b.png", "weight": 1}], "lines": ["l3"]},
       {"id": "later", "src": "gfx/minutes-later.mp4", "hold": 1.6, "lines": []}]}]}

Modes: fit (natural speed, slowed down to `min_rate` 0.72 when the lines
are longer, then holds the last frame), exact_fit (stretched to fill the
shot exactly), loop, hold (natural speed, then holds). zoom = [scale,
centre x, centre y] crops into the source (0–1 of its size). `clips`
splits a shot between several sources by `weight`.

What it writes in --out (default: `out_dir` in config.toml's [video], or
build/ beside the timeline):

- `<name>-voice-48k.wav`: the voice track, 48 kHz mono, two-pass loudnorm to
  -16 LUFS (true peak -1.5 dBTP), exactly as long as the video;
- `subtitles.ass` / `.srt` (rows broken at pauses, two rows per cue;
  `--no-punct` replaces punctuation by spaces, keeping the dots and dashes
  of domains, file names and version numbers), `chapters.txt` (for the
  description), `chapters.ffmeta`, `timeline.resolved.json`;
- `chunks/<chapter>.mp4`, one per chapter, rendered again only when its
  shots changed (`--force`: all of them);
- `<name>-voice.mp4`: chunks + a pixel chapter progress bar along the bottom
  + burned-in subtitles + the voice track, with chapters. No music: add it
  with video_bgm.py.

`--recomposite` re-uses every chunk as it is (it stops if a chapter's
length changed) and only redoes the subtitles, the bar and the final mix:
for a subtitle or bar change. `--dry-run` writes the timeline, subtitles
and chapters only.

The bar's chapter names are drawn with a pixel font at its native size,
enlarged by a whole number (`--pixel-font`, `pixel_font` in config.toml);
a character the font lacks stops the build. Without one, the bar has no
names. Subtitles use an installed font by name (`subtitle_font`,
`--fonts-dir` for a folder of fonts).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_common import (VideoError, count_frames, expand, load_font, load_video_config, missing_glyphs,  # noqa: E402
                          pick, pixel_mask, probe, run, stream, strip_punct, width_units, wrap)

SR = 48000
LOUDNORM = "I={i}:TP={tp}:LRA=11"
MODES = ("fit", "exact_fit", "loop", "hold")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
BAR_COLORS = {  # dark teal with a gold accent; "style": {"bar": {...}} overrides any of them
    "bg": "#0b1c26f0", "seg": "#122c38", "active": "#204858", "track": "#24414b",
    "label": "#98b4b6", "label_active": "#f5f4e8", "accent": "#f0c26c", "edge": "#1c3540",
}


def q(t: float) -> float:
    return round(t, 4)


def rgba(value: str) -> tuple[int, int, int, int]:
    s = value.lstrip("#")
    if len(s) not in (6, 8):
        raise VideoError(f"颜色要写成 #RRGGBB 或 #RRGGBBAA：{value}")
    parts = [int(s[i:i + 2], 16) for i in range(0, len(s), 2)]
    return tuple(parts + [255] * (4 - len(parts)))


def key_of(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def file_stamp(p: Path) -> list:
    st = p.stat()
    return [str(p), st.st_size, int(st.st_mtime)]


# --- inputs ---------------------------------------------------------------

def load_narration(path: Path, measure=None) -> dict[str, dict]:
    """Lines by id, wav paths made absolute, durations measured when missing."""
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("lines", []) if isinstance(data, dict) else data
    measure = measure or (lambda p: float(probe(p)["format"]["duration"]))
    out = {}
    for ln in items:
        if "id" not in ln or "wav" not in ln:
            raise VideoError(f"口播条目缺 id 或 wav：{ln}")
        wav = (path.parent / expand(ln["wav"])).resolve()
        if not wav.is_file():
            raise VideoError(f"找不到口播音频 {wav}（{ln['id']}）")
        d = ln.get("duration")
        out[ln["id"]] = {"text": ln.get("text", ""), "wav": str(wav), "duration": float(d if d is not None else measure(wav))}
    return out


def resolve(spec: dict, lines: dict[str, dict], base: Path) -> dict:
    """The timeline with every shot placed: start, duration and frame count
    (whole frames), and each line's start and end inside its shot."""
    fps = int(spec.get("fps", 60))
    timing = {"pre": 0.2, "gap": 0.28, "post": 0.35, **spec.get("timing", {})}

    def src(p):
        return str((base / expand(p)).resolve()) if p not in (None, "") else None

    chapters, t_global, used = [], 0.0, set()
    for ci, ch in enumerate(spec.get("chapters", [])):
        cid = str(ch.get("id") or f"c{ci + 1}")
        shots, t_ch = [], 0.0
        for si, sd in enumerate(ch.get("shots", [])):
            sid = str(sd.get("id") or f"{cid}s{si + 1}")
            pre, gap, post = (float(sd.get(k, timing[k])) for k in ("pre", "gap", "post"))
            t, placed = pre, []
            for lid in sd.get("lines", []):
                if lid not in lines:
                    raise VideoError(f"镜头 {sid} 用了口播清单里没有的 {lid}")
                used.add(lid)
                ln = lines[lid]
                placed.append({"id": lid, "text": ln["text"], "wav": ln["wav"],
                               "start": q(t), "end": q(t + ln["duration"])})
                t = q(t + ln["duration"] + gap)
            content = (t - gap + post) if placed else 0.0
            dur = max(content, float(sd.get("hold", 0.0)))
            frames = math.ceil(dur * fps - 1e-6)
            if frames <= 0:
                raise VideoError(f"镜头 {sid} 没有口播也没有 hold，时长为 0")
            mode = sd.get("mode", "fit")
            clips = sd.get("clips") or [{k: sd.get(k) for k in ("src", "t0", "t1", "mode", "zoom", "min_rate")}]
            norm = []
            for c in clips:
                m = c.get("mode") or mode
                if m not in MODES:
                    raise VideoError(f"镜头 {sid} 的 mode 不认识：{m}（可选 {', '.join(MODES)}）")
                if not c.get("src"):
                    raise VideoError(f"镜头 {sid} 没有 src")
                zoom = c.get("zoom") or sd.get("zoom") or [1.0, 0.5, 0.5]
                norm.append({"src": src(c["src"]), "t0": float(c.get("t0") or 0.0),
                             "t1": None if c.get("t1") is None else float(c["t1"]), "mode": m,
                             "zoom": [float(z) for z in zoom], "weight": max(0.01, float(c.get("weight", 1.0))),
                             "min_rate": float(c.get("min_rate") or sd.get("min_rate") or 0.72)})
            shots.append({"id": sid, "start": q(t_ch), "duration": q(frames / fps), "frames": frames,
                          "clips": norm, "lines": placed})
            t_ch = q(t_ch + frames / fps)
        if not shots:
            raise VideoError(f"章节 {cid} 没有镜头")
        chapters.append({"id": cid, "short": ch.get("short", ch.get("title", cid)), "title": ch.get("title", cid),
                         "start": q(t_global), "duration": t_ch, "frames": sum(s["frames"] for s in shots),
                         "shots": shots})
        t_global = q(t_global + t_ch)
    if not chapters:
        raise VideoError("时间线里没有章节")
    size = [int(v) for v in spec.get("size", [1920, 1080])]
    total_frames = sum(c["frames"] for c in chapters)
    return {"name": spec.get("name", "video"), "title": spec.get("title", ""), "fps": fps, "size": size,
            "total": q(total_frames / fps), "total_frames": total_frames, "chapters": chapters,
            "unused_lines": sorted(set(lines) - used)}


def split_frames(total: int, weights: list[float]) -> list[int]:
    """Frames for each clip in proportion to its weight; the last takes the rest."""
    out, left, tw = [], total, sum(weights)
    for i, w in enumerate(weights):
        n = left if i == len(weights) - 1 else min(left, max(1, round(total * w / tw)))
        out.append(n)
        left -= n
    return out


# --- subtitles and chapters -----------------------------------------------

def make_cues(tl: dict, max_units: float, no_punct: bool, rows_per_cue: int = 2) -> list[dict]:
    """Subtitle cues: each line wrapped into rows and split into cues of
    rows_per_cue rows, timed in proportion to their length."""
    cues = []
    for c in tl["chapters"]:
        for s in c["shots"]:
            for ln in s["lines"]:
                text = strip_punct(ln["text"]) if no_punct else " ".join(ln["text"].split())
                if not text:
                    continue
                t0, t1 = c["start"] + s["start"] + ln["start"], c["start"] + s["start"] + ln["end"]
                rows = wrap(text, max_units)
                groups = [rows[i:i + rows_per_cue] for i in range(0, len(rows), rows_per_cue)]
                weights = [max(1.0, sum(width_units(r) for r in g)) for g in groups]
                cur = t0
                for gi, (g, w) in enumerate(zip(groups, weights)):
                    nxt = t1 if gi == len(groups) - 1 else cur + (t1 - t0) * w / sum(weights)
                    cues.append({"start": cur, "end": nxt, "rows": g})
                    cur = nxt
    cues.sort(key=lambda x: x["start"])
    for i, cue in enumerate(cues):  # linger a little, never into the next cue
        limit = cues[i + 1]["start"] - 0.04 if i + 1 < len(cues) else tl["total"] - 0.05
        cue["end"] = max(cue["start"] + 0.1, min(cue["end"] + 0.14, limit))
    return cues


def ass_time(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def stamp(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def ass_escape(row: str) -> str:
    # Braces open override blocks and a backslash starts a tag in ASS.
    return row.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def write_subtitles(tl: dict, cues: list[dict], out: Path, sub: dict) -> dict[str, Path]:
    w, h = tl["size"]
    style = (f"Style: Bottom,{sub['font']},{sub['size']},&H00FFFFFF,&H00FFFFFF,&H00201812,&H96000000,"
             f"-1,0,0,0,100,100,0,0,1,{sub['outline']},{sub['shadow']},2,{sub['margin_lr']},{sub['margin_lr']},"
             f"{sub['margin_v']},1")
    ass = [f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\n"
           f"ScaledBorderAndShadow: yes\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, "
           f"SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
           f"Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
           f"{style}\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"]
    srt = []
    for i, cue in enumerate(cues, 1):
        ass.append(f"Dialogue: 0,{ass_time(cue['start'])},{ass_time(cue['end'])},Bottom,,0,0,0,,"
                   + "\\N".join(ass_escape(r) for r in cue["rows"]) + "\n")
        srt.append(f"{i}\n{srt_time(cue['start'])} --> {srt_time(cue['end'])}\n" + "\n".join(cue["rows"]) + "\n")
    paths = {k: out / n for k, n in (("ass", "subtitles.ass"), ("srt", "subtitles.srt"),
                                      ("chapters", "chapters.txt"), ("ffmeta", "chapters.ffmeta"))}
    paths["ass"].write_text("".join(ass), encoding="utf-8")
    paths["srt"].write_text("\n".join(srt), encoding="utf-8")
    paths["chapters"].write_text("".join(f"{stamp(c['start'])} {c['title']}\n" for c in tl["chapters"]), encoding="utf-8")

    def meta(v: str) -> str:
        return "".join("\\" + ch if ch in "=;#\\\n" else ch for ch in v)
    lines = [";FFMETADATA1"] + ([f"title={meta(tl['title'])}"] if tl["title"] else [])
    for c in tl["chapters"]:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(c['start'] * 1000)}",
                  f"END={round((c['start'] + c['duration']) * 1000)}", f"title={meta(c['title'])}"]
    paths["ffmeta"].write_text("\n".join(lines) + "\n", encoding="utf-8")
    return paths


# --- the voice track ------------------------------------------------------

def read_pcm(path: str) -> bytes:
    return run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
               text=False).stdout


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm)


def mix_voice(tl: dict, dst: Path, lufs: float, tp: float) -> str:
    """Every line at its place on one 48 kHz mono track, then a two-pass
    loudnorm, padded or cut to exactly the video's length."""
    import numpy as np
    n = round(tl["total_frames"] / tl["fps"] * SR)
    mix = np.zeros(n, dtype=np.int32)
    for c in tl["chapters"]:
        for s in c["shots"]:
            for ln in s["lines"]:
                off = round((c["start"] + s["start"] + ln["start"]) * SR)
                pcm = np.frombuffer(read_pcm(ln["wav"]), dtype=np.int16).astype(np.int32)
                end = min(n, off + len(pcm))
                if end > off:
                    mix[off:end] += pcm[:end - off]
    raw = dst.with_name(dst.stem + ".raw.wav")
    write_wav(raw, np.clip(mix, -32768, 32767).astype(np.int16).tobytes())
    target = LOUDNORM.format(i=lufs, tp=tp)
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(raw), "-af", f"loudnorm={target}:print_format=json",
             "-f", "null", "-"])
    m = json.loads(p.stderr[p.stderr.rfind("{"):p.stderr.rfind("}") + 1])
    if m["input_i"] in ("-inf", "inf") or float(m["input_i"]) < -70:
        raw.replace(dst)  # silence: nothing to normalise
        return "口播音轨是静音"
    flt = (f"loudnorm={target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
           f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,"
           f"aresample={SR},apad=whole_len={n},atrim=end_sample={n}")
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw), "-af", flt,
         "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le", str(dst)])
    raw.unlink(missing_ok=True)
    return f"口播音轨 {float(m['input_i']):.1f} → {lufs:g} LUFS，{n / SR:.3f} 秒"


# --- the chapter progress bar ---------------------------------------------

def build_bar(tl: dict, out: Path, colors: dict, bar_h: int, font, native: int) -> tuple[Path, Path, list]:
    """A segmented bar, one segment per chapter, its name in pixel type;
    a highlighted copy of each segment for while it plays, and a thin
    strip that fills from left to right with the playhead."""
    from PIL import Image, ImageDraw
    out.mkdir(parents=True, exist_ok=True)
    w = tl["size"][0]
    col = {k: rgba(v) for k, v in colors.items()}
    strip = max(2, round(bar_h * 5 / 44))
    factor = max(1, (bar_h - strip - 4) // (native + 4)) if font else 1
    segs = [(c, round(w * c["start"] / tl["total"]), round(w * (c["start"] + c["duration"]) / tl["total"]))
            for c in tl["chapters"]]

    def seg(im, c, x0, x1, active):
        d = ImageDraw.Draw(im)
        d.rectangle((x0 + 1, strip, x1 - 2, bar_h - 1), fill=col["active" if active else "seg"])
        if active:
            d.rectangle((x0 + 1, bar_h - max(2, strip - 1), x1 - 2, bar_h - 1), fill=col["accent"])
        if font is not None and c["short"]:
            m = pixel_mask(font, c["short"], factor)
            if m.width <= x1 - x0 - 8:
                y = strip + (bar_h - strip - m.height) // 2
                im.paste(col["label_active" if active else "label"], (x0 + (x1 - x0 - m.width) // 2, y), m)

    base = Image.new("RGBA", (w, bar_h), col["bg"])
    ImageDraw.Draw(base).rectangle((0, 0, w - 1, strip - 1), fill=col["track"])
    for c, x0, x1 in segs:
        seg(base, c, x0, x1, False)
        if x0 > 0:
            ImageDraw.Draw(base).rectangle((x0 - 1, 0, x0, bar_h - 1), fill=col["edge"])
    base_p = out / "base.png"
    base.save(base_p)
    actives = []
    for c, x0, x1 in segs:
        im = Image.new("RGBA", (w, bar_h), (0, 0, 0, 0))
        seg(im, c, x0, x1, True)
        p = out / f"active-{c['id']}.png"
        im.save(p)
        actives.append((p, c["start"], c["start"] + c["duration"]))
    fill_p = out / "fill.png"
    Image.new("RGBA", (w, strip), col["accent"]).save(fill_p)
    return base_p, fill_p, actives


# --- rendering ------------------------------------------------------------

def clip_inputs(clip: dict, frames: int, fps: int, size: list[int], idx: int, tmp: Path, info) -> tuple[list[str], str]:
    """ffmpeg input options and the filter chain giving exactly `frames`
    frames of this clip at the output size and rate."""
    w, h = size
    src = Path(clip["src"])
    if not src.is_file():
        raise VideoError(f"找不到素材 {src}")
    out_dur = frames / fps
    image = src.suffix.lower() in IMAGE_EXT
    if image:
        args, speed = ["-loop", "1", "-framerate", str(fps), "-t", f"{out_dur + 1:.3f}", "-i", str(src)], 1.0
        sw, sh = info(src)
    else:
        sw, sh, full = info(src)
        t0 = clip["t0"]
        t1 = full if clip["t1"] is None else min(clip["t1"], full)
        span = max(1.0 / fps, t1 - t0)
        mode = clip["mode"]
        if mode == "loop":
            # The source's size and time are in the name, so a file replaced in place is cut again.
            piece = tmp / f"loop-{key_of({**clip, 'file': file_stamp(src)})}.mp4"
            if not piece.is_file():
                run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{span:.3f}",
                     "-i", str(src), "-an", "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", str(piece)])
            args, speed = ["-stream_loop", "-1", "-i", str(piece)], 1.0
        else:
            args = ["-ss", f"{t0:.3f}", "-t", f"{span:.3f}", "-i", str(src)]
            speed = {"fit": max(clip["min_rate"], min(1.0, span / out_dur)), "exact_fit": span / out_dur,
                     "hold": 1.0}[mode]
    chain = [f"setpts=(PTS-STARTPTS)/{speed:.6f}", f"fps={fps}"]
    s, cx, cy = clip["zoom"]
    if abs(s - 1.0) > 1e-4:
        cw, ch = max(2, round(sw / s)), max(2, round(sh / s))
        x0 = max(0, min(sw - cw, round(cx * sw - cw / 2)))
        y0 = max(0, min(sh - ch, round(cy * sh - ch / 2)))
        chain.append(f"crop={cw}:{ch}:{x0}:{y0}")
    chain += [f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bicubic",
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black", "setsar=1", "format=yuv420p",
              "tpad=stop_mode=clone:stop=-1", f"trim=end_frame={frames}", "setpts=PTS-STARTPTS"]
    return args, f"[{idx}:v]" + ",".join(chain) + f"[v{idx}]"


def media_info():
    cache: dict = {}

    def info(p: Path):
        if p not in cache:
            d = probe(p)
            v = stream(d, "video")
            if not v:
                raise VideoError(f"{p} 里没有画面")
            dims = (int(v["width"]), int(v["height"]))
            cache[p] = dims if p.suffix.lower() in IMAGE_EXT else dims + (float(d["format"].get("duration") or 0),)
        return cache[p]
    return info


def render_chapter(ch: dict, dst: Path, tl: dict, crf: int, tmp: Path, info) -> None:
    inputs, chains, labels = [], [], []
    for s in ch["shots"]:
        for clip, n in zip(s["clips"], split_frames(s["frames"], [c["weight"] for c in s["clips"]])):
            if n <= 0:
                continue
            idx = len(labels)
            a, chain = clip_inputs(clip, n, tl["fps"], tl["size"], idx, tmp, info)
            inputs += a
            chains.append(chain)
            labels.append(f"[v{idx}]")
    graph = ";".join(chains) + ";" + "".join(labels) + f"concat=n={len(labels)}:v=1:a=0[out]"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[out]",
         "-frames:v", str(ch["frames"]), "-r", str(tl["fps"]), "-c:v", "libx264", "-preset", "fast",
         "-crf", str(crf), "-pix_fmt", "yuv420p", "-an", str(dst)])
    got = count_frames(dst)
    if got != ch["frames"]:
        raise VideoError(f"章节 {ch['id']} 渲染出 {got} 帧，应为 {ch['frames']}")


def filter_path(p: Path) -> str:
    return str(p).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def composite(tl: dict, chunks: list[Path], voice: Path, subs: dict, bar, out_mp4: Path, crf: int,
              fonts_dir: Path | None, bar_h: int) -> None:
    lst = out_mp4.parent / "chunks" / "chunks.txt"
    lst.write_text("".join("file '" + str(p).replace("'", r"'\''") + "'\n" for p in chunks), encoding="utf-8")
    inputs, graph, cur = [], [], "[0:v]"
    if bar:
        base, fill, actives = bar
        inputs += ["-i", str(base), "-i", str(fill)]
        graph.append(f"{cur}[3:v]overlay=0:H-{bar_h}[b0]")
        for i, (png, start, end) in enumerate(actives):
            inputs += ["-i", str(png)]
            graph.append(f"[b{i}][{5 + i}:v]overlay=0:H-{bar_h}:enable='between(t,{start:.3f},{end:.3f})'[b{i + 1}]")
        n = len(actives)
        graph.append(f"[b{n}][4:v]overlay=x='W*t/{tl['total']:.4f}-W':y=H-{bar_h}[bar]")
        cur = "[bar]"
    ass = f"ass=filename='{filter_path(subs['ass'])}'" + (f":fontsdir='{filter_path(fonts_dir)}'" if fonts_dir else "")
    graph.append(f"{cur}{ass}[vout]")
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
         "-i", str(voice), "-i", str(subs["ffmeta"]), *inputs, "-filter_complex", ";".join(graph),
         "-map", "[vout]", "-map", "1:a", "-map_metadata", "2", "-map_chapters", "2",
         "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-profile:v", "high", "-pix_fmt", "yuv420p",
         "-r", str(tl["fps"]), "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-ac", "1",
         "-movflags", "+faststart", str(out_mp4)])


def chapter_key(ch: dict, tl: dict, crf: int) -> str:
    srcs = sorted({c["src"] for s in ch["shots"] for c in s["clips"]})
    return key_of({"shots": [{k: s[k] for k in ("frames", "clips")} for s in ch["shots"]], "size": tl["size"],
                   "fps": tl["fps"], "crf": crf, "files": [file_stamp(Path(p)) for p in srcs if Path(p).is_file()]})


# --- main -----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("timeline", type=Path)
    ap.add_argument("narration", type=Path)
    ap.add_argument("--out", type=Path, help="output folder")
    ap.add_argument("--name", help="file name prefix (default: the timeline's name)")
    ap.add_argument("--no-punct", action="store_true", default=None, help="subtitles without punctuation")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--recomposite", action="store_true", help="re-use the rendered chapters as they are")
    mode.add_argument("--force", action="store_true", help="render every chapter again")
    mode.add_argument("--dry-run", action="store_true", help="timeline, subtitles and chapters only")
    ap.add_argument("--pixel-font", help="pixel font (TTF/OTF) for the chapter names on the bar")
    ap.add_argument("--pixel-font-size", type=int, help="its native pixel size (default 12)")
    ap.add_argument("--no-bar", action="store_true", help="no chapter progress bar")
    ap.add_argument("--subtitle-font", help="installed font name for subtitles")
    ap.add_argument("--fonts-dir", help="folder of fonts for the subtitles")
    ap.add_argument("--lufs", type=float, help="voice loudness target (default -16)")
    ap.add_argument("--crf", type=int, help="final x264 quality (default 17; chapters use crf-5)")
    ap.add_argument("--config", type=Path, help="config.toml to read [video] from")
    args = ap.parse_args(argv)
    try:
        cfg = load_video_config(args.config)
        spec = json.loads(args.timeline.read_text(encoding="utf-8"))
        tl = resolve(spec, load_narration(args.narration), args.timeline.parent.resolve())
        name = args.name or tl["name"]
        out = (args.out or expand(cfg.get("out_dir")) or args.timeline.parent / "build").resolve()
        out.mkdir(parents=True, exist_ok=True)
        w, h = tl["size"]
        k = min(w, h) / 1080
        st = spec.get("style", {})
        bar_h = 0 if (args.no_bar or st.get("bar") is False) else int((st.get("bar") or {}).get("height") or round(44 * k))
        sub_st = st.get("subtitle", {})
        size = int(sub_st.get("size") or round(44 * k))
        sub = {"font": pick(args.subtitle_font, cfg, "subtitle_font", sub_st.get("font") or "Noto Sans CJK SC"),
               "size": size, "outline": round(3.6 * size / 44, 1), "shadow": round(1.6 * size / 44, 1),
               "margin_lr": round(120 * k), "margin_v": bar_h + round(34 * k)}
        max_units = float(sub_st.get("max_units") or 22.5 * (w / 1920) * 44 / size)
        no_punct = bool(pick(args.no_punct, cfg, "no_punct", False))

        (out / "timeline.resolved.json").write_text(json.dumps(tl, ensure_ascii=False, indent=1), encoding="utf-8")
        subs = write_subtitles(tl, make_cues(tl, max_units, no_punct), out, sub)
        print(f"时间线 {tl['total']:.2f} 秒（{tl['total_frames']} 帧 @ {tl['fps']} fps），{len(tl['chapters'])} 章：")
        for c in tl["chapters"]:
            print(f"  {stamp(c['start'])} {c['id']} {c['title']}（{c['duration']:.2f} 秒）")
        if tl["unused_lines"]:
            print(f"口播清单里没用上的：{', '.join(tl['unused_lines'])}")
        if args.dry_run:
            print(f"只写了时间线和字幕：{out}")
            return 0

        lufs = float(pick(args.lufs, cfg, "loudness", -16.0))
        crf = int(pick(args.crf, cfg, "crf", 17))
        voice = out / f"{name}-voice-48k.wav"
        chunk_dir = out / "chunks"
        chunk_dir.mkdir(exist_ok=True)
        manifest_p = chunk_dir / "manifest.json"
        manifest = json.loads(manifest_p.read_text(encoding="utf-8")) if manifest_p.is_file() else {}

        voice_key = key_of({"lines": [[ln["start"] + s["start"] + c["start"], file_stamp(Path(ln["wav"]))]
                                      for c in tl["chapters"] for s in c["shots"] for ln in s["lines"]],
                            "frames": tl["total_frames"], "fps": tl["fps"], "lufs": lufs})
        if voice.is_file() and manifest.get("voice") == voice_key:
            print("口播音轨没变，沿用")
        else:
            print(mix_voice(tl, voice, lufs, -1.5))
            manifest["voice"] = voice_key

        bar = None
        if bar_h:
            font_path = expand(pick(args.pixel_font, cfg, "pixel_font"))
            native = int(pick(args.pixel_font_size, cfg, "pixel_font_size", 12))
            font = load_font(font_path, native) if font_path else None
            if font is None:
                print("没有像素字体（--pixel-font 或 config.toml 的 pixel_font）：进度条不写章节名")
            else:
                miss = missing_glyphs(font, [c["short"] for c in tl["chapters"]])
                if miss:
                    raise VideoError(f"像素字体缺字：{''.join(miss)}（改章节短名或换字体）")
            colors = {**BAR_COLORS, **{k2: v for k2, v in (st.get("bar") or {}).items() if k2 in BAR_COLORS}}
            bar = build_bar(tl, out / "bar", colors, bar_h, font, native)

        chunks, info, stale = [], media_info(), []
        for c in tl["chapters"]:
            p = chunk_dir / f"{c['id']}.mp4"
            chunks.append(p)
            ck = chapter_key(c, tl, max(0, crf - 5))
            prev = manifest.get("chapters", {}).get(c["id"], {})
            if args.recomposite:
                if not p.is_file() or prev.get("frames") != c["frames"]:
                    stale.append(c["id"])
                continue
            if not args.force and p.is_file() and prev.get("key") == ck:
                print(f"{c['id']} 没变，沿用")
                continue
            print(f"渲染 {c['id']}「{c['short']}」{c['duration']:.2f} 秒 / {c['frames']} 帧…", flush=True)
            render_chapter(c, p, tl, max(0, crf - 5), chunk_dir, info)
            manifest.setdefault("chapters", {})[c["id"]] = {"key": ck, "frames": c["frames"]}
            manifest_p.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        if stale:
            raise VideoError(f"--recomposite 不能用：这些章节没渲染过或时长变了：{', '.join(stale)}（去掉 --recomposite 重渲）")
        manifest_p.write_text(json.dumps(manifest, indent=1), encoding="utf-8")

        out_mp4 = out / f"{name}-voice.mp4"
        print("合成成片…", flush=True)
        composite(tl, chunks, voice, subs, bar, out_mp4, crf, expand(pick(args.fonts_dir, cfg, "fonts_dir")), bar_h)
        print(f"完成：{out_mp4}\n口播音轨：{voice}\n字幕：{subs['srt']}\n章节（可贴进简介）：{subs['chapters']}")
    except (VideoError, json.JSONDecodeError, OSError) as e:
        print(f"video_build: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
