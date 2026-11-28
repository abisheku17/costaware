from __future__ import annotations

import json
from pathlib import Path

import pytest

from costaware import code_analyzer
from costaware.code_analyzer import (
    AnthropicLLM,
    CodeAnalysisError,
    MockLLM,
    SourceFile,
    analyze_code,
    build_prompt,
    categorize,
    collect_files,
    default_llm,
    extract_requirements,
    parse_response,
    static_scan,
    system_prompt,
)

# --------------------------------------------------------------------------- helpers


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _valid_response(file: str = "app.py", line: int = 1, **overrides: object) -> str:
    data: dict[str, object] = {
        "db_pools": [{"pool_size": 5, "max_overflow": 5, "evidence": {"location": {"file": file, "line": line}, "detail": "pool"}}],
        "workers": None,
        "libraries": [],
        "aws_clients": [],
        "outbound_endpoints": [],
        "lambda_handlers": [],
    }
    data.update(overrides)
    return json.dumps(data)


FILES = [SourceFile(path="app.py", text="import os\nx = 1\n", is_python=True)]


# --------------------------------------------------------------------------- collection


def test_collect_skips_venvs_tests_and_migrations(tmp_path: Path) -> None:
    _write(tmp_path, "app/main.py", "x = 1\n")
    _write(tmp_path, "app/test_main.py", "x = 1\n")
    _write(tmp_path, "app/main_test.py", "x = 1\n")
    _write(tmp_path, "conftest.py", "x = 1\n")
    _write(tmp_path, "tests/test_x.py", "x = 1\n")
    _write(tmp_path, "migrations/0001.py", "x = 1\n")
    _write(tmp_path, ".venv/lib/site.py", "x = 1\n")
    _write(tmp_path, "myenv/pyvenv.cfg", "home = x\n")
    _write(tmp_path, "myenv/lib/thing.py", "x = 1\n")
    _write(tmp_path, "pkg.egg-info/x.py", "x = 1\n")
    _write(tmp_path, "Dockerfile", "CMD gunicorn -w 4 app:app\n")
    _write(tmp_path, "requirements-prod.txt", "redis\n")
    _write(tmp_path, "README.md", "# no\n")

    files, warnings = collect_files(tmp_path, relative_to=tmp_path)
    assert [f.path for f in files] == ["Dockerfile", "requirements-prod.txt", "app/main.py"]
    assert [f.is_python for f in files] == [False, False, True]
    assert warnings == []


def test_collect_skips_oversized_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_analyzer, "MAX_FILE_BYTES", 10)
    _write(tmp_path, "big.py", "x = 1  # " + "a" * 50 + "\n")
    files, warnings = collect_files(tmp_path, relative_to=tmp_path)
    assert files == [] and "big.py" in warnings[0]


def test_collect_refuses_instead_of_truncating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_analyzer, "MAX_TOTAL_CHARS", 10)
    _write(tmp_path, "a.py", "x = 1\ny = 2\nz = 3\n")
    with pytest.raises(CodeAnalysisError, match="exceeds"):
        collect_files(tmp_path)


def test_collect_missing_dir(tmp_path: Path) -> None:
    with pytest.raises(CodeAnalysisError):
        collect_files(tmp_path / "nope")


# --------------------------------------------------------------------------- static pre-pass


@pytest.mark.parametrize(
    ("module", "category"),
    [
        ("redis", "cache"),
        ("redis.asyncio", "cache"),
        ("pymemcache.client.base", "cache"),
        ("boto3", "aws_sdk"),
        ("requests", "http_client"),
        ("urllib.request", "http_client"),
        ("urllib.parse", None),
        ("urllib", None),
        ("sqlalchemy.orm", "orm"),
        ("myapp.redis_helpers", None),
    ],
)
def test_categorize(module: str, category: str | None) -> None:
    assert categorize(module) == category


STATIC_SRC = '''\
import os
import redis
from redis.asyncio import Redis
from urllib import request, parse
import requests as r
from pymemcache.client.base import Client
from . import local_module
import boto3

ddb = boto3.resource("dynamodb")
sqs = boto3.Session().client(service_name="sqs")
dynamic = boto3.client(os.environ["SVC"])
'''


def test_static_scan_imports_and_clients() -> None:
    scan = static_scan([SourceFile(path="svc.py", text=STATIC_SRC, is_python=True)])
    categorized = {(i.module, i.category, i.location.line) for i in scan.imports if i.category}
    assert categorized == {
        ("redis", "cache", 2),
        ("redis.asyncio", "cache", 3),
        ("urllib.request", "http_client", 4),
        ("requests", "http_client", 5),
        ("pymemcache.client.base", "cache", 6),
        ("boto3", "aws_sdk", 8),
    }
    assert not any(i.module.startswith("urllib.parse") for i in scan.imports)
    assert not any("local_module" in i.module for i in scan.imports)  # relative imports are local code
    assert {(c.service, c.location.line) for c in scan.aws_clients} == {("dynamodb", 10), ("sqs", 11)}


def test_static_scan_ignores_client_calls_without_aws_sdk() -> None:
    src = "import httpx\nc = httpx.client('x')\n"
    scan = static_scan([SourceFile(path="a.py", text=src, is_python=True)])
    assert scan.aws_clients == []


def test_static_scan_reports_syntax_errors() -> None:
    scan = static_scan([SourceFile(path="bad.py", text="def (:\n", is_python=True)])
    assert scan.imports == [] and "bad.py" in scan.warnings[0]


def test_static_scan_skips_non_python() -> None:
    scan = static_scan([SourceFile(path="requirements.txt", text="import redis\n", is_python=False)])
    assert scan.imports == []


# --------------------------------------------------------------------------- unused_cache independence


def test_uses_cache_ignores_llm_claims(tmp_path: Path) -> None:
    _write(tmp_path, "app.py", "import os\n")
    lying = _valid_response(libraries=[{"name": "redis", "category": "cache", "evidence": [{"location": {"file": "app.py", "line": 1}, "detail": "redis"}]}])
    req = analyze_code(tmp_path, llm=MockLLM([lying]), relative_to=tmp_path)
    assert req.libraries[0].name == "redis"  # the LLM said so...
    assert req.uses_cache is False  # ...but only the AST pre-pass decides


def test_uses_cache_true_even_if_llm_misses_it(tmp_path: Path) -> None:
    _write(tmp_path, "app.py", "import redis\n")
    req = analyze_code(tmp_path, llm=MockLLM([_valid_response()]), relative_to=tmp_path)
    assert req.libraries == []
    assert req.uses_cache is True
    assert str(req.cache_imports[0].location) == "app.py:1"


# --------------------------------------------------------------------------- response parsing


def test_parse_valid_response() -> None:
    extracted = parse_response(_valid_response(), FILES)
    assert extracted.db_pools[0].peak_connections == 10


def test_parse_accepts_code_fence() -> None:
    assert parse_response("```json\n" + _valid_response() + "\n```", FILES).db_pools


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("not json at all", "not valid JSON"),
        ('{"db_pools": [{"pool_size": "five"}]}', "does not match schema"),
        (_valid_response(file="ghost.py"), "unknown file"),
        (_valid_response(line=99), "line out of range"),
    ],
)
def test_parse_rejects_invalid(text: str, message: str) -> None:
    with pytest.raises(code_analyzer.InvalidLLMResponse, match=message):
        parse_response(text, FILES)


# --------------------------------------------------------------------------- retry


def test_retry_once_after_invalid_json() -> None:
    llm = MockLLM(["Sure! Here is the JSON:", _valid_response()])
    extracted = extract_requirements(FILES, llm)
    assert extracted.db_pools[0].pool_size == 5
    assert len(llm.calls) == 2
    first_parts, second_parts = llm.calls[0][1], llm.calls[1][1]
    assert len(first_parts) == 1
    assert second_parts[0] == first_parts[0]  # same cacheable code prefix
    assert "not valid JSON" in second_parts[1]


def test_retry_after_hallucinated_evidence() -> None:
    llm = MockLLM([_valid_response(line=500), _valid_response()])
    extract_requirements(FILES, llm)
    assert "line out of range" in llm.calls[1][1][1]


def test_gives_up_after_second_invalid_response() -> None:
    llm = MockLLM(["nope", "still nope", _valid_response()])
    with pytest.raises(CodeAnalysisError, match="twice"):
        extract_requirements(FILES, llm)
    assert len(llm.calls) == 2


def test_no_python_files_skips_llm(tmp_path: Path) -> None:
    _write(tmp_path, "Dockerfile", "FROM python\n")
    llm = MockLLM(["unused"])
    req = analyze_code(tmp_path, llm=llm, relative_to=tmp_path)
    assert llm.calls == []
    assert req.files_analyzed == ["Dockerfile"]
    assert any("no Python files" in w for w in req.warnings)


# --------------------------------------------------------------------------- prompt


def test_prompt_has_numbered_lines_and_schema(demo_repo: Path) -> None:
    files, _ = collect_files(demo_repo, relative_to=demo_repo)
    prompt = build_prompt(files)
    assert '<file path="app/db.py">' in prompt
    assert "16|     pool_size=5," in prompt
    system = system_prompt()
    assert '"ExtractedRequirements"' in system or '"db_pools"' in system
    assert "imports" not in json.loads(system[system.index("{") :]).get("properties", {})
    assert system == system_prompt()  # stable bytes -> cacheable


# --------------------------------------------------------------------------- mock mode / demo


def test_mock_mode_demo_repo(demo_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COSTAWARE_MOCK_LLM", "1")
    monkeypatch.chdir(demo_repo.parent)
    req = analyze_code("demo-repo")

    assert req.db_pools[0].pool_size == 5 and req.db_pools[0].max_overflow == 5
    assert str(req.db_pools[0].evidence.location) == "demo-repo/app/db.py:16"
    assert req.workers is not None and req.workers.workers == 2
    assert req.aws_services_used == ["s3"]
    assert req.public_internet_calls == []
    assert req.uses_cache is False
    assert req.http_client_imports == []  # urllib.parse in the Lambda is not an HTTP client
    assert req.lambda_handlers[0].workload == "lightweight"
    assert "demo-repo/gunicorn.conf.py" in req.files_analyzed
    assert req.warnings == []


def test_mock_fixture_paths_rebased_relative_to_code_dir(demo_repo: Path) -> None:
    req = analyze_code(demo_repo, relative_to=demo_repo)  # conftest enables mock mode
    assert str(req.workers.evidence.location) == "gunicorn.conf.py:3"


def test_mock_fixture_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, "code/app.py", "import os\n")
    fixture = _write(tmp_path, "fx.json", _valid_response(file="${CODE_DIR}/app.py"))
    monkeypatch.setenv("COSTAWARE_MOCK_FIXTURE", str(fixture))
    req = analyze_code(tmp_path / "code", relative_to=tmp_path)
    assert str(req.db_pools[0].evidence.location) == "code/app.py:1"


def test_default_llm_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COSTAWARE_MOCK_LLM", "1")
    assert isinstance(default_llm(), MockLLM)
    monkeypatch.setenv("COSTAWARE_MOCK_LLM", "0")
    assert isinstance(default_llm(), AnthropicLLM)


# --------------------------------------------------------------------------- Anthropic request shape (no network)


def test_anthropic_model_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COSTAWARE_MODEL", "claude-sonnet-5-5")
    assert AnthropicLLM().model == "claude-sonnet-5-5"
    monkeypatch.delenv("COSTAWARE_MODEL")
    assert AnthropicLLM().model == "claude-opus-5-5"


def test_anthropic_request_kwargs() -> None:
    kwargs = AnthropicLLM(model="claude-opus-5-5").request_kwargs("SYS", ["CODE", "FEEDBACK"])
    content = kwargs["messages"][0]["content"]  # type: ignore[index]
    assert content[0] == {"type": "text", "text": "CODE", "cache_control": {"type": "ephemeral"}}
    assert "cache_control" not in content[1]
    assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}  # type: ignore[index]
    assert kwargs["fallbacks"] == "default"
    assert "thinking" not in kwargs  # Opus 5.5: adaptive thinking is always on


def test_anthropic_no_fallbacks_for_unsupported_model() -> None:
    kwargs = AnthropicLLM(model="claude-haiku-5-5").request_kwargs("SYS", ["CODE"])
    assert "fallbacks" not in kwargs and "betas" not in kwargs
