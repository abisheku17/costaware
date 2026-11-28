"""Rule unused_cache: ElastiCache provisioned but no redis/memcached client in code.

Decided only by the deterministic import scan (AppRequirements.imports), never by the LLM.
"""

from __future__ import annotations

from costaware.models import AppRequirements, Confidence, Finding, Resource
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules._common import by_type, fallback_code_evidence, money, python_file_count, tf_evidence

RULE_ID = "unused_cache"


def check(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[Finding]:
    n_files = python_file_count(requirements)
    if requirements.uses_cache or n_files == 0:
        return []
    # A file we could not parse might hide a cache import.
    parse_failures = [w for w in requirements.warnings if w.startswith("could not parse")]
    confidence = Confidence.MEDIUM if parse_failures else Confidence.HIGH

    findings = []
    for cache in by_type(resources, "aws_elasticache_cluster", "aws_elasticache_replication_group"):
        try:
            cost = pricing.resource_monthly_cost(cache, resources)
        except PricingLookupError:
            continue
        if cost is None:
            continue
        engine = cache.get("engine", "redis")
        node_type = cache.get("node_type")
        findings.append(
            Finding(
                rule_id=RULE_ID,
                resource_address=cache.address,
                confidence=confidence,
                current_monthly_cost=cost.monthly_usd,
                proposed_monthly_cost=0.0,
                terraform_evidence=[tf_evidence(cache, "node_type", f"{engine} cache, node_type = {node_type}")],
                code_evidence=[
                    fallback_code_evidence(
                        requirements,
                        f"No redis/memcached client library is imported in any of the {n_files} analyzed Python files",
                    )
                ],
                explanation=(
                    f"{cache.address} runs a {node_type} {engine} node ({money(cost.monthly_usd)}/mo), but the application "
                    f"never imports a redis or memcached client, so nothing can connect to it. Removing the cache "
                    f"saves the full cost; its subnet group is free and can be cleaned up afterwards."
                    + (" Some files could not be parsed, so confidence is reduced." if parse_failures else "")
                ),
                proposed_change={"__remove__": True},
            )
        )
    return findings


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[str]:
    """The code imports a cache client but no cache is provisioned."""
    if requirements.uses_cache and not by_type(resources, "aws_elasticache_cluster", "aws_elasticache_replication_group"):
        modules = ", ".join(sorted({i.module for i in requirements.cache_imports}))
        return [f"code imports a cache client ({modules}) but no ElastiCache resource remains"]
    return []
