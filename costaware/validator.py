"""Validate patches on a temporary copy of the Terraform directory.

For each patch:
  1. apply it to a fresh temp copy (the original directory is never modified);
  2. re-parse the patched config;
  3. check that nothing still references a resource the patch commented out;
  4. ``terraform fmt -check`` on changed files, ``terraform init -backend=false``,
     ``terraform validate``;
  5. re-price the whole config and confirm the saving matches the finding;
  6. re-run every rule: the finding must be resolved, no new finding may appear,
     and no rule's safety check may be newly violated.

A patch is "validated" when every check passes, "failed" when any check fails,
and "unverified" when nothing failed but the Terraform CLI was not available.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from costaware.models import AppRequirements, Finding, Patch, Resource, ValidationCheck
from costaware.pricing import Pricing, PricingLookupError
from costaware.rules import run_rules, safety_violations
from costaware.terraform_parser import TerraformParseError, parse_directory

SAVINGS_TOLERANCE = 0.02
_IGNORE = shutil.ignore_patterns(".terraform", "*.tfstate", "*.tfstate.*", "build")


# --------------------------------------------------------------------------- terraform runner


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    output: str = ""


class TerraformRunner(Protocol):
    available: bool

    def fmt_check(self, workdir: Path, files: list[str]) -> CommandResult: ...
    def init(self, workdir: Path) -> CommandResult: ...
    def validate(self, workdir: Path) -> CommandResult: ...


class TerraformCLI:
    """Runs the real ``terraform`` binary (COSTAWARE_TERRAFORM or PATH).

    Providers are cached in COSTAWARE_TF_PLUGIN_CACHE (default: a temp dir) so each
    patch's ``init`` reuses the first download.
    """

    def __init__(self, binary: str | None = None, timeout: int = 600) -> None:
        self.binary = binary or os.environ.get("COSTAWARE_TERRAFORM") or shutil.which("terraform")
        self.available = self.binary is not None
        self.timeout = timeout
        cache = Path(os.environ.get("COSTAWARE_TF_PLUGIN_CACHE") or Path(tempfile.gettempdir()) / "costaware-tf-plugin-cache")
        cache.mkdir(parents=True, exist_ok=True)
        self.env = {**os.environ, "TF_PLUGIN_CACHE_DIR": str(cache), "TF_IN_AUTOMATION": "1", "TF_INPUT": "0"}

    def _run(self, args: list[str], cwd: Path) -> CommandResult:
        if not self.binary:
            return CommandResult(False, "terraform CLI not found")
        try:
            proc = subprocess.run(
                [self.binary, *args], cwd=cwd, env=self.env, capture_output=True, text=True, timeout=self.timeout
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return CommandResult(False, str(exc))
        output = (proc.stdout + proc.stderr).strip()
        return CommandResult(proc.returncode == 0, output[-2000:])

    def fmt_check(self, workdir: Path, files: list[str]) -> CommandResult:
        return self._run(["fmt", "-check", "-diff", "-no-color", *files], workdir)

    def init(self, workdir: Path) -> CommandResult:
        return self._run(["init", "-backend=false", "-input=false", "-no-color"], workdir)

    def validate(self, workdir: Path) -> CommandResult:
        return self._run(["validate", "-no-color"], workdir)


# --------------------------------------------------------------------------- helpers


def total_monthly_cost(resources: list[Resource], pricing: Pricing) -> float:
    total = 0.0
    for r in resources:
        try:
            est = pricing.resource_monthly_cost(r, resources)
        except PricingLookupError:
            continue
        if est is not None:
            total += est.monthly_usd
    return round(total, 2)


def _code_lines(text: str) -> list[tuple[int, str]]:
    return [(i, line) for i, line in enumerate(text.splitlines(), start=1) if not line.lstrip().startswith(("#", "//"))]


def dangling_references(workdir: Path, removed: set[str]) -> list[str]:
    """Uncommented lines that still reference a removed resource address."""
    problems = []
    for path in sorted(workdir.glob("*.tf")):
        for line_no, line in _code_lines(path.read_text(encoding="utf-8")):
            for address in removed:
                if re.search(rf"(?<![\w-]){re.escape(address)}(?![\w-])", line):
                    problems.append(f"{path.name}:{line_no} still references {address}")
    return problems


def _keys(findings: list[Finding]) -> set[tuple[str, str]]:
    return {(f.rule_id, f.resource_address) for f in findings}


# --------------------------------------------------------------------------- validator


class _Baseline:
    def __init__(self, tf_dir: Path, requirements: AppRequirements, pricing: Pricing, terraform: TerraformRunner) -> None:
        self.tf_dir = tf_dir
        self.terraform = terraform
        self.resources = parse_directory(tf_dir)
        self.findings = run_rules(self.resources, requirements, pricing)
        self.violations = safety_violations(self.resources, requirements, pricing)
        self.total = total_monthly_cost(self.resources, pricing)
        self._validate: CommandResult | None = None

    def validate_result(self) -> CommandResult:
        """Whether the unpatched config passes init+validate (computed once)."""
        if self._validate is None:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp) / "tf"
                shutil.copytree(self.tf_dir, work, ignore=_IGNORE)
                init = self.terraform.init(work)
                self._validate = self.terraform.validate(work) if init.ok else init
        return self._validate


def validate_patches(
    patches: list[Patch],
    findings: list[Finding],
    tf_dir: str | Path,
    requirements: AppRequirements,
    pricing: Pricing,
    terraform: TerraformRunner | None = None,
) -> list[Patch]:
    tf_dir = Path(tf_dir)
    runner = terraform or TerraformCLI()
    baseline = _Baseline(tf_dir, requirements, pricing, runner)
    by_key = {(f.rule_id, f.resource_address): f for f in findings}
    out = []
    for patch in patches:
        if patch.status == "failed":  # could not be generated
            out.append(patch)
            continue
        out.append(_validate_one(patch, by_key.get((patch.rule_id, patch.resource_address)), baseline, requirements, pricing))
    return out


def _validate_one(
    patch: Patch,
    finding: Finding | None,
    baseline: _Baseline,
    requirements: AppRequirements,
    pricing: Pricing,
) -> Patch:
    checks: list[ValidationCheck] = []
    confirmed: float | None = None
    terraform_missing = False

    def done(status: str | None = None) -> Patch:
        failed = any(c.status == "failed" for c in checks)
        final = status or ("failed" if failed else "unverified" if terraform_missing else "validated")
        return patch.model_copy(update={"status": final, "checks": checks, "confirmed_savings": confirmed})

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "tf"
        shutil.copytree(baseline.tf_dir, work, ignore=_IGNORE)

        # 1. apply
        changed: list[str] = []
        for change in patch.changes:
            target = work / Path(change.path).name
            if not target.is_file() or target.read_text(encoding="utf-8") != change.original:
                checks.append(ValidationCheck(name="apply", status="failed", detail=f"{change.path} changed since the patch was generated"))
                return done()
            target.write_text(change.patched, encoding="utf-8")
            changed.append(target.name)
        checks.append(ValidationCheck(name="apply", status="passed", detail=f"applied to {', '.join(changed)} in a temp copy"))

        # 2. parse
        try:
            patched = parse_directory(work)
        except TerraformParseError as exc:
            checks.append(ValidationCheck(name="parse", status="failed", detail=str(exc)))
            return done()
        checks.append(ValidationCheck(name="parse", status="passed", detail=f"{len(patched)} resources"))

        # 3. references to commented-out resources
        removed = {r.address for r in baseline.resources} - {r.address for r in patched}
        dangling = dangling_references(work, removed)
        checks.append(
            ValidationCheck(name="references", status="failed", detail="; ".join(dangling))
            if dangling
            else ValidationCheck(name="references", status="passed", detail=f"no references to {', '.join(sorted(removed))}" if removed else "no resources removed")
        )

        # 4. terraform fmt / init / validate
        tf = baseline.terraform
        if not tf.available:
            terraform_missing = True
            for name in ("terraform fmt", "terraform validate"):
                checks.append(ValidationCheck(name=name, status="skipped", detail="terraform CLI not found (install it or set COSTAWARE_TERRAFORM)"))
        else:
            fmt = tf.fmt_check(work, changed)
            if fmt.ok:
                checks.append(ValidationCheck(name="terraform fmt", status="passed", detail="-check clean"))
            elif not tf.fmt_check(baseline.tf_dir, changed).ok:
                checks.append(ValidationCheck(name="terraform fmt", status="skipped", detail="original files already fail fmt -check"))
            else:
                checks.append(ValidationCheck(name="terraform fmt", status="failed", detail=fmt.output))

            init = tf.init(work)
            result = tf.validate(work) if init.ok else init
            if result.ok:
                checks.append(ValidationCheck(name="terraform validate", status="passed", detail="init -backend=false + validate succeeded"))
            elif not baseline.validate_result().ok:
                checks.append(ValidationCheck(name="terraform validate", status="skipped", detail="the unpatched config also fails init/validate"))
            else:
                step = "validate" if init.ok else "init"
                checks.append(ValidationCheck(name="terraform validate", status="failed", detail=f"terraform {step}: {result.output}"))

        # 5. savings
        delta = round(baseline.total - total_monthly_cost(patched, pricing), 2)
        if finding is None:
            checks.append(ValidationCheck(name="savings", status="failed", detail="no matching finding"))
        elif abs(delta - finding.savings) <= SAVINGS_TOLERANCE:
            confirmed = delta
            checks.append(ValidationCheck(name="savings", status="passed", detail=f"re-priced saving ${delta:,.2f}/mo matches the finding"))
        else:
            checks.append(ValidationCheck(name="savings", status="failed", detail=f"finding claims ${finding.savings:,.2f}/mo but re-pricing gives ${delta:,.2f}/mo"))

        # 6. rules re-run
        patched_findings = run_rules(patched, requirements, pricing)
        keys = _keys(patched_findings)
        if (patch.rule_id, patch.resource_address) in keys:
            checks.append(ValidationCheck(name="resolved", status="failed", detail="the rule still reports this resource"))
        else:
            checks.append(ValidationCheck(name="resolved", status="passed", detail="the rule no longer reports this resource"))

        new = keys - _keys(baseline.findings)
        checks.append(
            ValidationCheck(name="no new findings", status="failed", detail="; ".join(f"{r} {a}" for r, a in sorted(new)))
            if new
            else ValidationCheck(name="no new findings", status="passed")
        )

        violations = safety_violations(patched, requirements, pricing) - baseline.violations
        checks.append(
            ValidationCheck(name="safety", status="failed", detail="; ".join(sorted(violations)))
            if violations
            else ValidationCheck(name="safety", status="passed", detail="no rule safety check newly violated")
        )
    return done()
