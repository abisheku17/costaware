"""Helpers shared by the detection rules. All deterministic."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from costaware.models import AppRequirements, Evidence, Resource, SourceLocation

NONPROD_PATTERN = re.compile(r"(?<![a-z0-9])(dev|develop|development|staging|stage|stg|test|testing|qa|uat|sandbox|nonprod|non-prod|preprod)(?![a-z0-9])", re.I)
ENVIRONMENT_TAG_KEYS = ("environment", "env", "stage", "tier")


def tf_evidence(resource: Resource, attribute: str | None, detail: str) -> Evidence:
    loc = resource.location_of(attribute) if attribute else resource.location
    return Evidence(location=loc, detail=detail)


def mentions(value: Any, address: str) -> bool:
    """True if any string inside ``value`` references ``address`` (e.g. aws_db_instance.orders)."""
    pattern = re.compile(rf"(?<![\w-]){re.escape(address)}(?![\w-])")
    return _any_string(value, lambda s: bool(pattern.search(s)))


def _any_string(value: Any, predicate: Any) -> bool:
    if isinstance(value, str):
        return predicate(value)
    if isinstance(value, dict):
        return any(_any_string(v, predicate) for v in value.values())
    if isinstance(value, list):
        return any(_any_string(v, predicate) for v in value)
    return False


def by_type(resources: list[Resource], *types: str) -> list[Resource]:
    return [r for r in resources if r.type in types]


def as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def as_bool(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.lower() == "true")


@dataclass(frozen=True)
class ServiceScale:
    service: Resource
    max_tasks: int
    evidence: Evidence


def ecs_service_scales(resources: list[Resource]) -> list[ServiceScale]:
    """Peak task count per ECS service: autoscaling max_capacity, else desired_count."""
    targets = by_type(resources, "aws_appautoscaling_target")
    scales = []
    for service in by_type(resources, "aws_ecs_service"):
        target = next((t for t in targets if mentions(t.get("resource_id"), service.address)), None)
        max_capacity = as_int(target.get("max_capacity")) if target else None
        if target is not None and max_capacity is not None:
            scales.append(ServiceScale(service, max_capacity, tf_evidence(target, "max_capacity", f"{service.address} autoscales to max_capacity = {max_capacity} tasks")))
            continue
        desired = as_int(service.get("desired_count", 1))
        if desired is not None:
            scales.append(ServiceScale(service, desired, tf_evidence(service, "desired_count", f"desired_count = {desired} (no autoscaling target)")))
    return scales


def task_definition_for(service: Resource, resources: list[Resource]) -> Resource | None:
    return next((td for td in by_type(resources, "aws_ecs_task_definition") if mentions(service.get("task_definition"), td.address)), None)


def environment_of(resource: Resource) -> tuple[str | None, Evidence | None, bool]:
    """(environment value, evidence, from_tag) if the resource looks non-production."""
    for key, value in resource.tags.items():
        if key.lower() in ENVIRONMENT_TAG_KEYS and NONPROD_PATTERN.fullmatch(value.strip()):
            attr = "tags" if key in (resource.get("tags") or {}) else None
            detail = f'tag {key} = "{value}"' + ("" if attr else " (provider default_tags)")
            return value, tf_evidence(resource, attr, detail), True
    for attr in ("identifier", "name", "cluster_id"):
        value = resource.get(attr)
        match = NONPROD_PATTERN.search(value) if isinstance(value, str) else None
        if match:
            return match.group(1), tf_evidence(resource, attr, f'{attr} = "{value}"'), False
    match = NONPROD_PATTERN.search(resource.name)
    if match:
        return match.group(1), tf_evidence(resource, None, f"resource name {resource.address}"), False
    return None, None, False


def fallback_code_evidence(requirements: AppRequirements, detail: str) -> Evidence:
    """Evidence for an absence ("no X in the code"): points at the dependency manifest or first analyzed file."""
    files = requirements.files_analyzed
    manifest = next((f for f in files if f.rsplit("/", 1)[-1].startswith("requirements")), None)
    target = manifest or next((f for f in files if f.endswith(".py")), files[0] if files else "<code>")
    return Evidence(location=SourceLocation(file=target, line=1), detail=detail)


def python_file_count(requirements: AppRequirements) -> int:
    return sum(1 for f in requirements.files_analyzed if f.endswith(".py"))


def money(value: float) -> str:
    return f"${value:,.2f}"
