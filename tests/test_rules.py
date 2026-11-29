from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from costaware.cli import main
from costaware.models import (
    AppRequirements,
    AWSClientUsage,
    Confidence,
    DBPoolConfig,
    Evidence,
    ImportRecord,
    LambdaHandlerProfile,
    OutboundEndpoint,
    Resource,
    SourceLocation,
    WorkerConfig,
)
from costaware.pricing import Pricing
from costaware.rules import (
    lambda_overprovisioned_memory,
    nat_gateway_unneeded,
    nonprod_multi_az,
    rds_oversized,
    run_rules,
    unused_cache,
)


@pytest.fixture(scope="module")
def pricing() -> Pricing:
    return Pricing.load()


# --------------------------------------------------------------------------- builders


def res(rtype: str, name: str, line: int = 1, tags: dict[str, str] | None = None, **attrs: Any) -> Resource:
    if tags is not None:
        attrs["tags"] = tags
    return Resource(
        type=rtype,
        name=name,
        attributes=attrs,
        tags=tags or {},
        location=SourceLocation(file="main.tf", line=line),
        attribute_lines={k: line + i + 1 for i, k in enumerate(attrs)},
    )


def ev(file: str = "app/db.py", line: int = 1, detail: str = "x") -> Evidence:
    return Evidence(location=SourceLocation(file=file, line=line), detail=detail)


def reqs(
    pool: tuple[int, int] | None = (5, 5),
    workers: int | None = 2,
    imports: list[tuple[str, str | None]] | None = None,
    **kwargs: Any,
) -> AppRequirements:
    return AppRequirements(
        db_pools=[DBPoolConfig(pool_size=pool[0], max_overflow=pool[1], evidence=ev(line=16))] if pool else [],
        workers=WorkerConfig(workers=workers, evidence=ev("gunicorn.conf.py", 3)) if workers else None,
        imports=[ImportRecord(module=m, category=c, location=SourceLocation(file="app/x.py", line=1)) for m, c in (imports or [])],  # type: ignore[arg-type]
        files_analyzed=kwargs.pop("files_analyzed", ["requirements.txt", "app/db.py", "app/main.py"]),
        **kwargs,
    )


def ecs_stack(db_address: str = "aws_db_instance.main", max_tasks: int = 2) -> list[Resource]:
    return [
        res("aws_ecs_task_definition", "api", cpu="512", memory="1024",
            container_definitions="${jsonencode([{environment = [{name = \"DATABASE_URL\", value = \"postgresql://u@${" + db_address + ".address}/db\"}]}])}"),
        res("aws_ecs_service", "api", task_definition="${aws_ecs_task_definition.api.arn}", desired_count=1, launch_type="FARGATE"),
        res("aws_appautoscaling_target", "api", resource_id="service/c/${aws_ecs_service.api.name}", min_capacity=1, max_capacity=max_tasks),
    ]


def db(name: str = "main", cls: str = "db.r6g.2xlarge", tags: dict[str, str] | None = None, **attrs: Any) -> Resource:
    base = dict(engine="postgres", instance_class=cls, allocated_storage=100, storage_type="gp3", multi_az=False)
    base.update(attrs)
    return res("aws_db_instance", name, tags=tags or {"environment": "production"}, **base)


# --------------------------------------------------------------------------- unused_cache


def test_unused_cache_flags_cache_without_client(pricing: Pricing) -> None:
    cache = res("aws_elasticache_cluster", "sessions", engine="redis", node_type="cache.r6g.large", num_cache_nodes=1)
    findings = unused_cache.check([cache], reqs(imports=[("sqlalchemy", "orm")]), pricing)
    assert len(findings) == 1
    f = findings[0]
    assert f.resource_address == "aws_elasticache_cluster.sessions"
    assert f.confidence == Confidence.HIGH
    assert f.proposed_monthly_cost == 0 and f.savings == pytest.approx(0.206 * 730, abs=0.01)
    assert f.proposed_change == {"__remove__": True}
    assert str(f.terraform_evidence[0].location) == "main.tf:3"  # node_type line
    assert str(f.code_evidence[0].location) == "requirements.txt:1"

    # The same cache is left alone when a redis client is imported (decided by the AST scan only).
    assert unused_cache.check([cache], reqs(imports=[("redis", "cache")]), pricing) == []


# --------------------------------------------------------------------------- rds_oversized


def test_rds_oversized_downsizes_to_cheapest_class_with_headroom(pricing: Pricing) -> None:
    # Staging: burstable classes are allowed, so the cheapest fitting class overall wins.
    resources = [db(tags={"environment": "staging"}), *ecs_stack()]
    findings = rds_oversized.check(resources, reqs(), pricing)
    assert len(findings) == 1
    f = findings[0]
    demand = (5 + 5) * 2 * 2
    new_class = f.proposed_change["instance_class"]
    capacity = pricing.rds_max_connections(new_class, "postgres")

    assert demand == 40
    assert capacity * 0.7 >= demand  # >= 30% headroom
    cheaper_fitting = [c for c in pricing.rds_classes("postgres") if pricing.rds_max_connections(c, "postgres") * 0.7 >= demand]
    assert new_class == cheaper_fitting[0] == "db.t4g.micro"  # cheapest that fits
    expected = pricing.rds_instance_monthly(new_class, "postgres", storage_gb=100, storage_type="gp3").monthly_usd
    assert f.proposed_monthly_cost == expected
    assert f.savings == pytest.approx((0.899 - 0.016) * 730, abs=0.02)  # same storage, smaller instance
    assert "= 40 connections" in f.explanation
    assert "Burstable (db.t*) classes were considered because the environment is staging" in f.explanation
    assert {str(e.location) for e in f.code_evidence} == {"app/db.py:16", "gunicorn.conf.py:3"}
    assert any("max_capacity = 2" in e.detail for e in f.terraform_evidence)
    assert any('environment = "staging"' in e.detail for e in f.terraform_evidence)


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        ({"environment": "production"}, 'the environment is production (tag environment = "production")'),
        ({"team": "orders"}, "the environment is unknown"),
    ],
)
def test_rds_oversized_skips_burstable_for_production_or_unknown(pricing: Pricing, tags: dict[str, str], reason: str) -> None:
    resources = [db(tags=tags), *ecs_stack()]
    (f,) = rds_oversized.check(resources, reqs(), pricing)
    new_class = f.proposed_change["instance_class"]
    assert not new_class.startswith("db.t")
    fitting = [c for c in pricing.rds_classes("postgres")
               if not c.startswith("db.t") and pricing.rds_max_connections(c, "postgres") >= rds_oversized.required_capacity(40)]
    assert new_class == fitting[0] == "db.m6g.large"  # cheapest non-burstable that fits
    assert f"Burstable (db.t*) classes were not considered because {reason}" in f.explanation


def test_rds_oversized_keeps_burstable_prod_db_when_no_non_burstable_is_cheaper(pricing: Pricing) -> None:
    # A production db.t4g.medium is cheaper than every non-burstable class: nothing to suggest.
    resources = [db(cls="db.t4g.medium"), *ecs_stack()]
    assert rds_oversized.check(resources, reqs(), pricing) == []


def test_rds_oversized_uses_mysql_formula(pricing: Pricing) -> None:
    # MySQL: max_connections = memory / 12582880 (vs 9531392 for Postgres), so the cut-off differs.
    # 10 x 2 x 4 = 80 connections -> needs 115. db.t4g.small: Postgres ~202, MySQL ~153 (fits both);
    # db.t4g.micro: Postgres ~101, MySQL ~76 (fits neither).
    resources = [db(tags={"environment": "staging"}, engine="mysql"), *ecs_stack(max_tasks=4)]
    (f,) = rds_oversized.check(resources, reqs(), pricing)
    assert f.proposed_change["instance_class"] == "db.t4g.small"
    assert f"allows ~{int(2 * 1024**3 * 0.9 // 12582880)} connections" in f.explanation


def test_rds_oversized_declines_when_connection_demand_is_high(pricing: Pricing) -> None:
    # (20 + 30) x 8 workers x 10 tasks = 4000 connections; needs ceil(4000 / 0.7) = 5715 > the 5000 Postgres cap.
    resources = [db(cls="db.r6g.2xlarge"), *ecs_stack(max_tasks=10)]
    assert rds_oversized.check(resources, reqs(pool=(20, 30), workers=8), pricing) == []


def test_rds_oversized_never_proposes_below_demand(pricing: Pricing) -> None:
    # 10 x 4 x 6 = 240 connections -> needs >= 343; t4g.micro/small (101/202) must be skipped.
    resources = [db(), *ecs_stack(max_tasks=6)]
    (f,) = rds_oversized.check(resources, reqs(workers=4), pricing)
    capacity = pricing.rds_max_connections(f.proposed_change["instance_class"], "postgres")
    assert capacity >= rds_oversized.required_capacity(240) >= 240


def test_rds_oversized_ignores_db_not_used_by_service(pricing: Pricing) -> None:
    resources = [db("staging", cls="db.r6g.2xlarge"), *ecs_stack(db_address="aws_db_instance.prod")]
    assert rds_oversized.check(resources, reqs(), pricing) == []


def test_rds_oversized_needs_known_demand(pricing: Pricing) -> None:
    resources = [db(), *ecs_stack()]
    assert rds_oversized.check(resources, reqs(workers=None), pricing) == []
    assert rds_oversized.check(resources, reqs(pool=None), pricing) == []


# --------------------------------------------------------------------------- nonprod_multi_az


def test_nonprod_multi_az_flags_staging_only(pricing: Pricing) -> None:
    staging = db("staging", cls="db.t4g.medium", tags={"environment": "staging"}, multi_az=True, allocated_storage=20)
    prod = db("prod", cls="db.t4g.medium", tags={"environment": "production"}, multi_az=True, allocated_storage=20)
    findings = nonprod_multi_az.check([staging, prod], reqs(), pricing)

    assert [f.resource_address for f in findings] == ["aws_db_instance.staging"]
    f = findings[0]
    assert f.confidence == Confidence.HIGH
    assert f.proposed_change == {"multi_az": False}
    assert f.proposed_monthly_cost == pytest.approx(f.current_monthly_cost / 2, abs=0.01)


def test_nonprod_provisioned_iops_and_name_based_env(pricing: Pricing) -> None:
    dev = db("orders", cls="db.m6g.large", tags={}, identifier="orders-dev", storage_type="io1", iops=3000)
    (f,) = nonprod_multi_az.check([dev], reqs(), pricing)
    assert f.confidence == Confidence.MEDIUM  # inferred from the identifier, not a tag
    assert f.proposed_change == {"storage_type": "gp3", "iops": None}
    assert f.savings == pytest.approx(3000 * 0.10 + 100 * (0.125 - 0.115), abs=0.01)


# --------------------------------------------------------------------------- nat_gateway_unneeded


def _network(with_s3_endpoint: bool = True) -> list[Resource]:
    out = [
        res("aws_eip", "nat", domain="vpc"),
        res("aws_nat_gateway", "main", allocation_id="${aws_eip.nat.id}", subnet_id="${aws_subnet.public[0].id}"),
        res("aws_route_table", "private", route=[{"cidr_block": "0.0.0.0/0", "nat_gateway_id": "${aws_nat_gateway.main.id}"}]),
    ]
    if with_s3_endpoint:
        out.append(res("aws_vpc_endpoint", "s3", service_name="com.amazonaws.us-east-1.s3", vpc_endpoint_type="Gateway"))
    return out


def _s3_reqs(**kwargs: Any) -> AppRequirements:
    return reqs(
        aws_clients=[AWSClientUsage(service="s3", evidence=ev("app/storage.py", 11))],
        outbound_endpoints=[OutboundEndpoint(target="s3", kind="aws_service", evidence=ev("app/storage.py", 11))],
        **kwargs,
    )


def test_nat_gateway_unneeded(pricing: Pricing) -> None:
    findings = nat_gateway_unneeded.check(_network(), _s3_reqs(imports=[("boto3", "aws_sdk")]), pricing)
    assert len(findings) == 1
    f = findings[0]
    assert f.resource_address == "aws_nat_gateway.main"
    assert f.current_monthly_cost == pytest.approx(0.045 * 730 + 0.005 * 730, abs=0.01)  # NAT + EIP
    assert f.proposed_change["also_remove"] == ["aws_eip.nat"]
    assert f.proposed_change["update_references"] == ["aws_route_table.private"]

    # Not flagged when the code can reach the internet, or an AWS service lacks a VPC endpoint.
    assert nat_gateway_unneeded.check(_network(), _s3_reqs(imports=[("requests", "http_client")]), pricing) == []
    internet = _s3_reqs()
    internet.outbound_endpoints.append(OutboundEndpoint(target="https://api.stripe.com", kind="public_internet", evidence=ev()))
    assert nat_gateway_unneeded.check(_network(), internet, pricing) == []
    assert nat_gateway_unneeded.check(_network(with_s3_endpoint=False), _s3_reqs(), pricing) == []


# --------------------------------------------------------------------------- lambda_overprovisioned_memory


def _lambda_reqs(workload: str) -> AppRequirements:
    profile = LambdaHandlerProfile(handler="fn.handler", workload=workload, reason="parses events", evidence=ev("lambda/fn.py", 5))  # type: ignore[arg-type]
    return reqs(lambda_handlers=[profile])


def test_lambda_overprovisioned_memory(pricing: Pricing) -> None:
    big = res("aws_lambda_function", "fn", handler="fn.handler", memory_size=2048, runtime="python3.11")
    (f,) = lambda_overprovisioned_memory.check([big], _lambda_reqs("lightweight"), pricing)
    assert f.proposed_change == {"memory_size": 512}
    assert f.savings > 0
    assert str(f.code_evidence[0].location) == "lambda/fn.py:5"

    small = res("aws_lambda_function", "fn", handler="fn.handler", memory_size=256)
    assert lambda_overprovisioned_memory.check([small], _lambda_reqs("lightweight"), pricing) == []
    assert lambda_overprovisioned_memory.check([big], _lambda_reqs("heavy"), pricing) == []


# --------------------------------------------------------------------------- runner + demo


def test_run_rules_sorted_by_savings(pricing: Pricing) -> None:
    cache = res("aws_elasticache_cluster", "c", engine="redis", node_type="cache.t4g.micro", num_cache_nodes=1)
    resources = [db(), *ecs_stack(), cache, *_network()]
    findings = run_rules(resources, _s3_reqs(imports=[("boto3", "aws_sdk")]), pricing)
    savings = [f.savings for f in findings]
    assert savings == sorted(savings, reverse=True)
    assert {f.rule_id for f in findings} == {"rds_oversized", "unused_cache", "nat_gateway_unneeded"}


def test_demo_repo_flags_every_planted_issue_and_not_the_control(demo_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COSTAWARE_MOCK_LLM", "1")
    monkeypatch.chdir(demo_repo.parent)
    out = io.StringIO()
    assert main(["analyze", "--tf-dir", "demo-repo/terraform", "--code-dir", "demo-repo", "--json"], out=out) == 0

    import json

    findings = json.loads(out.getvalue())["findings"]
    flagged = {(f["rule_id"], f["resource_address"]) for f in findings}
    assert flagged == {
        ("rds_oversized", "aws_db_instance.orders"),
        ("unused_cache", "aws_elasticache_cluster.sessions"),
        ("nonprod_multi_az", "aws_db_instance.orders_staging"),
        ("nat_gateway_unneeded", "aws_nat_gateway.main"),
    }
    addresses = {f["resource_address"] for f in findings}
    assert "aws_lambda_function.receipt_indexer" not in addresses
    assert [f["savings"] for f in findings] == sorted((f["savings"] for f in findings), reverse=True)
