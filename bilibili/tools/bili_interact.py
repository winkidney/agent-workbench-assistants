#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright"]
# ///
"""Interactive components (互动组件 / 互动弹幕) on the user's own published videos.

  uv run tools/bili_interact.py list BV…           the video's current components (reads only)
  uv run tools/bili_interact.py show FILE.json     current components + what each item would add, checked (reads only)
  uv run tools/bili_interact.py apply FILE.json    add the items with status "approved" [--direct]

FILE.json (drafts/<date>-<slug>-interact.json) items, times as "m:ss", "h:mm:ss" or seconds:

  {"kind": "vote",   "bvid": "BV…", "start": "0:48", "question": "≤12 字", "options": ["≤6 字", "≤6 字"], "status": "draft"}
  {"kind": "link",   "bvid": "BV…", "start": "3:43", "target": "BV…", "msg": "≤12 字", "status": "draft"}
  {"kind": "guide",  "bvid": "BV…", "start": "1:15", "status": "draft"}
  {"kind": "rating", "bvid": "BV…", "start": "4:22", "msg": "≤12 字", "skin": 1, "status": "draft"}

Only "approved" items are done (only the user's approval sets that); each ends
"done" (with the new component's id and whether the read-back found it) or
"failed" (with error). The first risk-control answer (-352/-412, HTTP 412)
stops the run and leaves the rest approved. An optional "end" is only
compared: each component lasts a fixed time from its start. The checks use
the duration the page puts in its request (TEMPLATES, captured 2026-12-02:
投票 7 s, 关联视频 10 s although the panel says 5 s and the editor draws 5 s,
评分 5 s) and the panel's for 互动引导 (5 s); an existing component's own
extra.duration wins when it has one.

Rules checked before anything is sent (limits from the page's own panel
endpoint, falling back to the values seen on 2026-12-02): the char limits
(question and descriptions ≤12, options ≤6, 2–4 distinct options without
";"), at most 1 vote, 1 guide, 5 links, 20 ratings per video, the video and a
link's target both the signed-in account's (a target whose owner cannot be
read is refused), the component inside the video (part 1), and no two
components at the same time ("相同时间段只能添加一个互动弹幕"), counting the
ones already there.

The page is the creator centre's 稿件管理 → ⋮ → 个性化配置
(member.bilibili.com/platform/upload-manager/article/PlayerSetting?bvid=…),
whose editor is an iframe (www.bilibili.com/web/player/index.html?scene=custom).
It reads GET api.bilibili.com/x/v2/dm/command/creative/list?aid&oid=<cid>&plat=8
(the components) and /x/v2/dm/command/panel (rules) and adds one component
with POST api.bilibili.com/x/v2/dm/command/post (form: type, aid, cid,
progress (ms), plat=8, data (JSON), csrf); the same POST with dmid edits one,
/x/v2/dm/command/del deletes one: never used here, and a request with any
other top-level key (dmid…) is refused.

How apply sends (the bili_edit.py approach): a headless Chrome (/usr/bin/
google-chrome, else Playwright's Chromium) signed in with the biliup cookie
file opens that page (service workers blocked), fills the component and
presses 提交 while every non-GET request, to any host, is aborted, so the page
itself never writes; the request it built is caught (raw/interact/<BV>-<n>-
template.json, csrf fields removed), its top-level keys, type/aid/cid, data
keys and duration checked against the shape captured on 2026-12-02
(TEMPLATES); only progress and the component's own fields are set from the
item, and it is sent. --direct skips the browser and fills TEMPLATES instead
(not for guide: its shape could not be captured, the video already had one).
Each item stands alone: one that cannot be captured or built fails without
taking the others with it. Afterwards the list is read again: each new
component must be there, and none of the old ones may be gone.

Browser: the user's Firefox profile is deliberately not used (their choice,
2026-12-02); Chrome with the biliup cookie file works here.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import RAW, UA, BiliError, Client, cookie_path, load_config, read_cookies  # noqa: E402
from bili_comments import is_risk, load_json, save_json  # noqa: E402

VIEW = "https://api.bilibili.com/x/web-interface/view"
NAV = "https://api.bilibili.com/x/web-interface/nav"
LIST = "https://api.bilibili.com/x/v2/dm/command/creative/list"
PANEL = "https://api.bilibili.com/x/v2/dm/command/panel"
POST = "https://api.bilibili.com/x/v2/dm/command/post"
PAGE = "https://member.bilibili.com/platform/upload-manager/article/PlayerSetting?bvid={bvid}"
FOLDER = RAW / "interact"
GAP = 5.0

KINDS = {"vote": 9, "link": 2, "guide": 5, "rating": 11}
TABS = {"vote": "投票弹幕", "link": "关联视频", "guide": "互动引导", "rating": "评分弹幕"}
NAMES = {2: "关联视频", 5: "互动引导", 6: "合作UP主", 9: "投票弹幕", 10: "下期预告", 11: "评分弹幕", 12: "评分总结"}
# The panel endpoint's values on 2026-12-02; the live panel wins when it answers.
DURATION = {2: 5, 5: 5, 9: 7, 10: 5, 11: 5, 12: 6}
LIMIT = {2: 5, 5: 1, 9: 1, 11: 20}
TEXT_MAX, OPTION_MAX = 12, 6
# The data the page built on 2026-12-02 (POST /x/v2/dm/command/post, captured
# with the request aborted), without the item's own fields (FIELDS). Their
# duration is also what the overlap and length checks use.
TEMPLATES = {
    9: {"duration": 7000, "posX_2": 97, "posY_2": 85, "pub_dynamic": False, "has_self_def": "0"},
    2: {"duration": 10000, "posX_2": 50, "posY_2": 65},
    11: {"duration": 5000, "posX_2": 50, "posY_2": 65, "skin": 1},
}
FIELDS = {9: {"question", "optionA", "optionB", "optionC", "optionD"}, 2: {"oid", "msg"}, 11: {"msg", "skin"}, 5: set()}
# The only top-level keys an add request may have (csrf fields are stripped
# first); dmid would turn the add into an edit of an existing component.
TOP_KEYS = {"type", "aid", "cid", "progress", "plat", "data"}
BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")


def is_stop(msg: str) -> bool:
    """Risk control: stop the run instead of going on."""
    return is_risk(msg) or "412" in msg


def no_csrf(d: dict) -> dict:
    return {k: v for k, v in d.items() if "csrf" not in str(k).lower()}


# --- times ---

def parse_time(v) -> int | None:
    """Seconds from 48, "0:48", "00:00:48"; None if unreadable."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v >= 0 else None
    parts = str(v or "").strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.strip().isdigit() for p in parts):
        return None
    s = 0
    for p in parts:
        s = s * 60 + int(p)
    return s


def fmt(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 60:02d}:{sec % 60:02d}"


# --- reading the video ---

def panel_rules(raw: dict) -> dict:
    """{type: {"duration": s, "limit": n}} from the panel endpoint's data."""
    out = {}
    for p in (raw or {}).get("panels") or []:
        try:
            extra = json.loads(p.get("extra") or "{}")
        except ValueError:
            extra = {}
        t = p.get("type")
        if t is not None:
            out[t] = {"duration": (extra.get("duration") or DURATION.get(t, 5) * 1000) / 1000,
                      "limit": extra.get("limit") or LIMIT.get(t)}
    return out


def type_duration(t: int, rules: dict) -> float:
    """Seconds a new component of type t lasts: the page's request, else the panel."""
    if t in TEMPLATES:
        return TEMPLATES[t]["duration"] / 1000
    return (rules.get(t) or {}).get("duration") or DURATION.get(t, 5)


def component(c: dict, rules: dict) -> dict:
    """One entry of creative/list, as the scripts use it."""
    t = c.get("type")
    try:
        extra = json.loads(c.get("extra") or "{}")
    except ValueError:
        extra = {}
    start = (c.get("progress") or 0) / 1000
    dur = (extra.get("duration") or 0) / 1000 or type_duration(t, rules)
    if t == 9:
        opts = [o.get("desc", "") for o in extra.get("options") or []]
        text = f"「{extra.get('question') or c.get('content', '')}」" + "/".join(opts)
    elif t == 2:
        text = f"→ {extra.get('bvid', '')}「{c.get('content', '')}」"
    else:
        text = c.get("content", "")
    return {"id": c.get("idStr") or str(c.get("id", "")), "type": t, "name": NAMES.get(t, f"类型{t}"),
            "start": start, "end": start + dur, "text": text, "extra": extra, "content": c.get("content", "")}


def my_mid(client: Client) -> int | None:
    """The signed-in account: the DedeUserID cookie, else nav."""
    v = str(client.cookies.get("DedeUserID") or "")
    if v.isdigit():
        return int(v)
    d = client.get_json(NAV).get("data") or {}
    return d.get("mid") if d.get("isLogin") else None


def video_state(client: Client, bvid: str) -> dict:
    v = client.get_json(VIEW, {"bvid": bvid}).get("data") or {}
    if not v.get("aid") or not v.get("pages"):
        raise BiliError(f"找不到稿件 {bvid}")
    page = v["pages"][0]
    q = {"aid": v["aid"], "oid": page["cid"], "plat": 8}
    rules = panel_rules(client.get_json(PANEL, q).get("data") or {})
    items = client.get_json(LIST, q).get("data") or []
    return {"bvid": bvid, "aid": v["aid"], "cid": page["cid"], "duration": page.get("duration") or v.get("duration") or 0,
            "title": v.get("title", ""), "owner": (v.get("owner") or {}).get("mid"), "me": my_mid(client),
            "rules": rules, "components": sorted((component(c, rules) for c in items), key=lambda c: c["start"])}


def owner_of(client: Client, bvid: str) -> int | None:
    return ((client.get_json(VIEW, {"bvid": bvid}).get("data") or {}).get("owner") or {}).get("mid")


def describe_state(st: dict) -> str:
    lines = [f"{st['bvid']}「{st['title']}」时长 {fmt(st['duration'])}，现有互动组件 {len(st['components'])} 个："]
    lines += [f"  {c['name']} {fmt(c['start'])}–{fmt(c['end'])} {c['text']}" for c in st["components"]] or ["  （没有）"]
    return "\n".join(lines)


# --- items ---

def duration_of(kind: str, st: dict) -> float:
    return type_duration(KINDS[kind], st["rules"])


def limit_of(kind: str, st: dict) -> int:
    t = KINDS[kind]
    return (st["rules"].get(t) or {}).get("limit") or LIMIT[t]


def describe_item(item: dict) -> str:
    k = item.get("kind")
    s = parse_time(item.get("start"))
    head = f"{TABS.get(k, k)} {fmt(s) if s is not None else item.get('start')}"
    if k == "vote":
        return f"{head}「{item.get('question', '')}」" + "/".join(item.get("options") or [])
    if k == "link":
        return f"{head} → {item.get('target', '')}「{item.get('msg', '')}」"
    if k == "rating":
        return f"{head}「{item.get('msg', '')}」"
    return head


def check_fields(item: dict) -> list[str]:
    """What is wrong with the item on its own (no network)."""
    errs = []
    k = item.get("kind")
    if k not in KINDS:
        return [f"kind 只能是 {'/'.join(KINDS)}"]
    if not BV_RE.match(str(item.get("bvid", ""))):
        errs.append("bvid 不对")
    if parse_time(item.get("start")) is None:
        errs.append("start 读不懂（写 m:ss）")
    if item.get("end") is not None and parse_time(item.get("end")) is None:
        errs.append("end 读不懂（写 m:ss）")

    def text(key, name, mx):
        t = str(item.get(key) or "").strip()
        if not t:
            errs.append(f"{name}为空")
        elif len(t) > mx:
            errs.append(f"{name}「{t}」{len(t)} 字，超过 {mx} 字")

    if k == "vote":
        text("question", "问题", TEXT_MAX)
        opts = item.get("options")
        if not isinstance(opts, list) or not 2 <= len(opts) <= 4:
            errs.append("投票要 2–4 个选项")
        else:
            clean = [str(o or "").strip() for o in opts]
            for o in clean:
                if not o:
                    errs.append("有空选项")
                elif len(o) > OPTION_MAX:
                    errs.append(f"选项「{o}」{len(o)} 字，超过 {OPTION_MAX} 字")
            if any(";" in o for o in clean):
                errs.append("选项不能有分号")
            if len(set(clean)) != len(clean):
                errs.append("投票选项不能相同")
    elif k == "link":
        if not BV_RE.match(str(item.get("target", ""))):
            errs.append("target 要写关联视频的 BV 号")
        elif item.get("target") == item.get("bvid"):
            errs.append("不能关联视频自己")
        text("msg", "描述", TEXT_MAX)
    elif k == "rating":
        text("msg", "标题", TEXT_MAX)
        if item.get("skin", 1) not in (1, 2, 3):
            errs.append("skin 只能是 1 星星 / 2 爱心 / 3 柠檬")
    return errs


def plan(items: list[dict], st: dict, owners: dict | None = None) -> list[dict]:
    """Checks the items for one video together with what it already has.
    owners: link target -> owner mid (None = could not be read).
    [{"item", "errors", "warnings", "start", "end", "exists"}], in order."""
    owners = owners or {}
    me = st.get("me")
    taken = [(c["start"], c["end"], f"已有的{c['name']} {fmt(c['start'])}–{fmt(c['end'])}") for c in st["components"]]
    counts: dict[int, int] = {}
    for c in st["components"]:
        counts[c["type"]] = counts.get(c["type"], 0) + 1
    out = []
    for item in items:
        errs, warns = check_fields(item), []
        r = {"item": item, "errors": errs, "warnings": warns, "start": None, "end": None, "exists": None}
        out.append(r)
        if errs:
            continue
        if me is None:
            errs.append("读不到当前登录的账号，没有放行")
            continue
        if st["owner"] != me:
            errs.append(f"{st['bvid']} 不是当前登录账号的稿件")
            continue
        kind, t = item["kind"], KINDS[item["kind"]]
        start = parse_time(item["start"])
        end = start + duration_of(kind, st)
        r.update(start=start, end=end)
        same = [c for c in st["components"] if c["type"] == t and abs(c["start"] - start) <= 2 and same_fields(c, item)]
        if same:
            r["exists"] = same[0]
            continue
        if item.get("end") is not None and parse_time(item["end"]) != end:
            warns.append(f"按固定时长 {duration_of(kind, st):g} 秒算，会是 {fmt(start)}–{fmt(end)}，不是到 {item['end']}")
        if end > st["duration"]:
            errs.append(f"{fmt(start)}–{fmt(end)} 超出视频长度 {fmt(st['duration'])}")
        if counts.get(t, 0) >= limit_of(kind, st):
            have = [fmt(c["start"]) for c in st["components"] if c["type"] == t]
            errs.append(f"{TABS[kind]}每个视频最多 {limit_of(kind, st)} 个" + (f"，已有 {'、'.join(have)}" if have else "（含本文件里排在前面的）"))
        for a, b, what in taken:
            if start < b and a < end:
                errs.append(f"和{what}时间重叠")
        if kind == "link":
            owner = owners.get(item["target"])
            if owner is None:
                errs.append(f"查不到 {item['target']} 的作者，没有放行")
            elif owner != me:
                errs.append(f"{item['target']} 不是你的稿件（只能关联自己的视频）")
        if not errs:
            counts[t] = counts.get(t, 0) + 1
            taken.append((start, end, f"本文件里的{TABS[kind]} {fmt(start)}–{fmt(end)}"))
    return out


def fields(item: dict) -> dict:
    """The component's own fields in the request's data."""
    k = item["kind"]
    if k == "vote":
        opts = [str(o).strip() for o in item["options"]]
        return {"question": item["question"].strip(), **{f"option{'ABCD'[i]}": o for i, o in enumerate(opts)}}
    if k == "link":
        return {"oid": item["target"], "msg": item["msg"].strip()}
    if k == "rating":
        return {"msg": item["msg"].strip(), "skin": item.get("skin", 1)}
    return {}


def same_fields(c: dict, item: dict) -> bool:
    """Whether an existing component is the item (for the read-back and for
    items already there)."""
    k = item.get("kind")
    if k == "vote":
        opts = [o.get("desc") for o in c["extra"].get("options") or []]
        return c["extra"].get("question", c["content"]) == str(item.get("question", "")).strip() and \
            (not opts or opts == [str(o).strip() for o in item.get("options") or []])
    if k == "link":
        return c["extra"].get("bvid") == item.get("target")
    if k == "rating":
        return c["content"] == str(item.get("msg", "")).strip()
    return True


# --- the request ---

def direct_body(item: dict, st: dict) -> dict:
    t = KINDS[item["kind"]]
    if t not in TEMPLATES:
        raise BiliError(f"{TABS[item['kind']]}没有截到过请求形状，不能 --direct；去掉 --direct 让页面生成")
    return {"type": str(t), "aid": str(st["aid"]), "cid": str(st["cid"]), "progress": "0", "plat": "8",
            "data": json.dumps(TEMPLATES[t], ensure_ascii=False, separators=(",", ":"))}


def build_body(template: dict, item: dict, st: dict) -> dict:
    """The page's (or --direct's) request with only progress and the item's
    own fields set. Refuses one with other top-level keys (dmid = an edit),
    for another video or type, or of a shape or duration not seen before."""
    t = KINDS[item["kind"]]
    body = no_csrf(template)
    if set(body) != TOP_KEYS:
        extra = sorted(set(body) - TOP_KEYS)
        raise BiliError(f"请求的顶层字段不对（多了 {extra or '无'}，少了 {sorted(TOP_KEYS - set(body)) or '无'}；"
                        "dmid 会改写已有组件），没有提交")
    if str(body.get("type")) != str(t) or str(body.get("aid")) != str(st["aid"]) or str(body.get("cid")) != str(st["cid"]):
        raise BiliError("页面生成的请求和这个组件对不上（类型或稿件），没有提交")
    if str(body.get("plat")) != "8":
        raise BiliError(f"请求的 plat 是 {body.get('plat')}，不是 8，没有提交")
    try:
        data = json.loads(body.get("data") or "")
    except ValueError:
        raise BiliError("页面生成的请求里 data 读不懂，没有提交") from None
    if not isinstance(data, dict):
        raise BiliError("页面生成的请求里 data 不是对象，没有提交")
    if any("csrf" in str(k).lower() for k in data):
        data = no_csrf(data)
    if t in TEMPLATES and set(data) - FIELDS[t] != set(TEMPLATES[t]) - FIELDS[t]:
        raise BiliError(f"页面的请求形状变了（{sorted(set(data) - FIELDS[t])}），没有提交；先更新 TEMPLATES")
    if "duration" in data and data["duration"] != duration_of(item["kind"], st) * 1000:
        raise BiliError(f"页面请求里的时长 {data['duration']} ms 和检查用的 {duration_of(item['kind'], st):g} 秒不一样，没有提交")
    if t == 9:
        for k in ("optionC", "optionD"):
            data.pop(k, None)
    data.update(fields(item))
    body["data"] = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    body["progress"] = str(parse_time(item["start"]) * 1000)
    return body


def guard_for(cur: dict):
    """The route handler while the page is open: any non-GET request, to any
    host, is aborted; the add request's body is kept in cur["body"]."""
    def guard(route):
        r = route.request
        if r.method != "GET":
            if "/x/v2/dm/command/post" in r.url and r.post_data:
                cur["body"] = r.post_data
            route.abort()
        else:
            route.continue_()
    return guard


def fill_ui(fr, item: dict) -> None:
    """Adds the item's component in the editor iframe (not submitted)."""
    tab = TABS[item["kind"]]
    fr.locator(".editor-right-tab-item", has_text=tab).first.click()
    fr.wait_for_timeout(800)
    cards = fr.locator(".editor-right-card")
    n0 = cards.count()
    fr.locator(".editor-right-add", has_text="添加" + tab).first.click()
    fr.wait_for_timeout(1500)
    if cards.count() != n0 + 1:
        raise BiliError(f"页面没有出现新的{tab}卡片（数量已满，或页面变了）")
    card = fr.locator(".editor-right-card.editor-unfold").last
    times = card.locator(".editor-right-time input")
    if times.count() != 3:
        raise BiliError(f"新的{tab}卡片里没有起始时间（页面变了）")
    s = parse_time(item["start"])
    for i, v in enumerate((s // 3600, s % 3600 // 60, s % 60)):
        times.nth(i).fill(f"{v:02d}")
        times.nth(i).press("Tab")
    inputs = card.locator(".editor-right-card-input-item:not(.editor-right-time) input")
    if item["kind"] == "vote":
        values = [item["question"], *item["options"]]
        for _ in range(len(item["options"]) - 2):
            card.locator(".editor-right-card-add-options").first.evaluate("e => e.click()")
            fr.wait_for_timeout(500)
    else:
        values = {"link": [item.get("target"), item.get("msg")], "rating": [item.get("msg")]}.get(item["kind"], [])
    for i, v in enumerate(values):
        if i < inputs.count():
            inputs.nth(i).fill(str(v).strip())
            inputs.nth(i).press("Tab")
            fr.wait_for_timeout(300)
    fr.locator(".editor-right-btn button", has_text="提交").first.click()


def as_bili_error(e: Exception) -> BiliError:
    if isinstance(e, BiliError):
        return e
    first = (str(e).strip().splitlines() or [""])[0][:120]
    return BiliError(f"页面操作失败（{type(e).__name__}：{first}）")


def capture(bvid: str, items: list[dict], cookies: dict[str, str]) -> list:
    """For each item, the add request the creator centre's page builds,
    caught with every write aborted: a form dict, or a BiliError for an item
    that could not be captured. Same order as items."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BiliError("缺少 playwright：用 `uv run tools/bili_interact.py` 运行（会自动安装）") from None
    got: list = []
    cur: dict = {}
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True, channel="chrome")
            except Exception:
                browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 1500, "height": 1000}, locale="zh-CN", user_agent=UA,
                                          service_workers="block")
                ctx.add_cookies([{"name": k, "value": v, "domain": ".bilibili.com", "path": "/"} for k, v in cookies.items()])
                ctx.route("**/*", guard_for(cur))
                page = ctx.new_page()
                for item in items:
                    cur.clear()
                    try:
                        page.goto(PAGE.format(bvid=bvid), wait_until="domcontentloaded", timeout=60000)
                        fr = None
                        for _ in range(80):
                            fr = next((f for f in page.frames if "scene=custom" in f.url), None)
                            if fr and fr.locator(".editor-right-tab-item").count():
                                break
                            page.wait_for_timeout(500)
                        else:
                            raise BiliError("个性化配置页没打开（登录失效或页面变了）")
                        page.wait_for_timeout(1500)
                        fill_ui(fr, item)
                        for _ in range(30):
                            if cur.get("body"):
                                break
                            page.wait_for_timeout(500)
                        if not cur.get("body"):
                            raise BiliError(f"没截到{TABS[item['kind']]}的提交请求（页面可能弹了提示或变了）")
                        got.append(dict(urllib.parse.parse_qsl(cur["body"], keep_blank_values=True)))
                    except Exception as e:  # one item's page trouble fails that item only
                        got.append(as_bili_error(e))
            finally:
                browser.close()
    except Exception as e:  # the browser itself: every item not reached fails
        err = as_bili_error(e)
        got += [err] * (len(items) - len(got))
    return got


# --- commands ---

def owners_for(client: Client, items: list[dict]) -> dict:
    """link target -> owner mid, None when it cannot be read (refused later).
    Risk control is raised."""
    out = {}
    for t in {i.get("target") for i in items if i.get("kind") == "link" and BV_RE.match(str(i.get("target", "")))}:
        try:
            out[t] = owner_of(client, t)
        except BiliError as e:
            if is_stop(str(e)):
                raise
            out[t] = None
    return out


def by_video(items: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for i in items:
        out.setdefault(str(i.get("bvid", "")), []).append(i)
    return out


def cmd_list(client: Client, bvid: str) -> str:
    return describe_state(video_state(client, bvid))


def cmd_show(client: Client, path: Path) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    items = [i for i in data.get("items", []) if i.get("kind") in KINDS]
    lines = []
    for bvid, group in by_video(items).items():
        pending = [i for i in group if i.get("status") in ("draft", "approved")]
        if not BV_RE.match(bvid):
            lines += [f"{describe_item(i)}：bvid 不对" for i in group]
            continue
        st = video_state(client, bvid)
        lines.append(describe_state(st))
        lines.append("要加的：")
        for r in plan(pending, st, owners_for(client, pending)):
            i = r["item"]
            tail = ("已经有了，不用加" if r["exists"] else ("；".join(r["errors"]) if r["errors"] else
                    f"可以加（{fmt(r['start'])}–{fmt(r['end'])}）"))
            warn = ("；注意：" + "；".join(r["warnings"])) if r["warnings"] and not r["errors"] else ""
            lines.append(f"  [{i.get('status')}] {describe_item(i)}：{tail}{warn}")
        for i in group:
            if i.get("status") not in ("draft", "approved"):
                lines.append(f"  [{i.get('status')}] {describe_item(i)}" + (f"：{i['error']}" if i.get("error") else ""))
    return "\n".join(lines) or "文件里没有互动组件"


def cmd_apply(client: Client, path: Path, grab=capture, direct: bool = False, sleep=time.sleep, now=time.time,
              folder: Path = FOLDER) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    if not client.cookies.get("bili_jct"):
        raise BiliError("登录文件里没有 bili_jct，不能操作；请重新扫码登录")
    approved = [i for i in data.get("items", []) if i.get("kind") in KINDS and i.get("status") == "approved"]
    lines: list[str] = []
    stamp = lambda: datetime.fromtimestamp(now()).strftime("%Y-%m-%d %H:%M")  # noqa: E731

    def fail(item, msg):
        item.update(status="failed", error=msg)
        lines.append(f"{describe_item(item)}：失败，{msg}")

    def risk(msg):
        lines.append(f"遇到风控停下：{msg}（剩下的保持已批准）")

    stopped = False
    for bvid, group in by_video(approved).items():
        if stopped:
            break
        if not BV_RE.match(bvid):
            for i in group:
                fail(i, "bvid 不对")
            continue
        try:
            st = video_state(client, bvid)
            checked = plan(group, st, owners_for(client, group))
        except BiliError as e:
            if is_stop(str(e)):
                risk(str(e))
                stopped = True
                break
            for i in group:
                fail(i, str(e))
            continue
        todo = []
        for r in checked:
            if r["exists"]:
                r["item"].update(status="done", result={"id": r["exists"]["id"], "note": "本来就有"}, done_at=stamp(), error="")
                lines.append(f"{describe_item(r['item'])}：本来就有，没有提交")
            elif r["errors"]:
                fail(r["item"], "；".join(r["errors"]))
            else:
                todo.append(r["item"])
        if not todo:
            continue
        before = {c["id"] for c in st["components"]}
        # One template (or BiliError) per item: a failure stays with its item.
        if direct:
            templates = []
            for i in todo:
                try:
                    templates.append(direct_body(i, st))
                except BiliError as e:
                    templates.append(e)
        else:
            try:
                templates = list(grab(bvid, todo, client.cookies))
            except Exception as e:
                templates = [as_bili_error(e)] * len(todo)
            templates += [BiliError("没截到这条的请求")] * (len(todo) - len(templates))
        folder.mkdir(parents=True, exist_ok=True)
        sent = []
        for n, (item, template) in enumerate(zip(todo, templates), 1):
            if isinstance(template, Exception):
                fail(item, str(template))
                continue
            save_json(folder / f"{bvid}-{n}-template.json", no_csrf(template))
            try:
                body = build_body(template, item, st)
            except BiliError as e:
                fail(item, str(e))
                continue
            if sent:
                sleep(GAP)
            try:
                res = client.post_form(POST, {**body, "csrf": client.cookies["bili_jct"]}).get("data") or {}
            except BiliError as e:
                msg = str(e)
                if is_stop(msg):
                    risk(msg)
                    stopped = True
                    break
                fail(item, msg)
                save_json(path, data)
                continue
            item.update(status="done", result={"id": str(res.get("idStr") or res.get("id") or "")}, done_at=stamp(), error="")
            sent.append(item)
            save_json(path, data)
        if not sent:
            continue
        try:
            after = video_state(client, bvid)
        except BiliError as e:
            lines.append(f"{bvid}：已提交 {len(sent)} 个，但读回失败：{e}")
            if is_stop(str(e)):
                risk(str(e))
                stopped = True
            save_json(path, data)
            continue
        for item in sent:
            sec = parse_time(item["start"])
            hit = [c for c in after["components"] if c["type"] == KINDS[item["kind"]] and abs(c["start"] - sec) < 1
                   and same_fields(c, item)]
            item["result"]["verified"] = bool(hit)
            lines.append(f"{describe_item(item)}：已添加" + ("，读回看到了" if hit else "，**但读回没看到**，去个性化配置页看一眼"))
        gone = before - {c["id"] for c in after["components"]}
        if gone:
            lines.append(f"{bvid}：**原有的组件少了 {len(gone)} 个**（{', '.join(sorted(gone))}），去个性化配置页看一眼")
        save_json(path, data)
    save_json(path, data)
    return "\n".join(lines) or "没有已批准的互动组件"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["list", "show", "apply"])
    ap.add_argument("target", help="BV… (list) or FILE.json (show, apply)")
    ap.add_argument("--direct", action="store_true", help="apply: fill the 2026-12-02 request shape without the browser")
    args = ap.parse_args(argv)
    try:
        client = Client(read_cookies(cookie_path(load_config())))
        if args.action == "list":
            print(cmd_list(client, args.target))
        elif args.action == "show":
            print(cmd_show(client, Path(args.target)))
        else:
            print(cmd_apply(client, Path(args.target), direct=args.direct))
    except BiliError as e:
        print(f"bili_interact: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
