"""Rule nonprod_multi_az: Multi-AZ or provisioned IOPS on dev/staging databases."""

from __future__ import annotations

from typing import Any

from costaware.models import AppRequirements, Confidence, Evidence, Finding, Resource
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules._common import as_bool, by_type, environment_of, fallback_code_evidence, money, tf_evidence

RULE_ID = "nonprod_multi_az"


def check(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[Finding]:
    findings = []
    for db in by_type(resources, "aws_db_instance"):
        env, env_evidence, from_tag = environment_of(db)
        if env is None or env_evidence is None:
            continue

        multi_az = as_bool(db.get("multi_az", False))
        storage_type = str(db.get("storage_type") or ("io1" if db.get("iops") else "gp2"))
        piops = storage_type in ("io1", "io2") or (storage_type == "gp3" and db.get("iops") is not None)
        if not (multi_az or piops):
            continue

        change: dict[str, Any] = {}
        tf_ev: list[Evidence] = [env_evidence]
        problems = []
        if multi_az:
            change["multi_az"] = False
            tf_ev.append(tf_evidence(db, "multi_az", "multi_az = true"))
            problems.append("a Multi-AZ standby")
        if piops:
            change["storage_type"] = "gp3"
            change["iops"] = None
            tf_ev.append(tf_evidence(db, "iops" if db.get("iops") else "storage_type", f"storage_type = {storage_type}, iops = {db.get('iops')}"))
            problems.append("provisioned IOPS")

        try:
            current = pricing.resource_monthly_cost(db)
            proposed = pricing.rds_instance_monthly(
                instance_class=str(db.get("instance_class")),
                engine=str(db.get("engine", "postgres")),
                multi_az=False,
                storage_gb=float(db.get("allocated_storage", 20)),
                storage_type="gp3" if piops else storage_type,
                iops=None,
            )
        except PricingLookupError:
            continue
        if current is None or proposed.monthly_usd >= current.monthly_usd:
            continue

        code_ev = [p.evidence for p in requirements.db_pools] or [
            fallback_code_evidence(requirements, "No application code depends on database high availability")
        ]
        findings.append(
            Finding(
                rule_id=RULE_ID,
                resource_address=db.address,
                confidence=Confidence.HIGH if from_tag else Confidence.MEDIUM,
                current_monthly_cost=current.monthly_usd,
                proposed_monthly_cost=proposed.monthly_usd,
                terraform_evidence=tf_ev,
                code_evidence=code_ev,
                explanation=(
                    f"{db.address} is a {env} database ({env_evidence.detail}) but pays for {' and '.join(problems)}. "
                    f"Non-production environments rarely need a synchronous standby or guaranteed IOPS; "
                    f"turning these off cuts the cost from {money(current.monthly_usd)}/mo to {money(proposed.monthly_usd)}/mo. "
                    f"The instance class is unchanged."
                ),
                proposed_change=change,
            )
        )
    return findings


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[str]:
    """Production databases (not identified as non-prod) without Multi-AZ."""
    problems = []
    for db in by_type(resources, "aws_db_instance"):
        env, _, _ = environment_of(db)
        if env is None and not as_bool(db.get("multi_az", False)):
            problems.append(f"{db.address}: production database without Multi-AZ")
    return problems
