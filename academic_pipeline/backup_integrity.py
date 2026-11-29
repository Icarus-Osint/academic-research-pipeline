"""Pure-stdlib SHA-256 manifest verification and tree integrity checks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class IntegrityCheckResult:
    passed: bool
    expected_count: int
    actual_count: int
    missing_files: tuple[str, ...]
    extra_files: tuple[str, ...]
    mismatched_files: tuple[str, ...]


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_manifest_against_tree(manifest: dict[str, Any], root_dir: Path) -> IntegrityCheckResult:
    expected = {item["relative_path"]: item for item in manifest.get("files", [])}
    actual = {
        p.relative_to(root_dir).as_posix(): p
        for p in root_dir.rglob("*")
        if p.is_file()
    }
    missing = tuple(sorted(k for k in expected if k not in actual))
    extra = tuple(sorted(k for k in actual if k not in expected))
    mismatched: list[str] = []
    for rel, exp in expected.items():
        if rel not in actual:
            continue
        p = actual[rel]
        if p.stat().st_size != exp["size_bytes"] or compute_sha256(p) != exp["sha256"]:
            mismatched.append(rel)
    mismatched_t = tuple(sorted(mismatched))
    passed = not missing and not extra and not mismatched_t and len(actual) == len(expected)
    return IntegrityCheckResult(
        passed=passed,
        expected_count=len(expected),
        actual_count=len(actual),
        missing_files=missing,
        extra_files=extra,
        mismatched_files=mismatched_t,
    )
