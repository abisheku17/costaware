"""Monthly cost lookup from costaware/data/pricing.json (approximate us-east-1 snapshot).

All cost arithmetic lives here and is deterministic. Low-level functions price a
configuration (so rules can price a *proposed* configuration); ``resource_monthly_cost``
prices a parsed Terraform Resource.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from costaware.models import Resource
from costaware.terraform_parser import find_resource, referenced_address

DEFAULT_PRICING_PATH = Path(__file__).resolve().parent / "data" / "pricing.json"
GIB = 1024**3


class PricingLookupError(Exception):
    """A priced resource type whose configuration is missing from the dataset or unresolved."""


# --------------------------------------------------------------------------- dataset schema


class _Meta(BaseModel):
    note: str
    region: str
    currency: str
    hours_per_month: float


class _MaxConnections(BaseModel):
    formula: str
    bytes_per_connection: int
    cap: int | None


class _RDSClass(BaseModel):
    vcpu: int
    memory_gib: float
    hourly_usd: dict[str, float]


class _RDS(BaseModel):
    multi_az_multiplier: float
    storage_gb_month: dict[str, float]
    provisioned_iops_month: dict[str, float]
    gp3_included_iops: int
    max_connections: dict[str, _MaxConnections]
    usable_memory_fraction: float
    instance_classes: dict[str, _RDSClass]


class _CacheNode(BaseModel):
    memory_gib: float
    hourly_usd: float


class _ElastiCache(BaseModel):
    node_types: dict[str, _CacheNode]


class _Hourly(BaseModel):
    hourly_usd: float


class _NAT(_Hourly):
    data_processed_per_gb: float


class _VPCEndpoint(BaseModel):
    interface_hourly_per_az: float
    gateway_hourly: float


class _FargateRate(BaseModel):
    vcpu_hourly: float
    gb_hourly: float


class _Lambda(BaseModel):
    gb_second: dict[str, float]
    requests_per_million: float
    assumed_monthly_invocations: int
    assumed_avg_duration_ms: float


class PricingData(BaseModel):
    meta: _Meta = Field(alias="_meta")
    rds: _RDS
    elasticache: _ElastiCache
    nat_gateway: _NAT
    eip: _Hourly
    vpc_endpoint: _VPCEndpoint
    fargate: dict[str, _FargateRate]
    lambda_: _Lambda = Field(alias="lambda")


# --------------------------------------------------------------------------- results


class CostLineItem(BaseModel):
    description: str
    monthly_usd: float


class CostEstimate(BaseModel):
    monthly_usd: float
    line_items: list[CostLineItem] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)

    @classmethod
    def of(cls, items: list[CostLineItem], assumptions: list[str] | None = None) -> CostEstimate:
        return cls(
            monthly_usd=round(sum(i.monthly_usd for i in items), 2),
            line_items=items,
            assumptions=assumptions or [],
        )


# --------------------------------------------------------------------------- pricing


class Pricing:
    def __init__(self, data: PricingData) -> None:
        self.data = data

    @classmethod
    def load(cls, path: str | Path | None = None) -> Pricing:
        path = Path(path or os.environ.get("COSTAWARE_PRICING") or DEFAULT_PRICING_PATH)
        return cls(PricingData.model_validate_json(path.read_text(encoding="utf-8")))

    @property
    def note(self) -> str:
        return self.data.meta.note

    @property
    def hours(self) -> float:
        return self.data.meta.hours_per_month

    def _monthly(self, hourly: float) -> float:
        return round(hourly * self.hours, 2)

    # ----------------------------------------------------------------- RDS

    def rds_class(self, instance_class: str) -> _RDSClass:
        try:
            return self.data.rds.instance_classes[instance_class]
        except KeyError:
            raise PricingLookupError(f"no RDS pricing for instance class {instance_class!r}") from None

    def rds_classes(self, engine: str) -> list[str]:
        """Instance classes priced for ``engine``, cheapest first."""
        engine = _engine_family(engine)
        priced = [(c.hourly_usd[engine], name) for name, c in self.data.rds.instance_classes.items() if engine in c.hourly_usd]
        return [name for _, name in sorted(priced)]

    def rds_max_connections(self, instance_class: str, engine: str) -> int:
        """Default ``max_connections`` for a class, from its memory.

        Uses ``usable_memory_fraction`` of nominal memory to approximate
        DBInstanceClassMemory (which excludes OS/RDS overhead), so the result is
        conservative.
        """
        family = _engine_family(engine)
        formula = self.data.rds.max_connections.get(family)
        if formula is None:
            raise PricingLookupError(f"no max_connections formula for engine {engine!r}")
        usable_bytes = self.rds_class(instance_class).memory_gib * GIB * self.data.rds.usable_memory_fraction
        conns = int(usable_bytes // formula.bytes_per_connection)
        return min(conns, formula.cap) if formula.cap is not None else conns

    def rds_instance_monthly(
        self,
        instance_class: str,
        engine: str,
        multi_az: bool = False,
        storage_gb: float = 20,
        storage_type: str = "gp2",
        iops: int | None = None,
    ) -> CostEstimate:
        family = _engine_family(engine)
        cls_ = self.rds_class(instance_class)
        if family not in cls_.hourly_usd:
            raise PricingLookupError(f"no {family} pricing for {instance_class!r}")
        rds = self.data.rds
        mult = rds.multi_az_multiplier if multi_az else 1.0
        az = " (Multi-AZ)" if multi_az else ""

        items = [CostLineItem(description=f"{instance_class} {family}{az}", monthly_usd=self._monthly(cls_.hourly_usd[family] * mult))]

        gb_rate = rds.storage_gb_month.get(storage_type)
        if gb_rate is None:
            raise PricingLookupError(f"no RDS storage pricing for {storage_type!r}")
        items.append(CostLineItem(description=f"{storage_gb:g} GB {storage_type}{az}", monthly_usd=round(storage_gb * gb_rate * mult, 2)))

        if iops:
            billable = iops - rds.gp3_included_iops if storage_type == "gp3" else iops
            rate = rds.provisioned_iops_month.get(storage_type)
            if rate and billable > 0:
                items.append(CostLineItem(description=f"{billable} provisioned IOPS{az}", monthly_usd=round(billable * rate * mult, 2)))
        return CostEstimate.of(items)

    # ----------------------------------------------------------------- ElastiCache

    def elasticache_monthly(self, node_type: str, num_nodes: int = 1) -> CostEstimate:
        node = self.data.elasticache.node_types.get(node_type)
        if node is None:
            raise PricingLookupError(f"no ElastiCache pricing for node type {node_type!r}")
        return CostEstimate.of([CostLineItem(description=f"{num_nodes} x {node_type}", monthly_usd=self._monthly(node.hourly_usd * num_nodes))])

    # ----------------------------------------------------------------- networking

    def nat_gateway_monthly(self) -> CostEstimate:
        return CostEstimate.of(
            [CostLineItem(description="NAT gateway hours", monthly_usd=self._monthly(self.data.nat_gateway.hourly_usd))],
            [f"Excludes data processing (${self.data.nat_gateway.data_processed_per_gb}/GB)."],
        )

    def eip_monthly(self) -> CostEstimate:
        return CostEstimate.of([CostLineItem(description="Public IPv4 address", monthly_usd=self._monthly(self.data.eip.hourly_usd))])

    def vpc_endpoint_monthly(self, endpoint_type: str, az_count: int = 1) -> CostEstimate:
        if endpoint_type.lower() == "gateway":
            return CostEstimate.of([CostLineItem(description="Gateway endpoint", monthly_usd=self._monthly(self.data.vpc_endpoint.gateway_hourly))])
        hourly = self.data.vpc_endpoint.interface_hourly_per_az * az_count
        return CostEstimate.of(
            [CostLineItem(description=f"Interface endpoint x {az_count} AZ", monthly_usd=self._monthly(hourly))],
            ["Excludes data processing."],
        )

    # ----------------------------------------------------------------- compute

    def fargate_task_monthly(self, cpu_units: int, memory_mib: int, arch: str = "x86_64") -> CostEstimate:
        rate = self.data.fargate.get(arch)
        if rate is None:
            raise PricingLookupError(f"no Fargate pricing for architecture {arch!r}")
        vcpu, gb = cpu_units / 1024, memory_mib / 1024
        return CostEstimate.of(
            [
                CostLineItem(description=f"{vcpu:g} vCPU", monthly_usd=self._monthly(vcpu * rate.vcpu_hourly)),
                CostLineItem(description=f"{gb:g} GB memory", monthly_usd=self._monthly(gb * rate.gb_hourly)),
            ]
        )

    def lambda_monthly(
        self,
        memory_mb: int,
        arch: str = "x86_64",
        invocations: int | None = None,
        avg_duration_ms: float | None = None,
    ) -> CostEstimate:
        cfg = self.data.lambda_
        rate = cfg.gb_second.get(arch)
        if rate is None:
            raise PricingLookupError(f"no Lambda pricing for architecture {arch!r}")
        assumptions = []
        if invocations is None:
            invocations = cfg.assumed_monthly_invocations
            assumptions.append(f"Assumes {invocations:,} invocations/month.")
        if avg_duration_ms is None:
            avg_duration_ms = cfg.assumed_avg_duration_ms
            assumptions.append(f"Assumes {avg_duration_ms:g} ms average duration.")
        gb_seconds = (memory_mb / 1024) * (avg_duration_ms / 1000) * invocations
        return CostEstimate.of(
            [
                CostLineItem(description=f"{memory_mb} MB compute", monthly_usd=round(gb_seconds * rate, 2)),
                CostLineItem(description="Requests", monthly_usd=round(invocations / 1_000_000 * cfg.requests_per_million, 2)),
            ],
            assumptions,
        )

    # ----------------------------------------------------------------- resources

    def resource_monthly_cost(self, resource: Resource, resources: list[Resource] | None = None) -> CostEstimate | None:
        """Price a Terraform resource. Returns None for types with no fixed monthly cost.

        Raises PricingLookupError if the type is priced but its configuration is
        unknown to the dataset or depends on unresolved expressions.
        """
        handler = _RESOURCE_PRICERS.get(resource.type)
        return handler(self, resource, resources or []) if handler else None


# --------------------------------------------------------------------------- resource pricers


def _engine_family(engine: str) -> str:
    engine = engine.lower()
    if engine.startswith("aurora"):
        raise PricingLookupError(f"Aurora engines are out of scope: {engine!r}")
    if engine in ("mariadb", "mysql"):
        return "mysql"
    return engine


def _literal(resource: Resource, key: str, default: Any = None) -> Any:
    value = resource.get(key, default)
    if isinstance(value, str) and "${" in value:
        raise PricingLookupError(f"{resource.address}.{key} is an unresolved expression: {value}")
    return value


def _price_db_instance(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate:
    instance_class = _literal(r, "instance_class")
    if not instance_class:
        raise PricingLookupError(f"{r.address} has no instance_class")
    storage_type = _literal(r, "storage_type") or ("io1" if r.get("iops") else "gp2")
    return p.rds_instance_monthly(
        instance_class=instance_class,
        engine=_literal(r, "engine", "postgres"),
        multi_az=bool(_literal(r, "multi_az", False)),
        storage_gb=float(_literal(r, "allocated_storage", 20)),
        storage_type=storage_type,
        iops=int(_literal(r, "iops")) if r.get("iops") else None,
    )


def _price_elasticache_cluster(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate:
    return p.elasticache_monthly(_literal(r, "node_type"), int(_literal(r, "num_cache_nodes", 1)))


def _price_elasticache_replication_group(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate:
    if r.get("num_cache_clusters") is not None:
        nodes = int(_literal(r, "num_cache_clusters"))
    elif r.get("num_node_groups") is not None:
        nodes = int(_literal(r, "num_node_groups")) * (int(_literal(r, "replicas_per_node_group", 0)) + 1)
    else:
        nodes = 1
    return p.elasticache_monthly(_literal(r, "node_type"), nodes)


def _price_ecs_task_definition(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate | None:
    # A task definition costs nothing by itself; its tasks are priced on the service.
    return None


def _fargate_task_cost(p: Pricing, task_def: Resource) -> CostEstimate:
    cpu, memory = _literal(task_def, "cpu"), _literal(task_def, "memory")
    if cpu is None or memory is None:
        raise PricingLookupError(f"{task_def.address} has no task-level cpu/memory")
    arch = "x86_64"
    for platform in task_def.get("runtime_platform", []) or []:
        if str(platform.get("cpu_architecture", "")).upper() == "ARM64":
            arch = "arm64"
    return p.fargate_task_monthly(int(cpu), int(memory), arch)


def _price_ecs_service(p: Pricing, r: Resource, resources: list[Resource]) -> CostEstimate | None:
    if str(r.get("launch_type", "FARGATE")).upper() != "FARGATE":
        return None  # EC2 launch type: cost lives on the container instances
    td_address = referenced_address(r.get("task_definition"), "aws_ecs_task_definition")
    task_def = find_resource(resources, td_address) if td_address else None
    if task_def is None:
        raise PricingLookupError(f"{r.address}: cannot resolve task_definition")
    per_task = _fargate_task_cost(p, task_def)
    count = int(_literal(r, "desired_count", 1))
    return CostEstimate.of(
        [CostLineItem(description=f"{count} x Fargate task ({i.description})", monthly_usd=round(i.monthly_usd * count, 2)) for i in per_task.line_items],
        [f"Priced at desired_count = {count}."],
    )


def _price_lambda(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate:
    archs = r.get("architectures") or ["x86_64"]
    return p.lambda_monthly(int(_literal(r, "memory_size", 128)), arch=str(archs[0]))


def _price_vpc_endpoint(p: Pricing, r: Resource, _: list[Resource]) -> CostEstimate:
    subnets = r.get("subnet_ids")
    az_count = len(subnets) if isinstance(subnets, list) else 1
    return p.vpc_endpoint_monthly(str(_literal(r, "vpc_endpoint_type", "Gateway")), az_count)


_RESOURCE_PRICERS = {
    "aws_db_instance": _price_db_instance,
    "aws_elasticache_cluster": _price_elasticache_cluster,
    "aws_elasticache_replication_group": _price_elasticache_replication_group,
    "aws_nat_gateway": lambda p, r, _: p.nat_gateway_monthly(),
    "aws_eip": lambda p, r, _: p.eip_monthly(),
    "aws_vpc_endpoint": _price_vpc_endpoint,
    "aws_ecs_task_definition": _price_ecs_task_definition,
    "aws_ecs_service": _price_ecs_service,
    "aws_lambda_function": _price_lambda,
}
