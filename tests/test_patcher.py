from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from costaware.models import Confidence, Evidence, Finding, SourceLocation
from costaware.patcher import PatchError, generate_patch, generate_patches, hcl_literal
from costaware.terraform_parser import parse_directory

EV = Evidence(location=SourceLocation(file="x", line=1), detail="x")


def finding(address: str, change: dict, rule: str = "test_rule", savings: float = 10.0) -> Finding:
    return Finding(
        rule_id=rule,
        resource_address=address,
        confidence=Confidence.HIGH,
        current_monthly_cost=savings,
        proposed_monthly_cost=0.0,
        terraform_evidence=[EV],
        code_evidence=[EV],
        explanation="Because reasons.",
        proposed_change=change,
    )


@pytest.fixture
def tf(tmp_path: Path, demo_repo: Path) -> Path:
    dst = tmp_path / "terraform"
    shutil.copytree(demo_repo / "terraform", dst)
    return dst


def _apply(tf_dir: Path, patch) -> None:  # type: ignore[no-untyped-def]
    for change in patch.changes:
        (tf_dir / Path(change.path).name).write_text(change.patched, encoding="utf-8")


def test_hcl_literal() -> None:
    assert hcl_literal(True) == "true"
    assert hcl_literal(512) == "512"
    assert hcl_literal("db.t4g.micro") == '"db.t4g.micro"'
    with pytest.raises(PatchError):
        hcl_literal([1])


def test_attribute_edit_changes_one_line_and_keeps_alignment(tf: Path) -> None:
    resources = parse_directory(tf, relative_to=tf.parent)
    patch = generate_patch(finding("aws_db_instance.orders", {"instance_class": "db.t4g.micro"}), resources, tf)

    (change,) = patch.changes
    assert change.path == "terraform/rds.tf"
    removed = [l for l in change.diff.splitlines() if l.startswith("-") and not l.startswith("---")]
    added = [l for l in change.diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
    assert removed == ['-  instance_class         = "db.r6g.2xlarge"']
    assert added == ['+  instance_class         = "db.t4g.micro"']
    assert (tf / "rds.tf").read_text(encoding="utf-8") == change.original  # patcher never writes files

    _apply(tf, patch)
    db = next(r for r in parse_directory(tf) if r.address == "aws_db_instance.orders")
    assert db.get("instance_class") == "db.t4g.micro"


def test_bool_edit(tf: Path) -> None:
    resources = parse_directory(tf)
    patch = generate_patch(finding("aws_db_instance.orders_staging", {"multi_az": False}), resources, tf)
    _apply(tf, patch)
    staging = next(r for r in parse_directory(tf) if r.address == "aws_db_instance.orders_staging")
    assert staging.get("multi_az") is False
    assert patch.summary == "Set multi_az = false on aws_db_instance.orders_staging"


SMALL_TF = '''resource "aws_db_instance" "x" {
  engine            = "postgres"
  instance_class    = "db.m6g.large"
  storage_type      = "io1"
  allocated_storage = 100
  iops              = 3000

  tags = {
    environment = "dev"
  }
}
'''


def test_remove_attribute_realigns_group(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(SMALL_TF, encoding="utf-8")
    resources = parse_directory(tmp_path)
    patch = generate_patch(finding("aws_db_instance.x", {"storage_type": "gp3", "iops": None, "allocated_storage": None}), resources, tmp_path)
    patched = patch.changes[0].patched
    assert "iops" not in patched and "allocated_storage" not in patched
    # The longest key ("allocated_storage") is gone, so the remaining group re-aligns.
    assert '  engine         = "postgres"\n  instance_class = "db.m6g.large"\n  storage_type   = "gp3"\n' in patched


def test_insert_missing_attribute(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(SMALL_TF, encoding="utf-8")
    resources = parse_directory(tmp_path)
    patch = generate_patch(finding("aws_db_instance.x", {"multi_az": False}), resources, tmp_path)
    assert patch.changes[0].patched.startswith('resource "aws_db_instance" "x" {\n  multi_az = false\n\n  engine')


def test_multiline_attribute_is_refused(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(SMALL_TF, encoding="utf-8")
    with pytest.raises(PatchError, match="several lines"):
        generate_patch(finding("aws_db_instance.x", {"tags": "x"}), parse_directory(tmp_path), tmp_path)


def test_removal_comments_out_with_explanation(tf: Path) -> None:
    resources = parse_directory(tf)
    patch = generate_patch(finding("aws_elasticache_cluster.sessions", {"__remove__": True}, rule="unused_cache"), resources, tf)
    patched = patch.changes[0].patched
    assert "# CostAware [unused_cache]: commented out aws_elasticache_cluster.sessions" in patched
    assert "# Because reasons." in patched
    assert '# resource "aws_elasticache_cluster" "sessions" {' in patched
    assert 'resource "aws_elasticache_subnet_group" "main" {' in patched  # untouched
    _apply(tf, patch)
    assert "aws_elasticache_cluster.sessions" not in {r.address for r in parse_directory(tf)}


def test_removal_with_also_remove_and_references(tf: Path) -> None:
    resources = parse_directory(tf)
    change = {"__remove__": True, "also_remove": ["aws_eip.nat"], "update_references": ["aws_route_table.private"]}
    patch = generate_patch(finding("aws_nat_gateway.main", change, rule="nat_gateway_unneeded"), resources, tf)
    patched = patch.changes[0].patched
    assert "  # route {\n  #   cidr_block     = \"0.0.0.0/0\"\n  #   nat_gateway_id = aws_nat_gateway.main.id\n  # }" in patched
    _apply(tf, patch)
    remaining = {r.address: r for r in parse_directory(tf)}
    assert "aws_nat_gateway.main" not in remaining and "aws_eip.nat" not in remaining
    assert "route" not in remaining["aws_route_table.private"].attributes
    assert "route" in remaining["aws_route_table.public"].attributes  # the IGW route stays


def test_top_level_reference_cannot_be_auto_fixed(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'resource "aws_eip" "a" {\n  domain = "vpc"\n}\n\nresource "aws_nat_gateway" "n" {\n  allocation_id = aws_eip.a.id\n}\n',
        encoding="utf-8",
    )
    resources = parse_directory(tmp_path)
    (patch,) = generate_patches([finding("aws_eip.a", {"__remove__": True, "update_references": ["aws_nat_gateway.n"]})], resources, tmp_path)
    assert patch.status == "failed"
    assert "edit it manually" in patch.validation_errors[0]


def test_unknown_resource_yields_failed_patch(tf: Path) -> None:
    (patch,) = generate_patches([finding("aws_db_instance.ghost", {"multi_az": False})], parse_directory(tf), tf)
    assert patch.status == "failed" and "not found" in patch.validation_errors[0]
