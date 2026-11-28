"""Detection rules. Each rule is a pure function: (resources, requirements, pricing) -> list[Finding]."""

from __future__ import annotations

from collections.abc import Callable

from costaware.models import AppRequirements, Finding, Resource
from costaware.pricing import Pricing
from costaware.rules import (
    lambda_overprovisioned_memory,
    nat_gateway_unneeded,
    nonprod_multi_az,
    rds_oversized,
    unused_cache,
)

Rule = Callable[[list[Resource], AppRequirements, Pricing], list[Finding]]

ALL_RULES: dict[str, Rule] = {
    unused_cache.RULE_ID: unused_cache.check,
    rds_oversized.RULE_ID: rds_oversized.check,
    nonprod_multi_az.RULE_ID: nonprod_multi_az.check,
    nat_gateway_unneeded.RULE_ID: nat_gateway_unneeded.check,
    lambda_overprovisioned_memory.RULE_ID: lambda_overprovisioned_memory.check,
}


SafetyCheck = Callable[[list[Resource], AppRequirements, Pricing], list[str]]

# Invariants a patched config must not newly violate (checked by validator.py).
SAFETY_CHECKS: dict[str, SafetyCheck] = {
    unused_cache.RULE_ID: unused_cache.safety_violations,
    rds_oversized.RULE_ID: rds_oversized.safety_violations,
    nonprod_multi_az.RULE_ID: nonprod_multi_az.safety_violations,
    nat_gateway_unneeded.RULE_ID: nat_gateway_unneeded.safety_violations,
    lambda_overprovisioned_memory.RULE_ID: lambda_overprovisioned_memory.safety_violations,
}


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> set[str]:
    return {f"[{rule_id}] {msg}" for rule_id, check in SAFETY_CHECKS.items() for msg in check(resources, requirements, pricing)}


def run_rules(
    resources: list[Resource],
    requirements: AppRequirements,
    pricing: Pricing,
    rules: dict[str, Rule] | None = None,
) -> list[Finding]:
    """Run every rule and return findings sorted by monthly savings (largest first)."""
    findings: list[Finding] = []
    for rule in (rules or ALL_RULES).values():
        findings.extend(rule(resources, requirements, pricing))
    return sorted(findings, key=lambda f: (-f.savings, f.rule_id, f.resource_address))
