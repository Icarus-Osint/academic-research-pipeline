"""Field-level bibliographic provenance, match confidence, retraction reconciliation, and evidence guards."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from academic_pipeline.evidence import EvidenceDepth
from academic_pipeline.identifiers import normalize_doi, normalize_handle, normalize_multilingual_title, normalize_url, normalize_urn
from academic_pipeline.providers.base import ProviderRecord, ProviderRetractionStatus
from academic_pipeline.schema_v2 import CitationReadiness, FieldSentinel

_SENTINEL_VALUES = {s.value for s in FieldSentinel}


class MatchConfidence(str, Enum):
    EXACT_DOI = "exact_doi"
    VERIFIED_PERSISTENT_ID = "verified_persistent_id"
    URL_MATCH = "url_match"
    TITLE_ONLY_CANDIDATE = "title_only_candidate"
    NO_MATCH = "no_match"


@dataclass(frozen=True)
class FieldProvenanceRecord:
    field_name: str
    original_historical_value: str
    provider_supplied_value: str | None
    provider_name: str
    supporting_response_ref: str
    verification_date: str
    match_confidence: str
    conflict_status: str
    review_required: bool


def _norm_title_cmp(text: str | None) -> str:
    if not text:
        return ""
    _, nfc = normalize_multilingual_title(text)
    return nfc.lower().strip(" .\"'“”‘’")


def classify_match_confidence(historical_v2: Mapping[str, Any], provider_record: ProviderRecord) -> MatchConfidence:
    """Distinguish exact persistent identifier matches from URL matches and weak title-only candidates."""
    hist_doi_raw = str(historical_v2.get("DOI") or "").strip()
    if hist_doi_raw and hist_doi_raw not in _SENTINEL_VALUES:
        h_doi = normalize_doi(hist_doi_raw)
        if h_doi.syntax_valid and h_doi.normalized and provider_record.doi and h_doi.normalized == provider_record.doi.lower():
            return MatchConfidence.EXACT_DOI

    hist_handle_raw = str(historical_v2.get("Handle") or "").strip()
    hist_url_raw = str(historical_v2.get("Original_URL") or "").strip()
    hist_handle = None
    if hist_handle_raw and hist_handle_raw not in _SENTINEL_VALUES:
        r = normalize_handle(hist_handle_raw)
        if r.syntax_valid:
            hist_handle = r.normalized
    elif hist_url_raw:
        r = normalize_handle(hist_url_raw)
        if r.syntax_valid:
            hist_handle = r.normalized

    prov_handle = provider_record.handle
    if not prov_handle and provider_record.url:
        r = normalize_handle(provider_record.url)
        if r.syntax_valid:
            prov_handle = r.normalized

    if hist_handle and prov_handle and hist_handle == prov_handle:
        return MatchConfidence.VERIFIED_PERSISTENT_ID

    hist_urn_raw = str(historical_v2.get("URN") or "").strip()
    if hist_urn_raw and hist_urn_raw not in _SENTINEL_VALUES and provider_record.urn:
        u_res = normalize_urn(hist_urn_raw)
        if u_res.syntax_valid and u_res.normalized == provider_record.urn:
            return MatchConfidence.VERIFIED_PERSISTENT_ID

    if hist_url_raw:
        u_hist = normalize_url(hist_url_raw)
        if u_hist.syntax_valid and u_hist.normalized:
            for cand_u in (provider_record.url, provider_record.oa_url):
                if cand_u and u_hist.normalized == cand_u:
                    return MatchConfidence.URL_MATCH

    t_hist = _norm_title_cmp(str(historical_v2.get("Title") or ""))
    t_prov = _norm_title_cmp(provider_record.title)
    if t_hist and t_prov and t_hist == t_prov:
        return MatchConfidence.TITLE_ONLY_CANDIDATE

    return MatchConfidence.NO_MATCH


def reconcile_retraction_statuses(provider_records: Sequence[ProviderRecord]) -> dict[str, Any]:
    """Combine per-provider retraction/correction signals without hiding positive notices behind silent absence."""
    if not provider_records:
        return {
            "status": ProviderRetractionStatus.NOT_CHECKED.value,
            "positive_notice_visible": False,
            "asymmetric_provider_coverage": False,
            "review_required": False,
            "evidence_entries": [],
        }

    observed = {r.retraction_status for r in provider_records}
    entries = [
        {
            "provider": r.provider,
            "status": r.retraction_status,
            "checked_utc": r.checked_utc,
            "evidence_json": r.retraction_evidence_json,
            "source_ref": r.source_ref,
        }
        for r in provider_records
    ]

    has_retraction = ProviderRetractionStatus.RETRACTION_RECORDED.value in observed
    has_correction = ProviderRetractionStatus.CORRECTION_RECORDED.value in observed
    has_no_notice = ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value in observed
    has_explicit_conflict = ProviderRetractionStatus.CONFLICTING_STATUS.value in observed

    if has_explicit_conflict or (has_retraction and has_correction):
        status = ProviderRetractionStatus.CONFLICTING_STATUS.value
        positive_visible = True
        asymmetric = has_no_notice
        review = True
    elif has_retraction:
        # Absence of a notice in another provider does NOT negate a positive retraction notice
        status = ProviderRetractionStatus.RETRACTION_RECORDED.value
        positive_visible = True
        asymmetric = has_no_notice
        review = True
    elif has_correction:
        status = ProviderRetractionStatus.CORRECTION_RECORDED.value
        positive_visible = True
        asymmetric = has_no_notice
        review = True
    elif has_no_notice:
        status = ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value
        positive_visible = False
        asymmetric = False
        review = False
    else:
        status = ProviderRetractionStatus.NOT_CHECKED.value
        positive_visible = False
        asymmetric = False
        review = False

    return {
        "status": status,
        "positive_notice_visible": positive_visible,
        "asymmetric_provider_coverage": asymmetric,
        "review_required": review,
        "evidence_entries": entries,
    }


def _norm_field_cmp(field_name: str, value: str | None) -> str:
    if not value:
        return ""
    if field_name == "DOI":
        r = normalize_doi(value)
        return r.normalized or value.strip().lower()
    return " ".join(value.split()).strip().lower()


def build_field_provenance(
    historical_v2: Mapping[str, Any],
    provider_record: ProviderRecord,
    *,
    match_confidence: MatchConfidence,
) -> list[FieldProvenanceRecord]:
    """Compare historical v2 fields against a provider record without overwriting historical values."""
    field_map: tuple[tuple[str, str | None], ...] = (
        ("Title", provider_record.title),
        ("Canonical_Year", str(provider_record.publication_year) if provider_record.publication_year is not None else None),
        ("Journal_Title", provider_record.journal_title),
        ("Publisher", provider_record.publisher),
        ("Volume", provider_record.volume),
        ("Issue", provider_record.issue),
        ("Pages", provider_record.pages),
        ("Article_Number", provider_record.article_number),
        ("DOI", provider_record.doi),
        ("Publication_Type", provider_record.publication_type),
    )

    records: list[FieldProvenanceRecord] = []
    for field_name, prov_val in field_map:
        orig_raw = str(historical_v2.get(field_name, "") or "")
        orig_is_sentinel = orig_raw.strip().lower() in _SENTINEL_VALUES or not orig_raw.strip()

        if match_confidence == MatchConfidence.TITLE_ONLY_CANDIDATE:
            conflict = "title_only_unverified_identity"
            review = True
        elif prov_val is None:
            conflict = "missing_in_provider"
            review = False
        elif orig_is_sentinel:
            conflict = "enrichment_candidate"
            review = match_confidence == MatchConfidence.URL_MATCH
        elif _norm_field_cmp(field_name, orig_raw) == _norm_field_cmp(field_name, prov_val):
            conflict = "consistent"
            review = False
        else:
            conflict = "conflict_with_historical"
            review = True

        records.append(
            FieldProvenanceRecord(
                field_name=field_name,
                original_historical_value=orig_raw,
                provider_supplied_value=prov_val,
                provider_name=provider_record.provider,
                supporting_response_ref=provider_record.source_ref,
                verification_date=provider_record.checked_utc,
                match_confidence=match_confidence.value,
                conflict_status=conflict,
                review_required=review,
            )
        )
    return records


def assert_no_optimistic_evidence_upgrade(
    historical_v2: Mapping[str, Any],
    *,
    proposed_evidence_depth: str,
    proposed_citation_readiness: str,
) -> None:
    """Enforce that API abstract or OA PDF presence never promotes evidence depth or citation readiness."""
    orig_depth = str(historical_v2.get("Evidence_Depth") or "")
    if orig_depth == EvidenceDepth.METADATA_ONLY.value and proposed_evidence_depth != EvidenceDepth.METADATA_ONLY.value:
        raise ValueError("API response metadata/abstract must never upgrade metadata_only reading depth")
    if orig_depth != EvidenceDepth.FULL_TEXT_INSPECTED.value and proposed_evidence_depth == EvidenceDepth.FULL_TEXT_INSPECTED.value:
        raise ValueError("Open-access URL or PDF link must never upgrade depth to full_text_inspected")
    if proposed_citation_readiness == CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value:
        raise ValueError("Automated API responses must never auto-promote a record to citation-ready status")
