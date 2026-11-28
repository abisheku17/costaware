"""Pydantic models shared across modules: Resource, AppRequirements, Finding, Patch, Report."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, model_validator


class Confidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SourceLocation(BaseModel):
    """A position in a source file. ``file`` uses forward slashes."""

    file: str
    line: int = Field(ge=1)
    end_line: int | None = None

    def __str__(self) -> str:
        return f"{self.file}:{self.line}"


class Evidence(BaseModel):
    """A source location plus a short human-readable statement of what it shows."""

    location: SourceLocation
    detail: str


# --------------------------------------------------------------------------- Terraform


class Resource(BaseModel):
    """One Terraform ``resource`` block.

    ``attributes`` holds python-hcl2 output with string quotes stripped and simple
    ``local.*`` / ``var.*`` references resolved. Unresolvable expressions stay as
    ``"${...}"`` strings. ``tags`` merges provider ``default_tags`` under the
    resource's own ``tags``.
    """

    type: str
    name: str
    attributes: dict[str, Any] = Field(default_factory=dict)
    tags: dict[str, str] = Field(default_factory=dict)
    location: SourceLocation
    attribute_lines: dict[str, int] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def address(self) -> str:
        return f"{self.type}.{self.name}"

    def get(self, key: str, default: Any = None) -> Any:
        return self.attributes.get(key, default)

    def location_of(self, attribute: str) -> SourceLocation:
        """Location of a top-level attribute, falling back to the block start."""
        line = self.attribute_lines.get(attribute)
        if line is None:
            return self.location
        return SourceLocation(file=self.location.file, line=line)


# --------------------------------------------------------------------------- Application


class DBPoolConfig(BaseModel):
    """A SQLAlchemy (or similar) connection pool. Peak per process = pool_size + max_overflow."""

    pool_size: int = Field(ge=0)
    max_overflow: int = Field(ge=0)
    evidence: Evidence

    @property
    def peak_connections(self) -> int:
        return self.pool_size + self.max_overflow


class WorkerConfig(BaseModel):
    """Number of server worker processes per container (e.g. gunicorn ``workers``)."""

    workers: int = Field(ge=1)
    evidence: Evidence


class LambdaHandlerProfile(BaseModel):
    handler: str  # Terraform-style handler, e.g. "receipt_indexer.handler"
    workload: Literal["lightweight", "moderate", "heavy"]
    reason: str
    evidence: Evidence


LibraryCategory = Literal["cache", "aws_sdk", "http_client", "db_driver", "orm", "web_framework", "other"]


class DetectedLibrary(BaseModel):
    name: str  # import name, e.g. "redis", "boto3", "requests"
    category: LibraryCategory
    evidence: list[Evidence] = Field(min_length=1)


class AWSClientUsage(BaseModel):
    service: str  # boto3 service name, e.g. "s3", "dynamodb", "sqs"
    evidence: Evidence


class OutboundEndpoint(BaseModel):
    """Something the code connects to over the network."""

    target: str  # URL, hostname, env var name, or AWS service name
    kind: Literal["public_internet", "aws_service", "internal"]
    evidence: Evidence


class ExtractedRequirements(BaseModel):
    """The part of AppRequirements the LLM produces. Its JSON schema is the LLM contract."""

    db_pools: list[DBPoolConfig] = Field(default_factory=list)
    workers: WorkerConfig | None = None
    libraries: list[DetectedLibrary] = Field(default_factory=list)
    aws_clients: list[AWSClientUsage] = Field(default_factory=list)
    outbound_endpoints: list[OutboundEndpoint] = Field(default_factory=list)
    lambda_handlers: list[LambdaHandlerProfile] = Field(default_factory=list)


class ImportRecord(BaseModel):
    """One import statement found by the deterministic AST pre-pass."""

    module: str  # full dotted module, e.g. "redis.asyncio"
    category: LibraryCategory | None = None
    location: SourceLocation


class StaticAWSClient(BaseModel):
    """A literal ``boto3.client("svc")`` / ``.resource("svc")`` call found by the AST pre-pass."""

    service: str
    location: SourceLocation


class AppRequirements(ExtractedRequirements):
    """What the application code actually needs.

    LLM-extracted fields come from ExtractedRequirements. ``imports`` and
    ``static_aws_clients`` are filled only by the deterministic pre-pass and are
    never taken from the LLM; rules that must not depend on the LLM (e.g.
    unused_cache) read only these.
    """

    imports: list[ImportRecord] = Field(default_factory=list)
    static_aws_clients: list[StaticAWSClient] = Field(default_factory=list)
    files_analyzed: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @property
    def cache_imports(self) -> list[ImportRecord]:
        return [i for i in self.imports if i.category == "cache"]

    @property
    def uses_cache(self) -> bool:
        """Deterministic: True iff a redis/memcached client library is imported."""
        return bool(self.cache_imports)

    @property
    def http_client_imports(self) -> list[ImportRecord]:
        return [i for i in self.imports if i.category == "http_client"]

    @property
    def public_internet_calls(self) -> list[OutboundEndpoint]:
        return [e for e in self.outbound_endpoints if e.kind == "public_internet"]

    @property
    def aws_services_used(self) -> list[str]:
        services = {c.service for c in self.aws_clients} | {c.service for c in self.static_aws_clients}
        return sorted(services)


# --------------------------------------------------------------------------- Results


class Finding(BaseModel):
    rule_id: str
    resource_address: str
    confidence: Confidence
    current_monthly_cost: float = Field(ge=0)
    proposed_monthly_cost: float = Field(ge=0)
    terraform_evidence: list[Evidence] = Field(min_length=1)
    code_evidence: list[Evidence] = Field(min_length=1)
    explanation: str
    # Deterministic description of the intended change, e.g. {"instance_class": "db.t4g.small"}
    # or {"__remove__": True}. The patcher drafts HCL from this; the validator checks it.
    proposed_change: dict[str, Any] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def savings(self) -> float:
        return round(self.current_monthly_cost - self.proposed_monthly_cost, 2)

    @model_validator(mode="after")
    def _proposed_not_more_expensive(self) -> Finding:
        if self.proposed_monthly_cost > self.current_monthly_cost:
            raise ValueError("proposed_monthly_cost exceeds current_monthly_cost")
        return self


class Hunk(BaseModel):
    """Replace original lines start_line..end_line (1-based, inclusive) with ``replacement``.

    One hunk maps to one GitHub suggestion block anchored on those lines.
    """

    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    replacement: list[str]


class FileChange(BaseModel):
    path: str  # display path of the .tf file
    original: str
    patched: str
    hunks: list[Hunk] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def diff(self) -> str:
        import difflib

        return "".join(
            difflib.unified_diff(
                self.original.splitlines(keepends=True),
                self.patched.splitlines(keepends=True),
                fromfile=f"a/{self.path}",
                tofile=f"b/{self.path}",
            )
        )


class ValidationCheck(BaseModel):
    name: str
    status: Literal["passed", "failed", "skipped"]
    detail: str = ""


PatchStatus = Literal["pending", "validated", "failed", "unverified"]


class Patch(BaseModel):
    """A Terraform change for one Finding.

    status: "validated" = every check passed; "failed" = at least one check failed
    (see validation_errors); "unverified" = nothing failed but the Terraform CLI
    checks could not run; "pending" = not validated yet.
    """

    rule_id: str
    resource_address: str
    summary: str
    changes: list[FileChange] = Field(default_factory=list)
    status: PatchStatus = "pending"
    checks: list[ValidationCheck] = Field(default_factory=list)
    confirmed_savings: float | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def diff(self) -> str:
        return "".join(c.diff for c in self.changes)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def validation_errors(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if c.status == "failed"]

    @property
    def validated(self) -> bool:
        return self.status == "validated"


class Report(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    patches: list[Patch] = Field(default_factory=list)
    pricing_note: str = ""
    baseline_monthly_cost: float | None = None  # all priced resources in the Terraform
    warnings: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total_monthly_savings(self) -> float:
        return round(sum(f.savings for f in self.findings), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def current_monthly_cost(self) -> float:
        """Current cost of the flagged resources."""
        return round(sum(f.current_monthly_cost for f in self.findings), 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def optimized_monthly_cost(self) -> float:
        """Cost of the flagged resources after every proposed change."""
        return round(sum(f.proposed_monthly_cost for f in self.findings), 2)

    def patch_for(self, finding: Finding) -> Patch | None:
        return next(
            (p for p in self.patches if p.rule_id == finding.rule_id and p.resource_address == finding.resource_address),
            None,
        )
