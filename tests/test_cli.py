from __future__ import annotations

import io
from pathlib import Path

import pytest

from costaware.cli import main


def test_resources_command_lists_costs(demo_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(demo_repo.parent)
    out = io.StringIO()
    assert main(["resources", "--tf-dir", "demo-repo/terraform"], out=out) == 0
    text = out.getvalue()

    lines = {line.split()[0]: line for line in text.splitlines() if line.strip()}
    assert "demo-repo/terraform/rds.tf:" in lines["aws_db_instance.orders"]
    assert lines["aws_db_instance.orders"].endswith("$1,335.54")
    assert lines["aws_nat_gateway.main"].endswith("$32.85")
    assert lines["aws_vpc.main"].endswith("-")
    assert "TOTAL" in lines
    assert "approximate" in text.lower()
    assert "warning" not in text


def test_resources_command_warns_on_unknown_price(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'resource "aws_db_instance" "x" {\n  engine = "postgres"\n  instance_class = "db.x9.huge"\n}\n',
        encoding="utf-8",
    )
    out = io.StringIO()
    assert main(["resources", "--tf-dir", str(tmp_path)], out=out) == 0
    assert "unknown" in out.getvalue()
    assert "warning: no RDS pricing" in out.getvalue()


def test_bad_directory_returns_error(tmp_path: Path) -> None:
    assert main(["resources", "--tf-dir", str(tmp_path / "missing")]) == 1


def test_demo_command_summary(capsys: pytest.CaptureFixture[str]) -> None:
    out = io.StringIO()
    assert main(["demo"], out=out) == 0
    text = out.getvalue()
    assert "CostAware: 4 findings, $1,317.03/mo potential savings" in text
    assert "1. rds_oversized | aws_db_instance.orders" in text
    assert "receipt_indexer" not in text  # the correctly sized Lambda is never flagged
    assert text.isascii()  # renders on any console code page


def test_demo_diff_and_markdown(tmp_path: Path) -> None:
    out = io.StringIO()
    md = tmp_path / "comment.md"
    assert main(["demo", "--diff", "--markdown", str(md)], out=out) == 0
    assert '+  instance_class         = "db.m6g.large"' in out.getvalue()
    assert md.read_text(encoding="utf-8").startswith("<!-- costaware-report -->")


def test_mock_llm_flag(demo_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COSTAWARE_MOCK_LLM", raising=False)
    monkeypatch.chdir(demo_repo.parent)
    out = io.StringIO()
    assert main(["inspect-code", "--code-dir", "demo-repo", "--mock-llm"], out=out) == 0
    assert '"uses_cache": false' in out.getvalue()


def test_clear_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["analyze", "--tf-dir", str(tmp_path / "nope"), "--code-dir", str(tmp_path)]) == 1
    assert "--tf-dir" in capsys.readouterr().err

    assert main(["resources", "--tf-dir", str(tmp_path), "--pricing", str(tmp_path / "p.json")]) == 1
    assert "pricing file not found" in capsys.readouterr().err

    (tmp_path / "bad.tf").write_text('resource "x" "y" {\n  a = \n', encoding="utf-8")
    assert main(["resources", "--tf-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "bad.tf:2:" in err and "invalid HCL" in err and "Traceback" not in err


def test_mock_fixture_mismatch_is_explained(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert main(["inspect-code", "--code-dir", str(tmp_path), "--mock-llm"]) == 1
    assert "mock LLM fixture does not match this code" in capsys.readouterr().err
