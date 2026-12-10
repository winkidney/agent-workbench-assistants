---
name: video-editing
description: 剪辑一期口播视频：用 tools/video_build.py 按时间线和口播清单拼出成片（48 kHz -16 LUFS 口播、断行字幕、像素章节进度条），video_bgm.py 垫低音量 BGM，video_qr.py 做可解码的二维码，video_gfx.py 做转场卡、封面和像素字体检查，video_verify.py 一条命令校验。用户要剪辑、出片、加 BGM、做二维码或封面、改字幕后重新合成、投稿前检查成片时使用。
---

# 剪辑一期口播视频

这些脚本把"录屏或图片 + 一句句口播"剪成可以投稿的成片。它们只读素材、只写输出目录，不改用户的原始文件。用户的素材、口播录音和成片放在用户自己的视频工程目录里，不放进这个助手的文件夹，也不提交到 git。

## 前置条件

- `ffmpeg` 和 `ffprobe`（ffmpeg 要带 libass，用来烧字幕：`ffmpeg -filters | grep ass`）、`uv`。
- 像素字体（可选）：进度条章节名、封面和转场卡用。路径写在 `config.toml` 的 `[video] pixel_font`，或每次用 `--pixel-font` / `--font` 给。没有像素字体时，进度条不写章节名，封面和转场卡只能用 ASCII。
- 字幕字体：系统里装好的字体名（`subtitle_font`，默认 `Noto Sans CJK SC`），或 `--fonts-dir` 给字体文件夹。
- OpenCV 只在解码二维码时用到，脚本会自己经 `uv run --with opencv-python-headless` 临时装入；第一次要联网下载。

`config.toml` 会同步到用户的每台电脑：路径要在每台电脑上都一样，不一样的就每次用命令行参数给。

## 一期视频的流程

1. **口播清单** `narration.json`：每句一个条目，`id`、`text`（字幕显示的文字）、`wav`（这句的录音）。录音是用户自己录的，或用户自己的 TTS、声音克隆工具生成的；用哪个工具、参考音频在哪，问用户，记在 `AGENTS.local.md`，不写进定义。`duration` 可以不填，脚本会量。
2. **素材**：录屏片段、截图、图形。需要时：
   - 转场卡：`uv run tools/video_gfx.py card --out gfx/later.mp4 --text "数分钟后……" --sub "实测约 5 分钟"`。
   - 二维码：`uv run tools/video_qr.py <链接> --out gfx/qr.png --fit 420`（自动解码校验；放进结尾画面）。
   - 像素素材放大：`uv run tools/video_gfx.py upscale in.png out.png --factor 4`（只接受整数倍）。
3. **时间线** `timeline.json`：章节 → 镜头，格式见下文。先查像素字体缺字：`uv run tools/video_gfx.py audit --file timeline.json`；再 `uv run tools/video_build.py timeline.json narration.json --dry-run` 看每章时长和字幕断行。
4. **出片**：`uv run tools/video_build.py timeline.json narration.json [--no-punct]`。输出在 `--out`（默认时间线旁边的 `build/`）：
   - `<name>-voice.mp4`：无 BGM 的成片（画面 + 进度条 + 烧录字幕 + 口播，带章节）；
   - `<name>-voice-48k.wav`：口播音轨，48 kHz 单声道，两遍 loudnorm 到 -16 LUFS（真峰值 -1.5 dBTP），长度和画面逐帧对齐；
   - `subtitles.srt` / `.ass`、`chapters.txt`（可直接贴进简介的时间轴）、`timeline.resolved.json`。
5. **改了以后**：
   - 只改字幕文字、章节短名或进度条配色：`--recomposite`，不重渲各章，只重新合成（章节时长变了它会停下并说明）。
   - 改了某个镜头：直接再跑一遍，只重渲变了的章节（`--force` 全部重渲）。
6. **BGM**：`uv run tools/video_bgm.py build/<name>-voice.mp4 --bgm music.mp3 --voice build/<name>-voice-48k.wav`。默认比口播低 19 LU（-16 → -35 LUFS），整片恒定音量、不闪避；自动去掉音乐尾部静音（-50 dB 以下、一直持续到结尾的部分），交叉淡化循环；画面 `-c:v copy` 原样保留。输出 `<视频>-bgm.mp4`。音乐的版权和授权问用户，写进简介的素材来源。
7. **校验**：`uv run tools/video_verify.py build/<name>-voice-bgm.mp4 --timeline build/timeline.resolved.json --channels 2 --subs build/subtitles.srt --no-punct --qr=-3=<链接> --frames 5,60,120 --black`。全部 PASS 才算通过；截图（`<视频>-verify/`）给用户看。
8. **封面**：`uv run tools/video_gfx.py cover --out cover.png --title "3–8 字结论" --sub "补充一句" --badge "P3" --bg 关键帧.png`，生成 16:9 和 4:3 两张和一张 320×180 小图；按 `bilibili-copywriting` 的封面要求判断，小图上看不清就删字。
9. 交给投稿流程（`AGENTS.md` 的 Upload）。

校验通过不等于用户看过：成片和封面都要用户自己看过、点头，才进入投稿。报告时分开说"脚本校验结果"和"用户目视确认"。

## 时间线格式

```json
{"name": "ep01", "title": "成片标题（写进元数据）", "size": [1920, 1080], "fps": 60,
 "timing": {"pre": 0.2, "gap": 0.28, "post": 0.35},
 "style": {"bar": {"accent": "#f0c26c", "height": 44}, "subtitle": {"font": "Noto Sans CJK SC", "size": 44}},
 "chapters": [
   {"id": "c1", "short": "开场", "title": "开场与演示", "shots": [
     {"id": "s1", "src": "cap/demo.mp4", "t0": 0, "t1": 18, "mode": "fit", "zoom": [1.3, 0.5, 0.45],
      "lines": ["l1", "l2"], "post": 0.5},
     {"id": "s2", "lines": ["l3"], "clips": [
       {"src": "cap/a.mp4", "t0": 2, "t1": 5, "weight": 2, "mode": "exact_fit", "zoom": [2.2, 0.32, 0.23]},
       {"src": "cap/a.mp4", "t0": 30, "t1": 33, "weight": 1}]},
     {"id": "later", "src": "gfx/later.mp4", "hold": 1.6, "lines": []}]}]}
```

| 字段 | 含义 |
| --- | --- |
| `short` / `title` | 进度条上的章节短名 / 章节标题（`chapters.txt` 和视频章节）。短名要短，放不下就不显示 |
| `src`、`t0`、`t1` | 素材（视频或图片，相对时间线文件）和取用区间（秒）；`t1` 省略表示到结尾 |
| `lines` | 这个镜头里依次播放的口播 id |
| `pre` / `gap` / `post` | 第一句前、句与句之间、最后一句后的留白（秒），默认取 `timing` |
| `hold` | 镜头至少持续多久；没有口播的镜头（转场卡、结尾）靠它定时长 |
| `zoom` | `[倍数, 中心 x, 中心 y]`，中心是素材宽高的 0–1 比例；用来放大界面细节 |
| `clips` | 一个镜头分给几段素材，按 `weight` 分配时长 |
| `min_rate` | `fit` 模式最慢放到多少倍速，默认 0.72 |

镜头时长 = `pre` + 各句时长 + `gap` + `post`，或 `hold`（取大的），再向上取整到整帧。素材和画面比例不同时加黑边，不拉伸。

| `mode` | 素材比镜头短或长时 |
| --- | --- |
| `fit`（默认） | 正常速度播放；口播更长时最慢放到 `min_rate` 倍速，再不够就停在最后一帧 |
| `exact_fit` | 拉伸或压缩到正好填满镜头（适合操作录屏要和口播同步结束） |
| `loop` | 循环播放（适合待机动画、加载画面） |
| `hold` | 正常速度，放完停在最后一帧 |

## 参数

**video_build.py**

| 参数 | 说明 |
| --- | --- |
| `--out` | 输出目录（`config.toml` 的 `out_dir`，默认时间线旁的 `build/`） |
| `--no-punct` | 字幕去标点：停顿换成空格，再按空格断行；域名、文件名、版本号里的 `.` 和 `-` 保留（`config.toml` 的 `no_punct`） |
| `--recomposite` / `--force` / `--dry-run` | 只重新合成 / 全部重渲 / 只写时间线和字幕 |
| `--pixel-font`、`--pixel-font-size` | 进度条章节名的像素字体和它的原生像素高度（默认 12）；缺字直接报错 |
| `--no-bar` | 不要进度条（或时间线 `"style": {"bar": false}`） |
| `--subtitle-font`、`--fonts-dir` | 字幕字体名、字体文件夹 |
| `--lufs` | 口播响度目标，默认 -16 |
| `--crf` | 成片画质，默认 17（各章中间文件用 crf-5） |

进度条配色在时间线 `style.bar` 里改：`bg`、`seg`、`active`、`track`、`label`、`label_active`、`accent`、`edge`，写 `#RRGGBB` 或 `#RRGGBBAA`。字幕每行宽度可用 `style.subtitle.max_units` 调（一个汉字算 1，ASCII 字符算 0.55；1080p 默认 22.5）。

**video_bgm.py**：`--below 19`（比口播低多少 LU，`config.toml` 的 `bgm_below`）或 `--bgm-lufs -35`（直接给响度）；`--silence-db -50` 和 `--tail-slack 0.05`（多安静算静音、静音结束点离结尾多近仍算到结尾）；`--trim-end 秒`（手动指定音乐截止点）或 `--no-trim`。结尾是渐弱的音乐，默认阈值常常找不到静音（输出会说"没找到尾部静音"）：先试 `--silence-db -40 --tail-slack 1`，还不行就听一下结尾、用 `--trim-end` 手动指定；`--crossfade 3`、`--fade-in 1.2`、`--fade-out 3.5`、`--limit -1.5`（限幅 dBTP）；不给 `--voice` 时用视频自带的声音。

**video_qr.py**：`--scale N`（每个模块 N 像素）或 `--fit 像素`（能放下的最大整数倍）、`--border 4`、`--fg/--bg RRGGBB`、`--no-verify`。纠错等级 M，最多 180 字节。放进画面后别再缩放到非整数倍；深色码、浅色底，对比度要够。

**video_verify.py**：`--timeline`（给出分辨率、帧率、时长）或 `--size`、`--fps`、`--duration`；`--lufs -16 --lufs-tol 1 --max-tp -1`；`--audio-rate 48000`、`--channels`；`--subs` + `--no-punct`；`--qr 时间=内容`（时间为负数表示从结尾倒数；内容留空只要求能解出东西）；`--frames`；`--black`；`--evidence` 截图和报告目录。

**video_gfx.py**：`audit`（`--text`、`--file`，.json 文件检查其中全部字符串）、`upscale`（`--factor` 或 `--to 宽x高`）、`card`（`--text`、`--sub`、`--seconds`、`--size`、`--fps`、`--scale`；`--out` 是 .png 时只出一张静帧）、`cover`（`--title`、`--sub`、`--badge`、`--bg`、`--sizes`、`--no-outline` 只留投影不描边）。配色 `--bg-top`、`--bg-bottom`、`--ink`、`--accent`、`--sub-color`、`--shade`、`--card`。

## 注意

- 字幕文字以 `narration.json` 的 `text` 为准；口播稿（给 TTS 的读法）和字幕不一样时，分两个字段保存，`text` 只放观众该看到的字。
- 改完文案要重录对应的句子；`video_build.py` 会量新时长，镜头时长随之变化，受影响的章节会重渲。
- `--recomposite` 不检查画面内容是否过期：改了镜头的素材、区间或缩放，就不要加它。
- 渲染很耗时：先 `--dry-run`，确认后再出片；出片后先看 `video_verify.py` 截图，再给用户看整片。
- 输出目录里的中间文件（`chunks/`、`bar/`）可以随时删，下次会重新生成。
