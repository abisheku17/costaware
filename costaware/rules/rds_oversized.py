"""Rule rds_oversized: RDS class far exceeds peak connection demand.

Peak demand = (pool_size + max_overflow) per process x workers per container x ECS max tasks.
Capacity  = the engine's default max_connections, derived from instance memory.
Suggests the cheapest class whose max_connections leaves >= 30% headroom over demand.
Never suggests a class whose capacity is below demand.
Burstable classes (db.t*) are only suggested when the database is tagged/named dev or staging;
for production or unknown environments their CPU-credit throttling is too risky.
"""

from __future__ import annotations

from costaware.models import AppRequirements, Confidence, Evidence, Finding, Resource
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules._common import (
    ENVIRONMENT_TAG_KEYS,
    ServiceScale,
    as_bool,
    by_type,
    ecs_service_scales,
    environment_of,
    mentions,
    money,
    task_definition_for,
    tf_evidence,
)

RULE_ID = "rds_oversized"
HEADROOM = 0.30  # demand may use at most 70% of max_connections


def is_burstable(instance_class: str) -> bool:
    return instance_class.startswith("db.t")


def burstable_policy(db: Resource) -> tuple[bool, str, Evidence | None]:
    """(burstable allowed, sentence for the explanation, environment evidence)."""
    env, evidence, _ = environment_of(db)
    if env is not None:
        return True, (f"Burstable (db.t*) classes were considered because the environment is {env}; "
                      f"their CPU credits suit non-production load."), evidence
    tag = next((f'{k} = "{v}"' for k, v in db.tags.items() if k.lower() in ENVIRONMENT_TAG_KEYS), None)
    why = f"the environment is production (tag {tag})" if tag else "the environment is unknown (no dev/staging tag or name)"
    return False, (f"Burstable (db.t*) classes were not considered because {why}; they can be throttled "
                   f"when CPU credits run out."), None


def required_capacity(demand: int) -> int:
    """Smallest max_connections that keeps demand at or below 70% of capacity: ceil(demand / 0.7)."""
    return -(-demand * 10 // 7)


def check(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[Finding]:
    if not requirements.db_pools or requirements.workers is None:
        return []  # demand unknown: never guess
    per_process = sum(p.peak_connections for p in requirements.db_pools)
    workers = requirements.workers.workers

    findings = []
    for db in by_type(resources, "aws_db_instance"):
        scales = [s for s in ecs_service_scales(resources) if _service_uses_db(s.service, db, resources)]
        if not scales:
            continue  # this DB is not wired to the analyzed service (e.g. a staging copy)
        max_tasks = sum(s.max_tasks for s in scales)
        demand = per_process * workers * max_tasks
        finding = _evaluate(db, demand, per_process, workers, max_tasks, scales, requirements, pricing)
        if finding:
            findings.append(finding)
    return findings


def _service_uses_db(service: Resource, db: Resource, resources: list[Resource]) -> bool:
    td = task_definition_for(service, resources)
    return td is not None and mentions(td.attributes, db.address)


def _evaluate(
    db: Resource,
    demand: int,
    per_process: int,
    workers: int,
    max_tasks: int,
    scales: list[ServiceScale],
    requirements: AppRequirements,
    pricing: Pricing,
) -> Finding | None:
    current_class = str(db.get("instance_class"))
    engine = str(db.get("engine", "postgres"))
    try:
        current_cost = pricing.resource_monthly_cost(db)
        current_capacity = pricing.rds_max_connections(current_class, engine)
        candidates = pricing.rds_classes(engine)
    except PricingLookupError:
        return None
    if current_cost is None or requirements.workers is None:
        return None

    needed = required_capacity(demand)
    storage_type = str(db.get("storage_type") or ("io1" if db.get("iops") else "gp2"))
    storage = dict(
        multi_az=as_bool(db.get("multi_az", False)),
        storage_gb=float(db.get("allocated_storage", 20)),
        storage_type=storage_type,
        iops=int(db.get("iops")) if db.get("iops") else None,
    )

    allow_burstable, policy_note, env_evidence = burstable_policy(db)
    for candidate in candidates:  # cheapest first
        if is_burstable(candidate) and not allow_burstable:
            continue
        capacity = pricing.rds_max_connections(candidate, engine)
        if capacity < needed:
            continue
        if capacity < demand:  # unreachable given needed > demand; kept as an explicit guard
            continue
        proposed = pricing.rds_instance_monthly(candidate, engine, **storage)
        if candidate == current_class or proposed.monthly_usd >= current_cost.monthly_usd:
            return None  # the current class is already the cheapest that fits
        return Finding(
            rule_id=RULE_ID,
            resource_address=db.address,
            confidence=Confidence.MEDIUM,
            current_monthly_cost=current_cost.monthly_usd,
            proposed_monthly_cost=proposed.monthly_usd,
            terraform_evidence=[
                tf_evidence(db, "instance_class", f"instance_class = {current_class} (default max_connections ~{current_capacity})"),
                *[s.evidence for s in scales],
                *([env_evidence] if env_evidence else []),
            ],
            code_evidence=[*[p.evidence for p in requirements.db_pools], requirements.workers.evidence],
            explanation=(
                f"Peak connection demand is {per_process} per process (pool_size + max_overflow) x {workers} workers "
                f"x {max_tasks} ECS tasks = {demand} connections. {current_class} allows ~{current_capacity} connections "
                f"by default, about {current_capacity / max(demand, 1):.0f}x what is needed. {candidate} allows "
                f"~{capacity} connections, keeping demand at {demand / capacity:.0%} of capacity (at least "
                f"{HEADROOM:.0%} headroom), and costs {money(proposed.monthly_usd)}/mo instead of "
                f"{money(current_cost.monthly_usd)}/mo. {policy_note} This sizing considers connection capacity only; check CPU and "
                f"memory metrics before applying."
            ),
            proposed_change={"instance_class": candidate},
        )
    return None  # no priced class serves the demand with headroom: do not downsize


def safety_violations(resources: list[Resource], requirements: AppRequirements, pricing: Pricing) -> list[str]:
    """Databases whose default max_connections leaves less than 30% headroom over peak demand."""
    if not requirements.db_pools or requirements.workers is None:
        return []
    per_process = sum(p.peak_connections for p in requirements.db_pools)
    problems = []
    for db in by_type(resources, "aws_db_instance"):
        scales = [s for s in ecs_service_scales(resources) if _service_uses_db(s.service, db, resources)]
        if not scales:
            continue
        demand = per_process * requirements.workers.workers * sum(s.max_tasks for s in scales)
        try:
            capacity = pricing.rds_max_connections(str(db.get("instance_class")), str(db.get("engine", "postgres")))
        except PricingLookupError:
            continue
        if capacity < required_capacity(demand):
            problems.append(
                f"{db.address}: {db.get('instance_class')} allows ~{capacity} connections, "
                f"below the {required_capacity(demand)} needed for {demand} connections with {HEADROOM:.0%} headroom"
            )
    return problems
