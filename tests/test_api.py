from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.main import app

client = TestClient(app)
REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED = {
    ("rds_oversized", "aws_db_instance.orders"),
    ("unused_cache", "aws_elasticache_cluster.sessions"),
    ("nonprod_multi_az", "aws_db_instance.orders_staging"),
    ("nat_gateway_unneeded", "aws_nat_gateway.main"),
}


@pytest.fixture(autouse=True)
def api_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COSTAWARE_API_ROOT", str(REPO_ROOT))


def _zip_demo(prefix: str = "demo-repo/") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in (REPO_ROOT / "demo-repo").rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, prefix + path.relative_to(REPO_ROOT / "demo-repo").as_posix())
    return buf.getvalue()


def _flagged(body: dict) -> set[tuple[str, str]]:
    return {(f["rule_id"], f["resource_address"]) for f in body["findings"]}


def test_health() -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_analyze_repo_path() -> None:
    resp = client.post("/analyze", json={"repo_path": "demo-repo", "patch": False})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _flagged(body) == EXPECTED
    assert body["total_monthly_savings"] == 1525.81
    assert body["patches"] == []
    # Evidence paths are relative to the analyzed repository.
    rds = next(f for f in body["findings"] if f["rule_id"] == "rds_oversized")
    assert rds["terraform_evidence"][0]["location"]["file"] == "terraform/rds.tf"


def test_analyze_zip_upload_with_patches() -> None:
    resp = client.post("/analyze", files={"file": ("repo.zip", _zip_demo(), "application/zip")}, data={"tf_dir": "terraform"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _flagged(body) == EXPECTED
    assert len(body["patches"]) == 4
    assert {p["status"] for p in body["patches"]} <= {"validated", "unverified"}
    assert body["pricing_note"].startswith("Approximate")


def test_zip_without_top_level_folder() -> None:
    resp = client.post("/analyze", files={"file": ("repo.zip", _zip_demo(prefix=""), "application/zip")}, data={"patch": "false"})
    assert resp.status_code == 200, resp.text
    assert _flagged(resp.json()) == EXPECTED


def test_repo_path_outside_root_rejected() -> None:
    resp = client.post("/analyze", json={"repo_path": "../"})
    assert resp.status_code == 400 and "API root" in resp.json()["detail"]


def test_subdir_traversal_rejected() -> None:
    resp = client.post("/analyze", json={"repo_path": "demo-repo", "tf_dir": "../costaware"})
    assert resp.status_code == 400 and "inside the repository" in resp.json()["detail"]


def test_missing_tf_dir() -> None:
    resp = client.post("/analyze", json={"repo_path": "demo-repo", "tf_dir": "infra"})
    assert resp.status_code == 400 and "tf_dir 'infra' not found" in resp.json()["detail"]


def test_zip_slip_rejected() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.tf", "x")
    resp = client.post("/analyze", files={"file": ("x.zip", buf.getvalue(), "application/zip")})
    assert resp.status_code == 400 and "escapes" in resp.json()["detail"]


def test_bad_zip_rejected() -> None:
    resp = client.post("/analyze", files={"file": ("x.zip", b"not a zip", "application/zip")})
    assert resp.status_code == 400


def test_multipart_without_file() -> None:
    resp = client.post("/analyze", data={"tf_dir": "terraform"}, files={"other": ("a.txt", b"x")})
    assert resp.status_code == 400


def test_invalid_json_body() -> None:
    assert client.post("/analyze", json={"tf_dir": "terraform"}).status_code == 422


def test_unsupported_content_type() -> None:
    assert client.post("/analyze", content=b"x", headers={"content-type": "text/plain"}).status_code == 415


def test_openapi_documents_both_bodies() -> None:
    content = client.get("/openapi.json").json()["paths"]["/analyze"]["post"]["requestBody"]["content"]
    assert {"application/json", "multipart/form-data"} <= content.keys()
