"""Separate bibliographic verification, access, evidence depth, and provenance models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class BibliographicVerificationStatus(str, Enum):
    VERIFIED = "Verified"
    PARTIALLY_VERIFIED = "Partially verified"
    NOT_VERIFIED = "Not verified"


class AccessStatus(str, Enum):
    OPEN_ACCESS_FULL_TEXT = "Open Access - Full Text"
    OPEN_ACCESS_METADATA_DOI = "Open Access Metadata / DOI"
    OPEN_ACCESS_METADATA_REPO = "Open Access Metadata / Repository Link"
    ABSTRACT_ONLY_PAYWALLED = "Abstract Only / Paywalled"
    METADATA_ONLY = "Metadata Only"
    BIBLIOGRAPHIC_ONLY = "Bibliographic Record Only"


class EvidenceDepth(str, Enum):
    METADATA_ONLY = "metadata_only"
    ABSTRACT_INSPECTED = "abstract_inspected"
    PARTIAL_TEXT_INSPECTED = "partial_text_inspected"
    FULL_TEXT_INSPECTED = "full_text_inspected"
    EVIDENCE_UNKNOWN = "evidence_unknown"


class ClaimProvenance(str, Enum):
    SOURCE_SUPPORTED = "source_supported"
    PARTIALLY_SUPPORTED = "partially_supported"
    AI_UNVERIFIED = "ai_unverified"
    PROVENANCE_UNKNOWN = "provenance_unknown"


@dataclass(frozen=True)
class EvidenceAssessment:
    bibliographic_status: BibliographicVerificationStatus
    access_status: AccessStatus
    evidence_depth: EvidenceDepth
    claim_provenance: ClaimProvenance
    requires_review: bool
    rationale: str


def assess_evidence(
    *,
    bibliographic_status: BibliographicVerificationStatus,
    access_status: AccessStatus,
    has_abstract_evidence: bool,
    has_partial_text_evidence: bool = False,
    has_documented_full_text_reading: bool = False,
    summary_present: bool = False,
    evidence_record_missing: bool = False,
    claim_origin_confirmed_ai: bool | None = None,
) -> EvidenceAssessment:
    """Conservatively classify evidence depth and claim provenance without optimistic upgrades.

    Note: Access availability (e.g. an open-access PDF URL) never upgrades EvidenceDepth
    to full_text_inspected unless documentary evidence confirms the full text was inspected.
    """
    if evidence_record_missing:
        return EvidenceAssessment(
            bibliographic_status=bibliographic_status,
            access_status=access_status,
            evidence_depth=EvidenceDepth.EVIDENCE_UNKNOWN,
            claim_provenance=ClaimProvenance.PROVENANCE_UNKNOWN,
            requires_review=True,
            rationale="No documentary evidence log found to substantiate reading depth or claim provenance.",
        )

    if has_documented_full_text_reading:
        depth = EvidenceDepth.FULL_TEXT_INSPECTED
        provenance = ClaimProvenance.SOURCE_SUPPORTED
        requires_review = False
        rationale = "Full-text inspection is explicitly documented in saved research artifacts."
    elif has_partial_text_evidence:
        depth = EvidenceDepth.PARTIAL_TEXT_INSPECTED
        provenance = ClaimProvenance.PARTIALLY_SUPPORTED
        requires_review = False
        rationale = "Partial text or multi-section landing content documented; full-text completion not claimed."
    elif has_abstract_evidence:
        depth = EvidenceDepth.ABSTRACT_INSPECTED
        provenance = ClaimProvenance.PARTIALLY_SUPPORTED if summary_present else ClaimProvenance.PROVENANCE_UNKNOWN
        requires_review = True
        rationale = "Only abstract and metadata documented; analytical claims require full-text review before final citation."
    else:
        depth = EvidenceDepth.METADATA_ONLY
        if not summary_present or claim_origin_confirmed_ai is False:
            provenance = ClaimProvenance.PROVENANCE_UNKNOWN
            rationale = (
                "Metadata-only record without abstract or full-text evidence; claim origin cannot be "
                "established (missing historical evidence does not prove the source was unread)."
            )
        else:
            provenance = ClaimProvenance.AI_UNVERIFIED
            rationale = "Metadata-only record without abstract or full-text evidence; analytical summary cannot be treated as source-supported."
        requires_review = True

    return EvidenceAssessment(
        bibliographic_status=bibliographic_status,
        access_status=access_status,
        evidence_depth=depth,
        claim_provenance=provenance,
        requires_review=requires_review,
        rationale=rationale,
    )


def is_metadata_only_review_required(assessment: EvidenceAssessment) -> bool:
    """Return True when evidence depth or review flags prohibit treating a record as verified evidence."""
    return assessment.requires_review or assessment.evidence_depth in {
        EvidenceDepth.METADATA_ONLY,
        EvidenceDepth.EVIDENCE_UNKNOWN,
    }
