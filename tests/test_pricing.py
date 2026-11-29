from __future__ import annotations

import json
from pathlib import Path

import pytest

from costaware.pricing import DEFAULT_PRICING_PATH, Pricing, PricingLookupError
from costaware.terraform_parser import find_resource, parse_directory

HOURS = 730


@pytest.fixture(scope="module")
def pricing() -> Pricing:
    return Pricing.load()


@pytest.fixture(scope="module")
def demo(pricing: Pricing) -> list:
    root = Path(__file__).resolve().parent.parent / "demo-repo"
    return parse_directory(root / "terraform", relative_to=root)


def _cost(pricing: Pricing, resources: list, address: str) -> float:
    r = find_resource(resources, address)
    assert r is not None
    est = pricing.resource_monthly_cost(r, resources)
    assert est is not None
    return est.monthly_usd


# --------------------------------------------------------------------------- dataset


def test_dataset_is_labelled_approximate_and_us_east_1(pricing: Pricing) -> None:
    assert "approximate" in pricing.note.lower()
    assert pricing.data.meta.region == "us-east-1"
    assert pricing.hours == HOURS


def test_every_rds_class_has_memory_and_postgres_price(pricing: Pricing) -> None:
    for name, cls_ in pricing.data.rds.instance_classes.items():
        assert cls_.memory_gib > 0, name
        assert cls_.hourly_usd.get("postgres", 0) > 0, name


def test_demo_resource_classes_are_in_dataset() -> None:
    raw = json.loads(DEFAULT_PRICING_PATH.read_text(encoding="utf-8"))
    assert {"db.r6g.2xlarge", "db.t4g.medium", "db.t4g.micro"} <= raw["rds"]["instance_classes"].keys()
    assert "cache.r6g.large" in raw["elasticache"]["node_types"]


def test_rds_prices_scale_with_class_size(pricing: Pricing) -> None:
    family = ["db.r6g.large", "db.r6g.xlarge", "db.r6g.2xlarge", "db.r6g.4xlarge"]
    prices = [pricing.rds_class(c).hourly_usd["postgres"] for c in family]
    assert prices == sorted(prices)


def test_rds_classes_sorted_cheapest_first(pricing: Pricing) -> None:
    classes = pricing.rds_classes("postgres")
    prices = [pricing.rds_class(c).hourly_usd["postgres"] for c in classes]
    assert prices == sorted(prices)
    assert classes[0] == "db.t4g.micro"


# --------------------------------------------------------------------------- RDS


def test_rds_single_az(pricing: Pricing) -> None:
    est = pricing.rds_instance_monthly("db.t4g.medium", "postgres", multi_az=False, storage_gb=20, storage_type="gp3")
    assert est.monthly_usd == pytest.approx(0.065 * HOURS + 20 * 0.115, abs=0.01)


def test_rds_multi_az_doubles_instance_and_storage(pricing: Pricing) -> None:
    single = pricing.rds_instance_monthly("db.r6g.2xlarge", "postgres", storage_gb=100, storage_type="gp3")
    multi = pricing.rds_instance_monthly("db.r6g.2xlarge", "postgres", multi_az=True, storage_gb=100, storage_type="gp3")
    assert multi.monthly_usd == pytest.approx(2 * single.monthly_usd, abs=0.01)
    assert multi.monthly_usd == pytest.approx(0.899 * HOURS * 2 + 100 * 0.115 * 2, abs=0.01)


def test_rds_provisioned_iops(pricing: Pricing) -> None:
    base = pricing.rds_instance_monthly("db.m6g.large", "postgres", storage_gb=100, storage_type="io1")
    with_iops = pricing.rds_instance_monthly("db.m6g.large", "postgres", storage_gb=100, storage_type="io1", iops=1000)
    assert with_iops.monthly_usd - base.monthly_usd == pytest.approx(100.0, abs=0.01)
    gp3 = pricing.rds_instance_monthly("db.m6g.large", "postgres", storage_gb=100, storage_type="gp3", iops=3000)
    assert len(gp3.line_items) == 2  # baseline gp3 IOPS are included


def test_mariadb_uses_mysql_prices(pricing: Pricing) -> None:
    assert pricing.rds_instance_monthly("db.t3.small", "mariadb").monthly_usd == pricing.rds_instance_monthly("db.t3.small", "mysql").monthly_usd


def test_unknown_class_raises(pricing: Pricing) -> None:
    with pytest.raises(PricingLookupError):
        pricing.rds_instance_monthly("db.x9.huge", "postgres")
    with pytest.raises(PricingLookupError):
        pricing.rds_instance_monthly("db.t4g.micro", "aurora-postgresql")


# --------------------------------------------------------------------------- max_connections


def test_postgres_max_connections_from_memory(pricing: Pricing) -> None:
    # 1 GiB x 0.9 usable / 9531392 bytes per connection
    assert pricing.rds_max_connections("db.t4g.micro", "postgres") == int(1024**3 * 0.9 // 9531392)
    assert pricing.rds_max_connections("db.t4g.medium", "postgres") == int(4 * 1024**3 * 0.9 // 9531392)


def test_postgres_max_connections_capped_at_5000(pricing: Pricing) -> None:
    assert pricing.rds_max_connections("db.r6g.2xlarge", "postgres") == 5000


def test_max_connections_monotonic_in_memory(pricing: Pricing) -> None:
    classes = sorted(pricing.data.rds.instance_classes, key=lambda c: pricing.rds_class(c).memory_gib)
    conns = [pricing.rds_max_connections(c, "postgres") for c in classes]
    assert conns == sorted(conns)


def test_mysql_max_connections_uncapped(pricing: Pricing) -> None:
    assert pricing.rds_max_connections("db.r6g.4xlarge", "mysql") > 5000


# AWS defaults: PostgreSQL LEAST({DBInstanceClassMemory/9531392}, 5000); MySQL/MariaDB {DBInstanceClassMemory/12582880}.
# DBInstanceClassMemory is approximated as 90% of nominal memory.
@pytest.mark.parametrize(
    ("engine", "instance_class", "expected"),
    [
        ("postgres", "db.t4g.micro", 101),     # 1 GiB
        ("postgres", "db.m6g.large", 811),     # 8 GiB
        ("postgres", "db.r6g.xlarge", 3244),   # 32 GiB
        ("postgres", "db.r6g.4xlarge", 5000),  # 128 GiB, capped
        ("mysql", "db.t4g.micro", 76),
        ("mysql", "db.m6g.large", 614),
        ("mysql", "db.r6g.xlarge", 2457),
        ("mysql", "db.r6g.4xlarge", 9830),     # no 5000 cap
        ("mariadb", "db.m6g.large", 614),      # MariaDB uses the MySQL formula
    ],
)
def test_max_connections_default_formula_per_engine(pricing: Pricing, engine: str, instance_class: str, expected: int) -> None:
    assert pricing.rds_max_connections(instance_class, engine) == expected


def test_max_connections_postgres_and_mysql_differ(pricing: Pricing) -> None:
    pg, my = pricing.rds_max_connections("db.m6g.large", "postgres"), pricing.rds_max_connections("db.m6g.large", "mysql")
    assert pg == int(8 * 1024**3 * 0.9 // 9531392)
    assert my == int(8 * 1024**3 * 0.9 // 12582880)
    assert pg > my


# --------------------------------------------------------------------------- other services


def test_elasticache(pricing: Pricing) -> None:
    assert pricing.elasticache_monthly("cache.r6g.large", 2).monthly_usd == pytest.approx(0.206 * HOURS * 2, abs=0.01)
    with pytest.raises(PricingLookupError):
        pricing.elasticache_monthly("cache.nope")


def test_nat_and_eip(pricing: Pricing) -> None:
    nat = pricing.nat_gateway_monthly()
    assert nat.monthly_usd == pytest.approx(0.045 * HOURS, abs=0.01)
    assert any("data processing" in a.lower() for a in nat.assumptions)
    assert pricing.eip_monthly().monthly_usd == pytest.approx(0.005 * HOURS, abs=0.01)


def test_fargate(pricing: Pricing) -> None:
    est = pricing.fargate_task_monthly(512, 1024)
    assert est.monthly_usd == pytest.approx((0.5 * 0.04048 + 1 * 0.004445) * HOURS, abs=0.02)
    assert pricing.fargate_task_monthly(512, 1024, "arm64").monthly_usd < est.monthly_usd


def test_lambda_uses_documented_assumptions(pricing: Pricing) -> None:
    est = pricing.lambda_monthly(256)
    assert est.monthly_usd == pytest.approx(0.25 * 0.2 * 1_000_000 * 0.0000166667 + 0.20, abs=0.01)
    assert len(est.assumptions) == 2
    assert pricing.lambda_monthly(1024).monthly_usd > est.monthly_usd
    explicit = pricing.lambda_monthly(256, invocations=0, avg_duration_ms=0)
    assert explicit.monthly_usd == 0 and explicit.assumptions == []


# --------------------------------------------------------------------------- resources


def test_demo_resource_costs(pricing: Pricing, demo: list) -> None:
    assert _cost(pricing, demo, "aws_db_instance.orders") == pytest.approx(0.899 * HOURS * 2 + 100 * 0.115 * 2, abs=0.01)
    assert _cost(pricing, demo, "aws_db_instance.orders_staging") == pytest.approx(0.065 * HOURS * 2 + 20 * 0.115 * 2, abs=0.01)
    assert _cost(pricing, demo, "aws_elasticache_cluster.sessions") == pytest.approx(0.206 * HOURS, abs=0.01)
    assert _cost(pricing, demo, "aws_nat_gateway.main") == pytest.approx(0.045 * HOURS, abs=0.01)
    assert _cost(pricing, demo, "aws_vpc_endpoint.s3") == 0


def test_ecs_service_priced_from_task_definition(pricing: Pricing, demo: list) -> None:
    service = _cost(pricing, demo, "aws_ecs_service.api")
    assert service == pytest.approx(pricing.fargate_task_monthly(512, 1024).monthly_usd, abs=0.02)  # desired_count = 1
    td = find_resource(demo, "aws_ecs_task_definition.api")
    assert pricing.resource_monthly_cost(td, demo) is None


def test_unpriced_types_return_none(pricing: Pricing, demo: list) -> None:
    for address in ("aws_vpc.main", "aws_s3_bucket.receipts", "aws_iam_role.task_execution"):
        assert pricing.resource_monthly_cost(find_resource(demo, address), demo) is None


def test_unresolved_expression_raises(pricing: Pricing, tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'variable "cls" {}\nresource "aws_db_instance" "x" {\n  engine = "postgres"\n  instance_class = var.cls\n}\n',
        encoding="utf-8",
    )
    resources = parse_directory(tmp_path)
    with pytest.raises(PricingLookupError, match="unresolved"):
        pricing.resource_monthly_cost(resources[0], resources)


def test_replication_group_node_count(pricing: Pricing, tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'resource "aws_elasticache_replication_group" "rg" {\n'
        '  replication_group_id = "rg"\n  description = "x"\n'
        '  node_type = "cache.t4g.small"\n  num_cache_clusters = 3\n}\n',
        encoding="utf-8",
    )
    resources = parse_directory(tmp_path)
    assert pricing.resource_monthly_cost(resources[0]).monthly_usd == pytest.approx(0.032 * HOURS * 3, abs=0.01)


def test_pricing_path_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = json.loads(DEFAULT_PRICING_PATH.read_text(encoding="utf-8"))
    raw["nat_gateway"]["hourly_usd"] = 1.0
    custom = tmp_path / "p.json"
    custom.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("COSTAWARE_PRICING", str(custom))
    assert Pricing.load().nat_gateway_monthly().monthly_usd == HOURS
