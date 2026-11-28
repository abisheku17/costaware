"""Rule nat_gateway_unneeded: NAT gateway exists but code makes no outbound internet calls.

Flags only when (a) the deterministic scan finds no HTTP client import, (b) the LLM
found no public-internet endpoint, and (c) every AWS service the code uses has a VPC
endpoint in the Terraform.
"""

from __future__ import annotations

from costaware.models import AppRequirements, Confidence, Evidence, Finding, Resource
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules._common import by_type, fallback_code_evidence, mentions, money, python_file_count, tf_evidence

RULE_ID = "nat_gateway_unneeded"


def check(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[Finding]:
    if python_file_count(requirements) == 0:
        return []
    if requirements.http_client_imports or requirements.public_internet_calls:
        return []

    endpoints = by_type(resources, "aws_vpc_endpoint")
    covered: dict[str, Resource] = {}
    for svc in requirements.aws_services_used:
        ep = next((e for e in endpoints if str(e.get("service_name", "")).endswith(f".{svc}")), None)
        if ep is None:
            return []  # this AWS API would need the NAT (or a new endpoint): don't flag
        covered[svc] = ep

    findings = []
    for nat in by_type(resources, "aws_nat_gateway"):
        eips = [e for e in by_type(resources, "aws_eip") if mentions(nat.get("allocation_id"), e.address)]
        dependents = [r.address for r in resources if r is not nat and r.type != "aws_eip" and mentions(r.attributes, nat.address)]
        try:
            costs = [pricing.resource_monthly_cost(r, resources) for r in [nat, *eips]]
        except PricingLookupError:
            continue
        current = round(sum(c.monthly_usd for c in costs if c is not None), 2)

        tf_ev: list[Evidence] = [tf_evidence(nat, None, f"{nat.address} ({money(current)}/mo incl. Elastic IP, excl. data processing)")]
        tf_ev += [tf_evidence(ep, "service_name", f"VPC endpoint for {svc}: {ep.get('service_name')}") for svc, ep in covered.items()]

        code_ev: list[Evidence] = [c.evidence for c in requirements.aws_clients]
        code_ev.append(
            fallback_code_evidence(
                requirements,
                "No HTTP client library (requests, httpx, aiohttp, urllib.request, ...) is imported, and no public internet endpoint was found",
            )
        )
        services = ", ".join(requirements.aws_services_used) or "none"
        findings.append(
            Finding(
                rule_id=RULE_ID,
                resource_address=nat.address,
                confidence=Confidence.HIGH,
                current_monthly_cost=current,
                proposed_monthly_cost=0.0,
                terraform_evidence=tf_ev,
                code_evidence=code_ev,
                explanation=(
                    f"The application makes no outbound internet calls: no HTTP client is imported and the only AWS "
                    f"services it uses ({services}) are reachable through VPC endpoints already in the Terraform. "
                    f"{nat.address} therefore carries no needed traffic. Removing it"
                    + (f" with its Elastic IP ({', '.join(e.address for e in eips)})" if eips else "")
                    + f" saves {money(current)}/mo plus any data-processing charges."
                    + (f" Routes that point at it must also be removed: {', '.join(dependents)}." if dependents else "")
                ),
                proposed_change={"__remove__": True, "also_remove": [e.address for e in eips], "update_references": dependents},
            )
        )
    return findings


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[str]:
    """The code needs internet egress but no NAT gateway remains."""
    needs_internet = bool(requirements.http_client_imports or requirements.public_internet_calls)
    if needs_internet and not by_type(resources, "aws_nat_gateway"):
        return ["code makes outbound internet calls but no NAT gateway remains"]
    return []
