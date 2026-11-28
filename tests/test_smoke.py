from __future__ import annotations

import importlib
from pathlib import Path

import hcl2
import pytest
from fastapi.testclient import TestClient

MODULES = [
    "costaware.models",
    "costaware.terraform_parser",
    "costaware.code_analyzer",
    "costaware.pricing",
    "costaware.patcher",
    "costaware.validator",
    "costaware.reporter",
    "costaware.cli",
    "costaware.rules.unused_cache",
    "costaware.rules.rds_oversized",
    "costaware.rules.nonprod_multi_az",
    "costaware.rules.nat_gateway_unneeded",
    "costaware.rules.lambda_overprovisioned_memory",
    "api.main",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name: str) -> None:
    importlib.import_module(name)


def test_health() -> None:
    from api.main import app

    assert TestClient(app).get("/health").json() == {"status": "ok"}


def test_demo_terraform_parses(demo_repo: Path) -> None:
    tf_files = sorted((demo_repo / "terraform").glob("*.tf"))
    assert tf_files, "demo-repo/terraform has no .tf files"
    for path in tf_files:
        with path.open(encoding="utf-8") as fh:
            hcl2.load(fh)


def test_demo_app_compiles(demo_repo: Path) -> None:
    for path in demo_repo.rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
