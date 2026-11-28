"""FastAPI app exposing CostAware analysis over HTTP.

POST /analyze accepts either:
  - application/json: {"repo_path": "...", "tf_dir": "terraform", "code_dir": ".", "patch": true}
    where repo_path is inside COSTAWARE_API_ROOT (default: the server's working directory);
  - multipart/form-data: a ``file`` field with a .zip of the repository, plus optional
    ``tf_dir``, ``code_dir`` and ``patch`` fields.
It returns the Report as JSON.
"""

from __future__ import annotations

import io
import os
import stat
import tempfile
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile

from costaware.code_analyzer import CodeAnalysisError
from costaware.models import Report
from costaware.pipeline import run_analysis
from costaware.terraform_parser import TerraformParseError

MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000

app = FastAPI(title="CostAware", description="Application-aware IaC cost-refactoring engine.")


class AnalyzeRequest(BaseModel):
    repo_path: str
    tf_dir: str = "terraform"
    code_dir: str = "."
    patch: bool = True


_REQUEST_BODY_DOCS = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {"schema": AnalyzeRequest.model_json_schema()},
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary", "description": "Zip of the repository"},
                        "tf_dir": {"type": "string", "default": "terraform"},
                        "code_dir": {"type": "string", "default": "."},
                        "patch": {"type": "boolean", "default": True},
                    },
                }
            },
        },
    }
}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/analyze", response_model=Report, openapi_extra=_REQUEST_BODY_DOCS)
async def analyze(request: Request) -> Report:
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            body = AnalyzeRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"invalid request body: {exc}") from exc
        repo = _inside(_api_root(), body.repo_path, "repo_path")
        if not repo.is_dir():
            raise HTTPException(status_code=400, detail="repo_path is not a directory")
        return await run_in_threadpool(_analyze_repo, repo, body.tf_dir, body.code_dir, body.patch)

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(status_code=400, detail="multipart request needs a 'file' field with a .zip")
        data = await upload.read(MAX_ZIP_BYTES + 1)
        if len(data) > MAX_ZIP_BYTES:
            raise HTTPException(status_code=413, detail=f"zip larger than {MAX_ZIP_BYTES} bytes")
        tf_dir = str(form.get("tf_dir") or "terraform")
        code_dir = str(form.get("code_dir") or ".")
        patch = str(form.get("patch", "true")).lower() not in ("false", "0", "no")
        return await run_in_threadpool(_analyze_zip, data, tf_dir, code_dir, patch)

    raise HTTPException(status_code=415, detail="send application/json or multipart/form-data")


# --------------------------------------------------------------------------- helpers


def _api_root() -> Path:
    return Path(os.environ.get("COSTAWARE_API_ROOT") or Path.cwd()).resolve()


def _inside(base: Path, relative: str, field: str) -> Path:
    """Resolve ``relative`` under ``base``, rejecting anything that escapes it."""
    path = (base / relative).resolve()
    if path != base and base not in path.parents:
        raise HTTPException(status_code=400, detail=f"{field} must stay inside {'the repository' if field != 'repo_path' else 'the API root'}")
    return path


def _analyze_repo(repo: Path, tf_dir: str, code_dir: str, patch: bool) -> Report:
    tf_path = _inside(repo, tf_dir, "tf_dir")
    code_path = _inside(repo, code_dir, "code_dir")
    for name, path in (("tf_dir", tf_path), ("code_dir", code_path)):
        if not path.is_dir():
            raise HTTPException(status_code=400, detail=f"{name} '{path.relative_to(repo).as_posix() or '.'}' not found in the repository")
    try:
        return run_analysis(tf_path, code_path, relative_to=repo, patch=patch)
    except (TerraformParseError, CodeAnalysisError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _analyze_zip(data: bytes, tf_dir: str, code_dir: str, patch: bool) -> Report:
    with tempfile.TemporaryDirectory(prefix="costaware-") as tmp:
        root = _safe_extract(data, Path(tmp).resolve())
        return _analyze_repo(root, tf_dir, code_dir, patch)


def _safe_extract(data: bytes, dest: Path) -> Path:
    """Extract a zip without path traversal, symlinks or zip bombs; return the repo root."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="file is not a valid zip archive") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_ENTRIES:
            raise HTTPException(status_code=413, detail=f"zip has more than {MAX_ZIP_ENTRIES} entries")
        if sum(m.file_size for m in members) > MAX_UNCOMPRESSED_BYTES:
            raise HTTPException(status_code=413, detail="zip expands beyond the size limit")
        for member in members:
            target = (dest / member.filename).resolve()
            if target != dest and dest not in target.parents:
                raise HTTPException(status_code=400, detail=f"zip entry escapes the archive: {member.filename}")
            if stat.S_ISLNK(member.external_attr >> 16):
                continue  # never materialize symlinks
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as src:
                target.write_bytes(src.read())

    # Zipping a folder usually yields a single top-level directory: treat it as the repo root.
    entries = list(dest.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest
