from __future__ import annotations

from pathlib import Path

import pytest

from costaware.github import parse_diff_visible_lines, review_payload, suggestion_comments
from costaware.models import Patch, Report, ValidationCheck
from costaware.pipeline import run_analysis
from costaware.reporter import COMMENT_MARKER, LinkContext, render_markdown


class NoTerraform:
    available = False


@pytest.fixture(scope="module")
def report(demo_repo_path: Path) -> Report:
    return run_analysis(
        demo_repo_path / "terraform", demo_repo_path, relative_to=demo_repo_path.parent, terraform=NoTerraform()  # type: ignore[arg-type]
    )


@pytest.fixture(scope="module")
def demo_repo_path() -> Path:
    return Path(__file__).resolve().parent.parent / "demo-repo"


# --------------------------------------------------------------------------- markdown


def test_summary_table_and_marker(report: Report) -> None:
    md = render_markdown(report)
    assert md.startswith(COMMENT_MARKER + "\n")
    assert "| Current cost (flagged resources) | $1,621.92 |" in md
    assert "| Optimized cost | $304.89 |" in md
    assert "| **Monthly savings** | **$1,317.03** (~$15,804.36/yr) |" in md
    assert "All priced infrastructure: $1,640.97/mo" in md


def test_one_collapsible_section_per_finding(report: Report) -> None:
    md = render_markdown(report)
    assert md.count("<details>") == md.count("</details>") == len(report.findings) == 4
    assert "<summary><b>1. rds_oversized</b> — <code>aws_db_instance.orders</code> — saves $1,080.40/mo (medium confidence)</summary>" in md
    assert "**Confidence:** 🟡 medium" in md
    assert "**Why:** Peak connection demand" in md


def test_suggestion_blocks(report: Report) -> None:
    md = render_markdown(report)
    assert "Suggested change to `demo-repo/terraform/rds.tf` (line 24):\n\n```suggestion\n  instance_class         = \"db.m6g.large\"\n```" in md
    assert md.count("```suggestion") == 6  # rds, staging, cache, and NAT: eip + nat + route block


def test_evidence_links(report: Report) -> None:
    plain = render_markdown(report)
    assert "- Code: `demo-repo/app/db.py:16` — create_engine" in plain
    linked = render_markdown(report, LinkContext("https://github.com", "acme/shop", "abc123"))
    assert "[`demo-repo/app/db.py:16`](https://github.com/acme/shop/blob/abc123/demo-repo/app/db.py#L16)" in linked


def test_link_context_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert LinkContext.from_env() is None
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    monkeypatch.setenv("GITHUB_SHA", "merge-sha")
    assert LinkContext.from_env(sha="head-sha").sha == "head-sha"  # type: ignore[union-attr]


def test_pricing_note_and_patch_status(report: Report) -> None:
    md = render_markdown(report)
    assert "> **Note:** Approximate AWS on-demand pricing snapshot" in md
    assert "⚠️ unverified" in md
    assert "Not run: terraform fmt — terraform CLI not found" in md


def test_failed_patch_lists_reasons(report: Report) -> None:
    failed = report.patches[0].model_copy(update={
        "status": "failed",
        "checks": [ValidationCheck(name="savings", status="failed", detail="finding claims $5 but re-pricing gives $4")],
    })
    md = render_markdown(report.model_copy(update={"patches": [failed, *report.patches[1:]]}))
    assert "**Patch:** ❌ failed" in md
    assert "- ❌ savings: finding claims $5 but re-pricing gives $4" in md


def test_no_findings() -> None:
    md = render_markdown(Report(pricing_note="Approximate."))
    assert "No over-provisioned resources found" in md
    assert "<details>" not in md and "> **Note:** Approximate." in md


# --------------------------------------------------------------------------- GitHub review suggestions


DIFF = """\
diff --git a/demo-repo/terraform/rds.tf b/demo-repo/terraform/rds.tf
--- a/demo-repo/terraform/rds.tf
+++ b/demo-repo/terraform/rds.tf
@@ -20,6 +20,7 @@ resource "aws_db_instance" "orders" {
   identifier             = "${local.app}-prod"
@@ -50 +51,2 @@
diff --git a/old.tf b/old.tf
--- a/old.tf
+++ /dev/null
@@ -1,3 +0,0 @@
"""


def test_parse_diff_visible_lines() -> None:
    visible = parse_diff_visible_lines(DIFF)
    assert visible == {"demo-repo/terraform/rds.tf": set(range(20, 27)) | {51, 52}}


def test_suggestion_comments_only_inside_diff(report: Report) -> None:
    visible = {"demo-repo/terraform/rds.tf": set(range(1, 200)), "demo-repo/terraform/cache.tf": set(range(1, 10))}
    comments = suggestion_comments(report, visible)
    # rds.tf hunks (orders line 24, staging line 52) are visible; cache.tf hunk (lines 8-21) is not fully visible.
    assert [(c["path"], c["line"]) for c in comments] == [("demo-repo/terraform/rds.tf", 24), ("demo-repo/terraform/rds.tf", 52)]
    assert "start_line" not in comments[0]
    assert "```suggestion\n  instance_class         = \"db.m6g.large\"\n```" in comments[0]["body"]


def test_multiline_suggestion_and_dedupe(report: Report) -> None:
    visible = {"demo-repo/terraform/cache.tf": set(range(1, 40))}
    (comment,) = suggestion_comments(report, visible)
    assert comment["start_line"] == 8 and comment["line"] == 21 and comment["start_side"] == "RIGHT"
    marker = comment["body"].splitlines()[0]
    assert suggestion_comments(report, visible, existing=f"some text\n{marker}\n") == []


def test_failed_patches_are_not_suggested(report: Report) -> None:
    failed = [p.model_copy(update={"status": "failed"}) for p in report.patches]
    visible = {c.path: set(range(1, 500)) for p in report.patches for c in p.changes}
    assert suggestion_comments(report.model_copy(update={"patches": failed}), visible) == []


def test_review_payload() -> None:
    payload = review_payload([{"path": "a.tf", "line": 1, "side": "RIGHT", "body": "x"}], "sha1")
    assert payload["commit_id"] == "sha1" and payload["event"] == "COMMENT" and len(payload["comments"]) == 1


def test_patch_for(report: Report) -> None:
    f = report.findings[0]
    assert report.patch_for(f).resource_address == f.resource_address  # type: ignore[union-attr]
    assert Report(findings=[f]).patch_for(f) is None
    assert isinstance(report.patches[0], Patch)
