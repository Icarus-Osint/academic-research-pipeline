"""Atomic, non-overwriting UTF-8 export utilities with flush, verification, and staging cleanup."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from academic_pipeline.paths import PathSecurityError, SafePathManager, open_output_parent


class AtomicWriteError(OSError):
    """Raised when staged verification or atomic non-overwriting publication fails."""


@dataclass(frozen=True)
class AtomicWriteResult:
    path: Path
    size_bytes: int
    sha256: str
    created_utc: str


_BAD_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def build_unique_timestamped_name(
    prefix: str,
    extension: str,
    *,
    now: datetime | None = None,
) -> str:
    """Build a collision-resistant UTC-timestamped filename preserving valid UTF-8 characters."""
    cleaned_prefix = prefix.strip()
    if not cleaned_prefix or "/" in cleaned_prefix or "\\" in cleaned_prefix or ".." in cleaned_prefix:
        raise ValueError(f"Unsafe output filename prefix: {prefix!r}")
    if _BAD_FILENAME_CHARS_RE.search(cleaned_prefix):
        raise ValueError(f"Filename prefix contains invalid filesystem characters: {prefix!r}")

    ext = extension.strip()
    if not ext or "/" in ext or "\\" in ext or ".." in ext or "\x00" in ext:
        raise ValueError(f"Unsafe output filename extension: {extension!r}")
    if not ext.startswith("."):
        ext = f".{ext}"

    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    nonce = uuid.uuid4().hex[:8]
    return f"{cleaned_prefix}_{ts}_{nonce}{ext}"


def atomic_write_bytes(
    path_manager: SafePathManager,
    target: str | Path,
    payload: bytes,
    *,
    output_root: Path | None = None,
    _before_publish: Callable[[Path], None] | None = None,
    _link_fn: Callable[[Path, Path], None] | None = None,
) -> AtomicWriteResult:
    """Write bytes via exclusive staging, fsync, SHA-256 verification, and atomic non-overwriting link.

    Unlike os.replace, os.link raises FileExistsError atomically in the kernel if `dest` already exists
    (including under concurrent exports), guaranteeing zero silent overwrites. If the underlying
    filesystem does not support hard links, fail closed without falling back to overwriting APIs.
    """
    dest = path_manager.resolve_output_path(target, output_root=output_root)
    expected_sha = hashlib.sha256(payload).hexdigest()
    expected_size = len(payload)
    staging = dest.parent / f".tmp_{dest.name}_{uuid.uuid4().hex}.staging"

    open_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
    with open_output_parent(dest.parent) as parent_fd:
        stage_entry = staging if parent_fd is None else staging.name
        dest_entry = dest if parent_fd is None else dest.name
        try:
            os.stat(dest_entry, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"Refusing to overwrite existing output file: {dest}")

        fd = os.open(stage_entry, open_flags, 0o600, dir_fd=parent_fd)
        stage_stat = None
        try:
            with os.fdopen(fd, "w+b") as handle:
                stage_stat = os.fstat(handle.fileno())
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

                if _before_publish is not None:
                    _before_publish(staging)

                verified_stat = os.fstat(handle.fileno())
                actual_size = verified_stat.st_size
                if actual_size != expected_size:
                    raise AtomicWriteError(f"Staged size mismatch: expected {expected_size}, got {actual_size}")
                handle.seek(0)
                actual_sha = hashlib.file_digest(handle, "sha256").hexdigest()
                if actual_sha != expected_sha:
                    raise AtomicWriteError(f"Staged SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")

            path_manager.resolve_output_path(dest, output_root=output_root)
            if parent_fd is not None and not os.path.samestat(
                dest.parent.stat(follow_symlinks=False), os.fstat(parent_fd)
            ):
                raise PathSecurityError(f"Output parent changed before publication: {dest.parent}")
            current_stage = os.stat(stage_entry, dir_fd=parent_fd, follow_symlinks=False)
            if (
                not os.path.samestat(verified_stat, current_stage)
                or verified_stat.st_size != current_stage.st_size
                or verified_stat.st_mtime_ns != current_stage.st_mtime_ns
            ):
                raise AtomicWriteError("Staging entry changed before publication")

            try:
                if _link_fn is not None:
                    _link_fn(staging, dest)
                elif parent_fd is None:
                    os.link(staging, dest)
                else:
                    os.link(stage_entry, dest_entry, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                unsupported = {errno.EPERM, errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP}
                if exc.errno in unsupported or getattr(exc, "winerror", None) in {1, 50}:
                    raise AtomicWriteError(
                        "Atomic hard-link publication is unsupported on this filesystem"
                    ) from exc
                raise
        finally:
            try:
                if stage_stat is not None and os.path.samestat(
                    stage_stat, os.stat(stage_entry, dir_fd=parent_fd, follow_symlinks=False)
                ):
                    os.unlink(stage_entry, dir_fd=parent_fd)
            except OSError:
                pass

    return AtomicWriteResult(
        path=dest,
        size_bytes=expected_size,
        sha256=expected_sha,
        created_utc=datetime.now(timezone.utc).isoformat(),
    )


def atomic_write_text(
    path_manager: SafePathManager,
    target: str | Path,
    text: str,
    *,
    output_root: Path | None = None,
    _before_publish: Callable[[Path], None] | None = None,
) -> AtomicWriteResult:
    """Atomically write UTF-8 text without overwriting existing outputs."""
    return atomic_write_bytes(
        path_manager,
        target,
        text.encode("utf-8"),
        output_root=output_root,
        _before_publish=_before_publish,
    )


def atomic_write_json(
    path_manager: SafePathManager,
    target: str | Path,
    data: Any,
    *,
    output_root: Path | None = None,
    _before_publish: Callable[[Path], None] | None = None,
) -> AtomicWriteResult:
    """Atomically write UTF-8 JSON (preserve multilingual characters) without overwriting."""
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return atomic_write_text(
        path_manager,
        target,
        serialized,
        output_root=output_root,
        _before_publish=_before_publish,
    )


def export_timestamped_bytes(
    path_manager: SafePathManager,
    *,
    prefix: str,
    extension: str,
    payload: bytes,
    output_root: Path | None = None,
    max_name_attempts: int = 5,
) -> AtomicWriteResult:
    """Create a unique timestamped binary export (e.g. .xlsx) without ever overwriting existing artifacts."""
    for _ in range(max_name_attempts):
        filename = build_unique_timestamped_name(prefix, extension)
        try:
            return atomic_write_bytes(path_manager, filename, payload, output_root=output_root)
        except FileExistsError:
            continue
    raise AtomicWriteError(f"Could not allocate unique binary export filename for prefix {prefix!r} after {max_name_attempts} tries")


def export_timestamped_text(
    path_manager: SafePathManager,
    *,
    prefix: str,
    extension: str,
    text: str,
    output_root: Path | None = None,
    max_name_attempts: int = 5,
) -> AtomicWriteResult:
    """Create a unique timestamped UTF-8 text export without ever overwriting existing artifacts."""
    for _ in range(max_name_attempts):
        filename = build_unique_timestamped_name(prefix, extension)
        try:
            return atomic_write_text(path_manager, filename, text, output_root=output_root)
        except FileExistsError:
            continue
    raise AtomicWriteError(f"Could not allocate unique export filename for prefix {prefix!r} after {max_name_attempts} tries")


def export_timestamped_json(
    path_manager: SafePathManager,
    *,
    prefix: str,
    data: Any,
    output_root: Path | None = None,
    max_name_attempts: int = 5,
) -> AtomicWriteResult:
    """Create a unique timestamped UTF-8 JSON export without ever overwriting existing artifacts."""
    for _ in range(max_name_attempts):
        filename = build_unique_timestamped_name(prefix, ".json")
        try:
            return atomic_write_json(path_manager, filename, data, output_root=output_root)
        except FileExistsError:
            continue
    raise AtomicWriteError(f"Could not allocate unique JSON export filename for prefix {prefix!r} after {max_name_attempts} tries")
