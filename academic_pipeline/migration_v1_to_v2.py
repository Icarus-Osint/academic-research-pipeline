"""Read-only v1-to-v2 historical migration with Evidence Register reconciliation and atomic export."""

from __future__ import annotations

import csv
import json
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.citation_readiness import (
    assign_reading_priority,
    evaluate_citation_readiness,
    map_reading_status,
    sort_priority_queue,
)
from academic_pipeline.enrichment import (
    OfflineEvidenceIndex,
    detect_special_cases,
    extract_biblio_details,
    extract_canonical_year,
    extract_retraction_metadata,
    map_iso_language,
    parse_authors_list,
    parse_historical_identifiers,
)
from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    EvidenceDepth,
    assess_evidence,
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import (
    RetractionStatus,
    HISTORICAL_V1_COLUMNS,
    SCHEMA_VERSION_V2,
    V2_SCHEMA_COLUMNS,
    FieldSentinel,
    MetadataConflictStatus,
    compute_stable_fingerprint,
    serialize_csv_rows,
    validate_v2_record,
)


@dataclass(frozen=True)
class MigrationRunResult:
    v2_records: tuple[dict[str, Any], ...]
    priority_queue: tuple[dict[str, Any], ...]
    reconciliation_report: dict[str, Any]
    v2_json_export: AtomicWriteResult
    v2_csv_export: AtomicWriteResult
    report_json_export: AtomicWriteResult
    queue_json_export: AtomicWriteResult
    queue_csv_export: AtomicWriteResult


def _norm_text(val: str) -> str:
    return unicodedata.normalize("NFC", " ".join((val or "").split())).lower().strip()


def _parse_access_status(raw_access: str) -> AccessStatus:
    try:
        return AccessStatus(raw_access.strip())
    except ValueError:
        return AccessStatus.METADATA_ONLY


def _parse_biblio_status(raw_status: str) -> BibliographicVerificationStatus:
    try:
        return BibliographicVerificationStatus(raw_status.strip())
    except ValueError:
        return BibliographicVerificationStatus.NOT_VERIFIED


def _extract_matrix_and_gap_flags(register_doc: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    high_risk_matrix_ids: set[str] = set()
    for item in register_doc.get("matrix_flagged", []):
        if isinstance(item, Mapping) and item.get("worst_provenance") == "ai_unverified":
            for rid in item.get("matched_ids", []):
                high_risk_matrix_ids.add(str(rid))

    # Include confirmed Research_Gaps.md review lines (excluding lines 15 & 22 regex false positives)
    confirmed_gap_ids: set[str] = set()
    for item in register_doc.get("gaps_flagged", []):
        if not isinstance(item, Mapping):
            continue
        line_no = item.get("line")
        if line_no in {15, 22}:
            continue
        for cite in item.get("unverified_citations", []):
            rid = str(cite).split(" ", 1)[0].strip()
            if rid.startswith("ACAD_"):
                confirmed_gap_ids.add(rid)

    return high_risk_matrix_ids, confirmed_gap_ids


def _serialize_csv(records: list[Mapping[str, Any]], columns: tuple[str, ...]) -> str:
    return serialize_csv_rows(records, columns)


def migrate_v1_to_v2(
    *,
    baseline_dir: Path,
    evidence_register_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
) -> MigrationRunResult:
    """Safely migrate historical v1 CSV records into timestamped v2 JSON/CSV outputs without modifying inputs."""
    csv_path = path_manager.resolve_readonly_input("academic_literature.csv", base_root=baseline_dir)
    reg_path = path_manager.resolve_readonly_input(
        evidence_register_path, base_root=evidence_register_path.parent
    )
    logs_dir = baseline_dir / "08_Search_Logs"

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != HISTORICAL_V1_COLUMNS:
            raise ValueError(
                f"Historical CSV columns mismatch: expected {HISTORICAL_V1_COLUMNS}, got {reader.fieldnames}"
            )
        historical_rows = list(reader)

    register_doc = json.loads(reg_path.read_text(encoding="utf-8"))
    reg_entries = {str(r["Record_ID"]): r for r in register_doc.get("register", []) if isinstance(r, Mapping)}
    high_risk_matrix_ids, confirmed_gap_ids = _extract_matrix_and_gap_flags(register_doc)

    offline_index = OfflineEvidenceIndex.from_search_logs(logs_dir)

    v2_records: list[dict[str, Any]] = []
    priority_queue: list[dict[str, Any]] = []
    register_mismatches: list[str] = []
    validation_failures: list[dict[str, Any]] = []
    api_matched_count = 0
    enriched_field_counts: Counter[str] = Counter()

    for idx, row in enumerate(historical_rows, start=1):
        record_id = f"ACAD_{idx:03d}"
        reg_entry = reg_entries.get(record_id)
        join_mismatch = False
        if reg_entry is None:
            join_mismatch = True
            register_mismatches.append(f"{record_id}: missing in Evidence Review Register")
        else:
            if _norm_text(reg_entry.get("Original_Title", "")) != _norm_text(row.get("Title", "")) or _norm_text(
                reg_entry.get("Authors", "")
            ) != _norm_text(row.get("Authors", "")):
                join_mismatch = True
                register_mismatches.append(f"{record_id}: title/author mismatch vs Evidence Review Register")

        parsed_ids = parse_historical_identifiers(row.get("DOI_or_Identifier", ""))
        matched = offline_index.match_record(
            doi=parsed_ids["DOI"],
            url=row.get("Original_URL", ""),
            title=row.get("Title", ""),
        )
        if matched.records:
            api_matched_count += 1

        authors_list, duplicated_authors = parse_authors_list(row.get("Authors", ""))
        canon_year, year_note, year_conflict = extract_canonical_year(
            row.get("Publication_Year", ""), matched.api_years
        )
        biblio_details = extract_biblio_details(row, matched)
        retraction_status, update_to_json = extract_retraction_metadata(matched.crossref_records)
        version_type, conflict_status, special_flags = detect_special_cases(
            record_id=record_id,
            row=row,
            parsed_ids=parsed_ids,
            year_conflict=year_conflict,
            duplicated_authors=duplicated_authors,
            matched=matched,
        )
        iso_language = map_iso_language(row.get("Publication_Language", ""))

        # Reconcile evidence depth and claim provenance conservatively
        biblio_status = _parse_biblio_status(row.get("Verification_Status", ""))
        access_status = _parse_access_status(row.get("Full_Text_Access", ""))
        reg_depth = reg_entry.get("Proposed_Evidence_Depth") if reg_entry and not join_mismatch else ""

        if join_mismatch:
            evidence_res = assess_evidence(
                bibliographic_status=biblio_status,
                access_status=access_status,
                has_abstract_evidence=False,
                summary_present=bool((row.get("Abstract_or_Description") or "").strip()),
                evidence_record_missing=True,
            )
        else:
            has_partial = reg_depth == EvidenceDepth.PARTIAL_TEXT_INSPECTED.value
            has_abstract = has_partial or reg_depth == EvidenceDepth.ABSTRACT_INSPECTED.value
            has_full = reg_depth == EvidenceDepth.FULL_TEXT_INSPECTED.value
            # AI authorship is not assumed without explicit evidence; metadata-only unsupported claims -> provenance_unknown
            evidence_res = assess_evidence(
                bibliographic_status=biblio_status,
                access_status=access_status,
                has_abstract_evidence=has_abstract,
                has_partial_text_evidence=has_partial,
                has_documented_full_text_reading=has_full,
                summary_present=bool((row.get("Abstract_or_Description") or "").strip()),
                evidence_record_missing=False,
                claim_origin_confirmed_ai=False,
            )

        in_matrix = record_id in high_risk_matrix_ids
        in_gap = record_id in confirmed_gap_ids
        readiness, readiness_reason = evaluate_citation_readiness(
            bibliographic_status=biblio_status,
            evidence_depth=evidence_res.evidence_depth,
            conflict_status=MetadataConflictStatus(conflict_status),
            flagged_in_matrix_or_gaps=(in_matrix or in_gap),
            register_join_mismatch=join_mismatch,
            retraction_or_correction_recorded=retraction_status
            in {RetractionStatus.RETRACTION_RECORDED.value, RetractionStatus.CORRECTION_RECORDED.value},
        )
        reading_status = map_reading_status(evidence_res.evidence_depth)

        evidence_loc = (
            str(reg_entry.get("Evidence_Location") or FieldSentinel.UNAVAILABLE.value)
            if reg_entry
            else FieldSentinel.UNAVAILABLE.value
        )
        biblio_refs = list(matched.evidence_refs)
        if reg_entry and evidence_loc != FieldSentinel.UNAVAILABLE.value:
            biblio_refs.append(evidence_loc)
        biblio_ev_ref = "; ".join(sorted(set(biblio_refs))) if biblio_refs else FieldSentinel.UNAVAILABLE.value

        ev_source_ref = (
            f"evidence_review_register_2026-11-28.json#{record_id}"
            if reg_entry and not join_mismatch
            else FieldSentinel.UNKNOWN.value
        )

        if evidence_res.evidence_depth in {EvidenceDepth.METADATA_ONLY, EvidenceDepth.EVIDENCE_UNKNOWN}:
            claim_level_notes = (
                "Analytical summary preserved for historical traceability; claim origin is provenance_unknown "
                "(missing documentation does not prove unread) and statements are unsuitable as confirmed claims until verified."
            )
        elif evidence_res.evidence_depth == EvidenceDepth.ABSTRACT_INSPECTED:
            claim_level_notes = (
                "Only abstract/landing evidence is documented; detailed empirical or causal claims require full-text inspection."
            )
        else:
            claim_level_notes = (
                "Partial text notes documented; treat only specific claims anchored in inspected sections as supported."
            )

        review_reasons = list(special_flags)
        if join_mismatch:
            review_reasons.append("evidence_register_join_mismatch")
        if in_matrix:
            review_reasons.append("high_risk_literature_matrix_row")
        if in_gap:
            review_reasons.append("confirmed_research_gaps_flag")
        if evidence_res.requires_review:
            review_reasons.append(f"evidence_depth_{evidence_res.evidence_depth.value}")

        review_required = bool(
            join_mismatch
            or evidence_res.requires_review
            or conflict_status != MetadataConflictStatus.NONE_DETECTED.value
            or in_matrix
            or in_gap
        )

        fingerprint = compute_stable_fingerprint(
            row.get("Title", ""),
            row.get("Authors", ""),
            row.get("DOI_or_Identifier", ""),
            row.get("Original_URL", ""),
        )

        keywords_tags = [
            tag.strip()
            for tag in str(row.get("Research_Theme", "")).split(";")
            if tag.strip()
        ]

        v2_rec: dict[str, Any] = {
            "Record_ID": record_id,
            "Schema_Version": SCHEMA_VERSION_V2,
            "Source_Origin": "historical_v1_csv_migration",
            "Original_Record_Reference": f"academic_literature.csv#row={idx + 1}",
            "Stable_Fingerprint": fingerprint,
            "Original_Identifier": parsed_ids["Original_Identifier"],
            "Normalized_Identifier": parsed_ids["Normalized_Identifier"],
            "Identifier_Type": parsed_ids["Identifier_Type"],
        }
        # Preserve all 19 historical CSV columns verbatim
        for hist_col in HISTORICAL_V1_COLUMNS:
            v2_rec[hist_col] = row.get(hist_col, "")

        v2_rec.update(
            {
                "Authors_List_JSON": json.dumps(authors_list, ensure_ascii=False),
                "Journal_Title": biblio_details["Journal_Title"],
                "Book_or_Container_Title": biblio_details["Book_or_Container_Title"],
                "Publisher": biblio_details["Publisher"],
                "Volume": biblio_details["Volume"],
                "Issue": biblio_details["Issue"],
                "Pages": biblio_details["Pages"],
                "Article_Number": biblio_details["Article_Number"],
                "Canonical_Year": canon_year,
                "Year_Note": year_note,
                "ISO_Language": iso_language,
                "DOI": parsed_ids["DOI"],
                "ISBN": parsed_ids["ISBN"],
                "Handle": parsed_ids["Handle"],
                "URN": parsed_ids["URN"],
                "Additional_Identifiers_JSON": json.dumps(parsed_ids["Additional_Identifiers"], ensure_ascii=False),
                "Version_Type": version_type,
                "Keywords_Tags_JSON": json.dumps(keywords_tags, ensure_ascii=False),
                "Local_Attachment_Ref": FieldSentinel.UNAVAILABLE.value,
                "Zotero_Source_Key": FieldSentinel.NOT_YET_VERIFIED.value,
                "Bibliographic_Verification_Status": biblio_status.value,
                "Bibliographic_Evidence_Ref": biblio_ev_ref,
                "Access_Status": access_status.value,
                "Evidence_Depth": evidence_res.evidence_depth.value,
                "Evidence_Source_Ref": ev_source_ref,
                "Claim_Provenance": evidence_res.claim_provenance.value,
                "Claim_Level_Notes": claim_level_notes,
                "Evidence_Location": evidence_loc,
                "Retraction_Status": retraction_status,
                "Update_To_JSON": update_to_json,
                "Metadata_Conflict_Status": conflict_status,
                "Special_Case_Flags_JSON": json.dumps(list(special_flags), ensure_ascii=False),
                "Review_Required": review_required,
                "Review_Reason": "; ".join(sorted(set(review_reasons))) if review_reasons else FieldSentinel.NOT_APPLICABLE.value,
                "Citation_Readiness": readiness.value,
                "Citation_Readiness_Reason": readiness_reason,
                "Reading_Status": reading_status.value,
            }
        )

        priority, queue_reasons = assign_reading_priority(
            record=v2_rec,
            in_high_risk_matrix=in_matrix,
            in_confirmed_gap_flag=in_gap,
        )
        v2_rec["Reading_Priority"] = priority.value

        errs = validate_v2_record(v2_rec)
        if errs:
            validation_failures.append({"Record_ID": record_id, "errors": list(errs)})

        # Track genuine enriched fields (non-sentinel)
        for fld in ("DOI", "ISBN", "Handle", "URN", "Publisher", "Journal_Title", "Volume", "Issue", "Pages"):
            val = v2_rec[fld]
            if val not in {item.value for item in FieldSentinel}:
                enriched_field_counts[fld] += 1

        v2_records.append(v2_rec)
        priority_queue.append(
            {
                "Record_ID": record_id,
                "Stable_Fingerprint": fingerprint,
                "Reading_Priority": priority.value,
                "Reading_Status": reading_status.value,
                "Citation_Readiness": readiness.value,
                "Evidence_Depth": evidence_res.evidence_depth.value,
                "Claim_Provenance": evidence_res.claim_provenance.value,
                "Metadata_Conflict_Status": conflict_status,
                "Title": row.get("Title", ""),
                "Authors": row.get("Authors", ""),
                "Canonical_Year": canon_year,
                "Queue_Reasons": queue_reasons,
                "Special_Case_Flags": list(special_flags),
            }
        )

    if validation_failures:
        raise ValueError(f"v2 schema validation failed on {len(validation_failures)} records: {validation_failures[:3]}")

    sorted_queue = sort_priority_queue(priority_queue)
    reconciliation_report = {
        "schema_version": SCHEMA_VERSION_V2,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "historical_v1_count": len(historical_rows),
        "migrated_v2_count": len(v2_records),
        "historical_columns_preserved": len(HISTORICAL_V1_COLUMNS),
        "v2_schema_columns_count": len(V2_SCHEMA_COLUMNS),
        "evidence_register_joined": len(v2_records) - len(register_mismatches),
        "evidence_register_mismatches": register_mismatches,
        "api_metadata_matched_count": api_matched_count,
        "enriched_non_sentinel_counts": dict(sorted(enriched_field_counts.items())),
        "counts_by_evidence_depth": dict(Counter(r["Evidence_Depth"] for r in v2_records)),
        "counts_by_claim_provenance": dict(Counter(r["Claim_Provenance"] for r in v2_records)),
        "counts_by_citation_readiness": dict(Counter(r["Citation_Readiness"] for r in v2_records)),
        "counts_by_reading_priority": dict(Counter(r["Reading_Priority"] for r in v2_records)),
        "counts_by_reading_status": dict(Counter(r["Reading_Status"] for r in v2_records)),
        "counts_by_conflict_status": dict(Counter(r["Metadata_Conflict_Status"] for r in v2_records)),
        "counts_by_retraction_status": dict(Counter(r["Retraction_Status"] for r in v2_records)),
        "counts_by_iso_language": dict(Counter(r["ISO_Language"] for r in v2_records)),
        "special_case_counts": dict(
            Counter(
                flag
                for r in v2_records
                for flag in json.loads(r["Special_Case_Flags_JSON"])
            )
        ),
    }

    v2_json_res = export_timestamped_json(
        path_manager,
        prefix="academic_literature_v2",
        data={"schema_version": SCHEMA_VERSION_V2, "columns": list(V2_SCHEMA_COLUMNS), "records": v2_records},
        output_root=exports_dir,
    )
    v2_csv_res = export_timestamped_text(
        path_manager,
        prefix="academic_literature_v2",
        extension=".csv",
        text=_serialize_csv(v2_records, V2_SCHEMA_COLUMNS),
        output_root=exports_dir,
    )
    report_json_res = export_timestamped_json(
        path_manager,
        prefix="migration_reconciliation_report",
        data=reconciliation_report,
        output_root=exports_dir,
    )
    queue_json_res = export_timestamped_json(
        path_manager,
        prefix="priority_reading_verification_queue",
        data={"total": len(sorted_queue), "queue": sorted_queue},
        output_root=exports_dir,
    )
    queue_csv_cols = (
        "Record_ID",
        "Stable_Fingerprint",
        "Reading_Priority",
        "Reading_Status",
        "Citation_Readiness",
        "Evidence_Depth",
        "Claim_Provenance",
        "Metadata_Conflict_Status",
        "Title",
        "Authors",
        "Canonical_Year",
        "Queue_Reasons",
        "Special_Case_Flags",
    )
    queue_csv_rows = [
        {
            **item,
            "Queue_Reasons": "; ".join(item["Queue_Reasons"]),
            "Special_Case_Flags": "; ".join(item["Special_Case_Flags"]),
        }
        for item in sorted_queue
    ]
    queue_csv_res = export_timestamped_text(
        path_manager,
        prefix="priority_reading_verification_queue",
        extension=".csv",
        text=_serialize_csv(queue_csv_rows, queue_csv_cols),
        output_root=exports_dir,
    )

    return MigrationRunResult(
        v2_records=tuple(v2_records),
        priority_queue=tuple(sorted_queue),
        reconciliation_report=reconciliation_report,
        v2_json_export=v2_json_res,
        v2_csv_export=v2_csv_res,
        report_json_export=report_json_res,
        queue_json_export=queue_json_res,
        queue_csv_export=queue_csv_res,
    )
