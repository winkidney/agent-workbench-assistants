#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for draft.py (no network, writes only to a temporary folder).

Run: uv run tools/test_draft.py  or  python3 tools/test_draft.py
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("draft", Path(__file__).with_name("draft.py"))
draft = importlib.util.module_from_spec(spec)
spec.loader.exec_module(draft)

SHA = "0123456789abcdef0123456789abcdef01234567"
GOOD = f"""# acme/my-app#42: Add cache

Link: https://github.com/acme/my-app/pull/42 · Author: ana · Head: {SHA}
Verdict: request changes

## Summary
Adds a cache.

## Findings
- **blocking** `src/cache.go:10`: no lock.

## Review body
**blocking:** One issue with no line:

### Locking
The map is shared between goroutines.

## Line comments
- `src/cache.go:10`: **blocking:** This map needs a lock.
  Suggestion: use sync.Map.
- `src/cache.go:20-24`: **nit:** This block can go.
"""


class DraftTest(unittest.TestCase):
    def test_parse_good_draft(self):
        d = draft.parse(GOOD)
        self.assertEqual((d["repo"], d["number"]), ("acme/my-app", 42))
        r = d["request"]
        self.assertEqual(r["commit_id"], SHA)
        self.assertEqual(r["event"], "REQUEST_CHANGES")
        self.assertTrue(r["body"].startswith("**blocking:** One issue with no line:"))
        self.assertIn("### Locking", r["body"])
        self.assertNotIn("src/cache.go:10`: This map", r["body"])
        self.assertEqual(r["comments"][0], {"path": "src/cache.go", "line": 10, "side": "RIGHT",
                                            "body": "**blocking:** This map needs a lock.\nSuggestion: use sync.Map."})
        self.assertEqual(r["comments"][1]["start_line"], 20)
        self.assertEqual(r["comments"][1]["line"], 24)

    def test_no_line_comments(self):
        d = draft.parse(GOOD.split("## Line comments")[0] + "## Line comments\nnone\n")
        self.assertNotIn("comments", d["request"])
        d = draft.parse(GOOD.split("## Line comments")[0])
        self.assertNotIn("comments", d["request"])

    def test_rejects_unready_drafts(self):
        bad = {
            "heading": GOOD.replace("# acme/my-app#42", "# Add cache"),
            "head": GOOD.replace(SHA, "abc123"),
            "verdict": GOOD.replace("Verdict: request changes", "Verdict: maybe"),
            "body": GOOD.replace("**blocking:** One issue with no line:\n\n### Locking\nThe map is shared between goroutines.", "").split("## Line comments")[0],
            "comment": GOOD.replace("- `src/cache.go:20-24`: **nit:** This block can go.", "src/cache.go line 20: bad"),
            "no label": GOOD.replace("**nit:** This block", "This block"),
            "unknown label": GOOD.replace("**nit:** This block", "**minor:** This block"),
            "blocking under comment": GOOD.replace("Verdict: request changes", "Verdict: comment"),
            "range": GOOD.replace("20-24", "24-20"),
        }
        for what, text in bad.items():
            with self.subTest(what), self.assertRaises(draft.DraftError):
                draft.parse(text)

    def test_empty_body_with_line_comments(self):
        text = GOOD.split("## Review body")[0] + "## Review body\n\n## Line comments" + GOOD.split("## Line comments")[1]
        r = draft.parse(text)["request"]
        self.assertNotIn("body", r)
        self.assertEqual(len(r["comments"]), 2)

    def test_approve_may_have_no_body(self):
        text = GOOD.replace("Verdict: request changes", "Verdict: approve")
        text = text.split("## Review body")[0] + "## Review body\n"
        self.assertEqual(draft.parse(text)["request"]["event"], "APPROVE")

    def test_approve_with_title_suggestion_only(self):
        text = GOOD.replace("Verdict: request changes", "Verdict: approve")
        text = text.split("## Review body")[0] + "## Review body\nLGTM with comments\n**nit:** Title: `feat(cache): add LRU eviction`\n\n## Line comments\nnone\n"
        r = draft.parse(text)["request"]
        self.assertNotIn("comments", r)
        self.assertEqual(draft.label_counts(r)["nit"], 1)

    def test_request_changes_needs_blocking(self):
        text = GOOD.replace("**blocking:** One issue with no line:", "One issue with no line:")
        text = text.replace("**blocking:** This map", "**question:** This map")
        with self.assertRaises(draft.DraftError):
            draft.parse(text)
        r = draft.parse(text.replace("Verdict: request changes", "Verdict: comment"))["request"]
        self.assertEqual(draft.label_counts(r), {"blocking": 0, "question": 1, "comment": 0, "nit": 1, "follow-up": 0})

    def test_approve_with_question_and_labelled_body(self):
        text = GOOD.replace("Verdict: request changes", "Verdict: approve")
        text = text.replace("**blocking:** This map", "**question:** This map")
        text = text.split("## Review body")[0] + "## Review body\nLGTM with comments\n**follow-up:** Split the cache package.\n\n## Line comments" + text.split("## Line comments")[1]
        r = draft.parse(text)["request"]
        self.assertEqual(draft.label_counts(r), {"blocking": 0, "question": 1, "comment": 0, "nit": 1, "follow-up": 1})

    def test_main_writes_request_and_prints_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = draft.OUT
            draft.OUT = Path(tmp) / "post"
            try:
                path = Path(tmp) / "acme-my-app-42.md"
                path.write_text(GOOD, encoding="utf-8")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    draft.main([str(path)])
                written = json.loads((draft.OUT / "acme-my-app-42.json").read_text())
                self.assertEqual(written, draft.parse(GOOD)["request"])
                out = buf.getvalue()
                self.assertIn("Target: acme/my-app#42", out)
                self.assertIn("Labels: 2 blocking, 1 nit", out)
                self.assertIn("Line comment on src/cache.go:20-24:", out)
                self.assertIn("gh api --method POST repos/acme/my-app/pulls/42/reviews --input", out)

                wrong = Path(tmp) / "acme-other-42.md"
                wrong.write_text(GOOD, encoding="utf-8")
                with self.assertRaises(SystemExit) as e:
                    draft.main([str(wrong)])
                self.assertIn("acme-my-app-42.md", str(e.exception))
            finally:
                draft.OUT = old


if __name__ == "__main__":
    unittest.main()
