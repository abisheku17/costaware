"""Extract AppRequirements from Python application code.

Two stages:

1. A deterministic AST pre-pass (``static_scan``) records imports and literal
   ``boto3.client("svc")`` calls. Rules that must not depend on the LLM (e.g.
   unused_cache) read only these fields.
2. An LLM extraction (``extract_requirements``) returns JSON matching
   ``ExtractedRequirements``: DB pools, worker counts, libraries, AWS clients,
   outbound endpoints and Lambda workloads, each with file:line evidence. The
   response is validated with pydantic and every evidence location is checked
   against the real files; an invalid response is retried once.

Set COSTAWARE_MOCK_LLM=1 to replace the LLM with a fixture (offline tests).
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ValidationError

from costaware.models import (
    AppRequirements,
    ExtractedRequirements,
    ImportRecord,
    LibraryCategory,
    SourceLocation,
    StaticAWSClient,
)
from costaware.terraform_parser import display_path

DEFAULT_MODEL = "claude-opus-5-5"
# Models that accept the server-side refusal fallback ("default" routing).
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
DEFAULT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "code_analysis_demo.json"
CODE_DIR_PLACEHOLDER = "${CODE_DIR}"

MAX_FILE_BYTES = 200_000
MAX_TOTAL_CHARS = 600_000  # roughly 150k tokens; larger inputs are refused, never truncated
MAX_ATTEMPTS = 2  # initial request + one retry

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "virtualenv", "site-packages", "node_modules",
    "__pycache__", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".eggs",
    "build", "dist", ".terraform", "tests", "test", "testing", "migrations", "alembic",
}
CONTEXT_FILES = {"Dockerfile", "Procfile", "pyproject.toml", "uwsgi.ini", "gunicorn.conf"}

LIBRARY_CATEGORIES: dict[str, LibraryCategory] = {
    # cache clients
    "redis": "cache", "aioredis": "cache", "valkey": "cache", "django_redis": "cache",
    "pymemcache": "cache", "memcache": "cache", "pylibmc": "cache", "bmemcached": "cache", "aiomcache": "cache",
    # AWS SDK
    "boto3": "aws_sdk", "botocore": "aws_sdk", "aioboto3": "aws_sdk", "aiobotocore": "aws_sdk",
    # HTTP clients (urllib.parse is deliberately absent: it is string handling)
    "requests": "http_client", "httpx": "http_client", "aiohttp": "http_client", "urllib3": "http_client",
    "urllib.request": "http_client", "http.client": "http_client", "httplib2": "http_client", "pycurl": "http_client",
    # DB drivers / ORMs
    "psycopg2": "db_driver", "psycopg": "db_driver", "asyncpg": "db_driver", "pymysql": "db_driver",
    "MySQLdb": "db_driver", "aiomysql": "db_driver",
    "sqlalchemy": "orm", "peewee": "orm", "tortoise": "orm", "django.db": "orm", "sqlmodel": "orm",
    # web frameworks
    "fastapi": "web_framework", "flask": "web_framework", "django": "web_framework", "starlette": "web_framework",
}


class CodeAnalysisError(Exception):
    pass


_CREDENTIALS_HELP = (
    "Set ANTHROPIC_API_KEY (or run `ant auth login`), or pass --mock-llm / set COSTAWARE_MOCK_LLM=1 "
    "to use the offline demo fixture."
)


class InvalidLLMResponse(Exception):
    pass


# --------------------------------------------------------------------------- file collection


@dataclass(frozen=True)
class SourceFile:
    path: str  # display path used in evidence
    text: str
    is_python: bool

    @property
    def line_count(self) -> int:
        return len(self.text.splitlines())


def collect_files(code_dir: str | Path, relative_to: str | Path | None = None) -> tuple[list[SourceFile], list[str]]:
    """Collect application Python files plus deployment context files (Dockerfile, Procfile...).

    Skips virtualenvs, tests, migrations and build output. Returns (files, warnings).
    """
    root = Path(code_dir)
    if not root.is_dir():
        raise CodeAnalysisError(f"not a directory: {root}")
    base = Path(relative_to) if relative_to is not None else Path.cwd()

    files: list[SourceFile] = []
    warnings: list[str] = []
    for path in _walk(root):
        name = path.name
        is_python = path.suffix == ".py"
        if is_python:
            if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
                continue
        elif not (name in CONTEXT_FILES or name.startswith("Dockerfile") or re.fullmatch(r"requirements.*\.txt", name)):
            continue
        display = display_path(path, base)
        if path.stat().st_size > MAX_FILE_BYTES:
            warnings.append(f"skipped {display}: larger than {MAX_FILE_BYTES} bytes")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            warnings.append(f"skipped {display}: not UTF-8")
            continue
        files.append(SourceFile(path=display, text=text, is_python=is_python))

    total = sum(len(f.text) for f in files)
    if total > MAX_TOTAL_CHARS:
        raise CodeAnalysisError(
            f"{total} characters of code exceeds the {MAX_TOTAL_CHARS} limit; point --code-dir at the service directory"
        )
    return files, warnings


def _walk(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not d.endswith(".egg-info") and not (current / d / "pyvenv.cfg").exists()
        )
        for filename in sorted(filenames):
            yield current / filename


# --------------------------------------------------------------------------- deterministic pre-pass


@dataclass
class StaticScan:
    imports: list[ImportRecord]
    aws_clients: list[StaticAWSClient]
    warnings: list[str]


def categorize(module: str) -> LibraryCategory | None:
    """Category of a dotted module by its longest known prefix."""
    parts = module.split(".")
    for i in range(len(parts), 0, -1):
        category = LIBRARY_CATEGORIES.get(".".join(parts[:i]))
        if category:
            return category
    return None


def static_scan(files: list[SourceFile]) -> StaticScan:
    scan = StaticScan(imports=[], aws_clients=[], warnings=[])
    for f in files:
        if not f.is_python:
            continue
        try:
            tree = ast.parse(f.text, filename=f.path)
        except SyntaxError as exc:
            scan.warnings.append(f"could not parse {f.path}: {exc.msg} (line {exc.lineno})")
            continue
        file_imports = list(_imports(tree, f.path))
        scan.imports.extend(file_imports)
        if any(i.category == "aws_sdk" for i in file_imports):
            scan.aws_clients.extend(_boto3_clients(tree, f.path))
    return scan


def _imports(tree: ast.AST, path: str) -> Iterator[ImportRecord]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield ImportRecord(module=alias.name, category=categorize(alias.name), location=SourceLocation(file=path, line=node.lineno))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            loc = SourceLocation(file=path, line=node.lineno)
            if categorize(node.module):
                yield ImportRecord(module=node.module, category=categorize(node.module), location=loc)
                continue
            # e.g. "from urllib import request" -> urllib.request
            matched = False
            for alias in node.names:
                full = f"{node.module}.{alias.name}"
                if categorize(full):
                    matched = True
                    yield ImportRecord(module=full, category=categorize(full), location=loc)
            if not matched:
                yield ImportRecord(module=node.module, category=None, location=loc)


def _boto3_clients(tree: ast.AST, path: str) -> Iterator[StaticAWSClient]:
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("client", "resource")):
            continue
        service: object = None
        if node.args and isinstance(node.args[0], ast.Constant):
            service = node.args[0].value
        for kw in node.keywords:
            if kw.arg == "service_name" and isinstance(kw.value, ast.Constant):
                service = kw.value.value
        if isinstance(service, str):
            yield StaticAWSClient(service=service, location=SourceLocation(file=path, line=node.lineno))


# --------------------------------------------------------------------------- LLM clients


class LLMClient(Protocol):
    def complete(self, system: str, prompt_parts: list[str]) -> str:
        """Send one user turn made of ``prompt_parts`` (first part is the cacheable prefix); return the text."""
        ...


class AnthropicLLM:
    """Anthropic Messages API client. Model from COSTAWARE_MODEL (default claude-opus-5-5)."""

    def __init__(self, model: str | None = None, max_tokens: int = 16000) -> None:
        self.model = model or os.environ.get("COSTAWARE_MODEL") or DEFAULT_MODEL
        self.max_tokens = max_tokens
        self._client = None

    def request_kwargs(self, system: str, prompt_parts: list[str]) -> dict[str, object]:
        content = [{"type": "text", "text": part} for part in prompt_parts]
        content[0]["cache_control"] = {"type": "ephemeral"}  # code block is reused by the retry
        kwargs: dict[str, object] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": content}],
        }
        if self.model in _FALLBACK_MODELS:
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["fallbacks"] = "default"
        return kwargs

    def complete(self, system: str, prompt_parts: list[str]) -> str:
        import anthropic

        if self._client is None:
            self._client = anthropic.Anthropic()
        try:
            # Streaming keeps long inputs clear of HTTP timeouts.
            with self._client.beta.messages.stream(**self.request_kwargs(system, prompt_parts)) as stream:
                message = stream.get_final_message()
        except anthropic.AuthenticationError as exc:
            raise CodeAnalysisError(f"Anthropic rejected the credentials ({exc.message}). {_CREDENTIALS_HELP}") from exc
        except anthropic.APIError as exc:
            raise CodeAnalysisError(f"LLM request failed: {exc}") from exc
        except TypeError as exc:
            if "authentication" in str(exc).lower():
                raise CodeAnalysisError(f"No Anthropic credentials found. {_CREDENTIALS_HELP}") from exc
            raise
        if message.stop_reason == "refusal":
            raise CodeAnalysisError("LLM declined the request")
        return "".join(block.text for block in message.content if block.type == "text")


class MockLLM:
    """Returns canned responses. Used when COSTAWARE_MOCK_LLM=1 and in tests.

    ``responses`` are returned in order (the last one repeats). ``${CODE_DIR}`` in a
    response is replaced by ``code_dir_prefix`` so fixtures stay location-independent.
    """

    def __init__(self, responses: list[str], code_dir_prefix: str = ".") -> None:
        if not responses:
            raise ValueError("MockLLM needs at least one response")
        self.responses = responses
        self.prefix = code_dir_prefix
        self.fixture: Path | None = None  # set when responses come from a fixture file
        self.calls: list[tuple[str, list[str]]] = []

    @classmethod
    def from_fixture(cls, path: str | Path, code_dir_prefix: str = ".") -> MockLLM:
        mock = cls([Path(path).read_text(encoding="utf-8")], code_dir_prefix)
        mock.fixture = Path(path)
        return mock

    def complete(self, system: str, prompt_parts: list[str]) -> str:
        self.calls.append((system, prompt_parts))
        text = self.responses[min(len(self.calls), len(self.responses)) - 1]
        replacement = "" if self.prefix in ("", ".") else self.prefix.rstrip("/") + "/"
        return text.replace(CODE_DIR_PLACEHOLDER + "/", replacement)


def mock_mode() -> bool:
    return os.environ.get("COSTAWARE_MOCK_LLM", "").lower() in ("1", "true", "yes")


def default_llm(code_dir_prefix: str = ".") -> LLMClient:
    if mock_mode():
        fixture = os.environ.get("COSTAWARE_MOCK_FIXTURE") or DEFAULT_FIXTURE
        return MockLLM.from_fixture(fixture, code_dir_prefix)
    return AnthropicLLM()


# --------------------------------------------------------------------------- prompt


SYSTEM_PROMPT = """You extract infrastructure requirements from application source code for a cost-optimization tool. \
Your output is parsed by a program, so respond with exactly one JSON object that validates against the JSON Schema below: \
no prose, no markdown, no code fences.

Deterministic code makes all sizing and cost decisions from your output, so report only what the code shows. \
Omit anything you cannot support with a specific line; an empty list or null is a correct answer.

Evidence rules:
- Every `location.file` must be a path exactly as given in a <file path="..."> tag.
- Every `location.line` must be the number of the line (shown at the start of each line) that contains the fact.
- `detail` is a short quote or paraphrase of what that line shows.

Field guidance:
- db_pools: one entry per database engine/pool the app creates. Use the explicit pool_size and max_overflow. \
If they are omitted for SQLAlchemy create_engine, use the QueuePool defaults (pool_size 5, max_overflow 10) and say \
"SQLAlchemy default" in detail. Cite the line with the arguments (or the create_engine call when defaulted).
- workers: worker processes per container, from gunicorn config (`workers = N`), `-w N`/`--workers N` in a Dockerfile \
CMD/Procfile, or uvicorn `--workers N`. Only literal integers; if the count is computed at runtime \
(e.g. from cpu_count), set workers to null.
- libraries: network-relevant libraries the code imports (cache clients such as redis/pymemcache, AWS SDKs, HTTP clients, \
DB drivers, ORMs, web frameworks). `name` is the import name. urllib.parse is string handling, not an HTTP client.
- aws_clients: one entry per AWS service the code creates a client or resource for (boto3 service names like "s3").
- outbound_endpoints: each distinct network destination the code actually connects to. kind is "aws_service" for AWS \
APIs reached through an AWS SDK, "internal" for databases/caches/services inside the private network (e.g. a DATABASE_URL), \
and "public_internet" for third-party APIs or any URL reached with an HTTP client. If an HTTP client calls a URL whose \
host you cannot determine, classify it as "public_internet". Imports alone are not endpoints.
- lambda_handlers: functions with the AWS Lambda signature (event, context). handler is "<module>.<function>" relative \
to the file's directory. workload: "lightweight" for event parsing, routing, logging, or a few small API calls; \
"moderate" for meaningful data transformation or many API calls; "heavy" for image/video/PDF processing, ML inference, \
compression, pandas/numpy work, or large in-memory datasets. Explain the classification in reason.

JSON Schema:
"""


def build_prompt(files: list[SourceFile]) -> str:
    rendered = []
    for f in files:
        numbered = "\n".join(f"{i}| {line}" for i, line in enumerate(f.text.splitlines(), start=1))
        rendered.append(f'<file path="{f.path}">\n{numbered}\n</file>')
    return "Application files:\n\n" + "\n\n".join(rendered) + "\n\nReturn the JSON object now."


def system_prompt() -> str:
    schema = json.dumps(ExtractedRequirements.model_json_schema(), sort_keys=True, separators=(",", ":"))
    return SYSTEM_PROMPT + schema


# --------------------------------------------------------------------------- extraction


def extract_requirements(files: list[SourceFile], llm: LLMClient) -> ExtractedRequirements:
    """Ask the LLM for ExtractedRequirements; validate and retry once on an invalid response."""
    system = system_prompt()
    code_prompt = build_prompt(files)
    parts = [code_prompt]
    errors = ""
    for _ in range(MAX_ATTEMPTS):
        text = llm.complete(system, parts)
        try:
            return parse_response(text, files)
        except InvalidLLMResponse as exc:
            errors = str(exc)
            parts = [
                code_prompt,
                "Your previous response was rejected by the validator:\n"
                f"{errors}\n\nReturn a corrected JSON object only.",
            ]
    if isinstance(llm, MockLLM) and llm.fixture is not None:
        raise CodeAnalysisError(
            f"the mock LLM fixture does not match this code ({llm.fixture.name} describes demo-repo). Run without "
            "--mock-llm/COSTAWARE_MOCK_LLM to use the real LLM, or point COSTAWARE_MOCK_FIXTURE at a matching "
            f"fixture. Details: {errors[:300]}"
        )
    raise CodeAnalysisError(f"LLM returned invalid requirements twice: {errors}")


def parse_response(text: str, files: list[SourceFile]) -> ExtractedRequirements:
    raw = _extract_json(text)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidLLMResponse(f"not valid JSON: {exc}") from exc
    try:
        extracted = ExtractedRequirements.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:20])
        raise InvalidLLMResponse(f"does not match schema: {problems}") from exc
    problems = verify_evidence(extracted, files)
    if problems:
        raise InvalidLLMResponse("evidence does not match the files: " + "; ".join(problems[:20]))
    return extracted


def _extract_json(text: str) -> str:
    text = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


def verify_evidence(extracted: ExtractedRequirements, files: list[SourceFile]) -> list[str]:
    """Every cited file must be one we sent and every line must exist in it."""
    line_counts = {f.path: f.line_count for f in files}
    problems = []
    for loc in _locations(extracted):
        if loc.file not in line_counts:
            problems.append(f"{loc}: unknown file")
        elif not 1 <= loc.line <= line_counts[loc.file]:
            problems.append(f"{loc}: line out of range (file has {line_counts[loc.file]} lines)")
    return problems


def _locations(obj: object) -> Iterator[SourceLocation]:
    if isinstance(obj, SourceLocation):
        yield obj
    elif isinstance(obj, BaseModel):
        for name in type(obj).model_fields:
            yield from _locations(getattr(obj, name))
    elif isinstance(obj, list):
        for item in obj:
            yield from _locations(item)


# --------------------------------------------------------------------------- public entry point


def analyze_code(
    code_dir: str | Path,
    llm: LLMClient | None = None,
    relative_to: str | Path | None = None,
) -> AppRequirements:
    files, warnings = collect_files(code_dir, relative_to)
    scan = static_scan(files)
    base = Path(relative_to) if relative_to is not None else Path.cwd()

    if any(f.is_python for f in files):
        extracted = extract_requirements(files, llm or default_llm(display_path(Path(code_dir), base)))
    else:
        extracted = ExtractedRequirements()
        warnings.append("no Python files found; skipped LLM extraction")

    return AppRequirements(
        **extracted.model_dump(),
        imports=scan.imports,
        static_aws_clients=scan.aws_clients,
        files_analyzed=[f.path for f in files],
        warnings=warnings + scan.warnings,
    )
