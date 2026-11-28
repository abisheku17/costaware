"""Generate minimal Terraform patches for findings.

Patches are built deterministically from ``Finding.proposed_change``:

- attribute edits (``{"instance_class": "db.t4g.micro"}``) rewrite only the value on
  the attribute's line; ``None`` deletes the attribute; a missing attribute is inserted
  at the top of the block;
- removals (``{"__remove__": True}``) comment the resource out under a CostAware
  explanation instead of deleting it. ``also_remove`` lists resources commented out
  with it; ``update_references`` lists resources whose nested blocks referencing the
  removed resource (e.g. a NAT route) are commented out.

Every patch is checked afterwards by validator.py.
"""

from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from costaware.models import FileChange, Finding, Hunk, Patch, Resource, ValidationCheck
from costaware.rules._common import mentions
from costaware.terraform_parser import find_resource, line_start_depths

_ATTR_LINE = re.compile(r"^(\s*)([A-Za-z_][\w-]*)(\s*)=(?!=)\s?(.*)$")
_NESTED_BLOCK = re.compile(r"^\s*[A-Za-z_][\w-]*\s*\{\s*$")
WRAP = 96


class PatchError(Exception):
    pass


def hcl_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    raise PatchError(f"unsupported value for an attribute edit: {value!r}")


# --------------------------------------------------------------------------- editor


@dataclass
class _FileEdits:
    display_path: str
    original: str
    ops: list[tuple[int, int, list[str]]] = field(default_factory=list)  # (start, end) 1-based inclusive

    @property
    def lines(self) -> list[str]:
        return self.original.split("\n")

    def replace(self, start: int, end: int, new_lines: list[str]) -> None:
        for s, e, _ in self.ops:
            if start <= e and s <= end:
                raise PatchError(f"overlapping edits in {self.display_path} at lines {start}-{end}")
        self.ops.append((start, end, new_lines))

    def apply(self) -> str:
        lines = self.lines
        for start, end, new_lines in sorted(self.ops, key=lambda op: op[0], reverse=True):
            lines[start - 1 : end] = new_lines
        return "\n".join(lines)

    def hunks(self) -> list[Hunk]:
        return [Hunk(start_line=s, end_line=e, replacement=new) for s, e, new in sorted(self.ops, key=lambda op: op[0])]


class _Editor:
    def __init__(self, tf_dir: Path) -> None:
        self.tf_dir = tf_dir
        self.files: dict[str, _FileEdits] = {}

    def file_for(self, resource: Resource) -> _FileEdits:
        display = resource.location.file
        if display not in self.files:
            path = self.tf_dir / Path(display).name
            if not path.is_file():
                raise PatchError(f"cannot find {display} under {self.tf_dir}")
            self.files[display] = _FileEdits(display, path.read_text(encoding="utf-8"))
        return self.files[display]

    def changes(self) -> list[FileChange]:
        return [
            FileChange(path=f.display_path, original=f.original, patched=f.apply(), hunks=f.hunks())
            for f in self.files.values()
            if f.ops
        ]

    # ----------------------------------------------------------------- attribute edits

    def set_attributes(self, resource: Resource, changes: dict[str, Any]) -> None:
        """Apply all attribute edits for one resource (None deletes the attribute)."""
        f = self.file_for(resource)
        lines = f.lines
        new_value: dict[int, str | None] = {}  # 0-based line index -> new value text, None = delete
        inserts: list[str] = []

        for attr, value in changes.items():
            line_no = resource.attribute_lines.get(attr)
            if line_no is None:
                if value is not None:
                    inserts.append(f"{attr} = {hcl_literal(value)}")
                continue
            m = _ATTR_LINE.match(lines[line_no - 1])
            if not m or m.group(2) != attr:
                raise PatchError(f"{resource.address}: line {line_no} is not a simple '{attr} = ...' assignment")
            if not _single_line(m.group(4)):
                raise PatchError(f"{resource.address}.{attr} spans several lines; edit it manually")
            new_value[line_no - 1] = None if value is None else hcl_literal(value)

        # Groups containing a deletion are rewritten whole and re-aligned; other edits touch one line.
        done: set[int] = set()
        for idx in sorted(i for i, v in new_value.items() if v is None):
            if idx in done:
                continue
            lo, hi, group = _alignment_group(lines, idx)
            indent = _ATTR_LINE.match(lines[idx]).group(1)  # type: ignore[union-attr]
            kept = [(i, key, new_value.get(i, value)) for i, key, value in group if new_value.get(i, "") is not None]
            f.replace(lo + 1, hi + 1, _realign(kept, indent))  # type: ignore[arg-type]
            done.update(range(lo, hi + 1))
        for idx, value in new_value.items():
            if idx in done or value is None:
                continue
            m = _ATTR_LINE.match(lines[idx])
            f.replace(idx + 1, idx + 1, [f"{m.group(1)}{m.group(2)}{m.group(3)}= {value}"])  # type: ignore[union-attr]

        if inserts:
            start = resource.location.line
            block_indent = re.match(r"\s*", lines[start - 1]).group(0)  # type: ignore[union-attr]
            pairs = [s.split(" = ", 1) for s in inserts]
            new = [lines[start - 1], *_realign([(0, k, v) for k, v in pairs], block_indent + "  ")]
            if lines[start].strip():  # keep inserted lines in their own alignment group
                new.append("")
            f.replace(start, start, new)

    # ----------------------------------------------------------------- removals

    def comment_out(self, resource: Resource, header: list[str]) -> None:
        f = self.file_for(resource)
        start, end = resource.location.line, resource.location.end_line
        if end is None:
            raise PatchError(f"{resource.address}: block end not known")
        f.replace(start, end, _commented(f.lines[start - 1 : end], header))

    def comment_out_references(self, resource: Resource, address: str, header: list[str]) -> None:
        """Comment out nested blocks of ``resource`` that reference ``address``."""
        f = self.file_for(resource)
        lines = f.lines
        depths = line_start_depths(f.original)
        start, end = resource.location.line, resource.location.end_line or resource.location.line
        handled: set[int] = set()

        k = start  # 0-based index of the line after the resource header
        while k < end - 1:
            if depths[k] == 1 and _NESTED_BLOCK.match(lines[k]):
                j = k
                while j + 1 < len(depths) and depths[j + 1] != 1:
                    j += 1
                if mentions(lines[k : j + 1], address):
                    f.replace(k + 1, j + 1, _commented(lines[k : j + 1], header))
                    handled.update(range(k, j + 1))
                k = j + 1
            else:
                k += 1

        for idx in range(start, end - 1):
            if idx not in handled and not lines[idx].lstrip().startswith("#") and mentions(lines[idx], address):
                raise PatchError(f"{resource.address} references {address} at line {idx + 1}; edit it manually")


def _commented(block: list[str], header: list[str]) -> list[str]:
    indent = re.match(r"\s*", block[0]).group(0)  # type: ignore[union-attr]
    out = [f"{indent}# {h}" if h else f"{indent}#" for h in header]
    for line in block:
        body = line[len(indent) :] if line.startswith(indent) else line.lstrip()
        out.append(f"{indent}# {body}" if body.strip() else f"{indent}#")
    return out


def _single_line(value: str) -> bool:
    if value.lstrip().startswith("<<"):
        return False
    opens = sum(value.count(c) for c in "{[(")
    closes = sum(value.count(c) for c in "}])")
    return opens == closes


def _alignment_group(lines: list[str], idx: int) -> tuple[int, int, list[tuple[int, str, str]]]:
    """Contiguous single-line ``key = value`` lines at the same indentation as ``idx``."""
    indent = _ATTR_LINE.match(lines[idx]).group(1)  # type: ignore[union-attr]

    def member(i: int) -> tuple[str, str] | None:
        m = _ATTR_LINE.match(lines[i]) if 0 <= i < len(lines) else None
        if m and m.group(1) == indent and _single_line(m.group(4)):
            return m.group(2), m.group(4)
        return None

    lo = idx
    while member(lo - 1):
        lo -= 1
    hi = idx
    while member(hi + 1):
        hi += 1
    group = [(i, *member(i)) for i in range(lo, hi + 1)]  # type: ignore[misc]
    return lo, hi, group


def _realign(group: list[tuple[int, str, str]], indent: str) -> list[str]:
    width = max((len(key) for _, key, _ in group), default=0)
    return [f"{indent}{key.ljust(width)} = {value}" for _, key, value in group]


def _wrap(text: str) -> list[str]:
    return textwrap.wrap(text, width=WRAP)


# --------------------------------------------------------------------------- public API


def generate_patch(finding: Finding, resources: list[Resource], tf_dir: str | Path) -> Patch:
    target = find_resource(resources, finding.resource_address)
    if target is None:
        raise PatchError(f"{finding.resource_address} not found in the Terraform")
    editor = _Editor(Path(tf_dir))
    change = dict(finding.proposed_change)
    tag = f"CostAware [{finding.rule_id}]"

    if change.pop("__remove__", False):
        header = [
            f"{tag}: commented out {target.address}, saving ~${finding.savings:,.2f}/mo (approximate pricing).",
            *_wrap(finding.explanation),
            "Delete this block once the change is confirmed, or uncomment it to restore.",
        ]
        editor.comment_out(target, header)
        removed = [target.address]
        for address in change.pop("also_remove", []):
            extra = find_resource(resources, address)
            if extra is None:
                raise PatchError(f"{address} not found in the Terraform")
            editor.comment_out(extra, [f"{tag}: commented out together with {target.address}."])
            removed.append(address)
        for address in change.pop("update_references", []):
            dependent = find_resource(resources, address)
            if dependent is None:
                raise PatchError(f"{address} not found in the Terraform")
            editor.comment_out_references(dependent, target.address, [f"{tag}: removed because {target.address} is commented out."])
        if change:
            raise PatchError(f"unsupported keys alongside __remove__: {sorted(change)}")
        summary = f"Comment out {', '.join(removed)}"
    else:
        if not change:
            raise PatchError("finding has no proposed_change")
        editor.set_attributes(target, change)
        edits = ", ".join(f"{k} = {'(removed)' if v is None else hcl_literal(v)}" for k, v in change.items())
        summary = f"Set {edits} on {target.address}"

    changes = editor.changes()
    if not changes:
        raise PatchError("the proposed change produced no edits")
    return Patch(rule_id=finding.rule_id, resource_address=finding.resource_address, summary=summary, changes=changes)


def generate_patches(findings: list[Finding], resources: list[Resource], tf_dir: str | Path) -> list[Patch]:
    patches = []
    for finding in findings:
        try:
            patches.append(generate_patch(finding, resources, tf_dir))
        except PatchError as exc:
            patches.append(
                Patch(
                    rule_id=finding.rule_id,
                    resource_address=finding.resource_address,
                    summary="Patch could not be generated",
                    status="failed",
                    checks=[ValidationCheck(name="generate", status="failed", detail=str(exc))],
                )
            )
    return patches
