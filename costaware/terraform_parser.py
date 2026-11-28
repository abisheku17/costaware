"""Parse .tf files (python-hcl2) into Resource models with file:line evidence.

python-hcl2 8.x does not emit line numbers, so block and attribute lines are found
with a small brace-depth scanner that ignores braces inside strings, interpolations,
comments and heredocs.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import hcl2
from hcl2.utils import SerializationOptions

from costaware.models import Resource, SourceLocation

_HCL_OPTIONS = SerializationOptions(
    with_comments=False,
    explicit_blocks=False,
    strip_string_quotes=True,
)

_RESOURCE_RE = re.compile(r'^\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
_ATTR_RE = re.compile(r"^\s*([A-Za-z_][\w-]*)\s*(=(?!=)|\{)")
_REF_RE = re.compile(r"\$\{(local|var)\.([A-Za-z_][\w-]*)\}")
_HEREDOC_RE = re.compile(r"<<-?([A-Za-z_]\w*)")


class TerraformParseError(Exception):
    pass


# --------------------------------------------------------------------------- public API


def parse_directory(tf_dir: str | Path, relative_to: str | Path | None = None) -> list[Resource]:
    """Parse every ``*.tf`` file directly inside ``tf_dir`` (non-recursive, like a Terraform module).

    File paths in locations are relative to ``relative_to`` (default: the current
    working directory, falling back to absolute paths when outside it).
    """
    tf_dir = Path(tf_dir)
    if not tf_dir.is_dir():
        raise TerraformParseError(f"not a directory: {tf_dir}")
    base = Path(relative_to) if relative_to is not None else Path.cwd()

    parsed: list[tuple[Path, str, dict[str, Any]]] = []
    for path in sorted(tf_dir.glob("*.tf")):
        text = path.read_text(encoding="utf-8")
        try:
            parsed.append((path, text, hcl2.loads(text, serialization_options=_HCL_OPTIONS)))
        except Exception as exc:  # python-hcl2 raises lark errors of several types
            line, column = getattr(exc, "line", None), getattr(exc, "column", None)
            where = f"{display_path(path, base)}:{line}:{column}" if line else display_path(path, base)
            first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            first = re.sub(r"\s*at line \d+, column \d+\.?$", "", first)
            raise TerraformParseError(f"{where}: invalid HCL ({first})") from exc

    symbols = _build_symbol_table([doc for _, _, doc in parsed], tf_dir)
    default_tags = _provider_default_tags([doc for _, _, doc in parsed], symbols)

    resources: list[Resource] = []
    for path, text, doc in parsed:
        rel = display_path(path, base)
        blocks = _scan_resource_blocks(text)
        for entry in doc.get("resource", []):
            for rtype, named in entry.items():
                for rname, body in named.items():
                    attrs = _resolve(body, symbols)
                    span = blocks.get((rtype, rname))
                    start, end, attr_lines = span if span else (1, None, {})
                    own_tags = attrs.get("tags") if isinstance(attrs.get("tags"), dict) else {}
                    tags = {**default_tags, **{k: _stringify(v) for k, v in own_tags.items()}}
                    resources.append(
                        Resource(
                            type=rtype,
                            name=rname,
                            attributes=attrs,
                            tags=tags,
                            location=SourceLocation(file=rel, line=start, end_line=end),
                            attribute_lines=attr_lines,
                        )
                    )
    resources.sort(key=lambda r: (r.location.file, r.location.line))
    return resources


def find_resource(resources: list[Resource], address: str) -> Resource | None:
    return next((r for r in resources if r.address == address), None)


def referenced_address(value: Any, resource_type: str) -> str | None:
    """Return ``type.name`` if ``value`` is an expression referencing a resource of ``resource_type``."""
    if not isinstance(value, str):
        return None
    m = re.search(rf"\b{re.escape(resource_type)}\.([A-Za-z_][\w-]*)", value)
    return f"{resource_type}.{m.group(1)}" if m else None


# --------------------------------------------------------------------------- value resolution


def _build_symbol_table(docs: list[dict[str, Any]], tf_dir: Path) -> dict[str, dict[str, Any]]:
    variables: dict[str, Any] = {}
    for doc in docs:
        for entry in doc.get("variable", []):
            for name, body in entry.items():
                if isinstance(body, dict) and "default" in body:
                    variables[name] = body["default"]
    for tfvars in [tf_dir / "terraform.tfvars", *sorted(tf_dir.glob("*.auto.tfvars"))]:
        if tfvars.is_file():
            variables.update(hcl2.loads(tfvars.read_text(encoding="utf-8"), serialization_options=_HCL_OPTIONS))

    locals_: dict[str, Any] = {}
    for doc in docs:
        for entry in doc.get("locals", []):
            locals_.update(entry)

    symbols = {"var": variables, "local": locals_}
    # Locals may reference other locals/vars; a few passes resolve realistic chains.
    for _ in range(5):
        symbols["local"] = {k: _resolve(v, symbols) for k, v in symbols["local"].items()}
    return symbols


def _resolve(value: Any, symbols: dict[str, dict[str, Any]]) -> Any:
    if isinstance(value, dict):
        return {k: _resolve(v, symbols) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, symbols) for v in value]
    if not isinstance(value, str) or "${" not in value:
        return value

    whole = _REF_RE.fullmatch(value)
    if whole:
        kind, name = whole.groups()
        return symbols[kind].get(name, value)

    def substitute(m: re.Match[str]) -> str:
        kind, name = m.groups()
        found = symbols[kind].get(name)
        if found is None or isinstance(found, (dict, list)):
            return m.group(0)
        return _stringify(found)

    return _REF_RE.sub(substitute, value)


def _provider_default_tags(docs: list[dict[str, Any]], symbols: dict[str, dict[str, Any]]) -> dict[str, str]:
    for doc in docs:
        for entry in doc.get("provider", []):
            body = entry.get("aws")
            if not isinstance(body, dict) or "alias" in body:
                continue
            for block in body.get("default_tags", []):
                tags = _resolve(block.get("tags", {}), symbols)
                if isinstance(tags, dict):
                    return {k: _stringify(v) for k, v in tags.items()}
    return {}


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def display_path(path: Path, base: Path) -> str:
    try:
        return Path(os.path.relpath(path.resolve(), base.resolve())).as_posix()
    except ValueError:  # different drive on Windows
        return path.resolve().as_posix()


# --------------------------------------------------------------------------- line scanning


def _scan_resource_blocks(text: str) -> dict[tuple[str, str], tuple[int, int, dict[str, int]]]:
    """Map (type, name) -> (start_line, end_line, {top-level attribute: line})."""
    lines = text.split("\n")
    depths = line_start_depths(text)
    blocks: dict[tuple[str, str], tuple[int, int, dict[str, int]]] = {}
    for idx, line in enumerate(lines):
        if depths[idx] != 0:
            continue
        m = _RESOURCE_RE.match(line)
        if not m:
            continue
        end = idx
        while end + 1 < len(depths) and depths[end + 1] != 0:
            end += 1
        attr_lines: dict[str, int] = {}
        for k in range(idx + 1, end + 1):
            if depths[k] == 1:
                am = _ATTR_RE.match(lines[k])
                if am:
                    attr_lines.setdefault(am.group(1), k + 1)
        blocks[(m.group(1), m.group(2))] = (idx + 1, end + 1, attr_lines)
    return blocks


def line_start_depths(text: str) -> list[int]:
    """Brace depth at the start of each line, counting only braces in code."""
    depths = [0]
    depth = 0
    # Stack of lexical modes above plain code: "str", "interp" (inside ${ }), "ibrace" ({ } inside interp).
    modes: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        two = text[i : i + 2]
        top = modes[-1] if modes else "code"

        if c == "\n":
            depths.append(depth)
            i += 1
            continue

        if top == "str":
            if c == "\\":
                i += 2
            elif two in ("${", "%{"):
                modes.append("interp")
                i += 2
            elif c == '"':
                modes.pop()
                i += 1
            else:
                i += 1
            continue

        # code or interpolation
        if c == "#" or two == "//":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if two == "/*":
            close = text.find("*/", i + 2)
            close = n if close == -1 else close + 2
            for _ in range(text.count("\n", i, close)):
                depths.append(depth)
            i = close
            continue
        if c == '"':
            modes.append("str")
            i += 1
            continue
        if top == "code" and two == "<<":
            hm = _HEREDOC_RE.match(text, i)
            if hm:
                i = _skip_heredoc(text, hm, depths, depth)
                continue
        if c == "{":
            if top == "code":
                depth += 1
            else:
                modes.append("ibrace")
        elif c == "}":
            if top == "code":
                depth -= 1
            else:
                modes.pop()
        i += 1
    return depths


def _skip_heredoc(text: str, match: re.Match[str], depths: list[int], depth: int) -> int:
    """Advance past a heredoc body, recording depths for the lines it spans."""
    marker = match.group(1)
    pos = text.find("\n", match.end())
    if pos == -1:
        return len(text)
    while pos != -1:
        depths.append(depth)
        nxt = text.find("\n", pos + 1)
        line = text[pos + 1 : nxt if nxt != -1 else len(text)]
        if line.strip() == marker:
            return nxt if nxt != -1 else len(text)
        pos = nxt
    return len(text)
