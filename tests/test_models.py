from __future__ import annotations

import pytest
from pydantic import ValidationError

from costaware.models import Confidence, DBPoolConfig, Evidence, Finding, Report, Resource, SourceLocation

LOC = SourceLocation(file="terraform/rds.tf", line=20)
EV = Evidence(location=LOC, detail="instance_class = db.r6g.2xlarge")
CODE_EV = Evidence(location=SourceLocation(file="app/db.py", line=14), detail="pool_size=5, max_overflow=5")


def _finding(**overrides: object) -> Finding:
    data: dict[str, object] = dict(
        rule_id="rds_oversized",
        resource_address="aws_db_instance.orders",
        confidence=Confidence.HIGH,
        current_monthly_cost=1335.54,
        proposed_monthly_cost=46.96,
        terraform_evidence=[EV],
        code_evidence=[CODE_EV],
        explanation="x",
    )
    data.update(overrides)
    return Finding(**data)  # type: ignore[arg-type]


def test_source_location_str() -> None:
    assert str(LOC) == "terraform/rds.tf:20"


def test_resource_address_serialized() -> None:
    r = Resource(type="aws_eip", name="nat", location=LOC)
    assert r.address == "aws_eip.nat"
    assert r.model_dump()["address"] == "aws_eip.nat"


def test_finding_savings_computed_and_serialized() -> None:
    f = _finding()
    assert f.savings == 1288.58
    assert f.model_dump()["savings"] == 1288.58


def test_finding_rejects_negative_savings() -> None:
    with pytest.raises(ValidationError):
        _finding(proposed_monthly_cost=2000.0)


@pytest.mark.parametrize("field", ["terraform_evidence", "code_evidence"])
def test_finding_requires_evidence(field: str) -> None:
    with pytest.raises(ValidationError):
        _finding(**{field: []})


def test_pool_peak_connections() -> None:
    assert DBPoolConfig(pool_size=5, max_overflow=5, evidence=CODE_EV).peak_connections == 10


def test_report_total_savings() -> None:
    report = Report(findings=[_finding(), _finding(current_monthly_cost=100.0, proposed_monthly_cost=0.0)])
    assert report.total_monthly_savings == 1388.58
