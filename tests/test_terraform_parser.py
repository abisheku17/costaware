from __future__ import annotations

from pathlib import Path

import pytest

from costaware.models import Resource
from costaware.terraform_parser import (
    TerraformParseError,
    find_resource,
    parse_directory,
    referenced_address,
)


def _line_of(path: Path, needle: str) -> int:
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if needle in line:
            return i
    raise AssertionError(f"{needle!r} not in {path}")


@pytest.fixture
def demo_resources(demo_repo: Path) -> list[Resource]:
    return parse_directory(demo_repo / "terraform", relative_to=demo_repo)


def _get(resources: list[Resource], address: str) -> Resource:
    r = find_resource(resources, address)
    assert r is not None, address
    return r


def test_demo_contains_planted_and_control_resources(demo_resources: list[Resource]) -> None:
    addresses = {r.address for r in demo_resources}
    assert {
        "aws_db_instance.orders",
        "aws_db_instance.orders_staging",
        "aws_elasticache_cluster.sessions",
        "aws_nat_gateway.main",
        "aws_ecs_service.api",
        "aws_ecs_task_definition.api",
        "aws_appautoscaling_target.api",
        "aws_lambda_function.receipt_indexer",
    } <= addresses


def test_data_blocks_are_not_resources(demo_resources: list[Resource]) -> None:
    assert not any(r.type == "archive_file" for r in demo_resources)


def test_attributes_have_quotes_stripped_and_types_preserved(demo_resources: list[Resource]) -> None:
    db = _get(demo_resources, "aws_db_instance.orders")
    assert db.type == "aws_db_instance"
    assert db.name == "orders"
    assert db.get("instance_class") == "db.r6g.2xlarge"
    assert db.get("engine") == "postgres"
    assert db.get("multi_az") is True
    assert db.get("allocated_storage") == 100


def test_locals_resolved_and_references_kept(demo_resources: list[Resource]) -> None:
    db = _get(demo_resources, "aws_db_instance.orders")
    assert db.get("identifier") == "orders-prod"
    assert db.get("db_subnet_group_name") == "${aws_db_subnet_group.main.name}"


def test_tags_merge_provider_default_tags(demo_resources: list[Resource]) -> None:
    staging = _get(demo_resources, "aws_db_instance.orders_staging")
    assert staging.tags == {"app": "orders", "environment": "staging"}
    # Resources without their own tags still get default_tags.
    assert _get(demo_resources, "aws_ecs_cluster.main").tags == {"app": "orders"}


def test_locations_point_at_block_and_attribute_lines(demo_repo: Path, demo_resources: list[Resource]) -> None:
    rds = demo_repo / "terraform" / "rds.tf"
    db = _get(demo_resources, "aws_db_instance.orders")
    assert db.location.file == "terraform/rds.tf"
    assert db.location.line == _line_of(rds, 'resource "aws_db_instance" "orders" {')
    assert db.location.end_line is not None and db.location.end_line > db.location.line
    class_line = _line_of(rds, '"db.r6g.2xlarge"')
    assert db.location_of("instance_class").line == class_line
    assert str(db.location_of("instance_class")) == f"terraform/rds.tf:{class_line}"
    # Nested blocks are recorded as top-level attribute names too.
    assert db.location_of("tags").line > db.location.line
    # Unknown attributes fall back to the block start.
    assert db.location_of("nope") == db.location


def test_nested_attribute_does_not_shadow_top_level(demo_repo: Path, demo_resources: list[Resource]) -> None:
    td = _get(demo_resources, "aws_ecs_task_definition.api")
    ecs = demo_repo / "terraform" / "ecs.tf"
    # "name" appears only inside container_definitions, never at depth 1.
    assert "name" not in td.attribute_lines
    assert td.location_of("memory").line == _line_of(ecs, 'memory                   = "1024"')


def test_appautoscaling_max_capacity(demo_resources: list[Resource]) -> None:
    target = _get(demo_resources, "aws_appautoscaling_target.api")
    assert target.get("max_capacity") == 2
    assert referenced_address(target.get("resource_id"), "aws_ecs_service") == "aws_ecs_service.api"


def test_referenced_address() -> None:
    assert referenced_address("${aws_ecs_task_definition.api.arn}", "aws_ecs_task_definition") == "aws_ecs_task_definition.api"
    assert referenced_address("${aws_vpc.main.id}", "aws_ecs_task_definition") is None
    assert referenced_address(3, "aws_vpc") is None


def test_default_paths_relative_to_cwd(demo_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(demo_repo.parent)
    resources = parse_directory(demo_repo / "terraform")
    assert resources[0].location.file.startswith("demo-repo/terraform/")


# --------------------------------------------------------------------------- edge cases


TRICKY_TF = '''
locals {
  env = "staging"
}

variable "size" {
  default = "db.t4g.small"
}

# resource "aws_db_instance" "commented_out" {
resource "aws_db_instance" "tricky" {
  instance_class = var.size
  identifier     = "x-${local.env}-{not-a-brace"
  /* a { block comment
     with } braces */
  user_data = <<EOT
  { "heredoc": "braces" }
  EOT
  password  = jsonencode({ a = "}" })
  tags = {
    environment = local.env
  }
}

resource "aws_eip" "after" {
  domain = "vpc"
}
'''


def test_scanner_ignores_braces_in_strings_comments_heredocs(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(TRICKY_TF, encoding="utf-8")
    resources = parse_directory(tmp_path, relative_to=tmp_path)
    tricky = _get(resources, "aws_db_instance.tricky")
    after = _get(resources, "aws_eip.after")

    lines = TRICKY_TF.split("\n")
    assert tricky.location.line == lines.index('resource "aws_db_instance" "tricky" {') + 1
    assert after.location.line == lines.index('resource "aws_eip" "after" {') + 1
    assert tricky.location.end_line == after.location.line - 2
    assert tricky.location_of("tags").line == lines.index("  tags = {") + 1
    assert "environment" not in tricky.attribute_lines  # depth 2


def test_vars_and_locals_resolution(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(TRICKY_TF, encoding="utf-8")
    tricky = _get(parse_directory(tmp_path), "aws_db_instance.tricky")
    assert tricky.get("instance_class") == "db.t4g.small"
    assert tricky.get("identifier") == "x-staging-{not-a-brace"
    assert tricky.tags["environment"] == "staging"


def test_tfvars_override_defaults(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(TRICKY_TF, encoding="utf-8")
    (tmp_path / "terraform.tfvars").write_text('size = "db.r6g.large"\n', encoding="utf-8")
    tricky = _get(parse_directory(tmp_path), "aws_db_instance.tricky")
    assert tricky.get("instance_class") == "db.r6g.large"


def test_non_recursive(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text('resource "aws_eip" "a" {\n  domain = "vpc"\n}\n', encoding="utf-8")
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "x.tf").write_text('resource "aws_eip" "b" {\n  domain = "vpc"\n}\n', encoding="utf-8")
    assert [r.address for r in parse_directory(tmp_path)] == ["aws_eip.a"]


def test_invalid_hcl_raises(tmp_path: Path) -> None:
    (tmp_path / "bad.tf").write_text('resource "aws_eip" "a" {\n  domain = \n', encoding="utf-8")
    with pytest.raises(TerraformParseError):
        parse_directory(tmp_path)


def test_missing_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(TerraformParseError):
        parse_directory(tmp_path / "nope")
