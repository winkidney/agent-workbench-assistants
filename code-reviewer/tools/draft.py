#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Turn a review draft into the exact request GitHub's review API takes.

    uv run tools/draft.py reviews/<owner>-<repo>-<n>.md

Reads the draft (format: .agents/skills/review-pr/SKILL.md), checks it,
writes the request body to raw/post/<owner>-<repo>-<n>.json and prints
what would be posted plus the one command that posts it. It never talks to
GitHub: posting is a separate step, after the user approved this output.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
OUT = HERE / "raw" / "post"
EVENTS = {"comment": "COMMENT", "approve": "APPROVE", "request changes": "REQUEST_CHANGES"}
SECTIONS = ("Summary", "Findings", "Review body", "Line comments")
COMMENT = re.compile(r"^- `([^`]+?):(\d+)(?:-(\d+))?`:\s*(.*)$")
# Every posted point starts with one of these, in bold (review-pr skill, "Labels").
LABELS = ("blocking", "question", "comment", "nit", "follow-up")
LABEL = re.compile(r"^\*\*(" + "|".join(map(re.escape, LABELS)) + r"):\*\*\s")
BLOCKING = re.compile(r"^\s*(?:[-*]\s+)?\*\*blocking:\*\*", re.M)


class DraftError(ValueError):
    pass


def safe(name: str) -> str:
    return re.sub(r"[^\w.-]+", "-", name).strip("-")


def draft_name(repo: str, number: int) -> str:
    """reviews/ file name for a pull request: owner-repo-n.md."""
    owner, name = repo.split("/", 1)
    return f"{safe(owner)}-{safe(name)}-{number}.md"


def sections(text: str) -> dict[str, str]:
    """The draft's known `## ` sections; other headings stay in their text."""
    out, current = {}, None
    for line in text.splitlines():
        m = re.fullmatch(r"## (.+?)\s*", line)
        if m and m.group(1) in SECTIONS:
            current = m.group(1)
            out[current] = []
        elif current:
            out[current].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def line_comments(text: str) -> list[dict]:
    comments: list[dict] = []
    for line in text.splitlines():
        m = COMMENT.match(line)
        if m:
            path, start, end, body = m.groups()
            c = {"path": path, "line": int(end or start), "side": "RIGHT", "body": body.strip()}
            if end:
                if int(end) <= int(start):
                    raise DraftError(f"line comment {path}:{start}-{end}: the range must go up")
                c["start_line"], c["start_side"] = int(start), "RIGHT"
            comments.append(c)
        elif line.startswith("  ") and comments:
            comments[-1]["body"] += "\n" + line.strip()
        elif line.strip() and line.strip().lower() not in ("none", "- none", "(none)"):
            raise DraftError(f"line comment not understood (want - `path:line`: text): {line.strip()}")
    for c in comments:
        if not c["body"]:
            raise DraftError(f"line comment {c['path']}:{c['line']} is empty")
        if not LABEL.match(c["body"]):
            raise DraftError(f"line comment {c['path']}:{c['line']} must start with a label: "
                             + ", ".join(f"**{x}:**" for x in LABELS))
    return comments


def label_counts(request: dict) -> dict[str, int]:
    """How many posted points carry each label (line comments and body lines)."""
    texts = [c["body"] for c in request.get("comments", [])]
    texts += [re.sub(r"^\s*(?:[-*]\s+)?", "", line) for line in request.get("body", "").splitlines()]
    counts = {x: 0 for x in LABELS}
    for text in texts:
        m = LABEL.match(text)
        if m:
            counts[m.group(1)] += 1
    return counts


def parse(text: str) -> dict:
    """The target and the request body of a draft; DraftError when it is not ready."""
    m = re.search(r"^# ([\w.-]+/[\w.-]+)#(\d+)\b", text, re.M)
    if not m:
        raise DraftError("first heading must be `# owner/repo#n: title`")
    repo, number = m.group(1), int(m.group(2))
    head = re.search(r"\bHead:\s*([0-9a-f]{40})\b", text)
    if not head:
        raise DraftError("missing `Head: <40-character commit sha>`")
    verdict = re.search(r"^Verdict:\s*(.+?)\s*$", text, re.M | re.I)
    event = EVENTS.get(verdict.group(1).lower()) if verdict else None
    if not event:
        raise DraftError("`Verdict:` must be one of: " + ", ".join(EVENTS))
    s = sections(text)
    body = s.get("Review body", "")
    comments = line_comments(s.get("Line comments", ""))
    # An empty body is normal (everything is in line comments), but a comment or
    # request for changes with neither body nor line comments would say nothing.
    if not body and not comments and event != "APPROVE":
        raise DraftError("the `## Review body` section is empty and there are no line comments")
    # The verdict follows the labels: blocking means request changes, and only it does.
    blocking = BLOCKING.search(body) or any(c["body"].startswith("**blocking:**") for c in comments)
    if event == "REQUEST_CHANGES" and not blocking:
        raise DraftError("`request changes` needs a **blocking:** point; relabel or change the verdict")
    if event != "REQUEST_CHANGES" and blocking:
        raise DraftError("a **blocking:** point needs `Verdict: request changes`; relabel or change the verdict")
    request = {"commit_id": head.group(1), "event": event}
    if body:
        request["body"] = body
    if comments:
        request["comments"] = comments
    return {"repo": repo, "number": number, "request": request}


def preview(d: dict, out: Path) -> str:
    r = d["request"]
    lines = [f"Target: {d['repo']}#{d['number']} at {r['commit_id'][:12]}",
             f"Verdict: {r['event']}"]
    counts = ", ".join(f"{n} {x}" for x, n in label_counts(r).items() if n)
    if counts:
        lines.append(f"Labels: {counts}")
    lines += ["", "Review body:", r.get("body") or "(none)"]
    for c in r.get("comments", []):
        where = f"{c['path']}:{c.get('start_line', c['line'])}" + (f"-{c['line']}" if "start_line" in c else "")
        lines += ["", f"Line comment on {where}:", c["body"]]
    rel = out.relative_to(HERE) if out.is_relative_to(HERE) else out
    lines += ["", "Post with:",
              f"gh api --method POST repos/{d['repo']}/pulls/{d['number']}/reviews --input {rel}"]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit("usage: uv run tools/draft.py reviews/<owner>-<repo>-<n>.md")
    path = Path(argv[0])
    try:
        d = parse(path.read_text(encoding="utf-8"))
    except (OSError, DraftError) as e:
        raise SystemExit(f"{path}: {e}")
    want = draft_name(d["repo"], d["number"])
    if path.name != want:
        # The heading decides where it is posted; a mismatch means a mix-up.
        raise SystemExit(f"{path}: its heading is {d['repo']}#{d['number']}, so the file should be {want}")
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / (want.removesuffix(".md") + ".json")
    out.write_text(json.dumps(d["request"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(preview(d, out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
