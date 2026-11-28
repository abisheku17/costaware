"""End-to-end analysis shared by the CLI and the HTTP API."""

from __future__ import annotations

from pathlib import Path

from costaware.code_analyzer import LLMClient, analyze_code
from costaware.models import Report
from costaware.patcher import generate_patches
from costaware.pricing import Pricing
from costaware.rules import run_rules
from costaware.terraform_parser import parse_directory
from costaware.validator import TerraformRunner, total_monthly_cost, validate_patches


def run_analysis(
    tf_dir: str | Path,
    code_dir: str | Path,
    *,
    relative_to: str | Path | None = None,
    patch: bool = True,
    pricing: Pricing | None = None,
    llm: LLMClient | None = None,
    terraform: TerraformRunner | None = None,
) -> Report:
    """Parse Terraform, extract app requirements, run rules, and (optionally) patch + validate."""
    pricing = pricing or Pricing.load()
    resources = parse_directory(tf_dir, relative_to=relative_to)
    requirements = analyze_code(code_dir, llm=llm, relative_to=relative_to)
    findings = run_rules(resources, requirements, pricing)
    patches = []
    if patch and findings:
        patches = validate_patches(
            generate_patches(findings, resources, tf_dir), findings, tf_dir, requirements, pricing, terraform=terraform
        )
    return Report(
        findings=findings,
        patches=patches,
        pricing_note=pricing.note,
        baseline_monthly_cost=total_monthly_cost(resources, pricing),
        warnings=requirements.warnings,
    )
