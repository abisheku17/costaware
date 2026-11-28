"""Rule lambda_overprovisioned_memory: Lambda memory >= 1024 MB for lightweight handlers."""

from __future__ import annotations

from costaware.models import AppRequirements, Confidence, Finding, Resource
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules._common import as_int, by_type, money, tf_evidence

RULE_ID = "lambda_overprovisioned_memory"
THRESHOLD_MB = 1024
TARGET_MB = 512  # conservative: Lambda CPU scales with memory


def check(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[Finding]:
    profiles = {p.handler: p for p in requirements.lambda_handlers}
    findings = []
    for fn in by_type(resources, "aws_lambda_function"):
        memory = as_int(fn.get("memory_size", 128))
        if memory is None or memory < THRESHOLD_MB:
            continue
        profile = profiles.get(str(fn.get("handler", "")))
        if profile is None or profile.workload != "lightweight":
            continue
        arch = str((fn.get("architectures") or ["x86_64"])[0])
        try:
            current = pricing.lambda_monthly(memory, arch)
            proposed = pricing.lambda_monthly(TARGET_MB, arch)
        except PricingLookupError:
            continue
        findings.append(
            Finding(
                rule_id=RULE_ID,
                resource_address=fn.address,
                confidence=Confidence.MEDIUM,
                current_monthly_cost=current.monthly_usd,
                proposed_monthly_cost=proposed.monthly_usd,
                terraform_evidence=[tf_evidence(fn, "memory_size", f"memory_size = {memory}")],
                code_evidence=[profile.evidence],
                explanation=(
                    f"{fn.address} is allocated {memory} MB, but its handler {profile.handler} does lightweight work "
                    f"({profile.reason}). Reducing memory to {TARGET_MB} MB changes the estimated cost from "
                    f"{money(current.monthly_usd)}/mo to {money(proposed.monthly_usd)}/mo. "
                    + " ".join(current.assumptions)
                    + " Confirm duration with CloudWatch before applying."
                ),
                proposed_change={"memory_size": TARGET_MB},
            )
        )
    return findings


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[str]:
    """Non-lightweight handlers below the threshold, or memory outside Lambda's 128-10240 MB range."""
    profiles = {p.handler: p for p in requirements.lambda_handlers}
    problems = []
    for fn in by_type(resources, "aws_lambda_function"):
        memory = as_int(fn.get("memory_size", 128))
        if memory is None:
            continue
        if not 128 <= memory <= 10240:
            problems.append(f"{fn.address}: memory_size {memory} is outside 128-10240 MB")
        profile = profiles.get(str(fn.get("handler", "")))
        if profile is not None and profile.workload == "heavy" and memory < THRESHOLD_MB:
            problems.append(f"{fn.address}: heavy workload with only {memory} MB")
    return problems
