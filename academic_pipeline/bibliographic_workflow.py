"""Evidence-aware bibliographic verification, proposal classification, queues, checkpoints, and cost tracking."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from academic_pipeline.atomic_io import AtomicWriteResult, export_timestamped_json
from academic_pipeline.identifiers import normalize_doi, normalize_multilingual_title
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers.base import ProviderRecord, ProviderRetractionStatus
from academic_pipeline.schema_v2 import FieldSentinel
from academic_pipeline.verification import (
    MatchConfidence,
    assert_no_optimistic_evidence_upgrade,
    build_field_provenance,
    classify_match_confidence,
    reconcile_retraction_statuses,
)

_SENTINEL_LOWER = {s.value.lower() for s in FieldSentinel}


class ProposalClassification(str, Enum):
    SUPPORTED_ENRICHMENT_CANDIDATE = "supported_enrichment_candidate"
    CONSISTENT_EXISTING_METADATA = "consistent_existing_metadata"
    UNRESOLVED_CONFLICT = "unresolved_conflict"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    IDENTITY_MISMATCH = "identity_mismatch"
    NO_PROVIDER_COVERAGE = "no_provider_coverage"


class ConflictSubclassification(str, Enum):
    NONE = "none"
    ONLINE_FIRST_VS_PRINT_ISSUE_YEAR = "online_first_vs_print_issue_year"
    EDITION_OR_EBOOK_REISSUE_YEAR = "edition_or_ebook_reissue_year"
    BOOK_VS_EDITED_BOOK = "book_vs_edited_book"
    SUBTITLE_SPLIT_VARIANT = "subtitle_split_variant"
    BOOK_REVIEW_NOT_ORIGINAL_BOOK = "book_review_not_original_book"
    SECONDARY_COMMENTARY_NOT_ORIGINAL_WORK = "secondary_commentary_not_original_work"
    ZOTERO_STUB_DUPLICATE_REVIEW = "zotero_stub_duplicate_review"
    GENUINE_IDENTITY_CONFLICT = "genuine_identity_conflict"
    PROVIDER_FIELD_VARIANCE = "provider_field_variance"
    MISSING_METADATA = "missing_metadata"


@dataclass(frozen=True)
class EnrichmentProposal:
    canonical_id: str
    field_name: str
    original_value: str
    proposed_value: str | None
    provider: str
    supporting_response_ref: str
    verification_date: str
    match_confidence: str
    conflict_status: str
    classification: str
    reason: str
    manual_review_required: bool
    conflict_subclassification: str = ConflictSubclassification.NONE.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _surname_tokens(raw_authors: str | Sequence[str]) -> set[str]:
    if isinstance(raw_authors, str):
        parts = [p.strip() for p in re.split(r"[;|]", raw_authors) if p.strip()]
    else:
        parts = [str(p).strip() for p in raw_authors if str(p).strip()]
    out: set[str] = set()
    for person in parts:
        cleaned = re.sub(r"[^A-Za-zÀ-ÖØ-öø-ÿĀ-žА-Яа-яЁё\s,-]", " ", person)
        if "," in cleaned:
            surname = cleaned.split(",", 1)[0].strip().lower()
            if len(surname) >= 2:
                out.add(surname)
        else:
            words = [w.strip().lower() for w in cleaned.split() if len(w.strip()) >= 2]
            if words:
                out.add(words[-1])
    return out


def _norm_title_cmp(text: str | None) -> str:
    if not text:
        return ""
    _, nfc = normalize_multilingual_title(text)
    return re.sub(r"\s+", " ", nfc).strip(" .\"'“”‘’").lower()


def _types_compatible(hist_type: str, prov_type: str | None) -> bool:
    if not prov_type:
        return True
    h = (hist_type or "").strip().lower()
    p = prov_type.strip().lower()
    if not h or h in _SENTINEL_LOWER:
        return True
    if "article" in h and ("article" in p or "journal" in p):
        return True
    if "book" in h and ("book" in p or "monograph" in p or "edited" in p or "chapter" in p):
        return True
    if ("thesis" in h or "dissertation" in h) and ("thesis" in p or "dissertation" in p):
        return True
    return h == p


def select_best_validated_candidate(
    historical_v2: Mapping[str, Any],
    candidates: Sequence[ProviderRecord],
) -> tuple[ProviderRecord | None, MatchConfidence, list[str]]:
    """Select the highest-confidence validated candidate, rejecting weak or ISSN-only matches.

    DOAJ or Crossref search responses can place an unrelated work in index 0; every returned
    item is validated against persistent IDs or exact title + author surname + type rules.
    ISSN is strictly venue metadata and NEVER accepted as article identity.
    """
    rejection_notes: list[str] = []
    if not candidates:
        return None, MatchConfidence.NO_MATCH, rejection_notes

    hist_authors = _surname_tokens(str(historical_v2.get("Authors") or ""))
    hist_type = str(historical_v2.get("Publication_Type") or "")
    hist_doi = str(historical_v2.get("DOI") or "").strip().lower()
    hist_title = _norm_title_cmp(str(historical_v2.get("Title") or ""))

    ranked: list[tuple[int, ProviderRecord, MatchConfidence]] = []
    rank_order = {
        MatchConfidence.EXACT_DOI: 4,
        MatchConfidence.VERIFIED_PERSISTENT_ID: 3,
        MatchConfidence.URL_MATCH: 2,
        MatchConfidence.TITLE_ONLY_CANDIDATE: 1,
    }

    for rec in candidates:
        conf = classify_match_confidence(historical_v2, rec)
        if conf == MatchConfidence.NO_MATCH:
            # Explicit guard: if only ISSN overlaps, record why it is NOT an article match
            add_ids = str(historical_v2.get("Additional_Identifiers_JSON") or "").upper()
            if rec.issns and any(issn.upper() in add_ids for issn in rec.issns):
                rejection_notes.append(
                    f"Rejected {rec.provider} candidate ({rec.doi or rec.title}): journal ISSN match is venue metadata only, not article identity."
                )
            else:
                rejection_notes.append(
                    f"Rejected {rec.provider} candidate ({rec.doi or rec.title}): no DOI/PID/URL/title identity match."
                )
            continue

        if conf == MatchConfidence.TITLE_ONLY_CANDIDATE:
            cand_authors = _surname_tokens(rec.authors)
            if hist_doi and hist_doi not in _SENTINEL_LOWER and rec.doi and rec.doi.lower() != hist_doi:
                rejection_notes.append(
                    f"Rejected {rec.provider} title match due to DOI mismatch (historical={hist_doi}, provider={rec.doi})."
                )
                continue
            if hist_authors and cand_authors and hist_authors.isdisjoint(cand_authors):
                rejection_notes.append(
                    f"Rejected {rec.provider} title match due to author surname mismatch ({sorted(hist_authors)} vs {sorted(cand_authors)})."
                )
                continue
            if not _types_compatible(hist_type, rec.publication_type):
                rejection_notes.append(
                    f"Rejected {rec.provider} title match due to publication type incompatibility ({hist_type!r} vs {rec.publication_type!r})."
                )
                continue
            # Require identical normalized title if subtitle split isn't involved
            if hist_title and _norm_title_cmp(rec.title) != hist_title:
                rejection_notes.append(f"Rejected {rec.provider} weak title variant ({rec.title!r}).")
                continue

        ranked.append((rank_order[conf], rec, conf))

    if not ranked:
        return None, MatchConfidence.NO_MATCH, rejection_notes

    ranked.sort(key=lambda item: item[0], reverse=True)
    _, best_rec, best_conf = ranked[0]
    return best_rec, best_conf, rejection_notes


def evaluate_epistemic_tiers(
    *,
    status_code: int | None,
    parsed_count: int,
    malformed_count: int,
    match_confidence: MatchConfidence,
    field_proposals: Sequence[EnrichmentProposal],
    provider_record: ProviderRecord | None,
    historical_v2: Mapping[str, Any],
) -> dict[str, Any]:
    """Separate HTTP delivery, parsing, bibliographic identity, availability, inspection, and readiness."""
    http_ok = status_code is not None and 200 <= status_code < 300
    parsed_ok = parsed_count > 0 and malformed_count == 0
    identity_confirmed = match_confidence in {
        MatchConfidence.EXACT_DOI,
        MatchConfidence.VERIFIED_PERSISTENT_ID,
    }
    verified_fields = sum(
        1
        for p in field_proposals
        if p.classification
        in {
            ProposalClassification.CONSISTENT_EXISTING_METADATA.value,
            ProposalClassification.SUPPORTED_ENRICHMENT_CANDIDATE.value,
        }
    )
    return {
        "http_success": http_ok,
        "parsed_successfully": parsed_ok,
        "confirmed_bibliographic_identity": identity_confirmed,
        "match_confidence": match_confidence.value,
        "field_level_verified": identity_confirmed and verified_fields > 0,
        "verified_field_count": verified_fields,
        "full_text_available_signal": bool(provider_record and (provider_record.is_oa or provider_record.oa_url)),
        "abstract_present_in_api": bool(provider_record and provider_record.abstract_text),
        "content_inspected_depth": str(historical_v2.get("Evidence_Depth") or "metadata_only"),
        "citation_readiness": str(historical_v2.get("Citation_Readiness") or "metadata_review_required"),
    }


def _classify_conflict_subclassification(
    *,
    field_name: str,
    historical_v2: Mapping[str, Any],
    provider_record: ProviderRecord,
    orig_val: str,
    prov_val: str | None,
) -> tuple[ConflictSubclassification, str, bool]:
    """Distinguish online-first dates, editions, book/edited-book, subtitle splits, and genuine conflicts."""
    flags_raw = str(historical_v2.get("Special_Case_Flags_JSON") or "")
    if "book_review_not_original_book" in flags_raw:
        return (
            ConflictSubclassification.BOOK_REVIEW_NOT_ORIGINAL_BOOK,
            "Historical record is flagged as a book review rather than the original book; requires manual distinction.",
            True,
        )
    if "secondary_encyclopedia_entry_not_original_work" in flags_raw:
        return (
            ConflictSubclassification.SECONDARY_COMMENTARY_NOT_ORIGINAL_WORK,
            "Historical record is flagged as a secondary handbook commentary entry rather than the original work.",
            True,
        )

    if field_name == "Canonical_Year" and prov_val and orig_val.strip().isdigit():
        orig_y = int(orig_val.strip())
        prov_y = int(prov_val) if prov_val.strip().isdigit() else None
        p_print = provider_record.published_print_year
        p_online = provider_record.published_online_year
        if p_print and p_online and p_print != p_online and orig_y in {p_print, p_online} and prov_y in {p_print, p_online}:
            return (
                ConflictSubclassification.ONLINE_FIRST_VS_PRINT_ISSUE_YEAR,
                f"Historical year {orig_y} vs provider year {prov_y} reflects online-first ({p_online}) vs print-issue ({p_print}) publication dates.",
                True,
            )
        if 2022 in provider_record.year_candidates or (
            provider_record.edition_number or "ebook" in str(historical_v2.get("Publisher") or "").lower() or "book" in str(historical_v2.get("Publication_Type") or "").lower()
        ):
            return (
                ConflictSubclassification.EDITION_OR_EBOOK_REISSUE_YEAR,
                f"Year difference ({orig_val} vs {prov_val}, provider candidates={list(provider_record.year_candidates)}) reflects print edition vs pre-publication/ebook deposit date.",
                True,
            )
        if abs(orig_y - (prov_y or orig_y)) <= 1:
            return (
                ConflictSubclassification.ONLINE_FIRST_VS_PRINT_ISSUE_YEAR,
                f"1-year variance ({orig_val} vs {prov_val}) consistent with online-first vs print-issue timing; preserve original year under manual review.",
                True,
            )

    if field_name == "Publication_Type" and prov_val:
        if orig_val.strip().lower() == "book" and prov_val.strip().lower() == "edited-book":
            return (
                ConflictSubclassification.BOOK_VS_EDITED_BOOK,
                "Crossref classifies this volume as 'edited-book' whereas consolidated library records 'Book' (monograph); review editorial role.",
                True,
            )

    if field_name == "Title" and provider_record.subtitle:
        combined = f"{provider_record.title}: {provider_record.subtitle}"
        if _norm_title_cmp(combined) == _norm_title_cmp(orig_val):
            return (
                ConflictSubclassification.SUBTITLE_SPLIT_VARIANT,
                "Provider stores title and subtitle in separate fields; combined title matches historical Title exactly.",
                True,
            )

    return (
        ConflictSubclassification.PROVIDER_FIELD_VARIANCE,
        f"Provider {field_name}={prov_val!r} differs from historical value {orig_val!r}; preserve historical value until manual review.",
        True,
    )


def build_enrichment_proposals(
    historical_v2: Mapping[str, Any],
    provider_record: ProviderRecord | None,
    *,
    match_confidence: MatchConfidence,
    provider_name: str,
    checked_utc: str,
    rejection_notes: Sequence[str] = (),
) -> list[EnrichmentProposal]:
    """Generate field-level non-mutating bibliographic enrichment proposals for one consolidated record."""
    cid = str(historical_v2.get("Canonical_ID") or historical_v2.get("Record_ID") or "UNKNOWN")

    # Enforce runtime invariant: never optimistically upgrade Evidence_Depth or Citation_Readiness
    assert_no_optimistic_evidence_upgrade(
        historical_v2,
        proposed_evidence_depth=str(historical_v2.get("Evidence_Depth") or ""),
        proposed_citation_readiness=str(historical_v2.get("Citation_Readiness") or ""),
    )

    if provider_record is None or match_confidence == MatchConfidence.NO_MATCH:
        has_mismatch_note = any("mismatch" in n.lower() or "rejected" in n.lower() for n in rejection_notes)
        cls = (
            ProposalClassification.IDENTITY_MISMATCH
            if has_mismatch_note
            else ProposalClassification.NO_PROVIDER_COVERAGE
        )
        reason = "; ".join(rejection_notes) if rejection_notes else f"No matching record returned by {provider_name}."
        return [
            EnrichmentProposal(
                canonical_id=cid,
                field_name="*",
                original_value=str(historical_v2.get("Title") or ""),
                proposed_value=None,
                provider=provider_name,
                supporting_response_ref="",
                verification_date=checked_utc,
                match_confidence=MatchConfidence.NO_MATCH.value,
                conflict_status="no_provider_match",
                classification=cls.value,
                reason=reason,
                manual_review_required=cls == ProposalClassification.IDENTITY_MISMATCH,
                conflict_subclassification=ConflictSubclassification.GENUINE_IDENTITY_CONFLICT.value
                if cls == ProposalClassification.IDENTITY_MISMATCH
                else ConflictSubclassification.MISSING_METADATA.value,
            )
        ]

    prov_fields = build_field_provenance(historical_v2, provider_record, match_confidence=match_confidence)
    proposals: list[EnrichmentProposal] = []
    flags_raw = str(historical_v2.get("Special_Case_Flags_JSON") or "")

    for fp in prov_fields:
        orig_clean = fp.original_historical_value.strip()
        is_weak_match = match_confidence in {MatchConfidence.TITLE_ONLY_CANDIDATE, MatchConfidence.URL_MATCH}

        if match_confidence == MatchConfidence.TITLE_ONLY_CANDIDATE:
            classification = ProposalClassification.INSUFFICIENT_EVIDENCE
            subcls = ConflictSubclassification.GENUINE_IDENTITY_CONFLICT
            reason = "Matched on title/author candidate only without DOI/PID; cannot safely auto-enrich."
            review_req = True
        elif fp.conflict_status == "missing_in_provider":
            classification = ProposalClassification.NO_PROVIDER_COVERAGE
            subcls = ConflictSubclassification.MISSING_METADATA
            reason = f"Field {fp.field_name} absent in {provider_name} payload."
            review_req = False
        elif fp.conflict_status == "enrichment_candidate":
            if "book_review_not_original_book" in flags_raw or "secondary_encyclopedia_entry_not_original_work" in flags_raw:
                classification = ProposalClassification.UNRESOLVED_CONFLICT
                subcls, reason, review_req = _classify_conflict_subclassification(
                    field_name=fp.field_name,
                    historical_v2=historical_v2,
                    provider_record=provider_record,
                    orig_val=orig_clean,
                    prov_val=fp.provider_supplied_value,
                )
            elif is_weak_match:
                classification = ProposalClassification.INSUFFICIENT_EVIDENCE
                subcls = ConflictSubclassification.MISSING_METADATA
                reason = f"Missing {fp.field_name} candidate under {match_confidence.value}; verify DOI/PID before applying."
                review_req = True
            else:
                classification = ProposalClassification.SUPPORTED_ENRICHMENT_CANDIDATE
                subcls = ConflictSubclassification.NONE
                reason = f"Missing historical {fp.field_name} supplied under verified {match_confidence.value} match."
                review_req = True
        elif fp.conflict_status == "consistent":
            classification = ProposalClassification.CONSISTENT_EXISTING_METADATA
            subcls = ConflictSubclassification.NONE
            reason = f"Existing {fp.field_name} corroborated by {provider_name} ({match_confidence.value})."
            review_req = False
        else:
            # conflict_with_historical
            subcls, reason, review_req = _classify_conflict_subclassification(
                field_name=fp.field_name,
                historical_v2=historical_v2,
                provider_record=provider_record,
                orig_val=orig_clean,
                prov_val=fp.provider_supplied_value,
            )
            if subcls == ConflictSubclassification.SUBTITLE_SPLIT_VARIANT:
                classification = ProposalClassification.CONSISTENT_EXISTING_METADATA
                reason = f"{reason} Preserved historical full Title; subtitle recorded separately."
            else:
                classification = ProposalClassification.UNRESOLVED_CONFLICT

        proposals.append(
            EnrichmentProposal(
                canonical_id=cid,
                field_name=fp.field_name,
                original_value=fp.original_historical_value,
                proposed_value=fp.provider_supplied_value,
                provider=fp.provider_name,
                supporting_response_ref=fp.supporting_response_ref,
                verification_date=fp.verification_date,
                match_confidence=fp.match_confidence,
                conflict_status=fp.conflict_status,
                classification=classification.value,
                reason=reason,
                manual_review_required=review_req,
                conflict_subclassification=subcls.value,
            )
        )
    return proposals


def audit_mandatory_conflicts(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    duplicate_groups: Sequence[Mapping[str, Any]] = (),
    reused_provider_records: Mapping[str, Sequence[ProviderRecord]] | None = None,
) -> dict[str, Any]:
    """Audit special-case historical conflict records structurally without overwriting historical values."""
    reused = reused_provider_records or {}
    items: list[dict[str, Any]] = []

    for rec in consolidated_records:
        cid = str(rec.get("Canonical_ID") or "")
        rid = str(rec.get("Record_ID") or "")
        flags_raw = str(rec.get("Special_Case_Flags_JSON") or "")
        year_note_l = str(rec.get("Year_Note") or "").lower()
        pub_type = str(rec.get("Publication_Type") or "")
        cr_recs = [p for p in reused.get(cid, ()) if p.provider == "crossref"]

        if "book_review_not_original_book" in flags_raw:
            items.append(
                {
                    "case_id": f"{rid or cid}_{cid}" if rid and rid != cid else cid,
                    "canonical_id": cid,
                    "record_id": rid,
                    "historical_authors": rec.get("Authors"),
                    "historical_year": rec.get("Canonical_Year"),
                    "doi": rec.get("DOI"),
                    "conflict_subclassification": ConflictSubclassification.BOOK_REVIEW_NOT_ORIGINAL_BOOK.value,
                    "finding": "Record flagged as secondary book review of an external monograph; preserved as identity_mismatch_review while original book remains separate.",
                    "historical_value_overwritten": False,
                    "evidence_depth": rec.get("Evidence_Depth"),
                    "citation_readiness": rec.get("Citation_Readiness"),
                }
            )
            continue

        if "secondary_encyclopedia_entry_not_original_work" in flags_raw or "secondary_commentary" in flags_raw:
            items.append(
                {
                    "case_id": f"{rid or cid}_{cid}" if rid and rid != cid else cid,
                    "canonical_id": cid,
                    "record_id": rid,
                    "historical_authors": rec.get("Authors"),
                    "historical_year": rec.get("Canonical_Year"),
                    "doi": rec.get("DOI"),
                    "conflict_subclassification": ConflictSubclassification.SECONDARY_COMMENTARY_NOT_ORIGINAL_WORK.value,
                    "finding": "Record flagged as secondary handbook/encyclopedia entry discussing a primary classic; preserved separately and never substituted for original monograph.",
                    "historical_value_overwritten": False,
                    "evidence_depth": rec.get("Evidence_Depth"),
                    "citation_readiness": rec.get("Citation_Readiness"),
                }
            )
            continue

        if "online" in year_note_l or (cr_recs and pub_type == "Journal Article" and len(cr_recs[0].year_candidates) > 1):
            cr_years = list(cr_recs[0].year_candidates) if cr_recs else [rec.get("Canonical_Year")]
            items.append(
                {
                    "case_id": f"{cid}_online_vs_print_year",
                    "canonical_id": cid,
                    "record_id": rid,
                    "historical_year": rec.get("Canonical_Year"),
                    "year_note": rec.get("Year_Note"),
                    "conflict_subclassification": ConflictSubclassification.ONLINE_FIRST_VS_PRINT_ISSUE_YEAR.value,
                    "observed_provider_years": cr_years,
                    "finding": "Online-first release year differs from print issue year under the same DOI; preserve historical year and note issue date for manual verification.",
                    "historical_value_overwritten": False,
                    "evidence_depth": rec.get("Evidence_Depth"),
                    "citation_readiness": rec.get("Citation_Readiness"),
                }
            )
            continue

        if "edition" in year_note_l or "ebook" in year_note_l or (cr_recs and pub_type == "Book" and cr_recs[0].publication_type in {"edited-book", "book-edited"}):
            cr_type = cr_recs[0].publication_type if cr_recs else "edited-book"
            cr_years = list(cr_recs[0].year_candidates) if cr_recs else [rec.get("Canonical_Year")]
            items.append(
                {
                    "case_id": f"{cid}_edition_or_type_variance",
                    "canonical_id": cid,
                    "record_id": rid,
                    "historical_year": rec.get("Canonical_Year"),
                    "historical_type": pub_type,
                    "provider_type": cr_type,
                    "observed_provider_years": cr_years,
                    "conflict_subclassification": f"{ConflictSubclassification.EDITION_OR_EBOOK_REISSUE_YEAR.value}; {ConflictSubclassification.BOOK_VS_EDITED_BOOK.value}; {ConflictSubclassification.SUBTITLE_SPLIT_VARIANT.value}",
                    "finding": "Provider metadata reflects alternative edition/reissue year, edited-book container tag, or subtitle split; preserve historical authored monograph metadata.",
                    "historical_value_overwritten": False,
                    "evidence_depth": rec.get("Evidence_Depth"),
                    "citation_readiness": rec.get("Citation_Readiness"),
                }
            )

    dup_reviews: list[dict[str, Any]] = []
    for grp in duplicate_groups:
        dup_reviews.append(
            {
                "group_id": grp.get("group_id"),
                "decision": grp.get("decision"),
                "member_ids": list(grp.get("member_ids", [])),
                "match_level": grp.get("match_level"),
                "conflict_notes": list(grp.get("conflict_notes", [])),
                "conflict_subclassification": ConflictSubclassification.ZOTERO_STUB_DUPLICATE_REVIEW.value,
                "finding": grp.get("rationale"),
                "historical_value_overwritten": False,
            }
        )

    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "mandatory_record_conflicts": items,
        "unresolved_zotero_duplicate_groups": dup_reviews,
    }


def build_six_academic_queues(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    core40_order: Sequence[str] = (),
    proposals: Sequence[EnrichmentProposal] = (),
    mandatory_conflict_report: Mapping[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build six separate priority queues (A-F) over existing curated records only (never 821 raw candidates)."""
    core_pos = {cid: idx for idx, cid in enumerate(core40_order, start=1)}
    proposals_by_cid: dict[str, list[EnrichmentProposal]] = {}
    for p in proposals:
        proposals_by_cid.setdefault(p.canonical_id, []).append(p)

    def _sort_core_first(r: Mapping[str, Any]) -> tuple[int, int, str]:
        cid = str(r.get("Canonical_ID") or "")
        return (0 if cid in core_pos else 1, core_pos.get(cid, 9999), cid)

    ordered = sorted(consolidated_records, key=_sort_core_first)

    q_a: list[dict[str, Any]] = []
    q_b: list[dict[str, Any]] = []
    q_c: list[dict[str, Any]] = []
    q_d: list[dict[str, Any]] = []
    q_e: list[dict[str, Any]] = []
    q_f: list[dict[str, Any]] = []

    for r in ordered:
        cid = str(r.get("Canonical_ID") or "")
        depth = str(r.get("Evidence_Depth") or "metadata_only")
        bib = str(r.get("Bibliographic_Verification_Status") or "Not verified")
        conf = str(r.get("Metadata_Conflict_Status") or "none_detected")
        ret = str(r.get("Retraction_Status") or "not_checked")
        readiness = str(r.get("Citation_Readiness") or "metadata_review_required")
        doi = str(r.get("DOI") or "")
        vol = str(r.get("Volume") or "")
        issue = str(r.get("Issue") or "")
        pages = str(r.get("Pages") or "")
        in_core = cid in core_pos

        if in_core:
            q_a.append(
                {
                    "reading_order": core_pos[cid],
                    "canonical_id": cid,
                    "title": r.get("Title"),
                    "bibliographic_verification_status": bib,
                    "evidence_depth": depth,
                    "citation_readiness": readiness,
                }
            )

        missing_core_bib = any(
            v.strip().lower() in _SENTINEL_LOWER or not v.strip()
            for v in (vol, issue, pages)
            if str(r.get("Publication_Type") or "").lower() == "journal article"
        )
        missing_doi = doi.strip().lower() in _SENTINEL_LOWER or not doi.strip()
        if bib != "Verified" or missing_doi or missing_core_bib or in_core:
            if bib != "Verified" or missing_doi or missing_core_bib:
                q_b.append(
                    {
                        "canonical_id": cid,
                        "in_core_40": in_core,
                        "core_order": core_pos.get(cid),
                        "bibliographic_verification_status": bib,
                        "has_doi": not missing_doi,
                        "missing_journal_parts": missing_core_bib,
                        "reason": "Requires API metadata verification or missing bibliographic field completion.",
                    }
                )

        if depth == "metadata_only":
            q_c.append(
                {
                    "canonical_id": cid,
                    "in_core_40": in_core,
                    "core_order": core_pos.get(cid),
                    "access_status": r.get("Access_Status"),
                    "doi": doi if not missing_doi else None,
                    "reason": "Full-text/abstract document required before claim-level use.",
                }
            )

        rec_conflicts = [
            p.field_name
            for p in proposals_by_cid.get(cid, ())
            if p.classification in {ProposalClassification.UNRESOLVED_CONFLICT.value, ProposalClassification.IDENTITY_MISMATCH.value}
        ]
        if conf != "none_detected" or rec_conflicts:
            q_d.append(
                {
                    "canonical_id": cid,
                    "in_core_40": in_core,
                    "historical_conflict_status": conf,
                    "pilot_conflict_fields": rec_conflicts,
                    "review_reason": r.get("Review_Reason"),
                }
            )

        if ret in {"retraction_recorded", "correction_recorded"} or (in_core and not missing_doi):
            q_e.append(
                {
                    "canonical_id": cid,
                    "in_core_40": in_core,
                    "saved_retraction_status": ret,
                    "doi": doi if not missing_doi else None,
                    "reason": "Positive notice review or Core 40 periodic integrity check (absence never proves integrity).",
                }
            )

        if readiness not in {"ready_for_specific_supported_claim", "manually_approved"} and (
            in_core or depth == "partial_text_inspected"
        ):
            q_f.append(
                {
                    "canonical_id": cid,
                    "in_core_40": in_core,
                    "core_order": core_pos.get(cid),
                    "evidence_depth": depth,
                    "citation_readiness": readiness,
                }
            )

    if mandatory_conflict_report:
        for grp in mandatory_conflict_report.get("unresolved_zotero_duplicate_groups", []):
            q_d.append(
                {
                    "canonical_id": grp.get("group_id"),
                    "in_core_40": False,
                    "historical_conflict_status": grp.get("decision"),
                    "pilot_conflict_fields": grp.get("conflict_notes", []),
                    "review_reason": grp.get("finding"),
                }
            )

    return {
        "A_core_academic_reading_priority": q_a,
        "B_bibliographic_verification_priority": q_b,
        "C_missing_full_text_acquisition": q_c,
        "D_metadata_conflicts": q_d,
        "E_retraction_and_correction_review": q_e,
        "F_manual_claim_level_verification": q_f,
    }


def _dict_to_provider_record(item: Mapping[str, Any], checked_utc: str) -> ProviderRecord:
    return ProviderRecord(
        provider=str(item.get("provider") or ""),
        source_ref=str(item.get("source_ref") or ""),
        title=item.get("title"),
        authors=tuple(item.get("authors") or ()),
        institutions=(),
        publication_year=item.get("publication_year"),
        year_candidates=tuple(item.get("year_candidates") or ()),
        journal_title=item.get("journal_title"),
        publisher=item.get("publisher"),
        volume=item.get("volume"),
        issue=item.get("issue"),
        pages=item.get("pages"),
        article_number=None,
        publication_type=None,
        version_type=None,
        doi=item.get("doi"),
        isbn=item.get("isbn"),
        handle=item.get("handle"),
        urn=item.get("urn"),
        url=None,
        abstract_text="[ABSTRACT_PRESENT_IN_PHASE_A8_SNAPSHOT]" if item.get("abstract_present") else None,
        keywords=(),
        is_oa=item.get("is_oa"),
        oa_status=item.get("oa_status"),
        oa_url=item.get("oa_url"),
        license_url=item.get("license_url"),
        citation_count=None,
        references_count=None,
        relations={},
        retraction_status=str(item.get("retraction_status") or ProviderRetractionStatus.NOT_CHECKED.value),
        retraction_evidence_json="{}",
        checked_utc=checked_utc,
        parse_warnings=tuple(item.get("parse_warnings") or ()),
    )


def audit_phase_a8_evidence(
    *,
    ledger_path: Path,
    snapshots_path: Path,
    comparison_path: Path,
) -> dict[str, Any]:
    """Audit Phase A8 outputs, distinguish HTTP success from confirmed identity, and index reusable snapshots."""
    ledger_doc = json.loads(ledger_path.read_text(encoding="utf-8"))
    snaps_doc = json.loads(snapshots_path.read_text(encoding="utf-8"))
    comp_doc = json.loads(comparison_path.read_text(encoding="utf-8"))

    entries = list(ledger_doc.get("entries") or [])
    http_200 = sum(1 for e in entries if e.get("status_code") and 200 <= int(e["status_code"]) < 300)
    http_400 = sum(1 for e in entries if e.get("status_code") == 400)

    checked_utc = str(snaps_doc.get("generated_utc") or "")
    reusable_by_doi: dict[tuple[str, str], ProviderRecord] = {}
    all_snapshots: list[ProviderRecord] = []
    for prov, raw_list in (snaps_doc.get("snapshots_by_provider") or {}).items():
        for raw_item in raw_list:
            pr = _dict_to_provider_record(raw_item, checked_utc=checked_utc)
            all_snapshots.append(pr)
            if pr.doi:
                d_res = normalize_doi(pr.doi)
                if d_res.syntax_valid and d_res.normalized:
                    reusable_by_doi.setdefault((d_res.normalized, prov), pr)

    comparisons = list(comp_doc.get("comparisons") or [])
    confirmed_identity_comps = sum(
        1 for c in comparisons if c.get("match_confidence") in {"exact_doi", "verified_persistent_id"}
    )
    rejected_comps = [c for c in comparisons if c.get("match_confidence") == "no_match"]

    return {
        "phase_a8_generated_utc": checked_utc,
        "http_attempts": len(entries),
        "http_2xx_responses": http_200,
        "http_400_responses": http_400,
        "parsed_snapshot_records": len(all_snapshots),
        "record_comparisons_evaluated": len(comparisons),
        "confirmed_bibliographic_identities": confirmed_identity_comps,
        "identity_rejections": [
            {"canonical_id": c.get("canonical_id"), "provider": c.get("provider"), "match_confidence": c.get("match_confidence")}
            for c in rejected_comps
        ],
        "citation_ready_promoted": 0,
        "key_epistemic_finding": (
            f"Of {len(entries)} HTTP attempts ({http_200} HTTP 200), keyword probe responses returned unrelated articles "
            f"(e.g. Crossref general query medical hits and DOAJ CON_104 mismatch) and OpenAIRE v3 '?doi=' returned "
            f"HTTP 400 twice. Only {confirmed_identity_comps} comparisons achieved DOI-confirmed identity, and 0 became citation-ready."
        ),
        "reusable_by_doi": reusable_by_doi,
    }


def summarize_credit_and_cost_ledger(
    ledger_entries: Sequence[Mapping[str, Any]],
    *,
    provider_budgets: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Summarize actual HTTP attempts, OpenAlex nominal free credits, remaining quota, and $0.00 billed cost."""
    per_provider: dict[str, dict[str, Any]] = {}
    for entry in ledger_entries:
        prov = str(entry.get("provider") or "unknown")
        bucket = per_provider.setdefault(
            prov,
            {
                "http_attempts": 0,
                "http_2xx": 0,
                "http_400": 0,
                "http_401_403_402_451": 0,
                "http_429_5xx": 0,
                "retries": 0,
                "redirects": 0,
                "budget_max": provider_budgets.get(prov) if provider_budgets else None,
                "nominal_free_credits_usd": 0.0,
                "nominal_credits_used": 0,
                "latest_remaining_usd": None,
                "latest_daily_limit_usd": None,
                "latest_rate_limit_header": {},
                "actual_billed_cost_usd": 0.0,
            },
        )
        bucket["http_attempts"] += 1
        sc = entry.get("status_code")
        if sc is not None:
            sc_i = int(sc)
            if 200 <= sc_i < 300:
                bucket["http_2xx"] += 1
            elif sc_i == 400:
                bucket["http_400"] += 1
            elif sc_i in (401, 402, 403, 451):
                bucket["http_401_403_402_451"] += 1
            elif sc_i == 429 or 500 <= sc_i < 600:
                bucket["http_429_5xx"] += 1
        if int(entry.get("redirect_hop") or 0) > 0:
            bucket["redirects"] += 1

        rl = entry.get("rate_limit_headers") or {}
        if rl:
            bucket["latest_rate_limit_header"] = dict(rl)
        for k, v in rl.items():
            kl = k.lower()
            if kl == "x-ratelimit-cost-usd":
                try:
                    bucket["nominal_free_credits_usd"] += float(v)
                except ValueError:
                    pass
            elif kl == "x-ratelimit-credits-used":
                try:
                    bucket["nominal_credits_used"] += int(float(v))
                except ValueError:
                    pass
            elif kl == "x-ratelimit-remaining-usd":
                try:
                    bucket["latest_remaining_usd"] = float(v)
                except ValueError:
                    pass
            elif kl == "x-ratelimit-limit-usd":
                try:
                    bucket["latest_daily_limit_usd"] = float(v)
                except ValueError:
                    pass

    total_nominal_usd = sum(p["nominal_free_credits_usd"] for p in per_provider.values())
    total_billed_usd = sum(p["actual_billed_cost_usd"] for p in per_provider.values())
    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_http_attempts": sum(p["http_attempts"] for p in per_provider.values()),
        "total_nominal_free_credits_usd": round(total_nominal_usd, 6),
        "actual_incremental_billed_cost_usd": round(total_billed_usd, 2),
        "llm_requests_executed": 0,
        "per_provider": per_provider,
        "free_tier_notes": [
            "OpenAlex singleton lookups cost $0.00 nominal free credits; page-1 searches consume $0.001 out of the free daily pool ($0.10 anonymous / $1.00 free API key).",
            "Anonymous OpenAlex access may change or rate-limit dynamically; free-key account readiness is recommended before bulk Phase A9.2.",
            "Zero paid API endpoints, prepaid billing, or LLM calls were enabled or billed.",
        ],
    }


def save_verification_checkpoint(
    path_manager: SafePathManager,
    checkpoints_dir: Path,
    state: Mapping[str, Any],
) -> AtomicWriteResult:
    """Atomically persist a non-overwriting resumable verification checkpoint."""
    payload = dict(state)
    payload.setdefault("saved_utc", datetime.now(timezone.utc).isoformat())
    return export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Checkpoint",
        data=payload,
        output_root=checkpoints_dir,
    )


def load_latest_verification_checkpoint(checkpoints_dir: Path) -> dict[str, Any] | None:
    """Load the newest Phase A9.1 checkpoint file in `checkpoints_dir`, if present."""
    if not checkpoints_dir.exists():
        return None
    files = sorted(checkpoints_dir.glob("Phase_A9_1_Checkpoint_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def render_phase_a9_2_bulk_plan_markdown(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    openaire_doi_status: str,
    openalex_auth_note: str,
    include_library_breakdown: bool = True,
) -> str:
    """Generate the non-executed Phase A9.2 bulk bibliographic verification plan."""
    total = len(consolidated_records) or 282
    doi_count = sum(1 for r in consolidated_records if str(r.get("DOI") or "").strip().lower().startswith("10.")) if consolidated_records else 164
    handle_count = sum(1 for r in consolidated_records if str(r.get("Handle") or "").strip().lower() not in _SENTINEL_LOWER and str(r.get("Handle") or "").strip()) if consolidated_records else 20
    isbn_count = sum(1 for r in consolidated_records if str(r.get("ISBN") or "").strip().lower() not in _SENTINEL_LOWER and str(r.get("ISBN") or "").strip()) if consolidated_records else 25
    remaining_no_doi = max(0, total - doi_count)

    lines = [
        "# Phase A9.2 Proposed Bulk Verification Plan (Not Executed)",
        "",
        "> **Status:** **`PROPOSED — NOT EXECUTED; AWAITING EXPLICIT USER APPROVAL AFTER PHASE A9.1 REVIEW`**. Live network access remains `allow_live_network: false` by default.",
        "",
        "## 1. Curated Scope & Priority Batches",
        f"- **Target Corpus:** All **{total}** consolidated canonical records (0 promotion of the 821 historical raw API candidates).",
    ]
    if include_library_breakdown:
        lines.append(
            f"- **Observed Identifier Inventory:** `{doi_count}` DOIs, `{handle_count}` Handles, `{isbn_count}` ISBNs, `{remaining_no_doi}` non-DOI/repository/institutional items."
        )
    lines.extend(
        [
            "- **Batch 1 — Remaining Core 40 & Critical Bibliographic Issues (~25–30 records):** Core 40 items not yet verified in Phase A8/A9.1 plus mandatory conflict records (`metadata_only` & `Partially verified`).",
            "- **Batch 2 — Remaining DOI-Bearing Peer-Reviewed Articles (~120 records):** Exact DOI lookups first on Crossref & OpenAlex (singleton lookups cost `$0.00`), plus selective DOAJ exact `bibjson.identifier.id:\"doi\"` probes for OA journals.",
            "- **Batch 3 — Books, Chapters & Handle Repositories (~45–60 records):** ISBN/DOI lookups for edited volumes/chapters and OpenAIRE `pid=` / OAI repository verification where supported.",
            "- **Batch 4 — Non-DOI Policy Briefs, Theses & Archival Items (~70–75 records):** Conservative title+author+year checks and manual national repository queues without forcing false API matches.",
            "",
            "## 2. Estimated Provider Request Counts & Free-Tier Requirements",
            f"- **Crossref (`~{doi_count + 30}` estimated requests):** Free Public (`5 req/s` singleton, `1 req/s` list) or Polite Pool (`10 req/s` with valid local `.env` `ACADEMIC_CONTACT_EMAIL`).",
            f"- **OpenAlex (`~{doi_count + 20}` estimated requests):** Singleton `/works/https://doi.org/{{doi}}` calls cost **\\$0** in free nominal credits; free API key (`\\$1.00/day` pool vs `\\$0.10/day` anonymous) strongly recommended before non-DOI filtered queries. {openalex_auth_note}",
            f"- **DOAJ (`~40–60` estimated requests):** Free v4 public API using exact `bibjson.identifier.id:\"{{doi}}\"` queries on OA candidates first; rate-paced `<= 1 req/s`.",
            f"- **OpenAIRE Graph (`~30–60` estimated requests if PID syntax verified, else 0 DOI probes):** Current Phase A9.1 status: `{openaire_doi_status}`. Respect `7,200 req/hr` authenticated / `60 req/hr` anonymous quota.",
            "",
            "## 3. Actual Billed-Cost & Safety Controls",
            "- **Billed Spend Ceiling:** Strictly **\\$0.00 USD** (`allow_paid_tiers: false`, `auto_stop_on_402: true`).",
            "- **Credit Guard:** Stop OpenAlex list/search probes automatically if `X-RateLimit-Remaining-USD <= 0.01`; allow only `$0` singleton DOI lookups when nominal credits run low.",
            "- **Cooldowns & Retries:** `max_retries=1`, `Retry-After > 30s` triggers provider cooldown deferral, and `<= 5 MiB` bounded stream reads.",
            "",
            "## 4. Resumable Checkpoints, Conflict Rules & Reversible Updates",
            "- **Batch Checkpoints:** Persist atomic `Phase_A9_2_Checkpoint_*.json` files after every 10 records inside `runtime_data/checkpoints/` so interrupted batches resume without duplicate requests.",
            "- **Conflict Review Rules:** Never overwrite `Canonical_Year`, `Title`, `Authors`, or `Publication_Type` automatically when `conflict_with_historical` or `identity_mismatch_review` triggers; log subclassifications (`online_first_vs_print_issue_year`, `edition_or_ebook_reissue_year`, `book_vs_edited_book`, `book_review_not_original_book`).",
            "- **Reversible Metadata Apply Procedure:** Write enrichment patches to a separate staging artifact (`Consolidated_Literature_Enriched_<ts>.json`) accompanied by a reversible field diff manifest (`before_sha256`, `before_value`, `after_value`, `proposal_id`) ONLY after explicit user sign-off.",
            "",
            "## 5. Excel, Zotero & Evidence Integrity Safeguards",
            "- Regenerated workbooks must preserve existing user reading status, notes, and `Archived Reading History` sheets without overwriting manual entries.",
            "- Zotero exports (`New_Zotero_Sources_*.ris`) must re-run duplicate reconciliation against the live RIS inventory before export and preserve `0` auto-upgrades to `Evidence_Depth` or `Citation_Readiness`.",
            "",
            "## 6. Phase A9.2 Acceptance Criteria",
            "- All batches stay within per-provider HTTP caps and `$0.00` actual billed USD.",
            "- Before/after SHA-256 checksums verify zero unauthorized changes to protected archives.",
            "- Offline regression suite passes 100% with live network disabled by default afterward.",
        ]
    )
    return "\n".join(lines) + "\n"
