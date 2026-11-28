"""GitHub helpers: which PR lines are commentable, and review comments carrying suggestions."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from costaware.models import Report

SUGGESTION_MARKER = "costaware-suggestion"
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_diff_visible_lines(diff_text: str) -> dict[str, set[int]]:
    """Right-side (new file) line numbers shown in a unified diff, per file.

    GitHub only accepts review comments on lines visible in the PR diff.
    """
    visible: dict[str, set[int]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            current = None if target == "/dev/null" else target[2:] if target.startswith("b/") else target
            continue
        m = _HUNK_HEADER.match(line)
        if m and current is not None:
            start, count = int(m.group(1)), int(m.group(2) or "1")
            visible.setdefault(current, set()).update(range(start, start + count))
    return visible


def diff_visible_lines(base_ref: str, cwd: str | Path = ".") -> dict[str, set[int]]:
    proc = subprocess.run(
        ["git", "diff", "--unified=3", "--no-color", f"{base_ref}...HEAD"],
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    return parse_diff_visible_lines(proc.stdout)


def suggestion_comments(report: Report, visible: dict[str, set[int]], existing: str = "") -> list[dict[str, Any]]:
    """Review comments with ```suggestion blocks for patch hunks that sit inside the PR diff.

    Hunks already posted (their marker appears in ``existing``) are skipped. Failed patches
    are never suggested.
    """
    comments = []
    for patch in report.patches:
        if patch.status == "failed":
            continue
        for change in patch.changes:
            lines = visible.get(change.path, set())
            for hunk in change.hunks:
                if not set(range(hunk.start_line, hunk.end_line + 1)) <= lines:
                    continue
                marker = f"<!-- {SUGGESTION_MARKER}:{patch.rule_id}:{patch.resource_address}:{change.path}:{hunk.start_line} -->"
                if marker in existing:
                    continue
                body = "\n".join(
                    [
                        marker,
                        f"**CostAware [{patch.rule_id}]** {patch.summary} (patch {patch.status}).",
                        "",
                        "```suggestion",
                        *hunk.replacement,
                        "```",
                    ]
                )
                comment: dict[str, Any] = {"path": change.path, "line": hunk.end_line, "side": "RIGHT", "body": body}
                if hunk.start_line != hunk.end_line:
                    comment.update(start_line=hunk.start_line, start_side="RIGHT")
                comments.append(comment)
    return comments


def review_payload(comments: list[dict[str, Any]], head_sha: str) -> dict[str, Any]:
    return {
        "commit_id": head_sha,
        "event": "COMMENT",
        "body": "CostAware suggestions for the findings in the summary comment.",
        "comments": comments,
    }
