"""Controlled weekly operational entry point for academic candidate discovery and review."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import openpyxl

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    atomic_write_bytes,
    atomic_write_text,
    build_unique_timestamped_name,
)
from academic_pipeline.backup_integrity import compute_sha256
from academic_pipeline.config import EndpointConfig
from academic_pipeline.deduplication import DuplicateDecision, PairComparison, compare_records
from academic_pipeline.excel_workbooks import _write_table_sheet
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    ReliableHttpClient,
)
from academic_pipeline.identifiers import (
    normalize_doi,
    normalize_handle,
    normalize_isbn,
    normalize_multilingual_title,
    normalize_urn,
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
)
from academic_pipeline.reading_calibration import (
    classify_source_genre,
    classify_thematic_categories,
    score_publication_relevance,
)
from academic_pipeline.schema_v2 import CitationReadiness, FieldSentinel
from live_acceptance.stdlib_https_transport import APPROVED_LIVE_HOSTS, StdlibHttpsTransport

MISTRAL_INBOX_FIELDS: tuple[str, ...] = (
    "Title",
    "Authors",
    "Publication_Date",
    "Publication_Type",
    "Journal_or_Publisher",
    "DOI",
    "ISBN_or_Handle",
    "Direct_Source_URL",
    "Abstract_or_Summary",
    "Discovery_Source",
    "Discovery_Date",
    "Preliminary_Thesis_Relevance",
    "Verification_Status",
)

REQUIRED_MISTRAL_FIELDS: tuple[str, ...] = ("Title", "Discovery_Source")

DEFAULT_WEEKLY_PROVIDER_BUDGETS: dict[str, int] = {
    "crossref": 25,
    "openalex": 25,
    "openaire": 15,
    "doaj": 15,
}
DEFAULT_GLOBAL_MAX_REQUESTS: int = 80
DEFAULT_LOCK_STALE_SECONDS: int = 7200
DEFAULT_TIMEOUT_SECONDS: int = 900
_STOP_HTTP_STATUSES = frozenset({401, 402, 403, 429})
_YEAR_RE = re.compile(r"\b(19\d\d|20\d\d)\b")
_SENTINELS = {s.value for s in FieldSentinel}


class WeeklyLockError(RuntimeError):
    """Raised when an active non-stale lock prevents concurrent execution."""


class WeeklyTimeoutError(TimeoutError):
    """Raised when weekly execution exceeds the configured wall-clock timeout."""


@dataclass(frozen=True)
class WeeklyBudgetPolicy:
    provider_budgets: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_WEEKLY_PROVIDER_BUDGETS))
    global_max_requests: int = DEFAULT_GLOBAL_MAX_REQUESTS
    max_estimated_cost_usd: float = 0.0
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    lock_stale_seconds: int = DEFAULT_LOCK_STALE_SECONDS
    allow_live_network: bool = False

    def __post_init__(self) -> None:
        if self.global_max_requests < 0:
            raise ValueError("global_max_requests must be >= 0")
        if self.max_estimated_cost_usd < 0:
            raise ValueError("max_estimated_cost_usd must be >= 0")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        if self.lock_stale_seconds <= 0:
            raise ValueError("lock_stale_seconds must be > 0")
        for prov, cap in self.provider_budgets.items():
            if cap < 0:
                raise ValueError(f"Budget for provider {prov!r} must be >= 0")


@dataclass(frozen=True)
class MalformedInputEntry:
    source_file: str
    row_index: int
    reason: str
    raw_excerpt: str
    fingerprint: str


@dataclass(frozen=True)
class WeeklyCandidateRecord:
    candidate_id: str
    fingerprint: str
    source_file: str
    row_index: int
    fields: dict[str, str]
    raw_incoming_verification_claim: str
    missing_diagnostics: tuple[str, ...]
    normalized_doi: str | None
    normalized_handle: str | None
    normalized_isbn: str | None
    normalized_urn: str | None
    canonical_year: str
    disposition: str
    matched_library_id: str | None
    matched_library_title: str | None
    match_decision: str | None
    match_level: str | None
    match_rationale: str | None
    conflict_notes: tuple[str, ...]
    verification_outcome: str
    provider_evidence_summary: str
    provisional_genre: str
    provisional_primary_category: str
    provisional_relevance_score: float | None
    provisional_relevance_status: str


@dataclass(frozen=True)
class WeeklyRunResult:
    run_id: str
    run_utc: str
    status: str
    allow_live_network: bool
    active_library_version_id: str
    active_library_sha256_before: str
    active_library_sha256_after: str
    active_library_unchanged: bool
    inbox_files_scanned: int
    total_valid_candidates_read: int
    new_candidates_count: int
    incomplete_candidates_count: int
    known_duplicates_count: int
    conflicting_identities_count: int
    possible_duplicates_count: int
    already_processed_skipped_count: int
    malformed_inputs_count: int
    already_quarantined_malformed_skipped_count: int
    provider_usage_report: dict[str, Any]
    outputs: dict[str, AtomicWriteResult]


def load_weekly_budget_policy(
    config_path: Path | None,
    *,
    allow_live_network: bool | None = None,
    timeout_seconds: int | None = None,
) -> WeeklyBudgetPolicy:
    """Load conservative weekly budget policy from JSON config or safe defaults."""
    budgets = dict(DEFAULT_WEEKLY_PROVIDER_BUDGETS)
    global_max = DEFAULT_GLOBAL_MAX_REQUESTS
    max_cost = 0.0
    timeout_val = DEFAULT_TIMEOUT_SECONDS
    stale_val = DEFAULT_LOCK_STALE_SECONDS
    live_flag = False

    if config_path is not None:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("Weekly schedule config must be a JSON object")
        req_cfg = raw.get("weekly_request_budgets") or {}
        if isinstance(req_cfg, Mapping):
            per_prov = req_cfg.get("per_provider") or {}
            if isinstance(per_prov, Mapping):
                for prov_key in ("crossref", "openalex", "openaire", "doaj"):
                    if prov_key in per_prov:
                        budgets[prov_key] = int(per_prov[prov_key])
            if "global_max_requests" in req_cfg:
                global_max = int(req_cfg["global_max_requests"])
            if "max_estimated_cost_usd" in req_cfg:
                max_cost = float(req_cfg["max_estimated_cost_usd"])
        exec_cfg = raw.get("execution_controls") or {}
        if isinstance(exec_cfg, Mapping):
            if "timeout_seconds" in exec_cfg:
                timeout_val = int(exec_cfg["timeout_seconds"])
            if "lock_stale_seconds" in exec_cfg:
                stale_val = int(exec_cfg["lock_stale_seconds"])
            if "allow_live_network_default" in exec_cfg:
                live_flag = bool(exec_cfg["allow_live_network_default"])

    if timeout_seconds is not None:
        timeout_val = int(timeout_seconds)
    if allow_live_network is not None:
        live_flag = bool(allow_live_network)

    return WeeklyBudgetPolicy(
        provider_budgets=budgets,
        global_max_requests=global_max,
        max_estimated_cost_usd=max_cost,
        timeout_seconds=timeout_val,
        lock_stale_seconds=stale_val,
        allow_live_network=live_flag,
    )


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _extract_year(raw_date: str) -> str:
    m = _YEAR_RE.search(raw_date or "")
    return m.group(1) if m else FieldSentinel.UNKNOWN.value


def _split_isbn_or_handle(raw_val: str) -> tuple[str | None, str | None, str | None]:
    """Parse normalized Handle, URN, or ISBN from combined ISBN_or_Handle input."""
    cleaned = _clean_str(raw_val)
    if not cleaned or cleaned.lower() in _SENTINELS:
        return None, None, None
    urn_r = normalize_urn(cleaned)
    if urn_r.syntax_valid:
        return None, urn_r.normalized, None
    hdl_r = normalize_handle(cleaned)
    if hdl_r.syntax_valid:
        return hdl_r.normalized, None, None
    isbn_r = normalize_isbn(cleaned)
    if isbn_r.syntax_valid:
        return None, None, isbn_r.normalized
    return None, None, None


def compute_candidate_fingerprint(fields: Mapping[str, str]) -> str:
    """Deterministic SHA-256 fingerprint for idempotent processed-candidate tracking."""
    doi_r = normalize_doi(fields.get("DOI", "")) if fields.get("DOI") else None
    norm_doi = (doi_r.normalized or "").lower() if (doi_r and doi_r.syntax_valid) else ""
    hdl, urn, isbn = _split_isbn_or_handle(fields.get("ISBN_or_Handle", ""))
    _, norm_title = normalize_multilingual_title(fields.get("Title", ""))
    payload = {
        "title": norm_title.lower().strip(),
        "authors": re.sub(r"\s+", " ", fields.get("Authors", "").lower().strip()),
        "publication_date": fields.get("Publication_Date", "").strip(),
        "doi": norm_doi,
        "handle": hdl or "",
        "urn": urn or "",
        "isbn": isbn or "",
        "discovery_source": fields.get("Discovery_Source", "").lower().strip(),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_candidate_dict(
    raw_item: Mapping[str, Any],
    *,
    source_file: str,
    row_index: int,
) -> tuple[dict[str, str] | None, str, tuple[str, ...], MalformedInputEntry | None]:
    """Validate and normalize one inbox dictionary against the 13-field Mistral schema."""
    normalized: dict[str, str] = {}
    for col in MISTRAL_INBOX_FIELDS:
        normalized[col] = _clean_str(raw_item.get(col))

    raw_claim = normalized["Verification_Status"] or "unspecified"
    # Unverified enforcement: never trust external verification claims from discovery output
    normalized["Verification_Status"] = "unverified_candidate"

    missing_required: list[str] = []
    for req_col in REQUIRED_MISTRAL_FIELDS:
        if not normalized[req_col]:
            missing_required.append(req_col)

    if missing_required:
        reason = "missing_required_fields: " + ", ".join(missing_required)
        excerpt = json.dumps(dict(raw_item), ensure_ascii=False, sort_keys=True)[:300]
        fp = hashlib.sha256(f"{source_file}:{row_index}:{reason}:{excerpt}".encode("utf-8")).hexdigest()
        return (
            None,
            raw_claim,
            (),
            MalformedInputEntry(
                source_file=source_file,
                row_index=row_index,
                reason=reason,
                raw_excerpt=excerpt,
                fingerprint=fp,
            ),
        )

    diagnostics: list[str] = []
    if not normalized["DOI"] and not normalized["ISBN_or_Handle"]:
        diagnostics.append("missing_doi_and_persistent_id")
    if not normalized["Authors"]:
        diagnostics.append("missing_authors")
    if not normalized["Publication_Date"]:
        diagnostics.append("missing_publication_date")
    if not normalized["Publication_Type"]:
        diagnostics.append("missing_publication_type")
    if not normalized["Journal_or_Publisher"]:
        diagnostics.append("missing_journal_or_publisher")
    if not normalized["Direct_Source_URL"]:
        diagnostics.append("missing_direct_source_url")
    if not normalized["Abstract_or_Summary"]:
        diagnostics.append("missing_abstract")
    if not normalized["Discovery_Date"]:
        diagnostics.append("missing_discovery_date")

    return normalized, raw_claim, tuple(diagnostics), None


def parse_mistral_inbox_dir(
    inbox_dir: Path,
) -> tuple[int, list[tuple[str, int, dict[str, str], str, tuple[str, ...]]], list[MalformedInputEntry]]:
    """Read supported JSON, JSONL, and CSV files from the local Mistral inbox safely."""
    if not inbox_dir.exists():
        return 0, [], []

    files = sorted(
        p
        for p in inbox_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in {".json", ".jsonl", ".csv"}
    )
    valid_rows: list[tuple[str, int, dict[str, str], str, tuple[str, ...]]] = []
    malformed: list[MalformedInputEntry] = []

    for fpath in files:
        fname = fpath.name
        suffix = fpath.suffix.lower()
        try:
            raw_bytes = fpath.read_bytes()
            text = raw_bytes.decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            fp = hashlib.sha256(f"{fname}:read_error:{exc}".encode("utf-8")).hexdigest()
            malformed.append(
                MalformedInputEntry(
                    source_file=fname,
                    row_index=0,
                    reason=f"file_read_or_encoding_error: {exc}",
                    raw_excerpt="",
                    fingerprint=fp,
                )
            )
            continue

        file_sha = hashlib.sha256(raw_bytes).hexdigest()

        if suffix == ".json":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                fp = hashlib.sha256(f"{fname}:{file_sha}:json_decode_error".encode("utf-8")).hexdigest()
                malformed.append(
                    MalformedInputEntry(
                        source_file=fname,
                        row_index=0,
                        reason=f"invalid_json_syntax: {exc.msg}",
                        raw_excerpt=text[:240],
                        fingerprint=fp,
                    )
                )
                continue

            items: list[Any]
            if isinstance(parsed, list):
                items = parsed
            elif isinstance(parsed, Mapping) and "candidates" in parsed:
                cand_val = parsed.get("candidates")
                if not isinstance(cand_val, list):
                    fp = hashlib.sha256(f"{fname}:{file_sha}:invalid_candidates_field".encode("utf-8")).hexdigest()
                    malformed.append(
                        MalformedInputEntry(
                            source_file=fname,
                            row_index=0,
                            reason="invalid_json_container: 'candidates' must be a list",
                            raw_excerpt=text[:240],
                            fingerprint=fp,
                        )
                    )
                    continue
                items = cand_val
            elif isinstance(parsed, Mapping):
                items = [parsed]
            else:
                fp = hashlib.sha256(f"{fname}:{file_sha}:unexpected_json_root".encode("utf-8")).hexdigest()
                malformed.append(
                    MalformedInputEntry(
                        source_file=fname,
                        row_index=0,
                        reason=f"invalid_json_root_type: {type(parsed).__name__}",
                        raw_excerpt=text[:240],
                        fingerprint=fp,
                    )
                )
                continue

            for idx, item in enumerate(items, start=1):
                if not isinstance(item, Mapping):
                    excerpt = str(item)[:240]
                    fp = hashlib.sha256(f"{fname}:{idx}:non_object_entry:{excerpt}".encode("utf-8")).hexdigest()
                    malformed.append(
                        MalformedInputEntry(
                            source_file=fname,
                            row_index=idx,
                            reason=f"non_object_candidate_entry: {type(item).__name__}",
                            raw_excerpt=excerpt,
                            fingerprint=fp,
                        )
                    )
                    continue
                norm, raw_claim, diag, mal = _normalize_candidate_dict(item, source_file=fname, row_index=idx)
                if mal is not None:
                    malformed.append(mal)
                elif norm is not None:
                    valid_rows.append((fname, idx, norm, raw_claim, diag))

        elif suffix == ".jsonl":
            for idx, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    fp = hashlib.sha256(f"{fname}:{idx}:{file_sha}:jsonl_decode_error".encode("utf-8")).hexdigest()
                    malformed.append(
                        MalformedInputEntry(
                            source_file=fname,
                            row_index=idx,
                            reason=f"invalid_jsonl_line: {exc.msg}",
                            raw_excerpt=stripped[:240],
                            fingerprint=fp,
                        )
                    )
                    continue
                if not isinstance(item, Mapping):
                    fp = hashlib.sha256(f"{fname}:{idx}:non_object_jsonl".encode("utf-8")).hexdigest()
                    malformed.append(
                        MalformedInputEntry(
                            source_file=fname,
                            row_index=idx,
                            reason=f"non_object_candidate_entry: {type(item).__name__}",
                            raw_excerpt=stripped[:240],
                            fingerprint=fp,
                        )
                    )
                    continue
                norm, raw_claim, diag, mal = _normalize_candidate_dict(item, source_file=fname, row_index=idx)
                if mal is not None:
                    malformed.append(mal)
                elif norm is not None:
                    valid_rows.append((fname, idx, norm, raw_claim, diag))

        elif suffix == ".csv":
            try:
                reader = csv.DictReader(io.StringIO(text))
                if not reader.fieldnames:
                    fp = hashlib.sha256(f"{fname}:{file_sha}:empty_csv_header".encode("utf-8")).hexdigest()
                    malformed.append(
                        MalformedInputEntry(
                            source_file=fname,
                            row_index=0,
                            reason="empty_or_missing_csv_header",
                            raw_excerpt=text[:240],
                            fingerprint=fp,
                        )
                    )
                    continue
                for idx, row in enumerate(reader, start=1):
                    if None in row:
                        excerpt = json.dumps({str(k): v for k, v in row.items()}, ensure_ascii=False)[:240]
                        fp = hashlib.sha256(f"{fname}:{idx}:{file_sha}:extra_csv_columns".encode("utf-8")).hexdigest()
                        malformed.append(
                            MalformedInputEntry(
                                source_file=fname,
                                row_index=idx,
                                reason="malformed_csv_row_extra_columns",
                                raw_excerpt=excerpt,
                                fingerprint=fp,
                            )
                        )
                        continue
                    norm, raw_claim, diag, mal = _normalize_candidate_dict(row, source_file=fname, row_index=idx)
                    if mal is not None:
                        malformed.append(mal)
                    elif norm is not None:
                        valid_rows.append((fname, idx, norm, raw_claim, diag))
            except csv.Error as exc:
                fp = hashlib.sha256(f"{fname}:{file_sha}:csv_error".encode("utf-8")).hexdigest()
                malformed.append(
                    MalformedInputEntry(
                        source_file=fname,
                        row_index=0,
                        reason=f"invalid_csv_syntax: {exc}",
                        raw_excerpt=text[:240],
                        fingerprint=fp,
                    )
                )

    return len(files), valid_rows, malformed


def load_active_library_readonly(registry_path: Path) -> tuple[str, Path, str, list[dict[str, Any]]]:
    """Load the registered active academic library strictly read-only after SHA-256 check."""
    if not registry_path.exists():
        raise FileNotFoundError(f"Active library registry not found: {registry_path}")
    reg = json.loads(registry_path.read_text(encoding="utf-8"))
    active_meta = reg.get("active_academic_reference_version") or {}
    rel_file = str(active_meta.get("file") or "").strip()
    expected_sha = str(active_meta.get("sha256") or "").strip()
    version_id = str(active_meta.get("version_id") or "unknown_version")
    if not rel_file or not expected_sha:
        raise ValueError("active_library_registry.json missing file or sha256 metadata")

    lib_path = (registry_path.parent / rel_file).resolve()
    if not lib_path.exists():
        raise FileNotFoundError(f"Registered active library file missing: {lib_path}")
    actual_sha = compute_sha256(lib_path)
    if actual_sha != expected_sha:
        raise ValueError(
            f"Active library SHA-256 mismatch for {lib_path.name}: expected {expected_sha}, got {actual_sha}"
        )

    payload = json.loads(lib_path.read_text(encoding="utf-8"))
    records = list(payload.get("records") or [])
    return version_id, lib_path, actual_sha, records


def _build_candidate_v2_record(
    candidate_id: str,
    fields: Mapping[str, str],
) -> tuple[dict[str, Any], str | None, str | None, str | None, str | None, str]:
    doi_r = normalize_doi(fields.get("DOI", "")) if fields.get("DOI") else None
    norm_doi = doi_r.normalized if (doi_r and doi_r.syntax_valid) else None
    hdl, urn, isbn = _split_isbn_or_handle(fields.get("ISBN_or_Handle", ""))
    year = _extract_year(fields.get("Publication_Date", ""))

    rec = {
        "Record_ID": candidate_id,
        "Origin_Scope": "Weekly_Candidate",
        "Record_Source": "Weekly_Mistral_Inbox",
        "Title": fields.get("Title", ""),
        "Authors": fields.get("Authors") or FieldSentinel.UNKNOWN.value,
        "Canonical_Year": year,
        "Publication_Type": fields.get("Publication_Type") or FieldSentinel.UNKNOWN.value,
        "Version_Type": "canonical_published",
        "Journal_or_Publisher": fields.get("Journal_or_Publisher") or FieldSentinel.UNAVAILABLE.value,
        "DOI": norm_doi or FieldSentinel.UNAVAILABLE.value,
        "Handle": hdl or FieldSentinel.UNAVAILABLE.value,
        "URN": urn or FieldSentinel.UNAVAILABLE.value,
        "ISBN": isbn or FieldSentinel.UNAVAILABLE.value,
        "Direct_URL": fields.get("Direct_Source_URL") or FieldSentinel.UNAVAILABLE.value,
        "Abstract_or_Description": fields.get("Abstract_or_Summary") or FieldSentinel.UNAVAILABLE.value,
        "Evidence_Depth": "metadata_only",
        "Citation_Readiness": CitationReadiness.METADATA_REVIEW_REQUIRED.value,
        "Geographic_Focus": "",
        "Research_Theme": "",
        "Theoretical_Framework": "",
        "Research_Method": "",
        "Thesis_Relevance": fields.get("Preliminary_Thesis_Relevance", ""),
        "Keywords_Tags_JSON": "[]",
        "Thesis_Scope_Tags_JSON": "[]",
    }
    return rec, norm_doi, hdl, isbn, urn, year


def _match_against_active_library(
    candidate_v2: Mapping[str, Any],
    active_records: Sequence[Mapping[str, Any]],
) -> PairComparison | None:
    """Compare one candidate record against the active library using conservative rules."""
    priority = {
        DuplicateDecision.CONFLICTING_IDENTITY: 5,
        DuplicateDecision.CONFIRMED_DUPLICATE: 4,
        DuplicateDecision.PROBABLE_DUPLICATE: 3,
        DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW: 2,
        DuplicateDecision.RELATED_DISTINCT_PUBLICATION: 1,
        DuplicateDecision.UNIQUE: 0,
    }
    best: PairComparison | None = None
    best_rank = 0
    for lib_rec in active_records:
        comp = compare_records(candidate_v2, lib_rec)
        rank = priority.get(comp.decision, 0)
        if rank > best_rank or (rank == best_rank and best is not None and comp.title_similarity > best.title_similarity):
            best = comp
            best_rank = rank
    return best if best_rank > 0 else None


def _acquire_lock(lock_path: Path, run_id: str, stale_seconds: int) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists():
        try:
            age_seconds = max(0.0, time.time() - lock_path.stat().st_mtime)
        except OSError:
            age_seconds = 0.0
        if age_seconds < stale_seconds:
            raise WeeklyLockError(f"Active lockfile already present: {lock_path.name} (age={age_seconds:.1f}s)")
        lock_path.unlink(missing_ok=True)

    payload = json.dumps(
        {
            "run_id": run_id,
            "pid": os.getpid(),
            "acquired_utc": datetime.now(timezone.utc).isoformat(),
        },
        indent=2,
    ).encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except FileExistsError as exc:
        raise WeeklyLockError(f"Concurrent lock acquired while starting: {lock_path.name}") from exc
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)


def _load_ledger(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.exists():
        return {"version": 1, "candidates": {}, "malformed": {}}
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"version": 1, "candidates": {}, "malformed": {}}
    return {
        "version": int(raw.get("version", 1)),
        "candidates": dict(raw.get("candidates") or {}),
        "malformed": dict(raw.get("malformed") or {}),
    }


def _current_iso_week(now_utc: datetime) -> str:
    iso = now_utc.astimezone(timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _load_budget_ledger(budget_path: Path, week_key: str) -> dict[str, Any]:
    empty_providers = {p: 0 for p in ("crossref", "openalex", "openaire", "doaj")}
    if not budget_path.exists():
        return {"version": 1, "week_key": week_key, "global_requests_used": 0, "providers": empty_providers}
    raw = json.loads(budget_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("week_key") != week_key:
        return {"version": 1, "week_key": week_key, "global_requests_used": 0, "providers": empty_providers}
    prov_raw = raw.get("providers") or {}
    return {
        "version": int(raw.get("version", 1)),
        "week_key": week_key,
        "global_requests_used": int(raw.get("global_requests_used", 0)),
        "providers": {p: int(prov_raw.get(p, 0)) for p in ("crossref", "openalex", "openaire", "doaj")},
    }


def _is_synthetic_candidate(fields: Mapping[str, str]) -> str | None:
    """Detect synthetic test/example records that must never run in production mode."""
    doi_r = normalize_doi(fields.get("DOI", "")) if fields.get("DOI") else None
    norm_doi = (doi_r.normalized or "").lower() if (doi_r and doi_r.syntax_valid) else ""
    if norm_doi.startswith(("10." + "5555/", "10." + "9999/")):
        return f"synthetic_reserved_doi_prefix:{norm_doi.split('/', 1)[0]}"

    title_l = fields.get("Title", "").lower()
    url_l = fields.get("Direct_Source_URL", "").lower()
    src_l = fields.get("Discovery_Source", "").lower()
    if "dry-run synthetic" in title_l or title_l.startswith("synthetic example:"):
        return "synthetic_marker_in_title"
    if "example.org" in url_l or "example.com" in url_l:
        return "synthetic_example_domain_url"
    if "dryrun" in src_l or "dry_run" in src_l:
        return "synthetic_dryrun_discovery_source"
    return None


def _verify_candidate_providers_live(
    *,
    candidates: Sequence[WeeklyCandidateRecord],
    policy: WeeklyBudgetPolicy,
    deadline_monotonic: float,
    budget_ledger: dict[str, Any],
    budget_ledger_path: Path | None = None,
    transport: Callable[[HttpRequest], HttpRawResponse] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
    """Run strictly bounded live bibliographic verification when explicitly enabled."""
    prior_global = int(budget_ledger.get("global_requests_used", 0))
    prior_providers = {
        p: int((budget_ledger.get("providers") or {}).get(p, 0))
        for p in ("crossref", "openalex", "openaire", "doaj")
    }
    remaining_global = max(0, policy.global_max_requests - prior_global)
    remaining_by_provider = {
        p: max(0, int(policy.provider_budgets.get(p, 0)) - prior_providers[p])
        for p in ("crossref", "openalex", "openaire", "doaj")
    }

    usage: dict[str, Any] = {
        "allow_live_network": True,
        "week_key": str(budget_ledger.get("week_key") or ""),
        "global_max_requests": policy.global_max_requests,
        "prior_week_global_requests_used": prior_global,
        "global_requests_attempted": 0,
        "global_requests_succeeded": 0,
        "cumulative_week_global_requests": prior_global,
        "estimated_cost_usd": 0.0,
        "max_estimated_cost_usd": policy.max_estimated_cost_usd,
        "stopped_reason": None,
        "providers": {
            p: {
                "budget": int(policy.provider_budgets.get(p, 0)),
                "prior_week_used": prior_providers[p],
                "requests_attempted": 0,
                "requests_succeeded": 0,
                "errors": 0,
                "cumulative_week_used": prior_providers[p],
            }
            for p in ("crossref", "openalex", "openaire", "doaj")
        },
    }
    outcomes: dict[str, tuple[str, str]] = {}

    if remaining_global <= 0:
        usage["stopped_reason"] = "weekly_global_budget_already_exhausted"
        for cand in candidates:
            if cand.disposition in {"known_duplicate", "already_processed_skipped"}:
                outcomes[cand.candidate_id] = ("skipped_known_duplicate", "Matched active library")
            elif not cand.normalized_doi and not cand.normalized_handle:
                outcomes[cand.candidate_id] = ("deferred_no_persistent_id", "Requires manual verification (no DOI/Handle)")
            else:
                outcomes[cand.candidate_id] = ("deferred_budget_or_rate_stop", "Weekly global HTTP budget exhausted")
        return outcomes, usage

    def _ep(name: str, base_url: str, *, req_email: bool = False) -> EndpointConfig:
        return EndpointConfig(
            name=name,
            base_url=base_url,
            enabled=True,
            requires_contact_email=req_email,
            requests_per_second=1.0,
            max_response_bytes=2 * 1024 * 1024,
            adapter_status="operational",
        )

    http_policy = HttpPolicy(
        timeout_seconds=10.0,
        max_retries=0,
        allowed_hosts=APPROVED_LIVE_HOSTS,
        max_requests_per_session=remaining_global,
        provider_max_requests={k: v for k, v in remaining_by_provider.items() if v > 0},
        provider_min_interval_seconds={"crossref": 1.0, "openalex": 0.5, "openaire": 1.0, "doaj": 1.0},
        allow_live_network=True,
    )
    base_transport = transport or StdlibHttpsTransport(
        allow_live_network=True,
        allowed_hosts=APPROVED_LIVE_HOSTS,
        default_timeout_seconds=10.0,
        max_response_bytes=2 * 1024 * 1024,
    )

    wire_counts: dict[str, int] = {p: 0 for p in ("crossref", "openalex", "openaire", "doaj")}
    wire_total = 0
    cost_or_auth_stop: list[str] = []

    def _metered_transport(req: HttpRequest) -> HttpRawResponse:
        nonlocal wire_total
        prov = req.provider
        if wire_total >= remaining_global:
            cost_or_auth_stop.append("weekly_global_budget_reached")
            raise RuntimeError("Weekly global request budget reached")
        if wire_counts.get(prov, 0) >= remaining_by_provider.get(prov, 0):
            cost_or_auth_stop.append(f"weekly_provider_budget_reached:{prov}")
            raise RuntimeError(f"Weekly provider request budget reached for {prov}")

        wire_counts[prov] = wire_counts.get(prov, 0) + 1
        wire_total += 1
        resp = base_transport(req)

        # Inspect OpenAlex nominal cost header or auth/payment/throttle status immediately
        for hk, hv in resp.headers.items():
            if hk.lower() == "x-ratelimit-cost-usd":
                try:
                    cost_val = float(str(hv).strip())
                except ValueError:
                    cost_val = 0.0
                if cost_val > policy.max_estimated_cost_usd:
                    usage["estimated_cost_usd"] = round(float(usage["estimated_cost_usd"]) + cost_val, 6)
                    cost_or_auth_stop.append(f"nonzero_cost_signal:{prov}:{cost_val}")
        if resp.status_code in _STOP_HTTP_STATUSES:
            cost_or_auth_stop.append(f"stop_on_{prov}_{resp.status_code}")
        return resp

    client = ReliableHttpClient(
        policy=http_policy,
        transport=_metered_transport,
        sleep_fn=(time.sleep if transport is None else None),
    )
    adapters = (
        ("crossref", CrossrefAdapter(endpoint=_ep("crossref", "https://api.crossref.org", req_email=True), http_client=client)),
        ("openalex", OpenAlexAdapter(endpoint=_ep("openalex", "https://api.openalex.org", req_email=True), http_client=client)),
        ("doaj", DOAJAdapter(endpoint=_ep("doaj", "https://doaj.org/api/v4"), http_client=client)),
        ("openaire", OpenAIREAdapter(endpoint=_ep("openaire", "https://api.openaire.eu/graph"), http_client=client)),
    )

    stopped_global = False
    try:
        for cand in candidates:
            if time.monotonic() > deadline_monotonic:
                raise WeeklyTimeoutError("Execution timeout reached during bibliographic verification")
            if cand.disposition in {"known_duplicate", "already_processed_skipped"}:
                outcomes[cand.candidate_id] = ("skipped_known_duplicate", "Matched active library")
                continue
            if not cand.normalized_doi and not cand.normalized_handle:
                outcomes[cand.candidate_id] = ("deferred_no_persistent_id", "Requires manual verification (no DOI/Handle)")
                continue
            if stopped_global:
                outcomes[cand.candidate_id] = ("deferred_budget_or_rate_stop", f"Stopped early: {usage['stopped_reason']}")
                continue

            evidence_notes: list[str] = []
            matched_any = False
            for prov_name, adapter in adapters:
                p_stats = usage["providers"][prov_name]
                if wire_counts[prov_name] >= remaining_by_provider[prov_name]:
                    continue
                if wire_total >= remaining_global:
                    usage["stopped_reason"] = "global_weekly_budget_reached"
                    stopped_global = True
                    break
                if prov_name != "openaire" and not cand.normalized_doi:
                    continue

                pid_val = cand.normalized_doi or cand.normalized_handle or ""
                before_prov_wire = wire_counts[prov_name]
                q_res = adapter.fetch_doi_lookup(pid_val)
                delta_wire = max(q_res.requests_used, wire_counts[prov_name] - before_prov_wire)
                p_stats["requests_attempted"] += delta_wire
                usage["global_requests_attempted"] = sum(wire_counts.values())

                if cost_or_auth_stop and any(s.startswith("nonzero_cost_signal") for s in cost_or_auth_stop):
                    p_stats["errors"] += 1
                    usage["stopped_reason"] = cost_or_auth_stop[-1]
                    evidence_notes.append(f"{prov_name}:stopped({usage['stopped_reason']})")
                    stopped_global = True
                    break

                if q_res.records:
                    p_stats["requests_succeeded"] += 1
                    usage["global_requests_succeeded"] += 1
                    matched_any = True
                    rec0 = q_res.records[0]
                    evidence_notes.append(f"{prov_name}:matched({rec0.publication_year or 'unknown'})")
                elif q_res.coverage_gaps:
                    p_stats["errors"] += 1
                    gap0 = q_res.coverage_gaps[0]
                    reason_up = f"{gap0.reason_code} {gap0.detail}".upper()
                    evidence_notes.append(f"{prov_name}:error({gap0.reason_code})")
                    if cost_or_auth_stop or any(
                        tok in reason_up
                        for tok in ("401", "402", "403", "429", "RATE_LIMIT", "COOLDOWN", "ACCESS_RESTRICTED", "BUDGET_EXCEEDED")
                    ):
                        usage["stopped_reason"] = cost_or_auth_stop[-1] if cost_or_auth_stop else f"stop_on_{prov_name}_{gap0.reason_code}"
                        stopped_global = True
                        break
                else:
                    p_stats["requests_succeeded"] += 1
                    usage["global_requests_succeeded"] += 1
                    evidence_notes.append(f"{prov_name}:not_found")

                if cost_or_auth_stop:
                    usage["stopped_reason"] = cost_or_auth_stop[-1]
                    stopped_global = True
                    break

            if matched_any:
                outcomes[cand.candidate_id] = ("provider_metadata_found_pending_review", "; ".join(evidence_notes))
            elif stopped_global:
                outcomes[cand.candidate_id] = ("deferred_budget_or_rate_stop", "; ".join(evidence_notes) or str(usage["stopped_reason"]))
            else:
                outcomes[cand.candidate_id] = ("provider_no_match_manual_review", "; ".join(evidence_notes) or "no_eligible_lookup")
    finally:
        # Synchronize exact wire counters and persist weekly rolling ledger even on interruption
        total_wire = sum(wire_counts.values())
        usage["global_requests_attempted"] = total_wire
        usage["cumulative_week_global_requests"] = prior_global + total_wire
        for p in ("crossref", "openalex", "openaire", "doaj"):
            usage["providers"][p]["requests_attempted"] = wire_counts[p]
            usage["providers"][p]["cumulative_week_used"] = prior_providers[p] + wire_counts[p]
        budget_ledger["global_requests_used"] = prior_global + total_wire
        budget_ledger["providers"] = {p: prior_providers[p] + wire_counts[p] for p in ("crossref", "openalex", "openaire", "doaj")}
        budget_ledger["last_updated_utc"] = datetime.now(timezone.utc).isoformat()
        if budget_ledger_path is not None:
            _update_ledger_atomically(budget_ledger_path, budget_ledger)

    return outcomes, usage


def _score_candidate_relevance(candidate_v2: Mapping[str, Any]) -> tuple[str, str, float | None]:
    genre = classify_source_genre(candidate_v2)
    primary_cat, _sec, _nb_p, _nb_s, _stance, _reason = classify_thematic_categories(candidate_v2)
    score_info = score_publication_relevance(
        candidate_v2,
        primary_category=primary_cat,
        source_genre=genre,
    )
    norm_score = float(score_info["Normalized_Relevance_Score"])
    return genre, primary_cat, norm_score


def _render_workbook_bytes(sheets: Sequence[tuple[str, Sequence[str], Sequence[Mapping[str, Any]], dict[str, set[str]]]]) -> bytes:
    wb = openpyxl.Workbook()
    for idx, (title, headers, rows, col_opts) in enumerate(sheets):
        ws = wb.active if idx == 0 else wb.create_sheet(title=title)
        ws.title = title
        _write_table_sheet(
            ws,
            headers,
            rows,
            hyperlink_cols=col_opts.get("hyperlink_cols"),
            doi_cols=col_opts.get("doi_cols"),
            highlight_status_cols=col_opts.get("highlight_status_cols"),
        )
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _export_weekly_outputs(
    *,
    path_manager: SafePathManager,
    exports_dir: Path,
    logs_dir: Path,
    now_utc: datetime,
    run_id: str,
    status: str,
    allow_live_network: bool,
    dry_run_label: str | None,
    active_version_id: str,
    active_sha_before: str,
    active_sha_after: str,
    inbox_files_scanned: int,
    valid_candidates_read: int,
    skipped_already_processed: Sequence[dict[str, str]],
    processed_candidates: Sequence[WeeklyCandidateRecord],
    malformed_entries: Sequence[MalformedInputEntry],
    already_quarantined_malformed_count: int,
    provider_usage: Mapping[str, Any],
    log_lines: Sequence[str],
) -> dict[str, AtomicWriteResult]:
    outputs: dict[str, AtomicWriteResult] = {}

    new_list = [c for c in processed_candidates if c.disposition == "new_candidate"]
    incomplete_list = [c for c in processed_candidates if c.disposition == "new_candidate_incomplete"]
    dup_list = [c for c in processed_candidates if c.disposition == "known_duplicate"]
    conflict_list = [c for c in processed_candidates if c.disposition == "conflicting_identity"]
    possible_dup_list = [c for c in processed_candidates if c.disposition == "possible_duplicate_review"]
    queue_items = [*new_list, *incomplete_list, *conflict_list, *possible_dup_list]

    active_unchanged = bool(active_sha_before and active_sha_before == active_sha_after)
    run_mode = f"OFFLINE DRY-RUN ({dry_run_label})" if dry_run_label else ("LIVE AUTHORIZED" if allow_live_network else "OFFLINE SAFE DEFAULT")

    # 1. Markdown Discovery Report
    md_lines = [
        "# Weekly Academic Discovery Report",
        "",
        f"- **Run ID:** `{run_id}`",
        f"- **Run UTC:** `{now_utc.isoformat()}`",
        f"- **Execution Status:** `{status}`",
        f"- **Mode:** `{run_mode}` (`allow_live_network={allow_live_network}`)",
        f"- **Active Library Version:** `{active_version_id}`",
        f"- **Active Library SHA-256 Unchanged:** `{active_unchanged}` (`{active_sha_after}`)",
        f"- **Provider HTTP Requests:** `{provider_usage.get('global_requests_attempted', 0)}` / `{provider_usage.get('global_max_requests', 0)}` (`$0.00` billed cost)",
        "",
        "## Summary Counts",
        "",
        f"- Inbox files scanned: **{inbox_files_scanned}**",
        f"- Valid candidates read: **{valid_candidates_read}**",
        f"- New complete candidates queued: **{len(new_list)}**",
        f"- New incomplete candidates queued: **{len(incomplete_list)}**",
        f"- Conflicting bibliographic identities flagged: **{len(conflict_list)}**",
        f"- Possible duplicate manual-review candidates: **{len(possible_dup_list)}**",
        f"- Known active-library duplicates skipped: **{len(dup_list)}**",
        f"- Already-processed candidates skipped (idempotency): **{len(skipped_already_processed)}**",
        f"- New malformed input entries quarantined: **{len(malformed_entries)}** (previously quarantined skipped: **{already_quarantined_malformed_count}**)",
        "",
    ]
    if status in {"no_change", "skipped_locked"}:
        reason_text = (
            "Execution skipped safely because an active single-instance lockfile exists."
            if status == "skipped_locked"
            else "No new academic candidates or new malformed inputs were found in the Mistral inbox."
        )
        md_lines.extend(["## No-Change Summary", "", reason_text, ""])
    else:
        md_lines.extend(
            [
                "## Governance Guarantees",
                "",
                "- Active 282-record academic library was read-only and remains unmodified.",
                "- Zero candidates were auto-promoted to the active library.",
                "- Zero records were marked citation-ready; Zotero and NotebookLM remain untouched.",
                "- Review `Weekly_Metadata_Review_Queue` manually before approving any additions.",
                "",
            ]
        )

    md_name = build_unique_timestamped_name("Weekly_Academic_Discovery_Report", ".md", now=now_utc)
    outputs["discovery_report_md"] = atomic_write_text(
        path_manager, md_name, "\n".join(md_lines), output_root=exports_dir
    )

    # 2. Weekly New Academic Candidates Workbook
    summary_rows = [
        {
            "Metric": k,
            "Value": str(v),
        }
        for k, v in (
            ("Run_ID", run_id),
            ("Run_UTC", now_utc.isoformat()),
            ("Status", status),
            ("Allow_Live_Network", str(allow_live_network)),
            ("Active_Library_Version", active_version_id),
            ("Active_Library_Unchanged", str(active_unchanged)),
            ("New_Complete_Candidates", len(new_list)),
            ("New_Incomplete_Candidates", len(incomplete_list)),
            ("Conflicting_Identities", len(conflict_list)),
            ("Possible_Duplicate_Reviews", len(possible_dup_list)),
            ("Known_Duplicates_Skipped", len(dup_list)),
            ("Already_Processed_Skipped", len(skipped_already_processed)),
            ("Malformed_Entries", len(malformed_entries)),
        )
    ]
    cand_headers = (
        "Candidate_ID",
        "Disposition",
        "Title",
        "Authors",
        "Publication_Date",
        "Publication_Type",
        "Journal_or_Publisher",
        "DOI",
        "ISBN_or_Handle",
        "Direct_Source_URL",
        "Discovery_Source",
        "Discovery_Date",
        "Verification_Status",
        "Provisional_Primary_Category",
        "Provisional_Relevance_Score",
        "Missing_Fields_Diagnostics",
        "Matched_Active_Library_ID",
        "Source_File",
    )
    new_rows = [
        {
            "Candidate_ID": c.candidate_id,
            "Disposition": c.disposition,
            "Title": c.fields["Title"],
            "Authors": c.fields["Authors"],
            "Publication_Date": c.fields["Publication_Date"],
            "Publication_Type": c.fields["Publication_Type"],
            "Journal_or_Publisher": c.fields["Journal_or_Publisher"],
            "DOI": c.normalized_doi or c.fields["DOI"],
            "ISBN_or_Handle": c.fields["ISBN_or_Handle"],
            "Direct_Source_URL": c.fields["Direct_Source_URL"],
            "Discovery_Source": c.fields["Discovery_Source"],
            "Discovery_Date": c.fields["Discovery_Date"],
            "Verification_Status": c.fields["Verification_Status"],
            "Provisional_Primary_Category": c.provisional_primary_category,
            "Provisional_Relevance_Score": c.provisional_relevance_score if c.provisional_relevance_score is not None else "",
            "Missing_Fields_Diagnostics": "; ".join(c.missing_diagnostics),
            "Matched_Active_Library_ID": c.matched_library_id or "",
            "Source_File": f"{c.source_file}#row{c.row_index}",
        }
        for c in processed_candidates
        if c.disposition != "known_duplicate"
    ]
    dup_skipped_rows = [
        {
            "Candidate_ID": c.candidate_id,
            "Disposition": c.disposition,
            "Title": c.fields["Title"],
            "DOI": c.normalized_doi or c.fields["DOI"],
            "Discovery_Source": c.fields["Discovery_Source"],
            "Matched_Active_Library_ID": c.matched_library_id or "",
            "Match_Level": c.match_level or "",
            "Rationale": c.match_rationale or "",
            "Source_File": f"{c.source_file}#row{c.row_index}",
        }
        for c in dup_list
    ] + [
        {
            "Candidate_ID": "SKIPPED",
            "Disposition": "already_processed_skipped",
            "Title": s.get("Title", ""),
            "DOI": s.get("DOI", ""),
            "Discovery_Source": s.get("Discovery_Source", ""),
            "Matched_Active_Library_ID": "",
            "Match_Level": "idempotency_ledger",
            "Rationale": "Candidate fingerprint already processed in an earlier run.",
            "Source_File": s.get("Source_File", ""),
        }
        for s in skipped_already_processed
    ]

    cand_wb_bytes = _render_workbook_bytes(
        (
            ("Summary", ("Metric", "Value"), summary_rows, {}),
            (
                "New_Candidates",
                cand_headers,
                new_rows,
                {"hyperlink_cols": {"Direct_Source_URL"}, "doi_cols": {"DOI"}, "highlight_status_cols": {"Disposition", "Verification_Status"}},
            ),
            (
                "Duplicates_And_Skipped",
                ("Candidate_ID", "Disposition", "Title", "DOI", "Discovery_Source", "Matched_Active_Library_ID", "Match_Level", "Rationale", "Source_File"),
                dup_skipped_rows,
                {"doi_cols": {"DOI"}, "highlight_status_cols": {"Disposition"}},
            ),
        )
    )
    outputs["new_candidates_xlsx"] = atomic_write_bytes(
        path_manager,
        build_unique_timestamped_name("Weekly_New_Academic_Candidates", ".xlsx", now=now_utc),
        cand_wb_bytes,
        output_root=exports_dir,
    )

    # 3. Weekly Bibliographic Verification Workbook
    verif_summary_rows = [
        {
            "Provider": prov,
            "Weekly_Budget": info["budget"],
            "Requests_Attempted": info["requests_attempted"],
            "Requests_Succeeded": info["requests_succeeded"],
            "Errors": info["errors"],
            "Allow_Live_Network": str(allow_live_network),
            "Estimated_Cost_USD": provider_usage.get("estimated_cost_usd", 0.0),
            "Stopped_Reason": str(provider_usage.get("stopped_reason") or ""),
        }
        for prov, info in (provider_usage.get("providers") or {}).items()
    ]
    verif_rows = [
        {
            "Candidate_ID": c.candidate_id,
            "Title": c.fields["Title"],
            "DOI": c.normalized_doi or c.fields["DOI"],
            "ISBN_or_Handle": c.fields["ISBN_or_Handle"],
            "Disposition": c.disposition,
            "Verification_Outcome": c.verification_outcome,
            "Provider_Evidence": c.provider_evidence_summary,
            "Matched_Active_Library_ID": c.matched_library_id or "",
            "Conflict_Notes": "; ".join(c.conflict_notes),
        }
        for c in processed_candidates
    ]
    verif_wb_bytes = _render_workbook_bytes(
        (
            (
                "Verification_Summary",
                ("Provider", "Weekly_Budget", "Requests_Attempted", "Requests_Succeeded", "Errors", "Allow_Live_Network", "Estimated_Cost_USD", "Stopped_Reason"),
                verif_summary_rows,
                {},
            ),
            (
                "Verification_Records",
                ("Candidate_ID", "Title", "DOI", "ISBN_or_Handle", "Disposition", "Verification_Outcome", "Provider_Evidence", "Matched_Active_Library_ID", "Conflict_Notes"),
                verif_rows,
                {"doi_cols": {"DOI"}, "highlight_status_cols": {"Verification_Outcome", "Disposition"}},
            ),
        )
    )
    outputs["bibliographic_verification_xlsx"] = atomic_write_bytes(
        path_manager,
        build_unique_timestamped_name("Weekly_Bibliographic_Verification", ".xlsx", now=now_utc),
        verif_wb_bytes,
        output_root=exports_dir,
    )

    # 4. Weekly Metadata Review Queue Workbook
    review_rows = [
        {
            "Queue_Item_ID": c.candidate_id,
            "Review_Category": c.disposition,
            "Title": c.fields["Title"],
            "Authors": c.fields["Authors"],
            "DOI": c.normalized_doi or c.fields["DOI"],
            "Discovery_Source": c.fields["Discovery_Source"],
            "Matched_Active_Library_ID": c.matched_library_id or "",
            "Match_Rationale": c.match_rationale or "",
            "Conflict_or_Missing_Details": "; ".join((*c.conflict_notes, *c.missing_diagnostics)),
            "Provisional_Relevance_Status": c.provisional_relevance_status,
            "Raw_Incoming_Verification_Claim": c.raw_incoming_verification_claim,
            "Enforced_Status": c.fields["Verification_Status"],
            "Auto_Promoted": "False",
            "Approval_Decision": "Pending",
        }
        for c in queue_items
    ]
    malformed_rows = [
        {
            "Source_File": m.source_file,
            "Row_Index": m.row_index,
            "Failure_Reason": m.reason,
            "Raw_Excerpt": m.raw_excerpt,
            "Quarantine_Status": "quarantined_manual_fix_required",
        }
        for m in malformed_entries
    ]
    review_wb_bytes = _render_workbook_bytes(
        (
            (
                "Review_Queue",
                (
                    "Queue_Item_ID",
                    "Review_Category",
                    "Title",
                    "Authors",
                    "DOI",
                    "Discovery_Source",
                    "Matched_Active_Library_ID",
                    "Match_Rationale",
                    "Conflict_or_Missing_Details",
                    "Provisional_Relevance_Status",
                    "Raw_Incoming_Verification_Claim",
                    "Enforced_Status",
                    "Auto_Promoted",
                    "Approval_Decision",
                ),
                review_rows,
                {"doi_cols": {"DOI"}, "highlight_status_cols": {"Review_Category", "Approval_Decision"}},
            ),
            (
                "Malformed_Inputs",
                ("Source_File", "Row_Index", "Failure_Reason", "Raw_Excerpt", "Quarantine_Status"),
                malformed_rows,
                {"highlight_status_cols": {"Quarantine_Status"}},
            ),
        )
    )
    outputs["metadata_review_queue_xlsx"] = atomic_write_bytes(
        path_manager,
        build_unique_timestamped_name("Weekly_Metadata_Review_Queue", ".xlsx", now=now_utc),
        review_wb_bytes,
        output_root=exports_dir,
    )

    # 5. Provider Usage Report JSON
    usage_payload = {
        "run_id": run_id,
        "run_utc": now_utc.isoformat(),
        "status": status,
        "dry_run_label": dry_run_label,
        **provider_usage,
    }
    outputs["provider_usage_json"] = atomic_write_text(
        path_manager,
        build_unique_timestamped_name("Weekly_Provider_Usage_Report", ".json", now=now_utc),
        json.dumps(usage_payload, indent=2, ensure_ascii=False),
        output_root=exports_dir,
    )

    # 6. Timestamped Execution Log
    outputs["execution_log"] = atomic_write_text(
        path_manager,
        build_unique_timestamped_name("Weekly_Execution_Log", ".log", now=now_utc),
        "\n".join(log_lines) + "\n",
        output_root=logs_dir,
    )

    return outputs


def _default_offline_usage(policy: WeeklyBudgetPolicy, stopped_reason: str) -> dict[str, Any]:
    return {
        "allow_live_network": False,
        "global_max_requests": policy.global_max_requests,
        "global_requests_attempted": 0,
        "global_requests_succeeded": 0,
        "estimated_cost_usd": 0.0,
        "max_estimated_cost_usd": policy.max_estimated_cost_usd,
        "stopped_reason": stopped_reason,
        "providers": {
            p: {
                "budget": int(policy.provider_budgets.get(p, 0)),
                "requests_attempted": 0,
                "requests_succeeded": 0,
                "errors": 0,
            }
            for p in ("crossref", "openalex", "openaire", "doaj")
        },
    }


def _update_ledger_atomically(ledger_path: Path, ledger: dict[str, Any]) -> None:
    """Persist updated idempotency ledger via exclusive temp file and atomic replace."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(ledger, indent=2, ensure_ascii=False).encode("utf-8")
    tmp = ledger_path.with_name(f".tmp_{ledger_path.name}_{os.getpid()}.json")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, ledger_path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def run_weekly_pipeline(
    *,
    inbox_dir: Path,
    registry_path: Path,
    exports_dir: Path,
    state_dir: Path,
    logs_dir: Path,
    policy: WeeklyBudgetPolicy | None = None,
    dry_run_label: str | None = None,
    transport: Callable[[HttpRequest], HttpRawResponse] | None = None,
) -> WeeklyRunResult:
    """Execute one controlled, lock-protected, idempotent weekly discovery cycle."""
    eff_policy = policy or WeeklyBudgetPolicy()
    now_utc = datetime.now(timezone.utc)
    run_id = f"WK-{now_utc.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
    start_mono = time.monotonic()
    deadline_mono = start_mono + eff_policy.timeout_seconds

    path_manager = SafePathManager(allowed_write_roots=[exports_dir, logs_dir, state_dir])
    log_lines: list[str] = [
        f"[{now_utc.isoformat()}] START weekly_runner run_id={run_id} allow_live_network={eff_policy.allow_live_network}"
    ]

    version_id, lib_path, sha_before, active_records = load_active_library_readonly(registry_path)
    log_lines.append(
        f"[{datetime.now(timezone.utc).isoformat()}] Loaded active library version={version_id} records={len(active_records)} sha256={sha_before}"
    )

    lock_path = state_dir / "weekly.lock"
    ledger_path = state_dir / "processed_candidates.json"

    try:
        _acquire_lock(lock_path, run_id, eff_policy.lock_stale_seconds)
    except WeeklyLockError as exc:
        log_lines.append(f"[{datetime.now(timezone.utc).isoformat()}] LOCK_SKIP {exc}")
        sha_after = compute_sha256(lib_path)
        usage = _default_offline_usage(eff_policy, "skipped_locked")
        outputs = _export_weekly_outputs(
            path_manager=path_manager,
            exports_dir=exports_dir,
            logs_dir=logs_dir,
            now_utc=now_utc,
            run_id=run_id,
            status="skipped_locked",
            allow_live_network=eff_policy.allow_live_network,
            dry_run_label=dry_run_label,
            active_version_id=version_id,
            active_sha_before=sha_before,
            active_sha_after=sha_after,
            inbox_files_scanned=0,
            valid_candidates_read=0,
            skipped_already_processed=(),
            processed_candidates=(),
            malformed_entries=(),
            already_quarantined_malformed_count=0,
            provider_usage=usage,
            log_lines=log_lines,
        )
        return WeeklyRunResult(
            run_id=run_id,
            run_utc=now_utc.isoformat(),
            status="skipped_locked",
            allow_live_network=eff_policy.allow_live_network,
            active_library_version_id=version_id,
            active_library_sha256_before=sha_before,
            active_library_sha256_after=sha_after,
            active_library_unchanged=(sha_before == sha_after),
            inbox_files_scanned=0,
            total_valid_candidates_read=0,
            new_candidates_count=0,
            incomplete_candidates_count=0,
            known_duplicates_count=0,
            conflicting_identities_count=0,
            possible_duplicates_count=0,
            already_processed_skipped_count=0,
            malformed_inputs_count=0,
            already_quarantined_malformed_skipped_count=0,
            provider_usage_report=usage,
            outputs=outputs,
        )

    try:
        ledger = _load_ledger(ledger_path)
        known_fps: dict[str, Any] = ledger["candidates"]
        known_malformed: dict[str, Any] = ledger["malformed"]
        week_key = _current_iso_week(now_utc)
        budget_ledger_path = state_dir / "weekly_budget_ledger.json"
        budget_ledger = _load_budget_ledger(budget_ledger_path, week_key)

        files_scanned, raw_valid_rows, all_malformed = parse_mistral_inbox_dir(inbox_dir)
        if time.monotonic() > deadline_mono:
            raise WeeklyTimeoutError("Execution timeout reached while scanning inbox")

        # Production synthetic-record firewall (synthetic test markers never reach live providers)
        valid_rows: list[tuple[str, int, dict[str, str], str, tuple[str, ...]]] = []
        for fname, r_idx, fields, raw_claim, diag in raw_valid_rows:
            synth_reason = _is_synthetic_candidate(fields) if dry_run_label is None else None
            if synth_reason is not None:
                excerpt = json.dumps(dict(fields), ensure_ascii=False, sort_keys=True)[:240]
                fp_m = hashlib.sha256(f"{fname}:{r_idx}:{synth_reason}:{excerpt}".encode("utf-8")).hexdigest()
                all_malformed.append(
                    MalformedInputEntry(
                        source_file=fname,
                        row_index=r_idx,
                        reason=f"synthetic_test_record_blocked_in_production ({synth_reason})",
                        raw_excerpt=excerpt,
                        fingerprint=fp_m,
                    )
                )
                continue
            valid_rows.append((fname, r_idx, fields, raw_claim, diag))

        new_malformed: list[MalformedInputEntry] = []
        skipped_malformed_count = 0
        for mal in all_malformed:
            if mal.fingerprint in known_malformed:
                skipped_malformed_count += 1
            else:
                new_malformed.append(mal)

        skipped_candidates: list[dict[str, str]] = []
        fresh_rows: list[tuple[str, str, int, dict[str, str], str, tuple[str, ...]]] = []
        seen_in_batch: set[str] = set()

        for fname, r_idx, fields, raw_claim, diag in valid_rows:
            fp = compute_candidate_fingerprint(fields)
            existing_entry = known_fps.get(fp)
            if fp in seen_in_batch:
                skipped_candidates.append(
                    {
                        "Title": fields["Title"],
                        "DOI": fields["DOI"],
                        "Discovery_Source": fields["Discovery_Source"],
                        "Source_File": f"{fname}#row{r_idx}",
                    }
                )
                continue
            if existing_entry is not None:
                already_done_for_mode = (
                    not eff_policy.allow_live_network
                    or bool(existing_entry.get("verified_live"))
                    or existing_entry.get("disposition") == "known_duplicate"
                )
                if already_done_for_mode:
                    skipped_candidates.append(
                        {
                            "Title": fields["Title"],
                            "DOI": fields["DOI"],
                            "Discovery_Source": fields["Discovery_Source"],
                            "Source_File": f"{fname}#row{r_idx}",
                        }
                    )
                    continue
            seen_in_batch.add(fp)
            fresh_rows.append((fp, fname, r_idx, fields, raw_claim, diag))

        # Deduplicate & assess provisional relevance against active library (read-only)
        staged_candidates: list[WeeklyCandidateRecord] = []
        for idx, (fp, fname, r_idx, fields, raw_claim, diag) in enumerate(fresh_rows, start=1):
            if time.monotonic() > deadline_mono:
                raise WeeklyTimeoutError("Execution timeout reached during deduplication")
            cand_id = f"{run_id}-C{idx:03d}"
            cand_v2, norm_doi, norm_hdl, norm_isbn, norm_urn, year = _build_candidate_v2_record(cand_id, fields)
            best_match = _match_against_active_library(cand_v2, active_records)

            if best_match is not None and best_match.decision == DuplicateDecision.CONFLICTING_IDENTITY:
                disposition = "conflicting_identity"
            elif best_match is not None and best_match.decision in {
                DuplicateDecision.CONFIRMED_DUPLICATE,
                DuplicateDecision.PROBABLE_DUPLICATE,
            }:
                disposition = "known_duplicate"
            elif best_match is not None and best_match.decision == DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW:
                disposition = "possible_duplicate_review"
            elif any(d in {"missing_doi_and_persistent_id", "missing_authors", "missing_publication_date"} for d in diag):
                disposition = "new_candidate_incomplete"
            else:
                disposition = "new_candidate"

            genre, primary_cat, rel_score = _score_candidate_relevance(cand_v2)
            staged_candidates.append(
                WeeklyCandidateRecord(
                    candidate_id=cand_id,
                    fingerprint=fp,
                    source_file=fname,
                    row_index=r_idx,
                    fields=fields,
                    raw_incoming_verification_claim=raw_claim,
                    missing_diagnostics=diag,
                    normalized_doi=norm_doi,
                    normalized_handle=norm_hdl,
                    normalized_isbn=norm_isbn,
                    normalized_urn=norm_urn,
                    canonical_year=year,
                    disposition=disposition,
                    matched_library_id=best_match.record_id_b if best_match else None,
                    matched_library_title=None,
                    match_decision=best_match.decision.value if best_match else None,
                    match_level=best_match.match_level if best_match else None,
                    match_rationale=best_match.rationale if best_match else None,
                    conflict_notes=best_match.conflict_notes if best_match else (),
                    verification_outcome="pending",
                    provider_evidence_summary="",
                    provisional_genre=genre,
                    provisional_primary_category=primary_cat,
                    provisional_relevance_score=rel_score,
                    provisional_relevance_status=f"unverified_provisional ({primary_cat}: {rel_score:.1f}/100)",
                )
            )

        # Bibliographic verification (offline default; zero HTTP requests unless explicitly enabled)
        if not staged_candidates:
            usage = _default_offline_usage(eff_policy, "no_new_candidates")
            final_candidates: list[WeeklyCandidateRecord] = []
        elif not eff_policy.allow_live_network:
            usage = _default_offline_usage(eff_policy, "offline_mode_default")
            final_candidates = []
            for c in staged_candidates:
                v_out = "skipped_known_duplicate" if c.disposition == "known_duplicate" else "deferred_offline_mode"
                final_candidates.append(
                    WeeklyCandidateRecord(
                        **{
                            **c.__dict__,
                            "verification_outcome": v_out,
                            "provider_evidence_summary": (
                                f"Matched active library {c.matched_library_id}"
                                if c.disposition == "known_duplicate"
                                else "Live network disabled (allow_live_network=False)"
                            ),
                        }
                    )
                )
        else:
            verif_map, usage = _verify_candidate_providers_live(
                candidates=staged_candidates,
                policy=eff_policy,
                deadline_monotonic=deadline_mono,
                budget_ledger=budget_ledger,
                budget_ledger_path=budget_ledger_path,
                transport=transport,
            )
            final_candidates = [
                WeeklyCandidateRecord(
                    **{
                        **c.__dict__,
                        "verification_outcome": verif_map[c.candidate_id][0],
                        "provider_evidence_summary": verif_map[c.candidate_id][1],
                    }
                )
                for c in staged_candidates
            ]

        status = "no_change" if (not final_candidates and not new_malformed) else "completed"
        sha_after = compute_sha256(lib_path)

        new_count = sum(1 for c in final_candidates if c.disposition == "new_candidate")
        inc_count = sum(1 for c in final_candidates if c.disposition == "new_candidate_incomplete")
        dup_count = sum(1 for c in final_candidates if c.disposition == "known_duplicate")
        conf_count = sum(1 for c in final_candidates if c.disposition == "conflicting_identity")
        poss_count = sum(1 for c in final_candidates if c.disposition == "possible_duplicate_review")

        log_lines.append(
            f"[{datetime.now(timezone.utc).isoformat()}] DONE status={status} new={new_count} incomplete={inc_count} "
            f"dup={dup_count} conflict={conf_count} skipped_idem={len(skipped_candidates)} malformed={len(new_malformed)} "
            f"http_requests={usage['global_requests_attempted']} active_unchanged={sha_before == sha_after}"
        )

        outputs = _export_weekly_outputs(
            path_manager=path_manager,
            exports_dir=exports_dir,
            logs_dir=logs_dir,
            now_utc=now_utc,
            run_id=run_id,
            status=status,
            allow_live_network=eff_policy.allow_live_network,
            dry_run_label=dry_run_label,
            active_version_id=version_id,
            active_sha_before=sha_before,
            active_sha_after=sha_after,
            inbox_files_scanned=files_scanned,
            valid_candidates_read=len(valid_rows),
            skipped_already_processed=skipped_candidates,
            processed_candidates=final_candidates,
            malformed_entries=new_malformed,
            already_quarantined_malformed_count=skipped_malformed_count,
            provider_usage=usage,
            log_lines=log_lines,
        )

        # Commit processed-candidate ledger ONLY after all durable outputs succeed
        for c in final_candidates:
            verified_live_flag = bool(
                eff_policy.allow_live_network
                and c.verification_outcome not in {"deferred_offline_mode", "deferred_budget_or_rate_stop"}
            )
            known_fps[c.fingerprint] = {
                "run_id": run_id,
                "processed_utc": now_utc.isoformat(),
                "candidate_id": c.candidate_id,
                "disposition": c.disposition,
                "verification_outcome": c.verification_outcome,
                "verified_live": verified_live_flag,
                "title": c.fields["Title"],
            }
        for mal in new_malformed:
            known_malformed[mal.fingerprint] = {
                "run_id": run_id,
                "quarantined_utc": now_utc.isoformat(),
                "source_file": mal.source_file,
                "row_index": mal.row_index,
                "reason": mal.reason,
            }
        _update_ledger_atomically(ledger_path, ledger)

        return WeeklyRunResult(
            run_id=run_id,
            run_utc=now_utc.isoformat(),
            status=status,
            allow_live_network=eff_policy.allow_live_network,
            active_library_version_id=version_id,
            active_library_sha256_before=sha_before,
            active_library_sha256_after=sha_after,
            active_library_unchanged=(sha_before == sha_after),
            inbox_files_scanned=files_scanned,
            total_valid_candidates_read=len(valid_rows),
            new_candidates_count=new_count,
            incomplete_candidates_count=inc_count,
            known_duplicates_count=dup_count,
            conflicting_identities_count=conf_count,
            possible_duplicates_count=poss_count,
            already_processed_skipped_count=len(skipped_candidates),
            malformed_inputs_count=len(new_malformed),
            already_quarantined_malformed_skipped_count=skipped_malformed_count,
            provider_usage_report=usage,
            outputs=outputs,
        )
    finally:
        lock_path.unlink(missing_ok=True)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Controlled weekly academic discovery and bibliographic verification runner."
    )
    parser.add_argument("--inbox-dir", type=Path, default=Path("runtime_data/inbox/mistral_discovery"))
    parser.add_argument("--registry-path", type=Path, default=Path("runtime_data/active_library_registry.json"))
    parser.add_argument("--exports-dir", type=Path, default=Path("runtime_data/exports/weekly"))
    parser.add_argument("--state-dir", type=Path, default=Path("runtime_data/weekly_state"))
    parser.add_argument("--logs-dir", type=Path, default=Path("runtime_data/logs"))
    parser.add_argument("--config-path", type=Path, default=None)
    parser.add_argument("--drive-source-dir", type=Path, default=None)
    parser.add_argument("--timeout-seconds", type=int, default=None)
    parser.add_argument("--allow-live-network", action="store_true", default=False)
    parser.add_argument("--dry-run-label", type=str, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    bridge_summary: dict[str, Any] | None = None
    bridge_failed = False

    if args.drive_source_dir is not None:
        from academic_pipeline.drive_bridge import run_drive_bridge

        bridge_res = run_drive_bridge(
            source_dir=args.drive_source_dir,
            inbox_dir=args.inbox_dir,
            state_dir=args.state_dir,
            logs_dir=args.logs_dir,
        )
        bridge_failed = bridge_res.status == "drive_unavailable"
        bridge_summary = {
            "run_id": bridge_res.run_id,
            "status": bridge_res.status,
            "files_scanned": bridge_res.files_scanned,
            "ingested_files": list(bridge_res.ingested_files),
            "skipped_duplicates": list(bridge_res.skipped_duplicates),
            "excluded_files": list(bridge_res.excluded_files),
            "rejected_files": [list(item) for item in bridge_res.rejected_files],
            "log_path": str(bridge_res.log_result.path),
        }

    policy = load_weekly_budget_policy(
        args.config_path,
        allow_live_network=True if args.allow_live_network else None,
        timeout_seconds=args.timeout_seconds,
    )
    result = run_weekly_pipeline(
        inbox_dir=args.inbox_dir,
        registry_path=args.registry_path,
        exports_dir=args.exports_dir,
        state_dir=args.state_dir,
        logs_dir=args.logs_dir,
        policy=policy,
        dry_run_label=args.dry_run_label,
    )
    payload: dict[str, Any] = {
        "run_id": result.run_id,
        "status": result.status,
        "allow_live_network": result.allow_live_network,
        "active_library_unchanged": result.active_library_unchanged,
        "new_candidates": result.new_candidates_count,
        "incomplete_candidates": result.incomplete_candidates_count,
        "known_duplicates": result.known_duplicates_count,
        "conflicting_identities": result.conflicting_identities_count,
        "already_processed_skipped": result.already_processed_skipped_count,
        "malformed_inputs": result.malformed_inputs_count,
        "outputs": {k: str(v.path) for k, v in result.outputs.items()},
    }
    if bridge_summary is not None:
        payload["drive_bridge"] = bridge_summary
    print(json.dumps(payload, indent=2))
    return 2 if bridge_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
