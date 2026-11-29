"""Centralized versioned academic record schema (v2.0), sentinels, and CSV export guards."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from enum import Enum
from typing import Any, Mapping

from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    ClaimProvenance,
    EvidenceDepth,
)

SCHEMA_VERSION_V2 = "v2.0"

HISTORICAL_V1_COLUMNS: tuple[str, ...] = (
    "Title",
    "Authors",
    "Publication_Year",
    "Journal_or_Publisher",
    "Country_or_Institution",
    "Publication_Type",
    "DOI_or_Identifier",
    "Original_URL",
    "Abstract_or_Description",
    "Research_Method",
    "Geographic_Focus",
    "Research_Theme",
    "Theoretical_Framework",
    "Thesis_Relevance",
    "Relevance_Rating",
    "Publication_Language",
    "Full_Text_Access",
    "Verification_Status",
    "Reliability_Notes",
)


class FieldSentinel(str, Enum):
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"
    NOT_YET_VERIFIED = "not_yet_verified"


class RetractionStatus(str, Enum):
    NOT_CHECKED = "not_checked"
    NO_RETRACTION_IN_SAVED_METADATA = "no_retraction_in_saved_metadata"
    CORRECTION_RECORDED = "correction_recorded"
    RETRACTION_RECORDED = "retraction_recorded"
    UNKNOWN = "unknown"


class MetadataConflictStatus(str, Enum):
    NONE_DETECTED = "none_detected"
    YEAR_CONFLICT = "year_conflict"
    AUTHOR_DUPLICATION = "author_duplication"
    IDENTITY_MISMATCH_REVIEW = "identity_mismatch_review"
    MULTIPLE_IDENTIFIERS = "multiple_identifiers"
    PROVIDER_METADATA_CONFLICT = "provider_metadata_conflict"
    MULTIPLE_CONFLICTS = "multiple_conflicts"


class VersionType(str, Enum):
    PUBLISHED_VERSION = "published_version"
    PREPRINT_OR_WORKING_PAPER = "preprint_or_working_paper"
    BOOK_REVIEW = "book_review"
    SECONDARY_REFERENCE_ENTRY = "secondary_reference_entry"
    THESIS_OR_DISSERTATION = "thesis_or_dissertation"
    REPORT_OR_POLICY_BRIEF = "report_or_policy_brief"
    EDITION_OR_TRANSLATION_REVIEW = "edition_or_translation_review"
    UNKNOWN = "unknown"


class CitationReadiness(str, Enum):
    METADATA_REVIEW_REQUIRED = "metadata_review_required"
    BIBLIOGRAPHICALLY_VERIFIED_CONTENT_PENDING = "bibliographically_verified_content_pending"
    ABSTRACT_BASED_LIMITED_USE = "abstract_based_limited_use"
    PARTIAL_TEXT_SUPPORTED = "partial_text_supported"
    CLAIM_LEVEL_REVIEW_REQUIRED = "claim_level_review_required"
    READY_FOR_SPECIFIC_SUPPORTED_CLAIM = "ready_for_specific_supported_claim"
    MANUALLY_APPROVED = "manually_approved"


class ReadingPriority(str, Enum):
    P1_CRITICAL = "P1_Critical"
    P2_HIGH = "P2_High"
    P3_MEDIUM = "P3_Medium"
    P4_STANDARD = "P4_Standard"


class ReadingStatus(str, Enum):
    NOT_DOCUMENTED = "not_documented"
    ABSTRACT_ONLY_DOCUMENTED = "abstract_only_documented"
    PARTIAL_TEXT_DOCUMENTED = "partial_text_documented"
    FULL_TEXT_DOCUMENTED = "full_text_documented"


V2_IDENTITY_COLUMNS: tuple[str, ...] = (
    "Record_ID",
    "Schema_Version",
    "Source_Origin",
    "Original_Record_Reference",
    "Stable_Fingerprint",
    "Original_Identifier",
    "Normalized_Identifier",
    "Identifier_Type",
)

V2_BIBLIOGRAPHIC_COLUMNS: tuple[str, ...] = (
    "Authors_List_JSON",
    "Journal_Title",
    "Book_or_Container_Title",
    "Publisher",
    "Volume",
    "Issue",
    "Pages",
    "Article_Number",
    "Canonical_Year",
    "Year_Note",
    "ISO_Language",
    "DOI",
    "ISBN",
    "Handle",
    "URN",
    "Additional_Identifiers_JSON",
    "Version_Type",
    "Keywords_Tags_JSON",
    "Local_Attachment_Ref",
    "Zotero_Source_Key",
)

V2_VERIFICATION_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "Bibliographic_Verification_Status",
    "Bibliographic_Evidence_Ref",
    "Access_Status",
    "Evidence_Depth",
    "Evidence_Source_Ref",
    "Claim_Provenance",
    "Claim_Level_Notes",
    "Evidence_Location",
    "Retraction_Status",
    "Update_To_JSON",
    "Metadata_Conflict_Status",
    "Special_Case_Flags_JSON",
    "Review_Required",
    "Review_Reason",
)

V2_WORKFLOW_COLUMNS: tuple[str, ...] = (
    "Reading_Priority",
    "Reading_Status",
    "Citation_Readiness",
    "Citation_Readiness_Reason",
)

V2_SCHEMA_COLUMNS: tuple[str, ...] = (
    V2_IDENTITY_COLUMNS
    + HISTORICAL_V1_COLUMNS
    + V2_BIBLIOGRAPHIC_COLUMNS
    + V2_VERIFICATION_EVIDENCE_COLUMNS
    + V2_WORKFLOW_COLUMNS
)

_PERSONAL_PATH_RE = re.compile(
    "(?:[A-Za-z]:[/\\\\]|/)(?:" + "Users" + "|" + "home" + ")[/\\\\]",
    re.IGNORECASE,
)


def compute_stable_fingerprint(title: str, authors: str, identifier: str, url: str) -> str:
    """Compute a deterministic content fingerprint independent of CSV row position."""
    parts = [
        unicodedata.normalize("NFC", " ".join((p or "").split())).lower()
        for p in (title, authors, identifier, url)
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"fp_{digest}"


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula-injection triggers for CSV export only (lossless JSON stays untouched)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in {"=", "+", "-", "@", "\t", "\r"} or (stripped and stripped[0] in {"=", "+", "@"}):
        return f"'{text}"
    return text


def validate_v2_record(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Validate completeness, allowed enums, privacy, and conservative evidence invariants on a v2 record."""
    errors: list[str] = []

    missing_cols = [col for col in V2_SCHEMA_COLUMNS if col not in record]
    if missing_cols:
        errors.append(f"Missing required v2 columns: {missing_cols[:8]}")

    if record.get("Schema_Version") != SCHEMA_VERSION_V2:
        errors.append(f"Schema_Version must be {SCHEMA_VERSION_V2!r}, got {record.get('Schema_Version')!r}")

    for req_key in ("Record_ID", "Stable_Fingerprint", "Title"):
        val = record.get(req_key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{req_key} must be a non-empty string")

    for col, val in record.items():
        if isinstance(val, str) and _PERSONAL_PATH_RE.search(val):
            errors.append(f"Personal filesystem path forbidden in field {col!r}")

    enum_checks: tuple[tuple[str, type[Enum]], ...] = (
        ("Bibliographic_Verification_Status", BibliographicVerificationStatus),
        ("Access_Status", AccessStatus),
        ("Evidence_Depth", EvidenceDepth),
        ("Claim_Provenance", ClaimProvenance),
        ("Retraction_Status", RetractionStatus),
        ("Metadata_Conflict_Status", MetadataConflictStatus),
        ("Version_Type", VersionType),
        ("Citation_Readiness", CitationReadiness),
        ("Reading_Priority", ReadingPriority),
        ("Reading_Status", ReadingStatus),
    )
    for field_name, enum_cls in enum_checks:
        val = record.get(field_name)
        valid_values = {item.value for item in enum_cls}
        if val not in valid_values:
            errors.append(f"Invalid {field_name}={val!r}; allowed={sorted(valid_values)}")

    if not isinstance(record.get("Review_Required"), bool):
        errors.append("Review_Required must be a boolean")

    # Conservative evidence -> citation-readiness invariants
    depth = record.get("Evidence_Depth")
    prov = record.get("Claim_Provenance")
    readiness = record.get("Citation_Readiness")
    conflict = record.get("Metadata_Conflict_Status")

    if depth in {EvidenceDepth.METADATA_ONLY.value, EvidenceDepth.EVIDENCE_UNKNOWN.value}:
        if readiness in {
            CitationReadiness.ABSTRACT_BASED_LIMITED_USE.value,
            CitationReadiness.PARTIAL_TEXT_SUPPORTED.value,
            CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value,
        }:
            errors.append(
                f"Evidence_Depth={depth!r} cannot be assigned Citation_Readiness={readiness!r}"
            )

    if prov in {ClaimProvenance.AI_UNVERIFIED.value, ClaimProvenance.PROVENANCE_UNKNOWN.value}:
        if readiness == CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value:
            errors.append(
                f"Claim_Provenance={prov!r} cannot be ready_for_specific_supported_claim"
            )

    if depth != EvidenceDepth.FULL_TEXT_INSPECTED.value:
        if readiness == CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value:
            errors.append(
                "Only documented full_text_inspected claims may be ready_for_specific_supported_claim"
            )

    if depth == EvidenceDepth.ABSTRACT_INSPECTED.value and readiness == CitationReadiness.PARTIAL_TEXT_SUPPORTED.value:
        errors.append("abstract_inspected cannot claim partial_text_supported")

    if conflict == MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value:
        if not record.get("Review_Required"):
            errors.append("identity_mismatch_review requires Review_Required=True")
        if readiness not in {
            CitationReadiness.METADATA_REVIEW_REQUIRED.value,
            CitationReadiness.MANUALLY_APPROVED.value,
        }:
            errors.append("identity_mismatch_review requires metadata_review_required unless manually_approved")

    return tuple(errors)


def serialize_csv_rows(rows: Any, columns: Any) -> str:
    """Serialize rows to formula-safe CSV text with a fixed column order (shared by all CSV exports)."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(columns), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: sanitize_csv_cell(row.get(col, "")) for col in columns})
    return buf.getvalue()
