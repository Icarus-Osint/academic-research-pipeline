"""Offline bibliographic enrichment and special-case detection from saved search logs."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from academic_pipeline.identifiers import (
    IdentifierKind,
    normalize_doi,
    normalize_handle,
    normalize_isbn,
    normalize_url,
    normalize_urn,
)
from academic_pipeline.schema_v2 import (
    FieldSentinel,
    MetadataConflictStatus,
    RetractionStatus,
    VersionType,
)

_VOL_ISSUE_PP_RE = re.compile(
    r"\((?:Vol\.\s*(?P<vol>[A-Za-z0-9-]+))?(?:,\s*No\.\s*(?P<issue>[A-Za-z0-9-]+))?(?:,\s*pp\.\s*(?P<pages>[0-9]+[–-][0-9]+))?\)",
    re.IGNORECASE,
)
_INLINE_VOL_RE = re.compile(r"\bVol\.\s*([A-Za-z0-9-]+)\b", re.IGNORECASE)
_INLINE_ISSUE_RE = re.compile(r"\b(?:No\.|Issue)\s*([A-Za-z0-9-]+)\b", re.IGNORECASE)
_INLINE_PAGES_RE = re.compile(r"\bpp\.\s*([0-9]+[–-][0-9]+)\b", re.IGNORECASE)
_ISBN_NOTE_RE = re.compile(r"\s*\((?:pdf|print|online|ebook|hardcover|paperback)\)\s*", re.IGNORECASE)

_LANG_MAP: tuple[tuple[str, str], ...] = (
    ("english", "en"),
    ("estonian", "et"),
    ("latvian", "lv"),
    ("lithuanian", "lt"),
    ("russian", "ru"),
    ("polish", "pl"),
    ("german", "de"),
)


def _norm_title_key(title: str) -> str:
    return unicodedata.normalize("NFC", " ".join((title or "").split())).lower().strip(" .\"'“”‘’")


@dataclass(frozen=True)
class MatchedApiBundle:
    records: tuple[dict[str, Any], ...]
    crossref_records: tuple[dict[str, Any], ...]
    providers: tuple[str, ...]
    api_years: tuple[int, ...]
    publishers: tuple[str, ...]
    containers: tuple[str, ...]
    evidence_refs: tuple[str, ...]


class OfflineEvidenceIndex:
    """Read-only in-memory index of saved API responses and Phase 4 JSON logs."""

    def __init__(self) -> None:
        self.by_doi: dict[str, list[dict[str, Any]]] = {}
        self.by_url: dict[str, list[dict[str, Any]]] = {}
        self.by_title: dict[str, list[dict[str, Any]]] = {}
        self.files_loaded: list[str] = []

    def _add_record(self, rec: Mapping[str, Any], *, rel_source: str, default_provider: str = "") -> None:
        provider = str(rec.get("api") or rec.get("source_api") or default_provider or "unknown").lower()
        wrapped = dict(rec)
        wrapped["_rel_source"] = rel_source
        wrapped["_provider"] = provider

        raw_doi = str(rec.get("doi") or "").strip()
        if raw_doi:
            doi_res = normalize_doi(raw_doi)
            if doi_res.syntax_valid and doi_res.normalized:
                self.by_doi.setdefault(doi_res.normalized, []).append(wrapped)

        for url_key in ("url", "oa_url"):
            raw_url = str(rec.get(url_key) or "").strip()
            if raw_url:
                url_res = normalize_url(raw_url)
                if url_res.syntax_valid and url_res.normalized:
                    self.by_url.setdefault(url_res.normalized, []).append(wrapped)

        raw_title = str(rec.get("title") or "").strip()
        t_key = _norm_title_key(raw_title)
        if t_key:
            self.by_title.setdefault(t_key, []).append(wrapped)

    @classmethod
    def from_search_logs(cls, search_logs_dir: Path) -> "OfflineEvidenceIndex":
        index = cls()
        if not search_logs_dir.exists():
            return index

        resume_dir = search_logs_dir / "raw_api_results_resume"
        if resume_dir.exists():
            for prov in ("crossref", "openalex", "doaj", "openaire"):
                for path in sorted(resume_dir.glob(f"{prov}_*.json")):
                    try:
                        payload = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    rel = f"08_Search_Logs/raw_api_results_resume/{path.name}"
                    index.files_loaded.append(rel)
                    if isinstance(payload, list):
                        for item in payload:
                            if isinstance(item, dict):
                                index._add_record(item, rel_source=rel, default_provider=prov)

            merged = resume_dir / "merged_api_candidates.json"
            if merged.exists():
                try:
                    payload = json.loads(merged.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    payload = []
                rel = "08_Search_Logs/raw_api_results_resume/merged_api_candidates.json"
                index.files_loaded.append(rel)
                if isinstance(payload, list):
                    for item in payload:
                        if isinstance(item, dict):
                            index._add_record(item, rel_source=rel)

        p4v = search_logs_dir / "phase4_verified_api_records.json"
        if p4v.exists():
            try:
                payload = json.loads(p4v.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            rel = "08_Search_Logs/phase4_verified_api_records.json"
            index.files_loaded.append(rel)
            vr = payload.get("verified_records", {}) if isinstance(payload, dict) else {}
            if isinstance(vr, dict):
                for item in vr.values():
                    if isinstance(item, dict):
                        index._add_record(item, rel_source=rel)

        return index

    def match_record(self, *, doi: str, url: str, title: str) -> MatchedApiBundle:
        matched: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()

        def _collect(candidates: Iterable[dict[str, Any]]) -> None:
            for item in candidates:
                sig = (
                    str(item.get("_rel_source", "")),
                    str(item.get("doi", "")),
                    _norm_title_key(str(item.get("title", ""))),
                )
                if sig not in seen_keys:
                    seen_keys.add(sig)
                    matched.append(item)

        if doi and doi not in {FieldSentinel.UNAVAILABLE.value, FieldSentinel.UNKNOWN.value}:
            _collect(self.by_doi.get(doi.lower(), ()))

        if url:
            u_res = normalize_url(url)
            if u_res.syntax_valid and u_res.normalized:
                _collect(self.by_url.get(u_res.normalized, ()))

        t_key = _norm_title_key(title)
        if t_key:
            _collect(self.by_title.get(t_key, ()))

        crossref_recs = tuple(r for r in matched if r.get("_provider") == "crossref" or "update_to" in r)
        providers = tuple(sorted({str(r.get("_provider", "unknown")) for r in matched if r.get("_provider")}))

        years_set: set[int] = set()
        for r in matched:
            y = r.get("year")
            if isinstance(y, int) and 1900 <= y <= 2100:
                years_set.add(y)
            elif isinstance(y, str) and y.strip().isdigit() and len(y.strip()) == 4:
                years_set.add(int(y.strip()))

        publishers = tuple(
            sorted(
                {
                    str(r.get("publisher")).strip()
                    for r in matched
                    if isinstance(r.get("publisher"), str) and str(r.get("publisher")).strip()
                }
            )
        )
        containers = tuple(
            sorted(
                {
                    str(r.get(k)).strip()
                    for r in matched
                    for k in ("journal_or_publisher", "container_or_publisher")
                    if isinstance(r.get(k), str) and str(r.get(k)).strip()
                }
            )
        )
        refs = tuple(sorted({str(r.get("_rel_source")) for r in matched if r.get("_rel_source")}))

        return MatchedApiBundle(
            records=tuple(matched),
            crossref_records=crossref_recs,
            providers=providers,
            api_years=tuple(sorted(years_set)),
            publishers=publishers,
            containers=containers,
            evidence_refs=refs,
        )


def parse_historical_identifiers(raw_field: str) -> dict[str, Any]:
    """Parse one or more identifiers from a historical field without inventing or conflating IDs."""
    raw = (raw_field or "").strip()
    tokens = [tok.strip() for tok in re.split(r"\s*[;|]\s*", raw) if tok.strip()]

    dois: list[str] = []
    handles: list[str] = []
    isbns: list[str] = []
    urns: list[str] = []
    additional: list[str] = []

    for tok in tokens:
        if re.match(r"^(?:https?://(?:dx\.|www\.)?doi\.org/|urn:doi:|doi:|10\.\d{4,9}/)", tok, re.IGNORECASE):
            d_res = normalize_doi(tok)
            if d_res.syntax_valid and d_res.normalized:
                dois.append(d_res.normalized)
            else:
                additional.append(tok)
        elif re.match(r"^(?:https?://hdl\.handle\.net/|info:hdl/|hdl:|handle:)", tok, re.IGNORECASE):
            h_res = normalize_handle(tok)
            if h_res.syntax_valid and h_res.normalized:
                handles.append(h_res.normalized)
            else:
                additional.append(tok)
        elif "isbn" in tok.lower() or re.match(r"^[\dXx-]{10,17}$", _ISBN_NOTE_RE.sub("", tok).strip()):
            cleaned_isbn = _ISBN_NOTE_RE.sub("", tok).strip()
            i_res = normalize_isbn(cleaned_isbn)
            if i_res.syntax_valid and i_res.normalized:
                isbns.append(i_res.normalized)
            else:
                additional.append(tok)
        elif tok.lower().startswith("urn:"):
            u_res = normalize_urn(tok)
            if u_res.syntax_valid and u_res.normalized:
                urns.append(u_res.normalized)
            else:
                additional.append(tok)
        else:
            additional.append(tok)

    # Fallback: pick primary normalized identifier conservatively
    if dois:
        norm_id = dois[0]
        id_type = IdentifierKind.DOI.value
    elif handles:
        norm_id = handles[0]
        id_type = IdentifierKind.HANDLE.value
    elif isbns:
        first_isbn = normalize_isbn(isbns[0])
        norm_id = isbns[0]
        id_type = first_isbn.kind.value
    elif urns:
        norm_id = urns[0]
        id_type = IdentifierKind.URN.value
    elif additional:
        norm_id = additional[0]
        id_type = "repository_or_catalog_id"
    else:
        norm_id = FieldSentinel.UNAVAILABLE.value
        id_type = FieldSentinel.UNAVAILABLE.value

    return {
        "Original_Identifier": raw if raw else FieldSentinel.UNAVAILABLE.value,
        "Normalized_Identifier": norm_id,
        "Identifier_Type": id_type,
        "DOI": dois[0] if dois else FieldSentinel.UNAVAILABLE.value,
        "ISBN": isbns[0] if isbns else FieldSentinel.UNAVAILABLE.value,
        "Handle": handles[0] if handles else FieldSentinel.UNAVAILABLE.value,
        "URN": urns[0] if urns else FieldSentinel.UNAVAILABLE.value,
        "Additional_Identifiers": additional,
        "has_multiple_identifiers": len(tokens) > 1 or (len(dois) + len(handles) + len(isbns) + len(urns)) > 1,
        "missing_doi": len(dois) == 0,
    }


def map_iso_language(raw_language: str) -> str:
    """Map historical language strings (including all 7 primary thesis languages) to ISO codes."""
    text = (raw_language or "").strip()
    if not text:
        return FieldSentinel.UNKNOWN.value

    lowered = text.lower()
    if "(analyzing " in lowered:
        primary_part = lowered.split("(analyzing ", 1)[0]
    else:
        primary_part = lowered

    parts = [p.strip() for p in re.split(r"[/,;+]", primary_part) if p.strip()]
    codes: list[str] = []
    for part in parts:
        for name, code in _LANG_MAP:
            if name in part and code not in codes:
                codes.append(code)

    # Also detect shorthand bilingual markers inside parentheses e.g. "(PL Abstract, EN Full Text)"
    for marker, code in (("pl ", "pl"), ("en ", "en"), ("lv/", "lv"), ("/en", "en")):
        if marker in lowered and code not in codes:
            codes.append(code)

    return ";".join(codes) if codes else FieldSentinel.UNKNOWN.value


def extract_canonical_year(raw_year: str, matched_api_years: Iterable[int]) -> tuple[str, str, bool]:
    """Extract Canonical_Year and Year_Note without ever inferring years from DOI digits."""
    cleaned = (raw_year or "").strip()
    api_years = sorted({int(y) for y in matched_api_years if 1900 <= int(y) <= 2100})

    if not cleaned:
        return FieldSentinel.UNKNOWN.value, "Empty historical Publication_Year", True

    if re.fullmatch(r"\d{4}", cleaned):
        diff_api = [y for y in api_years if str(y) != cleaned]
        if diff_api:
            return cleaned, f"Historical CSV year {cleaned}; saved API metadata reports {diff_api}", True
        return cleaned, FieldSentinel.NOT_APPLICABLE.value, False

    if cleaned.lower().startswith("n.d."):
        note = f"Undated historical value: {cleaned}"
        if api_years:
            note += f"; saved API years={api_years}"
        return FieldSentinel.UNKNOWN.value, note, True

    m = re.match(r"^(\d{4})\s*\((.+)\)$", cleaned)
    if m:
        primary = m.group(1)
        note = f"Historical year note preserved: {cleaned}"
        if api_years:
            note += f"; saved API years={api_years}"
        return primary, note, True

    return FieldSentinel.UNKNOWN.value, f"Unparsed historical year: {cleaned}", True


def extract_retraction_metadata(crossref_records: Iterable[Mapping[str, Any]]) -> tuple[str, str]:
    """Preserve Crossref update-to notices without treating empty/False flags as proof of non-retraction."""
    records = list(crossref_records)
    if not records:
        return RetractionStatus.NOT_CHECKED.value, FieldSentinel.NOT_YET_VERIFIED.value

    updates: list[Any] = []
    has_checked_empty = False
    saw_boolean_false = False
    for rec in records:
        upd = rec.get("update_to")
        if isinstance(upd, list):
            if upd:
                updates.extend(upd)
            else:
                has_checked_empty = True
        elif upd is False:
            saw_boolean_false = True
        elif upd is True or (
            isinstance(upd, str) and upd.strip() and upd.strip().lower() not in {"false", "none", "[]"}
        ):
            updates.append(upd)

    if updates:
        raw_json = json.dumps(updates, ensure_ascii=False)
        lowered = raw_json.lower()
        status = (
            RetractionStatus.RETRACTION_RECORDED.value
            if "retract" in lowered
            else RetractionStatus.CORRECTION_RECORDED.value
        )
        return status, raw_json

    if has_checked_empty or saw_boolean_false:
        raw_val = "[]" if has_checked_empty else json.dumps({"crossref_update_to_present": False})
        return RetractionStatus.NO_RETRACTION_IN_SAVED_METADATA.value, raw_val

    return RetractionStatus.NOT_CHECKED.value, FieldSentinel.NOT_YET_VERIFIED.value


def parse_authors_list(raw_authors: str) -> tuple[list[str], bool]:
    """Split authors on ';' and detect duplicated author names within the same record."""
    parts = [p.strip() for p in (raw_authors or "").split(";") if p.strip()]
    token_sets: list[frozenset[str]] = []
    duplicated = False
    for part in parts:
        cleaned = re.sub(r"\([^)]*\)", "", part).lower()
        tokens = frozenset(tok for tok in re.findall(r"[A-Za-zÀ-žА-Яа-яЁё0-9]+", cleaned) if len(tok) >= 3)
        if tokens:
            for prev in token_sets:
                if tokens == prev or (len(tokens) >= 2 and tokens.issubset(prev)):
                    duplicated = True
            token_sets.append(tokens)
    return parts, duplicated


def extract_biblio_details(row: Mapping[str, str], matched: MatchedApiBundle) -> dict[str, str]:
    """Extract journal/container, publisher, volume, issue, pages without inventing missing values."""
    pub_type = (row.get("Publication_Type") or "").strip()
    jp = (row.get("Journal_or_Publisher") or "").strip()
    country_inst = (row.get("Country_or_Institution") or "").strip()
    notes = (row.get("Reliability_Notes") or "").strip()

    volume = FieldSentinel.UNAVAILABLE.value
    issue = FieldSentinel.UNAVAILABLE.value
    pages = FieldSentinel.UNAVAILABLE.value
    article_number = FieldSentinel.UNAVAILABLE.value

    clean_jp = jp
    m_all = _VOL_ISSUE_PP_RE.search(jp)
    if m_all:
        if m_all.group("vol"):
            volume = m_all.group("vol")
        if m_all.group("issue"):
            issue = m_all.group("issue")
        if m_all.group("pages"):
            pages = m_all.group("pages")
        clean_jp = _VOL_ISSUE_PP_RE.sub("", jp).strip(" ,;-")

    if volume == FieldSentinel.UNAVAILABLE.value:
        m_v = _INLINE_VOL_RE.search(notes)
        if m_v:
            volume = m_v.group(1)
    if issue == FieldSentinel.UNAVAILABLE.value:
        m_i = _INLINE_ISSUE_RE.search(notes)
        if m_i:
            issue = m_i.group(1)
    if pages == FieldSentinel.UNAVAILABLE.value:
        m_p = _INLINE_PAGES_RE.search(notes)
        if m_p:
            pages = m_p.group(1)

    if pub_type == "Journal Article":
        journal_title = clean_jp or (matched.containers[0] if matched.containers else FieldSentinel.UNKNOWN.value)
        book_container = FieldSentinel.NOT_APPLICABLE.value
        publisher = matched.publishers[0] if matched.publishers else FieldSentinel.UNKNOWN.value
    elif pub_type == "Book Chapter":
        journal_title = FieldSentinel.NOT_APPLICABLE.value
        book_container = clean_jp or (matched.containers[0] if matched.containers else FieldSentinel.UNKNOWN.value)
        publisher = matched.publishers[0] if matched.publishers else (clean_jp or FieldSentinel.UNKNOWN.value)
    elif pub_type in {"Book", "PhD Thesis", "Master's Thesis"}:
        journal_title = FieldSentinel.NOT_APPLICABLE.value
        book_container = FieldSentinel.NOT_APPLICABLE.value
        volume = FieldSentinel.NOT_APPLICABLE.value
        issue = FieldSentinel.NOT_APPLICABLE.value
        article_number = FieldSentinel.NOT_APPLICABLE.value
        if pub_type in {"PhD Thesis", "Master's Thesis"}:
            pages = FieldSentinel.NOT_APPLICABLE.value
        publisher = clean_jp or (matched.publishers[0] if matched.publishers else (country_inst or FieldSentinel.UNKNOWN.value))
    else:
        journal_title = FieldSentinel.NOT_APPLICABLE.value
        book_container = FieldSentinel.NOT_APPLICABLE.value
        volume = FieldSentinel.NOT_APPLICABLE.value
        issue = FieldSentinel.NOT_APPLICABLE.value
        article_number = FieldSentinel.NOT_APPLICABLE.value
        publisher = clean_jp or (matched.publishers[0] if matched.publishers else (country_inst or FieldSentinel.UNKNOWN.value))

    return {
        "Journal_Title": journal_title,
        "Book_or_Container_Title": book_container,
        "Publisher": publisher,
        "Volume": volume,
        "Issue": issue,
        "Pages": pages,
        "Article_Number": article_number,
    }


def detect_special_cases(
    *,
    record_id: str,
    row: Mapping[str, str],
    parsed_ids: Mapping[str, Any],
    year_conflict: bool,
    duplicated_authors: bool,
    matched: MatchedApiBundle,
) -> tuple[str, str, tuple[str, ...]]:
    """Classify Version_Type, Metadata_Conflict_Status, and all special bibliographic flags."""
    title = (row.get("Title") or "").strip()
    pub_type = (row.get("Publication_Type") or "").strip()
    jp = (row.get("Journal_or_Publisher") or "").strip()
    notes = (row.get("Reliability_Notes") or "").strip()
    year_raw = (row.get("Publication_Year") or "").strip()
    combined = f"{title} {pub_type} {jp} {notes}".lower()

    flags: list[str] = []
    version_type = VersionType.PUBLISHED_VERSION.value

    is_book_review = record_id == "ACAD_178" or (
        "book review" in combined
        or bool(re.search(r"\.\s*by\s+[a-z].*\([^)]*(?:press|19\d{2}|20\d{2})", title, re.IGNORECASE))
    )
    is_secondary_ref = record_id == "ACAD_179" or (
        "schlüsselwerke" in combined or "encyclopedia entry" in combined or "encyclopaedia entry" in combined
    )

    if is_book_review:
        flags.append("book_review_not_original_book")
        version_type = VersionType.BOOK_REVIEW.value
    elif is_secondary_ref:
        flags.append("secondary_encyclopedia_entry_not_original_work")
        version_type = VersionType.SECONDARY_REFERENCE_ENTRY.value
    elif any(k in combined for k in ("preprint", "arxiv", "ssrn", "working paper")):
        flags.append("preprint_or_working_paper")
        version_type = VersionType.PREPRINT_OR_WORKING_PAPER.value
    elif pub_type in {"PhD Thesis", "Master's Thesis"}:
        version_type = VersionType.THESIS_OR_DISSERTATION.value
    elif pub_type in {"Think Tank Report", "Policy Paper", "Official Report"}:
        version_type = VersionType.REPORT_OR_POLICY_BRIEF.value
    elif pub_type == "Book Chapter":
        flags.append("book_chapter_in_edited_volume")
    elif not pub_type:
        version_type = VersionType.UNKNOWN.value

    if any(k in combined for k in ("2nd ed", "3rd ed", "edition", "translated", "tõlge", "tulkoj")):
        flags.append("edition_or_translation_review_needed")
        if version_type == VersionType.PUBLISHED_VERSION.value:
            version_type = VersionType.EDITION_OR_TRANSLATION_REVIEW.value

    if year_conflict or ("(" in year_raw and ")" in year_raw) or year_raw.lower().startswith("n.d."):
        flags.append("conflicting_or_uncertain_publication_year")

    if duplicated_authors:
        flags.append("duplicated_author_names")

    if parsed_ids.get("has_multiple_identifiers"):
        flags.append("multiple_identifiers_in_historical_field")

    if parsed_ids.get("missing_doi"):
        flags.append("missing_doi")

    if len(matched.api_years) > 1 or len(matched.publishers) > 1:
        flags.append("provider_metadata_variance")

    if is_book_review or is_secondary_ref:
        conflict_status = MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value
    else:
        conflict_reasons: list[str] = []
        if "conflicting_or_uncertain_publication_year" in flags:
            conflict_reasons.append(MetadataConflictStatus.YEAR_CONFLICT.value)
        if duplicated_authors:
            conflict_reasons.append(MetadataConflictStatus.AUTHOR_DUPLICATION.value)
        if parsed_ids.get("has_multiple_identifiers"):
            conflict_reasons.append(MetadataConflictStatus.MULTIPLE_IDENTIFIERS.value)
        if "provider_metadata_variance" in flags:
            conflict_reasons.append(MetadataConflictStatus.PROVIDER_METADATA_CONFLICT.value)

        if len(conflict_reasons) > 1:
            conflict_status = MetadataConflictStatus.MULTIPLE_CONFLICTS.value
        elif len(conflict_reasons) == 1:
            conflict_status = conflict_reasons[0]
        else:
            conflict_status = MetadataConflictStatus.NONE_DETECTED.value

    return version_type, conflict_status, tuple(flags)
