"""Conservative claim-dependent citation readiness and priority reading queue assignment."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from academic_pipeline.evidence import BibliographicVerificationStatus, EvidenceDepth
from academic_pipeline.schema_v2 import (
    CitationReadiness,
    MetadataConflictStatus,
    ReadingPriority,
    ReadingStatus,
)


def evaluate_citation_readiness(
    *,
    bibliographic_status: BibliographicVerificationStatus,
    evidence_depth: EvidenceDepth,
    conflict_status: MetadataConflictStatus,
    flagged_in_matrix_or_gaps: bool = False,
    register_join_mismatch: bool = False,
    has_claim_level_full_text_verification: bool = False,
    manually_approved: bool = False,
    retraction_or_correction_recorded: bool = False,
) -> tuple[CitationReadiness, str]:
    """Determine claim-dependent citation readiness; DOIs, OA PDFs, and publisher pages never auto-approve."""
    if manually_approved:
        return (
            CitationReadiness.MANUALLY_APPROVED,
            "Explicit researcher approval recorded after manual source inspection.",
        )

    if retraction_or_correction_recorded:
        return (
            CitationReadiness.METADATA_REVIEW_REQUIRED,
            "A retraction or correction notice is recorded for this work; review the notice before any citation.",
        )

    if conflict_status == MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW or register_join_mismatch:
        return (
            CitationReadiness.METADATA_REVIEW_REQUIRED,
            "Record identity mismatch or bibliographic reconciliation issue requires review before any citation.",
        )

    if evidence_depth in {EvidenceDepth.METADATA_ONLY, EvidenceDepth.EVIDENCE_UNKNOWN}:
        if bibliographic_status == BibliographicVerificationStatus.VERIFIED:
            return (
                CitationReadiness.BIBLIOGRAPHICALLY_VERIFIED_CONTENT_PENDING,
                "Bibliographic metadata is verified, but abstract/full-text content is not yet documented; unsuitable for factual or analytical claims.",
            )
        return (
            CitationReadiness.METADATA_REVIEW_REQUIRED,
            "Insufficient bibliographic and content evidence; requires metadata and text verification before citation.",
        )

    has_other_conflict = conflict_status != MetadataConflictStatus.NONE_DETECTED
    if evidence_depth == EvidenceDepth.ABSTRACT_INSPECTED:
        if flagged_in_matrix_or_gaps or has_other_conflict:
            return (
                CitationReadiness.CLAIM_LEVEL_REVIEW_REQUIRED,
                "Only abstract is documented and record has metadata conflicts or flagged analytical claims; verify exact claims against full text.",
            )
        return (
            CitationReadiness.ABSTRACT_BASED_LIMITED_USE,
            "Only abstract-level evidence is documented; usable only for general scope description, not detailed empirical findings.",
        )

    if evidence_depth == EvidenceDepth.PARTIAL_TEXT_INSPECTED:
        if flagged_in_matrix_or_gaps or has_other_conflict:
            return (
                CitationReadiness.CLAIM_LEVEL_REVIEW_REQUIRED,
                "Partial text notes exist, but metadata variance or flagged analytical claims require claim-level review.",
            )
        return (
            CitationReadiness.PARTIAL_TEXT_SUPPORTED,
            "Partial-text inspection is documented; individual claims remain restricted to inspected sections until full text is verified.",
        )

    # FULL_TEXT_INSPECTED branch
    if has_claim_level_full_text_verification and not has_other_conflict and not flagged_in_matrix_or_gaps:
        return (
            CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM,
            "Full text is documented and claim-level verification passed for specific supported assertions.",
        )

    return (
        CitationReadiness.CLAIM_LEVEL_REVIEW_REQUIRED,
        "Full text is marked inspected, but individual claim-level linkage or conflict resolution is still pending.",
    )


def map_reading_status(evidence_depth: EvidenceDepth) -> ReadingStatus:
    mapping = {
        EvidenceDepth.METADATA_ONLY: ReadingStatus.NOT_DOCUMENTED,
        EvidenceDepth.EVIDENCE_UNKNOWN: ReadingStatus.NOT_DOCUMENTED,
        EvidenceDepth.ABSTRACT_INSPECTED: ReadingStatus.ABSTRACT_ONLY_DOCUMENTED,
        EvidenceDepth.PARTIAL_TEXT_INSPECTED: ReadingStatus.PARTIAL_TEXT_DOCUMENTED,
        EvidenceDepth.FULL_TEXT_INSPECTED: ReadingStatus.FULL_TEXT_DOCUMENTED,
    }
    return mapping[evidence_depth]


def assign_reading_priority(
    *,
    record: Mapping[str, Any],
    in_high_risk_matrix: bool,
    in_confirmed_gap_flag: bool,
) -> tuple[ReadingPriority, list[str]]:
    """Assign priority level and explicit reasons using thesis themes and verification gaps."""
    reasons: list[str] = []
    depth = str(record.get("Evidence_Depth", ""))
    conflict = str(record.get("Metadata_Conflict_Status", ""))
    relevance_rating = str(record.get("Relevance_Rating", "")).strip().upper()
    combined = " ".join(
        str(record.get(k, "")).lower()
        for k in ("Geographic_Focus", "Research_Theme", "Theoretical_Framework", "Research_Method", "Thesis_Relevance")
    )

    if depth in {EvidenceDepth.METADATA_ONLY.value, EvidenceDepth.EVIDENCE_UNKNOWN.value}:
        reasons.append("metadata_only_needs_content_verification")
    if in_high_risk_matrix:
        reasons.append("high_risk_literature_matrix_row")
    if in_confirmed_gap_flag:
        reasons.append("confirmed_research_gaps_flag")
    if conflict == MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value:
        reasons.append("bibliographic_identity_mismatch_review")

    if reasons:
        return ReadingPriority.P1_CRITICAL, reasons

    if ("estonia" in combined and "latvia" in combined) or relevance_rating == "A":
        reasons.append("core_estonia_latvia_comparative_or_grade_a")
    if any(k in combined for k in ("securit", "identity", "güvenlik", "kimlik")):
        reasons.append("securitization_and_identity_theory")
    if any(k in combined for k in ("language", "education", "citizenship", "minority", "dil", "eğitim", "vatandaşlık", "azınlık")):
        reasons.append("language_education_citizenship_minority_policy")
    if any(k in combined for k in ("process tracing", "comparative", "qualitative", "karşılaştırmalı", "nitel", "historical institutionalism")):
        reasons.append("qualitative_comparative_methodology")

    if reasons and depth == EvidenceDepth.ABSTRACT_INSPECTED.value:
        return ReadingPriority.P2_HIGH, reasons

    if relevance_rating == "B" or depth == EvidenceDepth.ABSTRACT_INSPECTED.value:
        if not reasons:
            reasons.append("abstract_inspected_contextual_review")
        return ReadingPriority.P3_MEDIUM, reasons

    if not reasons:
        reasons.append("partial_text_supported_standard_follow_up")
    return ReadingPriority.P4_STANDARD, reasons


def sort_priority_queue(queue_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rank = {
        ReadingPriority.P1_CRITICAL.value: 0,
        ReadingPriority.P2_HIGH.value: 1,
        ReadingPriority.P3_MEDIUM.value: 2,
        ReadingPriority.P4_STANDARD.value: 3,
    }
    return [
        dict(item)
        for item in sorted(
            queue_rows,
            key=lambda r: (
                rank.get(str(r.get("Reading_Priority")), 9),
                -len(r.get("Queue_Reasons", [])),
                str(r.get("Record_ID", "")),
            ),
        )
    ]
