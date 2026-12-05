"""Read-only Google Drive ingestion bridge for validated Mistral discovery outputs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    atomic_write_bytes,
    atomic_write_text,
    build_unique_timestamped_name,
)
from academic_pipeline.paths import SafePathManager, is_symlink_or_junction
from academic_pipeline.weekly_runner import (
    _is_synthetic_candidate,
    _normalize_candidate_dict,
    _update_ledger_atomically,
)

DEFAULT_MAX_BRIDGE_FILE_BYTES: int = 5 * 1024 * 1024
_SUPPORTED_EXTENSIONS = frozenset({".json", ".jsonl", ".csv"})
_TEMP_OR_EXCLUDED_SUFFIXES = frozenset({".tmp", ".part", ".crdownload", ".partial", ".download", ".bak", ".lock", ".gdoc"})
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_BAD_NAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class DriveBridgeResult:
    run_id: str
    run_utc: str
    status: str
    source_dir: str
    files_scanned: int
    ingested_files: tuple[str, ...]
    skipped_duplicates: tuple[str, ...]
    excluded_files: tuple[str, ...]
    rejected_files: tuple[tuple[str, str], ...]
    log_result: AtomicWriteResult


def _is_safe_source_filename(name: str) -> bool:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or ".." in name:
        return False
    return not bool(_BAD_NAME_CHARS_RE.search(name))


def _load_bridge_ledger(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.exists():
        return {"version": 1, "ingested_sha256": {}}
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"version": 1, "ingested_sha256": {}}
    return {
        "version": int(raw.get("version", 1)),
        "ingested_sha256": dict(raw.get("ingested_sha256") or {}),
    }


def _validate_candidate_payload_bytes(filename: str, raw_bytes: bytes) -> tuple[bool, int, str]:
    """Validate UTF-8 decoding, completeness, schema, and synthetic guard in memory."""
    suffix = Path(filename).suffix.lower()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return False, 0, f"invalid_utf8: {exc}"

    if not text.strip():
        return False, 0, "empty_text_content"

    raw_items: list[Mapping[str, Any]] = []
    if suffix == ".json":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return False, 0, f"invalid_or_incomplete_json: {exc.msg}"

        if isinstance(parsed, Mapping) and (
            parsed.get("production_data") is False
            or "CONNECTION" in str(parsed.get("test") or "").strip().upper()
        ):
            return False, 0, "connection_test_or_non_production_marker"

        if isinstance(parsed, list):
            items_seq = parsed
        elif isinstance(parsed, Mapping) and "candidates" in parsed:
            cands = parsed.get("candidates")
            if not isinstance(cands, list):
                return False, 0, "invalid_candidates_container"
            items_seq = cands
        elif isinstance(parsed, Mapping):
            items_seq = [parsed]
        else:
            return False, 0, f"unexpected_json_root: {type(parsed).__name__}"

        for idx, item in enumerate(items_seq, start=1):
            if not isinstance(item, Mapping):
                return False, 0, f"non_object_entry_at_row_{idx}"
            raw_items.append(item)

    elif suffix == ".jsonl":
        for idx, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return False, 0, f"invalid_or_incomplete_jsonl_line_{idx}: {exc.msg}"
            if not isinstance(item, Mapping):
                return False, 0, f"non_object_jsonl_entry_at_line_{idx}"
            raw_items.append(item)

    elif suffix == ".csv":
        try:
            reader = csv.DictReader(io.StringIO(text), strict=True)
            if not reader.fieldnames:
                return False, 0, "missing_csv_header"
            for idx, row in enumerate(reader, start=1):
                if None in row:
                    return False, 0, f"malformed_csv_extra_columns_at_row_{idx}"
                raw_items.append(row)
        except csv.Error as exc:
            return False, 0, f"invalid_or_incomplete_csv: {exc}"
    else:
        return False, 0, f"unsupported_extension: {suffix}"

    if not raw_items:
        return False, 0, "zero_candidates_in_file"

    for idx, item in enumerate(raw_items, start=1):
        norm, _raw_claim, _diag, mal = _normalize_candidate_dict(item, source_file=filename, row_index=idx)
        if mal is not None or norm is None:
            return False, 0, f"schema_validation_failed_row_{idx}: {mal.reason if mal else 'invalid'}"
        synth_reason = _is_synthetic_candidate(norm)
        if synth_reason is not None:
            return False, 0, f"synthetic_record_excluded_row_{idx}: {synth_reason}"

    return True, len(raw_items), "valid"


def _safe_inbox_filename(now_utc: datetime, sha256_hex: str, original_name: str) -> str:
    p = Path(original_name)
    cleaned_stem = _SAFE_STEM_RE.sub("_", p.stem).strip("._-") or "candidate"
    cleaned_stem = cleaned_stem[:48]
    ts = now_utc.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"gdrive_{ts}_{sha256_hex[:8]}_{cleaned_stem}{p.suffix.lower()}"


def run_drive_bridge(
    *,
    source_dir: Path,
    inbox_dir: Path,
    state_dir: Path,
    logs_dir: Path,
    max_file_bytes: int = DEFAULT_MAX_BRIDGE_FILE_BYTES,
) -> DriveBridgeResult:
    """Safely scan synchronized Google Drive directory read-only and stage valid files into inbox."""
    if max_file_bytes <= 0:
        raise ValueError("max_file_bytes must be > 0")

    now_utc = datetime.now(timezone.utc)
    run_id = f"BR-{now_utc.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
    log_pm = SafePathManager(allowed_write_roots=[logs_dir])
    log_lines: list[str] = [
        f"[{now_utc.isoformat()}] START drive_bridge run_id={run_id} source_dir={source_dir.name or str(source_dir)}"
    ]

    try:
        if not source_dir.exists() or not source_dir.is_dir():
            raise FileNotFoundError("Google Drive source directory does not exist or is unavailable")
        if is_symlink_or_junction(source_dir):
            raise OSError("Google Drive source directory must not be a symlink or junction")
        entries = sorted(os.listdir(source_dir))
    except OSError as exc:
        log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] DRIVE_UNAVAILABLE {exc}")
        log_name = build_unique_timestamped_name("Drive_Bridge_Ingestion_Log", ".log", now=now_utc)
        log_res = atomic_write_text(log_pm, log_name, "\n".join(log_lines) + "\n", output_root=logs_dir)
        return DriveBridgeResult(
            run_id=run_id,
            run_utc=now_utc.isoformat(),
            status="drive_unavailable",
            source_dir=str(source_dir),
            files_scanned=0,
            ingested_files=(),
            skipped_duplicates=(),
            excluded_files=(),
            rejected_files=(),
            log_result=log_res,
        )

    inbox_pm = SafePathManager(allowed_write_roots=[inbox_dir, state_dir])
    ledger_path = state_dir / "drive_bridge_state.json"
    ledger = _load_bridge_ledger(ledger_path)
    known_hashes: dict[str, Any] = ledger["ingested_sha256"]

    ingested: list[str] = []
    skipped_duplicates: list[str] = []
    excluded: list[str] = []
    rejected: list[tuple[str, str]] = []
    files_scanned = 0

    for name in entries:
        src_path = source_dir / name
        if not _is_safe_source_filename(name):
            rejected.append((name, "unsafe_filename"))
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED unsafe filename: {name!r}")
            continue
        if is_symlink_or_junction(src_path):
            rejected.append((name, "symlink_or_junction_blocked"))
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED symlink/junction: {name}")
            continue
        if not src_path.is_file():
            continue

        files_scanned += 1
        lower_name = name.lower()
        suffix = src_path.suffix.lower()

        if name.startswith(".") or name.startswith("~$") or suffix in _TEMP_OR_EXCLUDED_SUFFIXES:
            excluded.append(name)
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] EXCLUDED temp_or_hidden: {name}")
            continue
        if lower_name.startswith("_connection_test") or name.startswith("_"):
            excluded.append(name)
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] EXCLUDED connection_or_underscore: {name}")
            continue
        if suffix not in _SUPPORTED_EXTENSIONS:
            excluded.append(name)
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] EXCLUDED unsupported_extension: {name}")
            continue

        try:
            st = src_path.lstat()
            if not stat.S_ISREG(st.st_mode) or is_symlink_or_junction(src_path):
                raise OSError("Source entry is no longer a regular file")
            if st.st_size <= 0:
                rejected.append((name, "empty_or_incomplete_zero_bytes"))
                log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED zero_bytes: {name}")
                continue
            if st.st_size > max_file_bytes:
                rejected.append((name, f"exceeds_max_file_bytes:{st.st_size}"))
                log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED oversized ({st.st_size}B): {name}")
                continue
            flags = (
                os.O_RDONLY | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            )
            with os.fdopen(os.open(src_path, flags), "rb") as source:
                opened = os.fstat(source.fileno())
                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(st, opened):
                    raise OSError("Source entry changed before it could be read")
                raw_bytes = source.read(max_file_bytes + 1)
                after_read = os.fstat(source.fileno())
                current = src_path.lstat()
        except OSError as exc:
            rejected.append((name, f"sync_or_read_error:{exc}"))
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED read_error: {name} ({exc})")
            continue

        if len(raw_bytes) > max_file_bytes:
            rejected.append((name, f"exceeds_max_file_bytes:>{max_file_bytes}"))
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED oversized during read: {name}")
            continue

        if (
            len(raw_bytes) != st.st_size
            or not os.path.samestat(st, current)
            or is_symlink_or_junction(src_path)
            or any(
                (snapshot.st_size, snapshot.st_mtime_ns) != (st.st_size, st.st_mtime_ns)
                for snapshot in (opened, after_read, current)
            )
        ):
            rejected.append((name, "incomplete_sync_size_mismatch"))
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED size_mismatch: {name}")
            continue

        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        if file_sha in known_hashes:
            skipped_duplicates.append(name)
            log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] SKIPPED_DUPLICATE sha256={file_sha[:12]} file={name}")
            continue

        is_valid, cand_count, reason = _validate_candidate_payload_bytes(name, raw_bytes)
        if not is_valid:
            if reason == "connection_test_or_non_production_marker":
                excluded.append(name)
                log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] EXCLUDED non_production_payload: {name}")
            else:
                rejected.append((name, reason))
                log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] REJECTED validation_failed ({reason}): {name}")
            continue

        dest_name = _safe_inbox_filename(now_utc, file_sha, name)
        write_res = atomic_write_bytes(inbox_pm, dest_name, raw_bytes, output_root=inbox_dir)
        known_hashes[file_sha] = {
            "run_id": run_id,
            "ingested_utc": now_utc.isoformat(),
            "source_filename": name,
            "inbox_filename": write_res.path.name,
            "candidate_count": cand_count,
            "size_bytes": write_res.size_bytes,
        }
        _update_ledger_atomically(ledger_path, ledger)
        ingested.append(write_res.path.name)
        log_lines.append(
            f"[{datetime.now(timezone.utc).isoformat()}] INGESTED src={name} dest={write_res.path.name} "
            f"candidates={cand_count} sha256={file_sha[:12]}"
        )

    status = "ingested" if ingested else "no_new_files"
    log_lines.append(
        f"[{datetime.now(timezone.utc).isoformat()}] DONE status={status} scanned={files_scanned} "
        f"ingested={len(ingested)} skipped_dup={len(skipped_duplicates)} excluded={len(excluded)} rejected={len(rejected)}"
    )
    log_name = build_unique_timestamped_name("Drive_Bridge_Ingestion_Log", ".log", now=now_utc)
    log_res = atomic_write_text(log_pm, log_name, "\n".join(log_lines) + "\n", output_root=logs_dir)

    return DriveBridgeResult(
        run_id=run_id,
        run_utc=now_utc.isoformat(),
        status=status,
        source_dir=str(source_dir),
        files_scanned=files_scanned,
        ingested_files=tuple(ingested),
        skipped_duplicates=tuple(skipped_duplicates),
        excluded_files=tuple(excluded),
        rejected_files=tuple(rejected),
        log_result=log_res,
    )
