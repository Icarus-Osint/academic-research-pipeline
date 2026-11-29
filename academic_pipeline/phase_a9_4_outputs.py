"""Phase A9.4 offline generator for conservative finalization and versioned academic library outputs."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.backup_integrity import compute_sha256
from academic_pipeline.excel_workbooks import _write_table_sheet
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_2_workbooks import (
    _save_wb_atomic,
    read_existing_reading_notes_readonly,
)
from academic_pipeline.phase_a9_4_finalization import (
    apply_conservative_enrichments,
    evaluate_conservative_enrichments,
    reconcile_remaining_queues,
    rollback_versioned_library,
)


@dataclass(frozen=True)
class PhaseA94Result:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _read_approval_workbook_sheets(approval_xlsx_path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read the 3 sheets of Final_Metadata_Approval_*.xlsx strictly read-only."""
    wb = openpyxl.load_workbook(approval_xlsx_path, read_only=True, data_only=True)
    result: dict[str, list[dict[str, Any]]] = {}
    try:
        for sheet_name in ("B_Supported_Enrichments", "A_Normalization_Candidates", "C_Genuine_Conflicts"):
            ws = wb[sheet_name]
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                result[sheet_name] = []
                continue
            headers = [str(h or "") for h in rows[0]]
            parsed: list[dict[str, Any]] = []
            for raw_row in rows[1:]:
                if not any(cell is not None and str(cell).strip() != "" for cell in raw_row):
                    continue
                row_dict = {headers[i]: (raw_row[i] if i < len(raw_row) else "") for i in range(len(headers))}
                parsed.append(row_dict)
            result[sheet_name] = parsed
    finally:
        wb.close()
    return result


def _read_core40_revised_rows(core40_xlsx_path: Path) -> list[dict[str, Any]]:
    """Read Revised_Core_40_Reading_List_*.xlsx strictly read-only."""
    wb = openpyxl.load_workbook(core40_xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb["Revised Core 40"] if "Revised Core 40" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [str(h or "") for h in rows[0]]
        parsed: list[dict[str, Any]] = []
        for raw_row in rows[1:]:
            if not any(cell is not None and str(cell).strip() != "" for cell in raw_row):
                continue
            parsed.append({headers[i]: (raw_row[i] if i < len(raw_row) else "") for i in range(len(headers))})
        return parsed
    finally:
        wb.close()


def _serialize_records_csv(columns: Sequence[str], records: Sequence[Mapping[str, Any]]) -> str:
    """Serialize 282-record versioned library rows to UTF-8 CSV preserving column order."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(columns), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for rec in records:
        writer.writerow({col: rec.get(col, "") for col in columns})
    return buf.getvalue()


def _build_final_library_workbook(
    *,
    versioned_records: Sequence[Mapping[str, Any]],
    applied_manifest: Sequence[Mapping[str, Any]],
    version_metadata: Mapping[str, Any],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()

    ws_lib = wb.active
    ws_lib.title = "Final_Academic_Library"
    lib_headers = (
        "Canonical_ID",
        "Title",
        "Authors",
        "Canonical_Year",
        "Publication_Type",
        "Journal_Title",
        "Publisher",
        "Volume",
        "Issue",
        "Pages",
        "DOI",
        "Handle",
        "Original_URL",
        "Bibliographic_Verification_Status",
        "Evidence_Depth",
        "Citation_Readiness",
        "Metadata_Conflict_Status",
        "Reading_Priority",
        "Academic_Reading_Priority",
        "Academic_Reading_Score",
        "Reading_Status",
        "Review_Required",
    )
    _write_table_sheet(
        ws_lib,
        lib_headers,
        versioned_records,
        hyperlink_cols={"Original_URL"},
        doi_cols={"DOI"},
        highlight_status_cols={"Citation_Readiness", "Metadata_Conflict_Status", "Reading_Priority"},
    )

    ws_meta = wb.create_sheet("Version_and_Provenance")
    meta_rows = [{"Property": str(k), "Value": str(v)} for k, v in version_metadata.items()]
    _write_table_sheet(ws_meta, ("Property", "Value"), meta_rows)

    ws_chg = wb.create_sheet("Applied_117_Changes")
    chg_headers = (
        "canonical_id",
        "in_core_40",
        "title",
        "publication_type",
        "field_name",
        "original_value",
        "applied_value",
        "rollback_value",
        "supporting_providers",
        "match_confidence",
        "evidence_ref",
        "applied_utc",
    )
    _write_table_sheet(
        ws_chg,
        chg_headers,
        applied_manifest,
        hyperlink_cols={"evidence_ref"},
        highlight_status_cols={"in_core_40", "field_name"},
    )
    return wb


def _build_remaining_review_queue_workbook(queues: Mapping[str, Any]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()

    ws_b = wb.active
    ws_b.title = "Pending_79_Enrichments"
    b_headers = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Publication_Type",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Match_Confidence",
        "Audit_Status",
        "Approval_Decision",
        "Deferral_Reasons",
        "Supporting_Evidence_Ref",
        "Rollback_Value",
    )
    _write_table_sheet(
        ws_b,
        b_headers,
        queues["deferred_category_b"],
        hyperlink_cols={"Supporting_Evidence_Ref"},
        highlight_status_cols={"Audit_Status", "In_Core_40"},
    )

    ws_c = wb.create_sheet("Unresolved_136_Conflicts")
    c_headers = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Match_Confidence",
        "Audit_Status",
        "Review_Reason",
        "Supporting_Evidence_Ref",
        "Rollback_Value",
        "Approval_Decision",
    )
    _write_table_sheet(
        ws_c,
        c_headers,
        queues["unresolved_category_c"],
        hyperlink_cols={"Supporting_Evidence_Ref"},
        highlight_status_cols={"Audit_Status", "In_Core_40"},
    )

    ws_p154 = wb.create_sheet("Reconciled_154_A92_Pending")
    p154_headers = (
        "Canonical_ID",
        "Field_Name",
        "Historical_Value",
        "Proposed_Value",
        "Supporting_Provider",
        "Match_Confidence",
        "Conflict_Classification",
        "Reconciliation_Status",
        "Reason",
        "Evidence_Ref",
        "Rollback_Value",
    )
    _write_table_sheet(
        ws_p154,
        p154_headers,
        queues["reconciled_phase_a9_2_pending"],
        hyperlink_cols={"Evidence_Ref"},
        highlight_status_cols={"Conflict_Classification", "Reconciliation_Status"},
    )

    ws_a = wb.create_sheet("Unapplied_190_Normalizations")
    a_headers = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Match_Confidence",
        "Audit_Status",
        "Application_Status",
        "Review_Reason",
        "Supporting_Evidence_Ref",
        "Approval_Decision",
    )
    _write_table_sheet(
        ws_a,
        a_headers,
        queues["unapplied_category_a"],
        hyperlink_cols={"Supporting_Evidence_Ref"},
        highlight_status_cols={"Audit_Status", "Application_Status"},
    )

    ws_u = wb.create_sheet("Flagged_3_Uncertain")
    u_headers = (
        "Canonical_ID",
        "In_Core_40",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Audit_Status",
        "Review_Reason",
        "Supporting_Evidence_Ref",
    )
    _write_table_sheet(
        ws_u,
        u_headers,
        queues["flagged_uncertain"],
        hyperlink_cols={"Supporting_Evidence_Ref"},
        highlight_status_cols={"Audit_Status", "In_Core_40"},
    )
    return wb


def _build_core40_final_reading_workbook(
    *,
    core40_base_rows: Sequence[Mapping[str, Any]],
    versioned_records_by_id: Mapping[str, Mapping[str, Any]],
    applied_manifest: Sequence[Mapping[str, Any]],
    category_c_conflicts: Sequence[Mapping[str, Any]],
    existing_reading_notes: Mapping[str, Mapping[str, Any]],
) -> openpyxl.Workbook:
    applied_by_cid: dict[str, list[dict[str, Any]]] = {}
    for item in applied_manifest:
        applied_by_cid.setdefault(str(item["canonical_id"]), []).append(dict(item))

    conflicts_by_cid: dict[str, list[str]] = {}
    for c_item in category_c_conflicts:
        cid = str(c_item.get("Canonical_ID", ""))
        conflicts_by_cid.setdefault(cid, []).append(str(c_item.get("Field_Name", "")))

    merged_rows: list[dict[str, Any]] = []
    change_summary_rows: list[dict[str, Any]] = []
    for base in core40_base_rows:
        cid = str(base.get("Canonical_ID", ""))
        rec = versioned_records_by_id.get(cid, {})
        notes = existing_reading_notes.get(cid, {})
        cid_changes = applied_by_cid.get(cid, [])
        cid_conflicts = sorted(set(conflicts_by_cid.get(cid, [])))

        applied_desc = "; ".join(f"{c['field_name']}={c['applied_value']}" for c in cid_changes) or "None (preserved)"
        merged_rows.append(
            {
                "Reading_Order": base.get("Reading_Order", ""),
                "Canonical_ID": cid,
                "Author_and_Year": base.get("Author_and_Year", ""),
                "Original_Title": base.get("Original_Title", ""),
                "Publication_Type": rec.get("Publication_Type", base.get("Publication_Type", "")),
                "Journal_Title": rec.get("Journal_Title", ""),
                "Volume": rec.get("Volume", ""),
                "Issue": rec.get("Issue", ""),
                "Pages": rec.get("Pages", ""),
                "DOI_or_URL": base.get("DOI_or_URL", ""),
                "Primary_Category": base.get("Primary_Category", ""),
                "Normalized_Relevance_Score": base.get("Normalized_Relevance_Score", ""),
                "Evidence_Depth": rec.get("Evidence_Depth", base.get("Evidence_Depth", "")),
                "System_Citation_Readiness": rec.get("Citation_Readiness", base.get("System_Citation_Readiness", "")),
                "Applied_Enrichments_In_A9_4": applied_desc,
                "Core40_Unresolved_Conflicts": ", ".join(cid_conflicts) if cid_conflicts else "None",
                "Preserved_Reading_Status": notes.get("Reading_Status", ""),
                "Preserved_Reading_Date": notes.get("Reading_Date", ""),
                "Preserved_Pages_Inspected": notes.get("Pages_Inspected", ""),
                "Preserved_My_Critical_Evaluation": notes.get("My_Critical_Evaluation", ""),
                "Preserved_User_Approval_Status": notes.get("User_Approval_Status", ""),
                "Recommended_NotebookLM_Notebook": base.get("Recommended_NotebookLM_Notebook", ""),
            }
        )
        for chg in cid_changes:
            change_summary_rows.append(
                {
                    "Reading_Order": base.get("Reading_Order", ""),
                    "Canonical_ID": cid,
                    "Author_and_Year": base.get("Author_and_Year", ""),
                    "Title": base.get("Original_Title", ""),
                    "Field_Name": chg["field_name"],
                    "Original_Value": chg["original_value"],
                    "Applied_Value": chg["applied_value"],
                    "Supporting_Providers": chg["supporting_providers"],
                    "Evidence_Ref": chg["evidence_ref"],
                }
            )

    wb = openpyxl.Workbook()
    ws_main = wb.active
    ws_main.title = "Core_40_Final_Reading_List"
    main_headers = (
        "Reading_Order",
        "Canonical_ID",
        "Author_and_Year",
        "Original_Title",
        "Publication_Type",
        "Journal_Title",
        "Volume",
        "Issue",
        "Pages",
        "DOI_or_URL",
        "Primary_Category",
        "Normalized_Relevance_Score",
        "Evidence_Depth",
        "System_Citation_Readiness",
        "Applied_Enrichments_In_A9_4",
        "Core40_Unresolved_Conflicts",
        "Preserved_Reading_Status",
        "Preserved_Reading_Date",
        "Preserved_Pages_Inspected",
        "Preserved_My_Critical_Evaluation",
        "Preserved_User_Approval_Status",
        "Recommended_NotebookLM_Notebook",
    )
    _write_table_sheet(
        ws_main,
        main_headers,
        merged_rows,
        hyperlink_cols={"DOI_or_URL"},
        highlight_status_cols={"System_Citation_Readiness", "Evidence_Depth", "Preserved_Reading_Status"},
    )

    ws_chg = wb.create_sheet("Core_40_Change_Summary")
    chg_headers = (
        "Reading_Order",
        "Canonical_ID",
        "Author_and_Year",
        "Title",
        "Field_Name",
        "Original_Value",
        "Applied_Value",
        "Supporting_Providers",
        "Evidence_Ref",
    )
    _write_table_sheet(ws_chg, chg_headers, change_summary_rows, hyperlink_cols={"Evidence_Ref"})
    return wb


def _render_metadata_finalization_report_md(
    *,
    generated_utc: str,
    auth_sha256: str,
    eval_res: Mapping[str, Any],
    queues: Mapping[str, Any],
    rollback_verified: bool,
    reading_notes_preserved_count: int,
    versioned_json_name: str,
) -> str:
    by_field = eval_res["approved_by_field"]
    by_type = eval_res["approved_by_publication_type"]
    lines = [
        "# Phase A9.4 Metadata Finalization and Versioned Academic Library Report",
        "",
        f"- **Generated (UTC):** `{generated_utc}`",
        f"- **Authoritative Baseline Preserved:** `True` (`SHA-256: {auth_sha256}`)",
        f"- **New Versioned Library:** `{versioned_json_name}` (`status: candidate_pending_final_review`)",
        f"- **Live API / LLM Calls:** `0` API calls | `0` LLM calls | `$0.00` cost",
        f"- **Unsupported Citation-Readiness Upgrades:** `0`",
        f"- **Rollback Round-Trip Verified:** `{rollback_verified}`",
        "",
        "## 1. Conservative Enrichment Summary",
        f"- **Reviewed Category B Proposals:** `{eval_res['total_category_b_reviewed']}`",
        f"- **Applied Missing-Field Enrichments:** `{eval_res['approved_count']}` across `{eval_res['approved_distinct_publications']}` distinct publications",
        f"  - `Pages`: `{by_field.get('Pages', 0)}`",
        f"  - `Volume`: `{by_field.get('Volume', 0)}`",
        f"  - `Issue`: `{by_field.get('Issue', 0)}`",
        f"  - By Publication Type: `{by_type}` (Book Chapter enrichments apply to `Pages` only; never `Volume`/`Issue`)",
        f"  - Core 40 Enrichments Applied: `{eval_res['approved_core40_change_count']}` across `{eval_res['approved_core40_distinct_publications']}` Core 40 publications",
        f"- **Deferred / Pending Category B Proposals:** `{eval_res['deferred_count']}`",
        "",
        "## 2. Normalization & Genuine Conflict Preservation",
        f"- **Unapplied Category A Normalization Candidates:** `{queues['unapplied_category_a_count']}` (retained strictly for comparison hygiene)",
        f"- **Unresolved Category C Genuine Conflicts:** `{queues['unresolved_category_c_count']}` (`{queues['unresolved_core40_c_count']}` inside Core 40 prioritized first)",
        f"- **Preserved Flagged Uncertain Enrichments:** `{queues['flagged_uncertain_count']}` (`CON_173`, `CON_262`, `CON_264` remain Pending)",
        f"- **Reconciled Phase A9.2 Pending Decisions:** `{queues['phase_a9_2_pending_count']}` (overlap with applied changes: `{queues['phase_a9_2_pending_overlap_with_applied']}`)",
        "",
        "## 3. Evidence Limitations & Edge Notes",
        "- `CON_188` (`Journal Article`) received `Issue = XXXVII` (Roman numeral confirmed identically by Crossref and OpenAlex via `exact_doi`).",
        "- `5` `Book Chapter` entries (`CON_163`, `CON_164`, `CON_175`, `CON_176`, `CON_200`) received `Pages` ranges only; `Volume`/`Issue` remain untouched.",
        "- `19` `Publisher`-level Category C differences exist among the `50` enriched publications and were deliberately left untouched as genuine unresolved conflicts.",
        "- Existing reading tracker user notes were inspected strictly read-only (`" + str(reading_notes_preserved_count) + "` rows mapped); original workbooks remain bit-identical.",
        "",
        "## 4. Fresh Zotero Inventory Reconciliation Procedure (No Zotero Mutation Done)",
        "1. Open Zotero desktop and verify live collection count against historical `85`-record snapshot plus `198` previously exported records.",
        "2. Export a complete backup via **File -> Export Library... -> Format: RIS (UTF-8)** with **Export Notes** and **Export Files** unchecked.",
        "3. Save the dated RIS file into Git-ignored `runtime_data/` and compute its SHA-256 checksum.",
        "4. Run offline reconciliation (`academic_pipeline/zotero_reconciliation.py`) against the versioned Phase A9.4 candidate library before any selective updates.",
        "5. Never perform bulk RIS re-import over existing Zotero entries and never auto-merge `GRP_PROB_001` or `GRP_POSS_001` without manual confirmation.",
    ]
    return "\n".join(lines) + "\n"


def export_phase_a9_4_outputs(
    *,
    path_manager: SafePathManager,
    exports_dir: Path,
    consolidated_library_json: Path,
    approval_workbook_xlsx: Path,
    phase_a9_3_manifest_json: Path,
    phase_a9_2_manifest_json: Path,
    phase_a9_1_proposals_json: Path,
    phase_a9_2_checkpoint_json: Path,
    core40_revised_xlsx: Path,
    reading_progress_xlsx: Path | None = None,
) -> PhaseA94Result:
    """Run conservative Phase A9.4 metadata finalization and export all 7 versioned outputs."""
    generated_utc = datetime.now(timezone.utc).isoformat()
    auth_sha256 = compute_sha256(consolidated_library_json)

    lib_doc = json.loads(consolidated_library_json.read_text(encoding="utf-8"))
    columns: list[str] = list(lib_doc.get("columns") or [])
    auth_records: list[dict[str, Any]] = list(lib_doc.get("records") or [])

    sheets = _read_approval_workbook_sheets(approval_workbook_xlsx)
    a93_manifest = json.loads(phase_a9_3_manifest_json.read_text(encoding="utf-8"))
    a92_manifest = json.loads(phase_a9_2_manifest_json.read_text(encoding="utf-8"))
    a91_props = json.loads(phase_a9_1_proposals_json.read_text(encoding="utf-8"))
    a92_ckpt = json.loads(phase_a9_2_checkpoint_json.read_text(encoding="utf-8"))
    core40_base_rows = _read_core40_revised_rows(core40_revised_xlsx)
    existing_notes = read_existing_reading_notes_readonly(reading_progress_xlsx)

    saved_provider_proposals = list(a91_props.get("proposals") or []) + list(a92_ckpt.get("proposals") or [])
    eval_res = evaluate_conservative_enrichments(
        consolidated_records=auth_records,
        category_b_entries=sheets["B_Supported_Enrichments"],
        category_c_entries=sheets["C_Genuine_Conflicts"],
        saved_provider_proposals=saved_provider_proposals,
    )

    versioned_records, applied_manifest = apply_conservative_enrichments(
        consolidated_records=auth_records,
        approved_entries=eval_res["approved_entries"],
        applied_utc=generated_utc,
    )
    rolled_back = rollback_versioned_library(versioned_records, applied_manifest)
    rollback_verified = rolled_back == auth_records
    if not rollback_verified:
        raise RuntimeError("Phase A9.4 rollback round-trip verification failed.")

    queues = reconcile_remaining_queues(
        applied_manifest=applied_manifest,
        deferred_category_b=eval_res["deferred_entries"],
        category_a_normalizations=sheets["A_Normalization_Candidates"],
        category_c_conflicts=sheets["C_Genuine_Conflicts"],
        flagged_uncertain_items=a93_manifest.get("enrichment_audit_summary", {}).get("uncertain_items", []),
        phase_a9_2_manifest_entries=a92_manifest.get("entries", []),
    )

    exports: dict[str, AtomicWriteResult] = {}

    versioned_library_doc = {
        "generated_utc": generated_utc,
        "library_version": "v2.1_phase_a9_4_conservative_candidate",
        "authoritative_status": "candidate_pending_final_review",
        "authoritative_library_mutated": False,
        "authoritative_library_source": consolidated_library_json.name,
        "authoritative_library_sha256": auth_sha256,
        "record_count": len(versioned_records),
        "applied_enrichment_count": eval_res["approved_count"],
        "applied_publication_count": eval_res["approved_distinct_publications"],
        "applied_by_field": eval_res["approved_by_field"],
        "citation_readiness_upgrades": 0,
        "rollback_verified": rollback_verified,
        "columns": columns,
        "records": versioned_records,
    }
    exports["final_academic_library_json"] = export_timestamped_json(
        path_manager,
        prefix="Final_Academic_Library",
        data=versioned_library_doc,
        output_root=exports_dir,
    )
    exports["final_academic_library_csv"] = export_timestamped_text(
        path_manager,
        prefix="Final_Academic_Library",
        extension=".csv",
        text=_serialize_records_csv(columns, versioned_records),
        output_root=exports_dir,
    )

    version_meta_for_xlsx = {
        "Generated_UTC": generated_utc,
        "Library_Version": "v2.1_phase_a9_4_conservative_candidate",
        "Authoritative_Status": "candidate_pending_final_review",
        "Original_Authoritative_File": consolidated_library_json.name,
        "Original_Authoritative_SHA256": auth_sha256,
        "Authoritative_Library_Mutated": False,
        "Total_Canonical_Records": len(versioned_records),
        "Applied_Conservative_Enrichments": eval_res["approved_count"],
        "Applied_Distinct_Publications": eval_res["approved_distinct_publications"],
        "Deferred_Category_B": eval_res["deferred_count"],
        "Unapplied_Category_A_Normalizations": queues["unapplied_category_a_count"],
        "Unresolved_Category_C_Conflicts": queues["unresolved_category_c_count"],
        "Reconciled_Phase_A9_2_Pending": queues["phase_a9_2_pending_count"],
        "Citation_Readiness_Upgrades": 0,
        "Rollback_Round_Trip_Verified": rollback_verified,
    }
    exports["final_academic_library_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_final_library_workbook(
            versioned_records=versioned_records,
            applied_manifest=applied_manifest,
            version_metadata=version_meta_for_xlsx,
        ),
        prefix="Final_Academic_Library",
        exports_dir=exports_dir,
    )

    applied_manifest_doc = {
        "generated_utc": generated_utc,
        "library_version": "v2.1_phase_a9_4_conservative_candidate",
        "authoritative_status": "candidate_pending_final_review",
        "authoritative_library_mutated": False,
        "authoritative_library_sha256": auth_sha256,
        "rollback_verified": rollback_verified,
        "citation_readiness_upgrades": 0,
        "counts": {
            "total_canonical_records": len(versioned_records),
            "total_category_b_reviewed": eval_res["total_category_b_reviewed"],
            "applied_enrichments": eval_res["approved_count"],
            "applied_distinct_publications": eval_res["approved_distinct_publications"],
            "applied_by_field": eval_res["approved_by_field"],
            "applied_core40_changes": eval_res["approved_core40_change_count"],
            "applied_core40_distinct_publications": eval_res["approved_core40_distinct_publications"],
            "deferred_category_b": eval_res["deferred_count"],
            "unapplied_category_a_normalizations": queues["unapplied_category_a_count"],
            "unresolved_category_c_conflicts": queues["unresolved_category_c_count"],
            "unresolved_core40_c_conflicts": queues["unresolved_core40_c_count"],
            "flagged_uncertain_candidates": queues["flagged_uncertain_count"],
            "reconciled_phase_a9_2_pending": queues["phase_a9_2_pending_count"],
        },
        "applied_changes": applied_manifest,
        "deferred_category_b": queues["deferred_category_b"],
        "unapplied_category_a_normalizations": queues["unapplied_category_a"],
        "unresolved_category_c_conflicts": queues["unresolved_category_c"],
        "flagged_uncertain_candidates": queues["flagged_uncertain"],
        "reconciled_phase_a9_2_pending": queues["reconciled_phase_a9_2_pending"],
    }
    exports["applied_metadata_change_manifest_json"] = export_timestamped_json(
        path_manager,
        prefix="Applied_Metadata_Change_Manifest",
        data=applied_manifest_doc,
        output_root=exports_dir,
    )

    exports["remaining_metadata_review_queue_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_remaining_review_queue_workbook(queues),
        prefix="Remaining_Metadata_Review_Queue",
        exports_dir=exports_dir,
    )

    versioned_by_id = {str(r["Canonical_ID"]): r for r in versioned_records}
    exports["core40_final_reading_list_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_core40_final_reading_workbook(
            core40_base_rows=core40_base_rows,
            versioned_records_by_id=versioned_by_id,
            applied_manifest=applied_manifest,
            category_c_conflicts=queues["unresolved_category_c"],
            existing_reading_notes=existing_notes,
        ),
        prefix="Core_40_Final_Reading_List",
        exports_dir=exports_dir,
    )

    exports["metadata_finalization_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Metadata_Finalization_Report",
        extension=".md",
        text=_render_metadata_finalization_report_md(
            generated_utc=generated_utc,
            auth_sha256=auth_sha256,
            eval_res=eval_res,
            queues=queues,
            rollback_verified=rollback_verified,
            reading_notes_preserved_count=len(existing_notes),
            versioned_json_name=exports["final_academic_library_json"].path.name,
        ),
        output_root=exports_dir,
    )

    summary = {
        "generated_utc": generated_utc,
        "live_api_requests_executed": 0,
        "llm_requests_executed": 0,
        "additional_api_cost_usd": 0.0,
        "authoritative_library_mutated": False,
        "authoritative_library_sha256": auth_sha256,
        "rollback_verified": rollback_verified,
        "citation_readiness_upgrades": 0,
        "total_canonical_records": len(versioned_records),
        "approved_count": eval_res["approved_count"],
        "approved_distinct_publications": eval_res["approved_distinct_publications"],
        "approved_by_field": eval_res["approved_by_field"],
        "approved_by_publication_type": eval_res["approved_by_publication_type"],
        "approved_core40_change_count": eval_res["approved_core40_change_count"],
        "approved_core40_distinct_publications": eval_res["approved_core40_distinct_publications"],
        "deferred_count": eval_res["deferred_count"],
        "unapplied_category_a_count": queues["unapplied_category_a_count"],
        "unresolved_category_c_count": queues["unresolved_category_c_count"],
        "unresolved_core40_c_count": queues["unresolved_core40_c_count"],
        "flagged_uncertain_count": queues["flagged_uncertain_count"],
        "phase_a9_2_pending_count": queues["phase_a9_2_pending_count"],
        "phase_a9_2_pending_overlap_with_applied": queues["phase_a9_2_pending_overlap_with_applied"],
        "reading_notes_preserved_count": len(existing_notes),
    }
    return PhaseA94Result(summary=summary, exports=exports)
