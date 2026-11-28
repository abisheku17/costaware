"""Render the Markdown PR comment from a Report."""

from __future__ import annotations

import os
from dataclasses import dataclass

from costaware.models import Confidence, Evidence, Finding, Patch, Report

COMMENT_MARKER = "<!-- costaware-report -->"

_CONFIDENCE = {Confidence.HIGH: "🟢 high", Confidence.MEDIUM: "🟡 medium", Confidence.LOW: "🔴 low"}
_STATUS = {
    "validated": "✅ validated",
    "unverified": "⚠️ unverified",
    "failed": "❌ failed",
    "pending": "⏳ not validated",
}


@dataclass(frozen=True)
class LinkContext:
    """Where evidence links point: {server}/{repo}/blob/{sha}/{path}#L{line}."""

    server_url: str
    repository: str
    sha: str

    @classmethod
    def from_env(cls, sha: str | None = None) -> LinkContext | None:
        repo = os.environ.get("GITHUB_REPOSITORY")
        sha = sha or os.environ.get("GITHUB_SHA")
        if not repo or not sha:
            return None
        return cls(os.environ.get("GITHUB_SERVER_URL", "https://github.com"), repo, sha)

    def url(self, path: str, line: int) -> str:
        return f"{self.server_url}/{self.repository}/blob/{self.sha}/{path}#L{line}"


def money(value: float) -> str:
    return f"${value:,.2f}"


def _evidence_line(kind: str, ev: Evidence, links: LinkContext | None) -> str:
    label = f"{ev.location.file}:{ev.location.line}"
    ref = f"[`{label}`]({links.url(ev.location.file, ev.location.line)})" if links else f"`{label}`"
    return f"- {kind}: {ref} — {ev.detail}"


def _patch_section(patch: Patch | None) -> list[str]:
    if patch is None:
        return ["**Patch:** not generated."]
    out = [f"**Patch:** {_STATUS[patch.status]} — {patch.summary}"]
    if patch.status == "failed":
        out += ["", *[f"- ❌ {e}" for e in patch.validation_errors]]
    elif patch.status == "unverified":
        skipped = [c for c in patch.checks if c.status == "skipped"]
        out += ["", "All other checks passed. Not run: " + "; ".join(f"{c.name} — {c.detail}" for c in skipped) + "."]
    elif patch.status == "validated":
        out += ["", "Checks: " + ", ".join(c.name for c in patch.checks if c.status == "passed") + "."]
        if patch.confirmed_savings is not None:
            out[-1] += f" Re-priced saving: {money(patch.confirmed_savings)}/mo."
    for change in patch.changes:
        for hunk in change.hunks:
            lines = f"line {hunk.start_line}" if hunk.start_line == hunk.end_line else f"lines {hunk.start_line}–{hunk.end_line}"
            out += ["", f"Suggested change to `{change.path}` ({lines}):", "", "```suggestion", *hunk.replacement, "```"]
    return out


def _finding_section(index: int, finding: Finding, patch: Patch | None, links: LinkContext | None) -> list[str]:
    summary = (
        f"<b>{index}. {finding.rule_id}</b> — <code>{finding.resource_address}</code> — "
        f"saves {money(finding.savings)}/mo ({finding.confidence.value} confidence)"
    )
    return [
        "<details>",
        f"<summary>{summary}</summary>",
        "",
        f"**Confidence:** {_CONFIDENCE[finding.confidence]} · **Cost:** {money(finding.current_monthly_cost)}/mo → "
        f"{money(finding.proposed_monthly_cost)}/mo",
        "",
        f"**Why:** {finding.explanation}",
        "",
        "**Evidence**",
        "",
        *[_evidence_line("Terraform", ev, links) for ev in finding.terraform_evidence],
        *[_evidence_line("Code", ev, links) for ev in finding.code_evidence],
        "",
        *_patch_section(patch),
        "",
        "</details>",
        "",
    ]


def render_markdown(report: Report, links: LinkContext | None = None) -> str:
    out = [COMMENT_MARKER, "## CostAware cost review", ""]
    if not report.findings:
        out += ["No over-provisioned resources found for this change. 🎉", ""]
    else:
        yearly = report.total_monthly_savings * 12
        out += [
            f"Found **{len(report.findings)}** resource(s) provisioned beyond what the application needs.",
            "",
            "| | Monthly |",
            "|---|---:|",
            f"| Current cost (flagged resources) | {money(report.current_monthly_cost)} |",
            f"| Optimized cost | {money(report.optimized_monthly_cost)} |",
            f"| **Monthly savings** | **{money(report.total_monthly_savings)}** (~{money(yearly)}/yr) |",
            "",
        ]
        if report.baseline_monthly_cost is not None:
            after = max(report.baseline_monthly_cost - report.total_monthly_savings, 0.0)
            out += [f"All priced infrastructure: {money(report.baseline_monthly_cost)}/mo → ~{money(after)}/mo with every change applied.", ""]
        out += [
            "| # | Rule | Resource | Confidence | Current | Proposed | Savings | Patch |",
            "|---|---|---|---|---:|---:|---:|---|",
        ]
        for i, f in enumerate(report.findings, start=1):
            patch = report.patch_for(f)
            status = _STATUS[patch.status] if patch else "—"
            out.append(
                f"| {i} | `{f.rule_id}` | `{f.resource_address}` | {_CONFIDENCE[f.confidence]} | "
                f"{money(f.current_monthly_cost)} | {money(f.proposed_monthly_cost)} | **{money(f.savings)}** | {status} |"
            )
        out.append("")
        for i, f in enumerate(report.findings, start=1):
            out += _finding_section(i, f, report.patch_for(f), links)

    if report.warnings:
        out += ["**Analysis warnings:**", "", *[f"- {w}" for w in report.warnings], ""]
    out += [
        f"> **Note:** {report.pricing_note or 'Prices are an approximate snapshot.'} Savings exclude usage-based charges "
        "(data transfer, NAT data processing) unless stated.",
        ">",
        "> Requirements are extracted from the code by an LLM; every sizing decision, cost figure and patch check is "
        "computed deterministically. Suggestions apply with one click only on lines that are part of this PR's diff.",
        "",
        f"<sub>Generated by CostAware at {report.generated_at:%Y-%m-%d %H:%M UTC}.</sub>",
    ]
    return "\n".join(out) + "\n"
