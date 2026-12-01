"""Generate immutable build identity constants without replacing module APIs."""

from __future__ import annotations

import argparse
import ast
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
IDENTITY_PATH = ROOT / "build_identity.py"
GENERATED_FIELDS = ("BUILD_COMMIT", "BUILD_TIMESTAMP", "BUILD_PLATFORM")
REQUIRED_FIELDS = (*GENERATED_FIELDS, "BUILD_VERSION")


def _assignment_value(tree: ast.Module, name: str) -> ast.expr:
    matches: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue

        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            if len(targets) != 1 or value is None:
                raise SystemExit(f"{name} must be a single assignment with a value")
            matches.append(value)

    if len(matches) != 1:
        raise SystemExit(f"expected exactly one {name} assignment; found {len(matches)}")
    return matches[0]


def _byte_offset(lines: list[bytes], lineno: int, column: int) -> int:
    if lineno < 1 or lineno > len(lines):
        raise SystemExit("build_identity.py contains an invalid AST source position")
    return sum(len(line) for line in lines[: lineno - 1]) + column


def _replace_expression(
    source: bytes,
    lines: list[bytes],
    expression: ast.expr,
    replacement: str,
) -> tuple[int, int, bytes]:
    if expression.end_lineno is None or expression.end_col_offset is None:
        raise SystemExit("build identity assignment has no complete source location")
    start = _byte_offset(lines, expression.lineno, expression.col_offset)
    end = _byte_offset(lines, expression.end_lineno, expression.end_col_offset)
    if start < 0 or end <= start or end > len(source):
        raise SystemExit("build identity assignment has an invalid source range")
    return start, end, replacement.encode("ascii")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit", required=True)
    parser.add_argument("--timestamp", required=True)
    parser.add_argument("--platform", required=True)
    args = parser.parse_args()

    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise SystemExit("commit must be a full 40-character lowercase Git SHA")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", args.platform):
        raise SystemExit("platform contains unsupported characters")
    try:
        parsed = datetime.fromisoformat(args.timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit("timestamp must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise SystemExit("timestamp must be UTC")

    original = IDENTITY_PATH.read_bytes()
    try:
        source_text = original.decode("utf-8")
        tree = ast.parse(source_text, filename=str(IDENTITY_PATH))
    except (UnicodeDecodeError, SyntaxError) as exc:
        raise SystemExit(f"cannot safely parse build_identity.py: {exc}") from exc

    values: dict[str, ast.expr] = {}
    for field in REQUIRED_FIELDS:
        values[field] = _assignment_value(tree, field)

    try:
        version = ast.literal_eval(values["BUILD_VERSION"])
    except (ValueError, TypeError) as exc:
        raise SystemExit("BUILD_VERSION must be a literal string") from exc
    if not isinstance(version, str) or not version.strip():
        raise SystemExit("BUILD_VERSION default is missing or invalid")

    generated = {
        "BUILD_COMMIT": args.commit,
        "BUILD_TIMESTAMP": args.timestamp,
        "BUILD_PLATFORM": args.platform,
    }
    lines = original.splitlines(keepends=True)
    replacements = [
        _replace_expression(original, lines, values[field], repr(value))
        for field, value in generated.items()
    ]

    updated = original
    for start, end, replacement in sorted(replacements, reverse=True):
        updated = updated[:start] + replacement + updated[end:]

    try:
        ast.parse(updated.decode("utf-8"), filename=str(IDENTITY_PATH))
    except (UnicodeDecodeError, SyntaxError) as exc:
        raise SystemExit(f"generated build_identity.py is invalid: {exc}") from exc

    # Write only after every required symbol and the complete output have
    # passed validation. All functions, imports, annotations and helpers stay
    # byte-for-byte intact outside the three constant value expressions.
    IDENTITY_PATH.write_bytes(updated)
    print(
        "Generated AirBridge build identity: "
        f"commit={args.commit}, version={version}, "
        f"timestamp={args.timestamp}, platform={args.platform}"
    )


if __name__ == "__main__":
    main()
