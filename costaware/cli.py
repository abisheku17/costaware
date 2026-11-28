"""Command-line entry point.

    python -m costaware demo                                  # demo-repo, offline, with patches
    python -m costaware analyze --tf-dir X --code-dir Y [--patch] [--diff] [--markdown comment.md]
    python -m costaware resources --tf-dir X                  # every resource with its monthly cost
    python -m costaware inspect-code --code-dir Y             # requirements extracted from the code
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import textwrap
from pathlib import Path
from typing import TextIO

from costaware.code_analyzer import CodeAnalysisError, analyze_code
from costaware.github import diff_visible_lines, review_payload, suggestion_comments
from costaware.models import Report
from costaware.pipeline import run_analysis
from costaware.pricing import Pricing, PricingLookupError
from costaware.reporter import LinkContext, render_markdown
from costaware.terraform_parser import TerraformParseError, parse_directory

DEMO_REPO = Path(__file__).resolve().parent.parent / "demo-repo"


class CLIError(Exception):
    pass


def _width() -> int:
    return max(60, min(shutil.get_terminal_size((100, 24)).columns, 110))


def _wrap(text: str, indent: str) -> str:
    return textwrap.fill(text, width=_width(), initial_indent=indent, subsequent_indent=indent)


def _load_pricing(path: Path | None) -> Pricing:
    try:
        return Pricing.load(path)
    except FileNotFoundError as exc:
        raise CLIError(f"pricing file not found: {exc.filename}") from exc
    except ValueError as exc:
        raise CLIError(f"pricing file is invalid: {exc}") from exc


# --------------------------------------------------------------------------- resources / inspect-code


def _cmd_resources(args: argparse.Namespace, out: TextIO) -> int:
    resources = parse_directory(args.tf_dir)
    pricing = _load_pricing(args.pricing)

    rows: list[tuple[str, str, str]] = []
    total = 0.0
    warnings: list[str] = []
    for r in resources:
        try:
            estimate = pricing.resource_monthly_cost(r, resources)
        except PricingLookupError as exc:
            rows.append((r.address, str(r.location), "unknown"))
            warnings.append(str(exc))
            continue
        if estimate is None:
            cost = "-"
        else:
            cost = f"${estimate.monthly_usd:,.2f}"
            total += estimate.monthly_usd
        rows.append((r.address, str(r.location), cost))

    if not rows:
        print(f"No resources found in {args.tf_dir}.", file=out)
        return 0
    headers = ("RESOURCE", "LOCATION", "MONTHLY")
    widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(headers)]

    def fmt(row: tuple[str, str, str]) -> str:
        return f"{row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]:>{widths[2]}}"

    rule = "  ".join("-" * w for w in widths)
    print(fmt(headers), rule, *map(fmt, rows), rule, sep="\n", file=out)
    print(fmt(("TOTAL", f"{len(resources)} resources", f"${total:,.2f}")), file=out)
    print(file=out)
    for w in warnings:
        print(f"warning: {w}", file=out)
    print("'-' = no fixed monthly cost (free, usage-based, or priced on another resource).", file=out)
    print(_wrap(f"Note: {pricing.note}", ""), file=out)
    return 0


def _cmd_inspect_code(args: argparse.Namespace, out: TextIO) -> int:
    requirements = analyze_code(args.code_dir)
    payload = requirements.model_dump(mode="json")
    payload["derived"] = {
        "uses_cache": requirements.uses_cache,
        "aws_services_used": requirements.aws_services_used,
        "public_internet_calls": len(requirements.public_internet_calls),
    }
    print(json.dumps(payload, indent=2), file=out)
    return 0


# --------------------------------------------------------------------------- analyze


def _cmd_analyze(args: argparse.Namespace, out: TextIO) -> int:
    pricing = _load_pricing(args.pricing)
    report = run_analysis(args.tf_dir, args.code_dir, patch=args.patch, pricing=pricing)

    if args.markdown:
        args.markdown.write_text(render_markdown(report, LinkContext.from_env(sha=args.head_sha)), encoding="utf-8")
    if args.review_json:
        if not args.diff_base or not args.head_sha:
            raise CLIError("--review-json needs --diff-base and --head-sha")
        existing = args.existing_comments.read_text(encoding="utf-8") if args.existing_comments else ""
        comments = suggestion_comments(report, diff_visible_lines(args.diff_base), existing)
        args.review_json.write_text(json.dumps(review_payload(comments, args.head_sha) if comments else {}, indent=2), encoding="utf-8")

    if args.json:
        print(report.model_dump_json(indent=2), file=out)
    else:
        print_report(report, out, show_diff=args.diff)
        if args.markdown:
            print(f"PR comment written to {args.markdown}", file=out)
    return 0


def _cmd_demo(args: argparse.Namespace, out: TextIO) -> int:
    if not DEMO_REPO.is_dir():
        raise CLIError(f"demo-repo not found at {DEMO_REPO}")
    if not args.live:
        os.environ["COSTAWARE_MOCK_LLM"] = "1"
    args.tf_dir, args.code_dir = DEMO_REPO / "terraform", DEMO_REPO
    args.patch, args.pricing, args.json = True, None, False
    args.review_json = args.head_sha = args.diff_base = args.existing_comments = None
    return _cmd_analyze(args, out)


def print_report(report: Report, out: TextIO, show_diff: bool = False) -> None:
    n = len(report.findings)
    print(file=out)
    if not n:
        print("CostAware: no over-provisioned resources found.", file=out)
    else:
        print(f"CostAware: {n} finding{'s' * (n != 1)}, ${report.total_monthly_savings:,.2f}/mo potential savings "
              f"(${report.current_monthly_cost:,.2f} -> ${report.optimized_monthly_cost:,.2f} for flagged resources)", file=out)
        print(file=out)
        rows = [("#", "RULE", "RESOURCE", "CONF", "CURRENT", "PROPOSED", "SAVES", "PATCH")]
        for i, f in enumerate(report.findings, start=1):
            patch = report.patch_for(f)
            rows.append((str(i), f.rule_id, f.resource_address, f.confidence.value, f"${f.current_monthly_cost:,.2f}",
                         f"${f.proposed_monthly_cost:,.2f}", f"${f.savings:,.2f}", patch.status if patch else "-"))
        widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
        right = {0, 4, 5, 6}
        for r in rows:
            print("  " + "  ".join(v.rjust(w) if c in right else v.ljust(w) for c, (v, w) in enumerate(zip(r, widths))).rstrip(), file=out)

        for i, f in enumerate(report.findings, start=1):
            print(file=out)
            print(f"{i}. {f.rule_id} | {f.resource_address}", file=out)
            print(_wrap(f.explanation, "   "), file=out)
            evidence = [("terraform", e) for e in f.terraform_evidence] + [("code", e) for e in f.code_evidence]
            loc_width = max(len(str(e.location)) for _, e in evidence)
            for kind, e in evidence:
                print(f"   {kind:<9}  {str(e.location):<{loc_width}}  {e.detail}", file=out)
            patch = report.patch_for(f)
            if patch:
                print(f"   patch [{patch.status}]: {patch.summary}", file=out)
                for c in patch.checks:
                    # A missing Terraform CLI is explained once in the footer.
                    if c.status == "failed" or (c.status == "skipped" and "CLI not found" not in c.detail):
                        print(_wrap(f"{c.status}: {c.name} - {c.detail}", "     "), file=out)
                if show_diff and patch.diff:
                    print(textwrap.indent(patch.diff.rstrip(), "     "), file=out)

    if report.patches:
        counts = {s: sum(p.status == s for p in report.patches) for s in ("validated", "unverified", "failed")}
        print(file=out)
        print("Patches: " + ", ".join(f"{v} {k}" for k, v in counts.items() if v) + ("" if show_diff else "  (use --diff to show them)"), file=out)
        if counts["unverified"]:
            print(_wrap("Unverified = every check passed except terraform fmt/validate, which need the Terraform CLI "
                        "(install it or set COSTAWARE_TERRAFORM).", ""), file=out)
    for w in report.warnings:
        print(f"warning: {w}", file=out)
    print(_wrap(f"Note: {report.pricing_note}", ""), file=out)


# --------------------------------------------------------------------------- parser / main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="costaware", description="Application-aware IaC cost refactoring.")
    sub = parser.add_subparsers(dest="command", required=True)

    def mock_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--mock-llm", action="store_true", help="Use the offline LLM fixture (same as COSTAWARE_MOCK_LLM=1).")

    demo = sub.add_parser("demo", help="Analyze demo-repo offline (mock LLM) and validate patches.")
    demo.add_argument("--live", action="store_true", help="Call the real LLM instead of the fixture.")
    demo.add_argument("--diff", action="store_true", help="Show each patch as a diff.")
    demo.add_argument("--markdown", type=Path, default=None, help="Also write the PR comment Markdown to this file.")
    demo.set_defaults(func=_cmd_demo)

    ana = sub.add_parser("analyze", help="Analyze Terraform + application code and list cost findings.")
    ana.add_argument("--tf-dir", type=Path, required=True, help="Directory with the .tf files.")
    ana.add_argument("--code-dir", type=Path, required=True, help="Root of the Python application.")
    ana.add_argument("--patch", action="store_true", help="Generate and validate a Terraform patch per finding.")
    ana.add_argument("--diff", action="store_true", help="Show each patch as a diff (with --patch).")
    ana.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    ana.add_argument("--markdown", type=Path, default=None, help="Write the PR comment Markdown to this file.")
    ana.add_argument("--pricing", type=Path, default=None, help="Override the pricing dataset.")
    mock_flag(ana)
    gh = ana.add_argument_group("GitHub review suggestions (used by the workflow)")
    gh.add_argument("--review-json", type=Path, default=None, help="Write a review payload with suggestion comments.")
    gh.add_argument("--diff-base", default=None, help="Git ref of the PR base.")
    gh.add_argument("--head-sha", default=None, help="PR head commit (for links and suggestions).")
    gh.add_argument("--existing-comments", type=Path, default=None, help="Existing review comment text, to skip duplicates.")
    ana.set_defaults(func=_cmd_analyze)

    res = sub.add_parser("resources", help="List Terraform resources with estimated monthly cost.")
    res.add_argument("--tf-dir", type=Path, required=True)
    res.add_argument("--pricing", type=Path, default=None, help="Override the pricing dataset.")
    res.set_defaults(func=_cmd_resources)

    insp = sub.add_parser("inspect-code", help="Print the requirements extracted from the code as JSON.")
    insp.add_argument("--code-dir", type=Path, required=True)
    mock_flag(insp)
    insp.set_defaults(func=_cmd_inspect_code)
    return parser


def main(argv: list[str] | None = None, out: TextIO | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "mock_llm", False):
        os.environ["COSTAWARE_MOCK_LLM"] = "1"
    for name in ("tf_dir", "code_dir"):
        path = getattr(args, name, None)
        if path is not None and not Path(path).is_dir():
            print(f"error: --{name.replace('_', '-')} {path}: directory not found", file=sys.stderr)
            return 1
    try:
        return int(args.func(args, out or sys.stdout))
    except (TerraformParseError, CodeAnalysisError, CLIError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
