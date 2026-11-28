#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The signed-in channel's numbers, for the daily operations report.

  uv run tools/bili_stats.py              snapshot + day-over-day deltas (the routine)
  uv run tools/bili_stats.py --all        every published video and its totals
  uv run tools/bili_stats.py --video BV…  one video's numbers

The default run reads followers, the creator centre's totals, every
published video with its stats and, where the creator centre gives it, its
cover click-through rate. It saves data/stats/<date>.json (kept in git: a
past day cannot be fetched again; tools/bili_history.py reads them) and
prints the numbers with the change since the latest earlier snapshot (the
first run says it is a baseline): the videos published within
[stats].recent_days (config.toml) in full, and the older videos that gained
the most views.

Uses the biliup cookie file named in config.toml. Prints a one-line error
and exits 1 when it cannot work (not signed in, sign-in expired, risk
control, network).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import DATA, BiliError, Client, cookie_path, fmt_delta, fmt_num, load_config, read_cookies  # noqa: E402

MEMBER = "https://member.bilibili.com/"
STATS_DIR = DATA / "stats"
OLDER_SHOWN = 3
FIELDS = [("view", "播放"), ("like", "点赞"), ("coin", "投币"), ("favorite", "收藏"), ("share", "分享"), ("reply", "评论"), ("danmaku", "弹幕")]
MAX_PAGES = 20


def account(client: Client) -> dict:
    d = client.get_json("https://api.bilibili.com/x/web-interface/nav").get("data") or {}
    if not d.get("isLogin"):
        raise BiliError("B 站登录已失效：先试 `biliup -u <登录文件> renew`，不行就重新扫码登录")
    mid = d.get("mid")
    rel = client.get_json("https://api.bilibili.com/x/relation/stat", {"vmid": mid}).get("data") or {}
    return {"mid": mid, "uname": d.get("uname", ""), "follower": rel.get("follower")}


def parse_archives(data: dict) -> list[dict]:
    out = []
    for item in (data.get("data") or {}).get("arc_audits") or []:
        a = item.get("Archive") or {}
        stat = item.get("stat") or {}
        out.append({
            "bvid": a.get("bvid", ""),
            "title": a.get("title", ""),
            "ptime": a.get("ptime") or a.get("ctime") or 0,
            "duration": a.get("duration"),
            "stat": {k: stat.get(k) for k, _ in FIELDS} if stat else {},
        })
    return out


def archives(client: Client, since: float | None = None) -> list[dict]:
    """Published videos, newest first; stops at videos older than `since`."""
    out: list[dict] = []
    for pn in range(1, MAX_PAGES + 1):
        data = client.get_json(MEMBER + "x/web/archives", {"status": "pubed", "pn": pn, "ps": 20, "order": "senddate"}, referer=MEMBER)
        page = parse_archives(data)
        for v in page:
            if since is None or v["ptime"] >= since:
                out.append(v)
        count = ((data.get("data") or {}).get("page") or {}).get("count") or 0
        if not page or pn * 20 >= count or (since is not None and min(v["ptime"] for v in page) < since):
            break
    for v in out:
        if not v["stat"] or v["stat"].get("view") is None:
            v["stat"] = public_stat(client, v["bvid"])
    return out


def public_stat(client: Client, bvid: str) -> dict:
    d = client.get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid}).get("data") or {}
    s = d.get("stat") or {}
    return {k: s.get(k) for k, _ in FIELDS}


def creator_totals(client: Client) -> dict | None:
    """The creator centre's totals and yesterday's increments; None if unavailable."""
    try:
        return client.get_json(MEMBER + "x/web/index/stat", referer=MEMBER).get("data") or None
    except BiliError:
        return None


def click_rates(client: Client, size: int) -> dict[str, dict]:
    """Per-video cover click-through and related rates (percent), by bvid."""
    try:
        d = client.get_json(MEMBER + "x/web/data/archive_diagnose/compare", {"size": max(1, min(size, 50))}, referer=MEMBER).get("data") or {}
    except BiliError:
        return {}
    out = {}
    for row in d.get("list") or []:
        if not row.get("bvid"):
            continue
        s = row.get("stat") if isinstance(row.get("stat"), dict) else row
        pending = set(s.get("not_ready_field") or [])
        r = {k: (None if k in pending else pct(s.get(k))) for k in RATE_FIELDS}
        r.update({k: (None if k in pending else s.get(k)) for k in COUNT_FIELDS})
        out[row["bvid"]] = r
    return out


# Rates in the creator centre's video diagnosis: the video's own and, *_med,
# the median of similar videos; tm_* is the cover click-through (封标点击率),
# split into fans and other viewers; crash_rate is the early exit rate (跳出率).
RATE_FIELDS = ["tm_rate", "tm_rate_med", "tm_fan_rate", "tm_viewer_rate", "crash_rate", "crash_rate_med",
               "full_play_ratio", "interact_rate", "interact_rate_med", "play_trans_fan_rate"]
COUNT_FIELDS = ["total_new_attention_cnt", "unfollow"]


def pct(v) -> float | None:
    """The creator centre gives rates as percent x 100 (100 = 1%)."""
    return round(v / 100, 2) if isinstance(v, (int, float)) else None


def rates_line(r: dict) -> str:
    """One line of a video's diagnosis rates, or a note that they are not ready."""
    if not r or r.get("tm_rate") is None and r.get("full_play_ratio") is None:
        return "封标点击率等诊断数据还未生成（新发布的视频要等一阵）"

    def p(k):
        return f"{r[k]}%" if r.get(k) is not None else "-"

    parts = [f"封标点击率 {p('tm_rate')}（同类中位 {p('tm_rate_med')}；粉丝 {p('tm_fan_rate')} / 路人 {p('tm_viewer_rate')}）",
             f"跳出率 {p('crash_rate')}（中位 {p('crash_rate_med')}）", f"完播率 {p('full_play_ratio')}",
             f"互动率 {p('interact_rate')}（中位 {p('interact_rate_med')}）", f"播转粉 {p('play_trans_fan_rate')}"]
    if r.get("total_new_attention_cnt") is not None:
        parts.append(f"带来关注 {r['total_new_attention_cnt']}")
    return " ".join(parts)


def snapshot(client: Client, recent_days: int, now: float) -> dict:
    """Every published video, so an old video's history does not stop when
    it leaves the report's window; the window is recorded for the report."""
    acct = account(client)
    vids = archives(client)
    rates = click_rates(client, len(vids) or 1)
    for v in vids:
        if v["bvid"] in rates:
            v["rates"] = rates[v["bvid"]]
    return {"time": now, "recent_days": recent_days, "account": acct, "totals": creator_totals(client), "videos": vids}


def is_recent(v: dict, now: float, recent_days: int) -> bool:
    return bool(v.get("ptime")) and v["ptime"] >= now - recent_days * 86400


def previous(today: str, folder: Path = STATS_DIR) -> dict | None:
    files = sorted(p for p in folder.glob("*.json") if p.stem < today)
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except ValueError:
        return None


def delta(cur, old):
    return cur - old if isinstance(cur, (int, float)) and isinstance(old, (int, float)) else None


def report(cur: dict, prev: dict | None) -> str:
    when = datetime.fromtimestamp(cur["time"]).strftime("%Y-%m-%d %H:%M")
    a = cur["account"]
    lines = [f"账号 {a['uname']}（mid {a['mid']}），数据时间 {when}"]
    if prev:
        hours = (cur["time"] - prev["time"]) / 3600
        lines[0] += f"，对比 {datetime.fromtimestamp(prev['time']).strftime('%Y-%m-%d %H:%M')}（间隔 {hours:.1f} 小时）"
    else:
        lines.append("首次运行：已记录基线，下次起才有增量。")
    pf = (prev or {}).get("account", {}).get("follower")
    lines.append(f"粉丝 {a['follower']}（{fmt_delta(delta(a['follower'], pf)) if prev else '基线'}）")

    t = cur.get("totals")
    if t:
        lines.append(
            "创作中心（昨日增量，每天中午更新）：粉丝 {} 播放 {} 点赞 {} 投币 {} 收藏 {} 分享 {} 评论 {} 弹幕 {}".format(
                fmt_delta(t.get("incr_fans")), fmt_delta(t.get("incr_click")), fmt_delta(t.get("inc_like")), fmt_delta(t.get("inc_coin")),
                fmt_delta(t.get("inc_fav")), fmt_delta(t.get("inc_share")), fmt_delta(t.get("incr_reply")), fmt_delta(t.get("incr_dm"))))
        lines.append("创作中心累计：粉丝 {} 播放 {} 点赞 {}".format(fmt_num(t.get("total_fans")), fmt_num(t.get("total_click")), fmt_num(t.get("total_like"))))

    old = {v["bvid"]: v for v in (prev or {}).get("videos", [])}
    days_shown = int(cur.get("recent_days") or 30)
    vids = [v for v in cur["videos"] if is_recent(v, cur["time"], days_shown)]
    older = [v for v in cur["videos"] if not is_recent(v, cur["time"], days_shown)]
    lines.append(f"近 {days_shown} 天发布的视频 {len(vids)} 个（按播放增量排序）：")
    sums = {k: 0 for k, _ in FIELDS}

    def gain(v):
        return delta(v["stat"].get("view"), old.get(v["bvid"], {}).get("stat", {}).get("view")) or 0

    for v in sorted(vids, key=gain, reverse=True):
        o = old.get(v["bvid"], {}).get("stat", {})
        days = (cur["time"] - v["ptime"]) / 86400 if v["ptime"] else 0
        pub = datetime.fromtimestamp(v["ptime"]).strftime("%m-%d") if v["ptime"] else "?"
        head = f"- {v['bvid']}「{v['title']}」发布 {pub}（{days:.0f} 天）"
        if v["bvid"] not in old and prev:
            head += "，上次快照之后才进入统计"
        parts = []
        for k, label in FIELDS:
            d = delta(v["stat"].get(k), o.get(k))
            if d is not None:
                sums[k] += d
            parts.append(f"{label} {v['stat'].get(k, '-')}" + (f"（{fmt_delta(d)}）" if d is not None else ""))
        lines.append(head)
        lines.append("  " + " ".join(parts))
        if "rates" in v:
            lines.append("  " + rates_line(v["rates"]))
    if prev and vids:
        lines.append("近期视频合计增量：" + " ".join(f"{label} {fmt_delta(sums[k])}" for k, label in FIELDS))
    # Older videos only by their gain: one picking up again is worth a line.
    known = [v for v in older if v["bvid"] in old]
    if prev and older and not known:
        lines.append(f"更早发布的视频 {len(older)} 个：上次快照没有它们，下次起才有增量。")
    elif prev and known:
        risers = sorted((v for v in known if gain(v) > 0), key=gain, reverse=True)[:OLDER_SHOWN]
        if risers:
            lines.append(f"更早发布的视频（共 {len(known)} 个）中播放增量最多的：")
            for v in risers:
                pub = datetime.fromtimestamp(v["ptime"]).strftime("%Y-%m-%d") if v["ptime"] else "?"
                lines.append(f"- {v['bvid']}「{v['title']}」发布 {pub} 播放 {v['stat'].get('view', '-')}（{fmt_delta(gain(v))}）")
        else:
            lines.append(f"更早发布的视频（共 {len(known)} 个）播放没有增长。")
    dated = [v["ptime"] for v in cur["videos"] if v.get("ptime")]
    if dated:
        last = max(dated)
        lines.append(f"最近一次发布：{datetime.fromtimestamp(last).strftime('%Y-%m-%d')}（{(cur['time'] - last) / 86400:.0f} 天前）")
    return "\n".join(lines)


def list_all(client: Client) -> str:
    vids = archives(client)
    lines = [f"已发布视频 {len(vids)} 个（按播放排序）："]
    for v in sorted(vids, key=lambda v: v["stat"].get("view") or 0, reverse=True):
        pub = datetime.fromtimestamp(v["ptime"]).strftime("%Y-%m-%d") if v["ptime"] else "?"
        s = v["stat"]
        lines.append(f"- {v['bvid']} {pub}「{v['title']}」" + " ".join(f"{label} {fmt_num(s.get(k))}" for k, label in FIELDS))
    return "\n".join(lines)


def one_video(client: Client, bvid: str) -> str:
    d = client.get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid}).get("data") or {}
    s = d.get("stat") or {}
    pub = datetime.fromtimestamp(d.get("pubdate", 0)).strftime("%Y-%m-%d %H:%M")
    lines = [
        f"{bvid}「{d.get('title', '')}」发布 {pub}，分区 {d.get('tname_v2') or d.get('tname', '')}，时长 {d.get('duration', 0) // 60}分{d.get('duration', 0) % 60}秒",
        " ".join(f"{label} {s.get(k, '-')}" for k, label in FIELDS),
        f"标签见网页；简介：{(d.get('desc') or '').strip()[:300]}",
    ]
    r = click_rates(client, 50).get(bvid)
    if r is not None:
        lines.append(rates_line(r))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="every published video and its totals")
    ap.add_argument("--video", metavar="BV", help="one video's numbers")
    args = ap.parse_args(argv)
    try:
        config = load_config()
        client = Client(read_cookies(cookie_path(config)))
        if args.video:
            print(one_video(client, args.video))
        elif args.all:
            print(list_all(client))
        else:
            now = time.time()
            cur = snapshot(client, int(config.get("stats", {}).get("recent_days", 30)), now)
            # A same-day rerun replaces that day's file: one snapshot per day.
            today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            prev = previous(today)
            STATS_DIR.mkdir(parents=True, exist_ok=True)
            (STATS_DIR / f"{today}.json").write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")
            print(report(cur, prev))
    except BiliError as e:
        print(f"bili_stats: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
