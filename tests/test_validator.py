from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from costaware.code_analyzer import analyze_code
from costaware.models import AppRequirements, Confidence, Evidence, Finding, Patch, SourceLocation, WorkerConfig
from costaware.patcher import generate_patch, generate_patches
from costaware.pricing import Pricing
from costaware.rules import run_rules
from costaware.terraform_parser import parse_directory
from costaware.validator import CommandResult, TerraformCLI, validate_patches


class FakeTerraform:
    def __init__(self, available: bool = True, fmt_ok: bool = True, fail_validate_if: str | None = None, baseline_fmt_ok: bool = True) -> None:
        self.available = available
        self.fmt_ok, self.baseline_fmt_ok = fmt_ok, baseline_fmt_ok
        self.fail_validate_if = fail_validate_if  # validate fails when any .tf file contains this text
        self.calls: list[tuple[str, Path]] = []

    def fmt_check(self, workdir: Path, files: list[str]) -> CommandResult:
        self.calls.append(("fmt", workdir))
        is_temp_copy = workdir.name == "tf"
        return CommandResult(self.fmt_ok if is_temp_copy else self.baseline_fmt_ok, "fmt diff")

    def init(self, workdir: Path) -> CommandResult:
        self.calls.append(("init", workdir))
        return CommandResult(True)

    def validate(self, workdir: Path) -> CommandResult:
        self.calls.append(("validate", workdir))
        marker = self.fail_validate_if
        bad = marker is not None and any(marker in p.read_text(encoding="utf-8") for p in workdir.glob("*.tf"))
        return CommandResult(not bad, "Error: Reference to undeclared resource" if bad else "")


@pytest.fixture
def tf(tmp_path: Path, demo_repo: Path) -> Path:
    dst = tmp_path / "terraform"
    shutil.copytree(demo_repo / "terraform", dst)
    return dst


@pytest.fixture(scope="module")
def pricing() -> Pricing:
    return Pricing.load()


@pytest.fixture
def requirements(demo_repo: Path) -> AppRequirements:
    return analyze_code(demo_repo, relative_to=demo_repo)  # mock LLM via conftest


def _demo(tf: Path, requirements: AppRequirements, pricing: Pricing) -> tuple[list[Finding], list[Patch]]:
    resources = parse_directory(tf)
    findings = run_rules(resources, requirements, pricing)
    return findings, generate_patches(findings, resources, tf)


def _check(patch: Patch, name: str) -> str:
    return next(c.status for c in patch.checks if c.name == name)


def test_all_demo_patches_validate(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    originals = {p.name: p.read_text(encoding="utf-8") for p in tf.glob("*.tf")}
    fake = FakeTerraform()
    validated = validate_patches(patches, findings, tf, requirements, pricing, terraform=fake)

    assert [p.status for p in validated] == ["validated"] * 4
    for patch, f in zip(validated, findings):
        assert patch.confirmed_savings == pytest.approx(f.savings, abs=0.02)
        assert all(c.status == "passed" for c in patch.checks), patch.checks
        assert patch.validation_errors == []
    assert {p.name: p.read_text(encoding="utf-8") for p in tf.glob("*.tf")} == originals  # source dir untouched
    assert ("init", tf) not in fake.calls  # terraform only ever runs in temp copies


def test_without_terraform_patches_are_unverified(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    validated = validate_patches(patches, findings, tf, requirements, pricing, terraform=FakeTerraform(available=False))
    assert {p.status for p in validated} == {"unverified"}
    assert _check(validated[0], "terraform validate") == "skipped"
    assert _check(validated[0], "savings") == "passed"


def test_terraform_validate_failure_fails_patch(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    fake = FakeTerraform(fail_validate_if='"db.t4g.micro"')  # only the patched copy contains it
    validated = validate_patches(patches[:1], findings, tf, requirements, pricing, terraform=fake)
    assert validated[0].status == "failed"
    assert "undeclared resource" in validated[0].validation_errors[0]


def test_preexisting_validate_failure_is_not_blamed_on_patch(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    fake = FakeTerraform(fail_validate_if="aws_vpc")  # baseline and patched copies both fail
    (result,) = validate_patches(patches[:1], findings, tf, requirements, pricing, terraform=fake)
    assert result.status == "validated"
    assert _check(result, "terraform validate") == "skipped"


def test_fmt_failure_new_vs_preexisting(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    new = validate_patches(patches[:1], findings, tf, requirements, pricing, terraform=FakeTerraform(fmt_ok=False))
    assert new[0].status == "failed" and _check(new[0], "terraform fmt") == "failed"
    old = validate_patches(patches[:1], findings, tf, requirements, pricing, terraform=FakeTerraform(fmt_ok=False, baseline_fmt_ok=False))
    assert old[0].status == "validated" and _check(old[0], "terraform fmt") == "skipped"


def _manual_finding(address: str, change: dict, savings: float, rule: str = "rds_oversized") -> Finding:
    ev = Evidence(location=SourceLocation(file="x", line=1), detail="x")
    return Finding(rule_id=rule, resource_address=address, confidence=Confidence.HIGH, current_monthly_cost=savings,
                   proposed_monthly_cost=0.0, terraform_evidence=[ev], code_evidence=[ev], explanation="x", proposed_change=change)


def test_safety_violation_fails_patch(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    # With 8 workers demand is 160 connections (needs 229); db.t4g.micro (~101) would be unsafe.
    busy = requirements.model_copy(update={"workers": WorkerConfig(workers=8, evidence=requirements.workers.evidence)})  # type: ignore[union-attr]
    bad = _manual_finding("aws_db_instance.orders", {"instance_class": "db.t4g.micro"}, savings=1289.18)
    patch = generate_patch(bad, parse_directory(tf), tf)
    (result,) = validate_patches([patch], [bad], tf, busy, pricing, terraform=FakeTerraform())
    assert result.status == "failed"
    assert _check(result, "safety") == "failed"
    assert any("below the 229 needed" in e for e in result.validation_errors)


def test_savings_mismatch_fails_patch(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    wrong = _manual_finding("aws_db_instance.orders", {"instance_class": "db.t4g.micro"}, savings=5000.0)
    patch = generate_patch(wrong, parse_directory(tf), tf)
    (result,) = validate_patches([patch], [wrong], tf, requirements, pricing, terraform=FakeTerraform())
    assert _check(result, "savings") == "failed"
    assert "re-pricing gives $1,289.18/mo" in " ".join(result.validation_errors)


def test_dangling_reference_fails_patch(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    # Removing the NAT without fixing the private route table leaves a dangling reference.
    f = _manual_finding("aws_nat_gateway.main", {"__remove__": True, "also_remove": ["aws_eip.nat"]}, savings=36.5, rule="nat_gateway_unneeded")
    patch = generate_patch(f, parse_directory(tf), tf)
    (result,) = validate_patches([patch], [f], tf, requirements, pricing, terraform=FakeTerraform())
    assert _check(result, "references") == "failed"
    assert "network.tf" in result.validation_errors[0] and "aws_nat_gateway.main" in result.validation_errors[0]


def test_stale_patch_fails(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    (tf / "rds.tf").write_text((tf / "rds.tf").read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    (result,) = validate_patches(patches[:1], findings, tf, requirements, pricing, terraform=FakeTerraform())
    assert result.status == "failed" and _check(result, "apply") == "failed"


def test_generation_failures_pass_through(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    failed = Patch(rule_id="r", resource_address="a.b", summary="x", status="failed")
    assert validate_patches([failed], [], tf, requirements, pricing, terraform=FakeTerraform()) == [failed]


@pytest.mark.skipif(not TerraformCLI().available, reason="terraform CLI not installed")
def test_real_terraform_validates_demo_patches(tf: Path, requirements: AppRequirements, pricing: Pricing) -> None:
    findings, patches = _demo(tf, requirements, pricing)
    validated = validate_patches(patches, findings, tf, requirements, pricing)
    assert [p.status for p in validated] == ["validated"] * 4, [p.validation_errors for p in validated]
