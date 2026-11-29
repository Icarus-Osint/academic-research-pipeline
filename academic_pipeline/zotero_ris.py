"""Reusable pure-stdlib Zotero RIS parser and v2.0 schema mapper."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from academic_pipeline.enrichment import map_iso_language
from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    ClaimProvenance,
    EvidenceDepth,
)
from academic_pipeline.http_client import redact_sensitive_text
from academic_pipeline.identifiers import (
    IdentifierKind,
    normalize_doi,
    normalize_handle,
    normalize_isbn,
    normalize_multilingual_title,
    normalize_url,
)
from academic_pipeline.schema_v2 import (
    SCHEMA_VERSION_V2,
    CitationReadiness,
    FieldSentinel,
    MetadataConflictStatus,
    ReadingPriority,
    ReadingStatus,
    RetractionStatus,
    VersionType,
    compute_stable_fingerprint,
    validate_v2_record,
)

_RIS_TAG_RE = re.compile(r"^([A-Z0-9]{2})  - ?(.*)$")
_ISSN_RE = re.compile(r"^\d{4}-\d{3}[\dXx]$")
_YEAR_RE = re.compile(r"\b(18\d{2}|19\d{2}|20\d{2})\b")

_TY_MAP = {
    "JOUR": "Journal Article",
    "BOOK": "Book",
    "CHAP": "Book Chapter",
    "THES": "PhD Thesis",
    "RPRT": "Think Tank Report",
    "ELEC": "Electronic Resource",
    "CONF": "Conference Paper",
    "GEN": "Report / Working Paper",
    "MGZN": "Magazine Article",
    "NEWS": "Newspaper Article",
    "ICOMM": "Web Resource",
}


@dataclass(frozen=True)
class RisRecord:
    record_index: int
    start_line: int
    end_line: int
    ris_type: str
    title: str
    authors: tuple[str, ...]
    editors: tuple[str, ...]
    journal_or_secondary_title: str | None
    short_title: str | None
    publisher: str | None
    publication_year: str | None
    date_raw: str | None
    doi: str | None
    isbns: tuple[str, ...]
    issns: tuple[str, ...]
    url: str | None
    volume: str | None
    issue: str | None
    start_page: str | None
    end_page: str | None
    abstract: str | None
    keywords: tuple[str, ...]
    language: str | None
    database_provider: str | None
    zotero_item_key_raw: str | None
    sanitized_attachments: tuple[str, ...]
    raw_fields_safe: dict[str, tuple[str, ...]]
    parse_warnings: tuple[str, ...]


@dataclass(frozen=True)
class RejectedRisBlock:
    start_line: int
    end_line: int
    reason: str
    raw_preview: str


@dataclass(frozen=True)
class RisParseResult:
    source_ref: str
    records: tuple[RisRecord, ...]
    rejected_blocks: tuple[RejectedRisBlock, ...]
    multiline_continuations: int
    ty_distribution: dict[str, int]


def sanitize_attachment_reference(raw_value: str) -> str:
    """Anonymize local attachment filesystem paths so private user directories never leak."""
    cleaned = " ".join((raw_value or "").split()).strip()
    if not cleaned:
        return FieldSentinel.UNAVAILABLE.value
    lowered = cleaned.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        url_res = normalize_url(cleaned)
        safe = url_res.normalized if (url_res.syntax_valid and url_res.normalized) else cleaned
        return f"external_link:{redact_sensitive_text(safe)}"
    tail = cleaned.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    ext = Path(tail).suffix.lstrip(".").lower() or "file"
    if not ext.isalnum():
        ext = "file"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:10]
    return f"local_attachment_ref:{ext}_{digest}"


def _build_ris_record(
    tags: list[tuple[str, str]],
    *,
    record_index: int,
    start_line: int,
    end_line: int,
) -> tuple[RisRecord | None, RejectedRisBlock | None]:
    by_tag: dict[str, list[str]] = defaultdict(list)
    for t, v in tags:
        cleaned = v.strip()
        if cleaned:
            by_tag[t].append(cleaned)

    ris_type = (by_tag.get("TY") or [""])[0].strip().upper()
    if not ris_type:
        return None, RejectedRisBlock(
            start_line=start_line,
            end_line=end_line,
            reason="Missing TY record type tag",
            raw_preview=str(tags[:3])[:120],
        )

    title_raw = (by_tag.get("TI") or by_tag.get("T1") or [""])[0]
    _, title = normalize_multilingual_title(title_raw)
    doi_candidates = by_tag.get("DO", [])
    doi = None
    for cand in doi_candidates:
        d_res = normalize_doi(cand)
        if d_res.syntax_valid and d_res.normalized:
            doi = d_res.normalized
            break

    if not title and not doi:
        return None, RejectedRisBlock(
            start_line=start_line,
            end_line=end_line,
            reason="Malformed RIS block missing both title (TI/T1) and valid DOI (DO)",
            raw_preview=f"TY={ris_type}",
        )

    warnings: list[str] = []
    authors = tuple(by_tag.get("AU", []) + by_tag.get("A1", []))
    editors = tuple(by_tag.get("A2", []) + by_tag.get("ED", []))
    if not authors:
        warnings.append("Missing author metadata (AU/A1)")

    journal_or_sec = (
        by_tag.get("T2") or by_tag.get("JF") or by_tag.get("JO") or by_tag.get("J2") or [None]
    )[0]
    if journal_or_sec:
        _, journal_or_sec = normalize_multilingual_title(journal_or_sec)
    short_title = (by_tag.get("ST") or [None])[0]
    publisher = (by_tag.get("PB") or [None])[0]

    py_raw = (by_tag.get("PY") or by_tag.get("Y1") or [None])[0]
    da_raw = (by_tag.get("DA") or [None])[0]
    pub_year = None
    for y_src in (py_raw, da_raw):
        if y_src:
            m = _YEAR_RE.search(y_src)
            if m:
                pub_year = m.group(1)
                break
    if not pub_year:
        warnings.append("Missing publication year (PY/DA)")

    isbns: list[str] = []
    issns: list[str] = []
    for sn_line in by_tag.get("SN", []):
        for tok in re.split(r"\s*[,;]\s*", sn_line):
            tok = tok.strip()
            if not tok:
                continue
            if _ISSN_RE.match(tok):
                issns.append(tok.upper())
            else:
                i_res = normalize_isbn(tok)
                if i_res.syntax_valid and i_res.normalized:
                    isbns.append(i_res.normalized)
                else:
                    warnings.append(f"Unparsed SN token: {tok}")

    url = None
    for u_cand in by_tag.get("UR", []):
        u_res = normalize_url(u_cand)
        if u_res.syntax_valid and u_res.normalized:
            url = u_res.normalized
            break

    volume = (by_tag.get("VL") or [None])[0]
    issue = (by_tag.get("IS") or [None])[0]
    sp = (by_tag.get("SP") or [None])[0]
    ep = (by_tag.get("EP") or [None])[0]
    abstract = "\n".join(by_tag.get("AB", []) or by_tag.get("N2", [])) or None
    keywords = tuple(
        k.strip()
        for kw_val in by_tag.get("KW", [])
        for k in re.split(r"\s*[;,]\s*", kw_val)
        if k.strip()
    )
    language = (by_tag.get("LA") or [None])[0]
    db_provider = (by_tag.get("DP") or [None])[0]
    # Preserve explicit Zotero item ID only if exported (`ID`); NEVER fabricate missing keys
    zotero_key = (by_tag.get("ID") or [None])[0]

    raw_atts = [v for tag in ("L1", "L2", "L3", "L4") for v in by_tag.get(tag, [])]
    sanitized_atts = tuple(sanitize_attachment_reference(v) for v in raw_atts)

    raw_fields_safe: dict[str, tuple[str, ...]] = {}
    for k, vals in by_tag.items():
        if k in {"L1", "L2", "L3", "L4"}:
            raw_fields_safe[k] = sanitized_atts
        else:
            raw_fields_safe[k] = tuple(vals)

    return (
        RisRecord(
            record_index=record_index,
            start_line=start_line,
            end_line=end_line,
            ris_type=ris_type,
            title=title,
            authors=authors,
            editors=editors,
            journal_or_secondary_title=journal_or_sec,
            short_title=short_title,
            publisher=publisher,
            publication_year=pub_year,
            date_raw=da_raw or py_raw,
            doi=doi,
            isbns=tuple(isbns),
            issns=tuple(issns),
            url=url,
            volume=volume,
            issue=issue,
            start_page=sp,
            end_page=ep,
            abstract=abstract,
            keywords=keywords,
            language=language,
            database_provider=db_provider,
            zotero_item_key_raw=zotero_key,
            sanitized_attachments=sanitized_atts,
            raw_fields_safe=raw_fields_safe,
            parse_warnings=tuple(warnings),
        ),
        None,
    )


def parse_ris_text(text: str, *, source_ref: str = "zotero_export.ris") -> RisParseResult:
    """Parse RIS text supporting multiline continuations, Unicode, and malformed-block isolation."""
    cleaned_text = text.lstrip("\ufeff")
    records: list[RisRecord] = []
    rejected: list[RejectedRisBlock] = []
    ty_dist: dict[str, int] = defaultdict(int)
    multiline_continuations = 0

    current_tags: list[tuple[str, str]] | None = None
    start_line = 0

    for lineno, line in enumerate(cleaned_text.splitlines(), start=1):
        m = _RIS_TAG_RE.match(line)
        if m:
            tag, val = m.group(1), m.group(2)
            if tag == "TY":
                if current_tags is not None:
                    rejected.append(
                        RejectedRisBlock(
                            start_line=start_line,
                            end_line=lineno - 1,
                            reason="Unterminated RIS block before next TY tag (missing ER)",
                            raw_preview=str(current_tags[:2])[:120],
                        )
                    )
                current_tags = [(tag, val)]
                start_line = lineno
            elif tag == "ER":
                if current_tags is None:
                    rejected.append(
                        RejectedRisBlock(
                            start_line=lineno,
                            end_line=lineno,
                            reason="Stray ER tag without matching TY",
                            raw_preview=line[:80],
                        )
                    )
                else:
                    current_tags.append((tag, val))
                    rec, rej = _build_ris_record(
                        current_tags,
                        record_index=len(records) + 1,
                        start_line=start_line,
                        end_line=lineno,
                    )
                    if rec is not None:
                        records.append(rec)
                        ty_dist[rec.ris_type] += 1
                    elif rej is not None:
                        rejected.append(rej)
                    current_tags = None
            else:
                if current_tags is None:
                    rejected.append(
                        RejectedRisBlock(
                            start_line=lineno,
                            end_line=lineno,
                            reason=f"Orphan RIS tag {tag!r} outside TY..ER block",
                            raw_preview=line[:80],
                        )
                    )
                else:
                    current_tags.append((tag, val))
        else:
            if line.strip():
                if current_tags:
                    multiline_continuations += 1
                    prev_tag, prev_val = current_tags[-1]
                    current_tags[-1] = (prev_tag, f"{prev_val}\n{line}")
                else:
                    rejected.append(
                        RejectedRisBlock(
                            start_line=lineno,
                            end_line=lineno,
                            reason="Malformed line outside RIS block",
                            raw_preview=line[:80],
                        )
                    )

    if current_tags is not None:
        rejected.append(
            RejectedRisBlock(
                start_line=start_line,
                end_line=len(cleaned_text.splitlines()),
                reason="Unterminated trailing RIS block missing ER tag",
                raw_preview=str(current_tags[:2])[:120],
            )
        )

    return RisParseResult(
        source_ref=source_ref,
        records=tuple(records),
        rejected_blocks=tuple(rejected),
        multiline_continuations=multiline_continuations,
        ty_distribution=dict(sorted(ty_dist.items())),
    )


def map_ris_to_v2_record(ris_rec: RisRecord, *, record_id: str) -> dict[str, Any]:
    """Map one parsed RisRecord into a validated v2.0 record without upgrading evidence statuses."""
    pub_type = _TY_MAP.get(ris_rec.ris_type, f"RIS:{ris_rec.ris_type}")
    authors_str = "; ".join(ris_rec.authors) if ris_rec.authors else ""
    if ris_rec.editors and not authors_str:
        authors_str = "; ".join(f"{ed} (ed.)" for ed in ris_rec.editors)

    pages = (
        f"{ris_rec.start_page}-{ris_rec.end_page}"
        if ris_rec.start_page and ris_rec.end_page
        else (ris_rec.start_page or FieldSentinel.UNAVAILABLE.value)
    )

    doi_val = ris_rec.doi or FieldSentinel.UNAVAILABLE.value
    isbn_val = ris_rec.isbns[0] if ris_rec.isbns else FieldSentinel.UNAVAILABLE.value
    handle_val = FieldSentinel.UNAVAILABLE.value
    if ris_rec.url:
        h_res = normalize_handle(ris_rec.url)
        if h_res.syntax_valid and h_res.normalized:
            handle_val = h_res.normalized

    if doi_val != FieldSentinel.UNAVAILABLE.value:
        norm_id = doi_val
        id_type = IdentifierKind.DOI.value
        orig_id = doi_val
        access_status = AccessStatus.OPEN_ACCESS_METADATA_DOI.value
    elif isbn_val != FieldSentinel.UNAVAILABLE.value:
        i_res = normalize_isbn(isbn_val)
        norm_id = isbn_val
        id_type = i_res.kind.value
        orig_id = isbn_val
        access_status = AccessStatus.METADATA_ONLY.value
    elif handle_val != FieldSentinel.UNAVAILABLE.value:
        norm_id = handle_val
        id_type = IdentifierKind.HANDLE.value
        orig_id = handle_val
        access_status = AccessStatus.OPEN_ACCESS_METADATA_REPO.value
    else:
        norm_id = FieldSentinel.UNAVAILABLE.value
        id_type = FieldSentinel.UNAVAILABLE.value
        orig_id = FieldSentinel.UNAVAILABLE.value
        access_status = AccessStatus.METADATA_ONLY.value

    biblio_status = (
        BibliographicVerificationStatus.PARTIALLY_VERIFIED.value
        if (ris_rec.doi or ris_rec.isbns or (ris_rec.authors and ris_rec.publication_year))
        else BibliographicVerificationStatus.NOT_VERIFIED.value
    )

    is_book_review = bool(
        re.search(r"\bbook review\b|\.\s*by\s+[a-z].*\([^)]*(?:press|19\d{2}|20\d{2})", ris_rec.title, re.IGNORECASE)
    )
    if is_book_review:
        version_type = VersionType.BOOK_REVIEW.value
        conflict_status = MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value
    elif ris_rec.ris_type in {"RPRT", "GEN"}:
        version_type = VersionType.REPORT_OR_POLICY_BRIEF.value
        conflict_status = MetadataConflictStatus.NONE_DETECTED.value
    elif ris_rec.ris_type == "THES":
        version_type = VersionType.THESIS_OR_DISSERTATION.value
        conflict_status = MetadataConflictStatus.NONE_DETECTED.value
    elif ris_rec.ris_type == "ELEC":
        version_type = VersionType.UNKNOWN.value
        conflict_status = MetadataConflictStatus.NONE_DETECTED.value
    else:
        version_type = VersionType.PUBLISHED_VERSION.value
        conflict_status = MetadataConflictStatus.NONE_DETECTED.value

    flags: list[str] = ["imported_from_zotero_ris"]
    if not ris_rec.doi:
        flags.append("missing_doi")
    if ris_rec.parse_warnings:
        flags.append("incomplete_ris_metadata")
    if is_book_review:
        flags.append("book_review_not_original_book")

    if pub_type == "Journal Article":
        journal_title = ris_rec.journal_or_secondary_title or FieldSentinel.UNKNOWN.value
        book_container = FieldSentinel.NOT_APPLICABLE.value
        vol = ris_rec.volume or FieldSentinel.UNAVAILABLE.value
        iss = ris_rec.issue or FieldSentinel.UNAVAILABLE.value
    elif pub_type == "Book Chapter":
        journal_title = FieldSentinel.NOT_APPLICABLE.value
        book_container = ris_rec.journal_or_secondary_title or FieldSentinel.UNKNOWN.value
        vol = ris_rec.volume or FieldSentinel.UNAVAILABLE.value
        iss = ris_rec.issue or FieldSentinel.UNAVAILABLE.value
    else:
        journal_title = FieldSentinel.NOT_APPLICABLE.value
        book_container = ris_rec.journal_or_secondary_title or FieldSentinel.NOT_APPLICABLE.value
        vol = ris_rec.volume or FieldSentinel.NOT_APPLICABLE.value
        iss = ris_rec.issue or FieldSentinel.NOT_APPLICABLE.value

    canon_year = ris_rec.publication_year or FieldSentinel.UNKNOWN.value
    year_note = ris_rec.date_raw if (ris_rec.date_raw and ris_rec.date_raw != canon_year) else FieldSentinel.NOT_APPLICABLE.value
    iso_lang = map_iso_language(ris_rec.language or "")
    if iso_lang == FieldSentinel.UNKNOWN.value and ris_rec.language:
        raw_l = ris_rec.language.strip().lower()
        if raw_l in {"en", "eng"}:
            iso_lang = "en"
        elif raw_l in {"et", "est"}:
            iso_lang = "et"
        elif raw_l in {"lv", "lav"}:
            iso_lang = "lv"
        elif raw_l in {"lt", "lit"}:
            iso_lang = "lt"
        elif raw_l in {"ru", "rus"}:
            iso_lang = "ru"
        elif raw_l in {"pl", "pol"}:
            iso_lang = "pl"
        elif raw_l in {"de", "ger", "deu"}:
            iso_lang = "de"

    additional_ids: list[str] = [f"ISSN:{sn}" for sn in ris_rec.issns]
    if len(ris_rec.isbns) > 1:
        additional_ids.extend(f"ISBN:{i}" for i in ris_rec.isbns[1:])

    fingerprint = compute_stable_fingerprint(
        ris_rec.title,
        authors_str,
        orig_id,
        ris_rec.url or "",
    )

    rec: dict[str, Any] = {
        "Record_ID": record_id,
        "Schema_Version": SCHEMA_VERSION_V2,
        "Source_Origin": "zotero_ris_export",
        "Original_Record_Reference": f"ris#record={ris_rec.record_index};lines={ris_rec.start_line}-{ris_rec.end_line}",
        "Stable_Fingerprint": fingerprint,
        "Original_Identifier": orig_id,
        "Normalized_Identifier": norm_id,
        "Identifier_Type": id_type,
        # 19 Historical CSV compatibility columns
        "Title": ris_rec.title,
        "Authors": authors_str,
        "Publication_Year": canon_year if canon_year != FieldSentinel.UNKNOWN.value else "",
        "Journal_or_Publisher": ris_rec.journal_or_secondary_title or ris_rec.publisher or "",
        "Country_or_Institution": FieldSentinel.UNKNOWN.value,
        "Publication_Type": pub_type,
        "DOI_or_Identifier": doi_val if doi_val != FieldSentinel.UNAVAILABLE.value else orig_id,
        "Original_URL": ris_rec.url or "",
        "Abstract_or_Description": ris_rec.abstract or "",
        "Research_Method": FieldSentinel.UNKNOWN.value,
        "Geographic_Focus": FieldSentinel.UNKNOWN.value,
        "Research_Theme": "; ".join(ris_rec.keywords) if ris_rec.keywords else FieldSentinel.UNKNOWN.value,
        "Theoretical_Framework": FieldSentinel.UNKNOWN.value,
        "Thesis_Relevance": "Pending review of imported Zotero RIS entry",
        "Relevance_Rating": FieldSentinel.NOT_YET_VERIFIED.value,
        "Publication_Language": ris_rec.language or FieldSentinel.UNKNOWN.value,
        "Full_Text_Access": access_status,
        "Verification_Status": biblio_status,
        "Reliability_Notes": (
            f"Zotero RIS export (TY={ris_rec.ris_type}, DP={ris_rec.database_provider or 'unknown'}). "
            "Imported abstract/attachment tags do NOT verify reading depth."
        ),
        # v2 Bibliographic & Zotero compatibility columns
        "Authors_List_JSON": json.dumps(list(ris_rec.authors), ensure_ascii=False),
        "Journal_Title": journal_title,
        "Book_or_Container_Title": book_container,
        "Publisher": ris_rec.publisher or FieldSentinel.UNKNOWN.value,
        "Volume": vol,
        "Issue": iss,
        "Pages": pages,
        "Article_Number": FieldSentinel.UNAVAILABLE.value,
        "Canonical_Year": canon_year,
        "Year_Note": year_note,
        "ISO_Language": iso_lang,
        "DOI": doi_val,
        "ISBN": isbn_val,
        "Handle": handle_val,
        "URN": FieldSentinel.UNAVAILABLE.value,
        "Additional_Identifiers_JSON": json.dumps(additional_ids, ensure_ascii=False),
        "Version_Type": version_type,
        "Keywords_Tags_JSON": json.dumps(list(ris_rec.keywords), ensure_ascii=False),
        "Local_Attachment_Ref": (
            "; ".join(ris_rec.sanitized_attachments)
            if ris_rec.sanitized_attachments
            else FieldSentinel.UNAVAILABLE.value
        ),
        "Zotero_Source_Key": ris_rec.zotero_item_key_raw or FieldSentinel.UNAVAILABLE.value,
        # v2 Verification & evidence columns
        "Bibliographic_Verification_Status": biblio_status,
        "Bibliographic_Evidence_Ref": f"zotero_ris#record={ris_rec.record_index}",
        "Access_Status": access_status,
        "Evidence_Depth": EvidenceDepth.METADATA_ONLY.value,
        "Evidence_Source_Ref": f"zotero_ris#record={ris_rec.record_index}",
        "Claim_Provenance": ClaimProvenance.PROVENANCE_UNKNOWN.value,
        "Claim_Level_Notes": (
            "Imported Zotero RIS metadata only; any imported abstract or attachment tag does not verify reading."
        ),
        "Evidence_Location": FieldSentinel.UNAVAILABLE.value,
        "Retraction_Status": RetractionStatus.NOT_CHECKED.value,
        "Update_To_JSON": FieldSentinel.NOT_YET_VERIFIED.value,
        "Metadata_Conflict_Status": conflict_status,
        "Special_Case_Flags_JSON": json.dumps(flags, ensure_ascii=False),
        "Review_Required": True,
        "Review_Reason": "; ".join(flags),
        # v2 Workflow columns
        "Reading_Priority": ReadingPriority.P1_CRITICAL.value,
        "Reading_Status": ReadingStatus.NOT_DOCUMENTED.value,
        "Citation_Readiness": CitationReadiness.METADATA_REVIEW_REQUIRED.value,
        "Citation_Readiness_Reason": (
            "Imported Zotero RIS record requires bibliographic verification and documented reading before citation."
        ),
    }

    errs = validate_v2_record(rec)
    if errs:
        raise ValueError(f"Mapped Zotero RIS record {record_id} failed v2 validation: {errs}")
    return rec
