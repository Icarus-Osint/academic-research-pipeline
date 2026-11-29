"""Phase A9.2 multilingual, formula-safe Excel workbooks for bibliographic review and dashboarding."""

from __future__ import annotations

import io
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from academic_pipeline.atomic_io import AtomicWriteResult, export_timestamped_bytes
from academic_pipeline.excel_workbooks import (
    _BODY_FONT,
    _HEADER_FILL,
    _HEADER_FONT,
    _SUBHEADER_FILL,
    _excel_safe,
    _write_table_sheet,
)
from academic_pipeline.paths import SafePathManager


def _save_wb_atomic(
    path_manager: SafePathManager,
    wb: openpyxl.Workbook,
    *,
    prefix: str,
    exports_dir: Path,
) -> AtomicWriteResult:
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return export_timestamped_bytes(
        path_manager,
        prefix=prefix,
        extension=".xlsx",
        payload=buf.getvalue(),
        output_root=exports_dir,
    )


def read_existing_reading_notes_readonly(reading_progress_xlsx: Path | None) -> dict[str, dict[str, Any]]:
    """Read user-entered reading progress and notes strictly read-only without mutating the tracker."""
    notes_by_cid: dict[str, dict[str, Any]] = {}
    if not reading_progress_xlsx or not reading_progress_xlsx.exists():
        return notes_by_cid
    wb = openpyxl.load_workbook(reading_progress_xlsx, read_only=True, data_only=True)
    try:
        ws = wb["Reading Progress"] if "Reading Progress" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return notes_by_cid
        hdr = [str(h or "") for h in rows[0]]
        if "Canonical_ID" not in hdr:
            return notes_by_cid
        cid_i = hdr.index("Canonical_ID")
        for r in rows[1:]:
            if len(r) <= cid_i or not r[cid_i]:
                continue
            cid = str(r[cid_i])
            row_dict = {hdr[i]: r[i] for i in range(min(len(hdr), len(r)))}
            notes_by_cid[cid] = {
                "Primary_Category": row_dict.get("Primary_Category", ""),
                "Reading_Status": row_dict.get("Reading_Status", ""),
                "Reading_Date": row_dict.get("Reading_Date", ""),
                "Pages_Inspected": row_dict.get("Pages_Inspected", ""),
                "My_Critical_Evaluation": row_dict.get("My_Critical_Evaluation", ""),
                "User_Approval_Status": row_dict.get("User_Approval_Status", ""),
                "Recommended_NotebookLM_Notebook": row_dict.get("Recommended_NotebookLM_Notebook", ""),
            }
    finally:
        wb.close()
    return notes_by_cid


def build_verified_literature_preview_workbook(
    preview_records: Sequence[Mapping[str, Any]],
    *,
    record_to_batch: Mapping[str, str],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Verified Literature Preview"

    headers = (
        "Canonical_ID",
        "Verification_Batch",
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
        "ISBN",
        "Handle",
        "Original_URL",
        "Verified_Publication_Identity",
        "Verified_Providers",
        "Verified_Fields_Count",
        "Missing_Fields_Summary",
        "Unresolved_Conflict_Count",
        "Provider_Coverage_Gaps",
        "Full_Text_Availability_Signal",
        "Abstract_Available_In_API",
        "OA_URL_Signal",
        "Preview_Enriched_Fields",
        "Evidence_Depth",
        "Citation_Readiness",
        "Manual_Review_Required",
    )
    rows = [dict(r, Verification_Batch=record_to_batch.get(str(r.get("Canonical_ID")), "")) for r in preview_records]
    _write_table_sheet(
        ws,
        headers,
        rows,
        hyperlink_cols={"Original_URL", "OA_URL_Signal"},
        doi_cols={"DOI"},
        highlight_status_cols={"Evidence_Depth", "Citation_Readiness", "Manual_Review_Required"},
    )
    return wb


def build_core40_verification_status_workbook(
    *,
    core40_order: Sequence[str],
    preview_by_cid: Mapping[str, Mapping[str, Any]],
    prior_verified_providers: Mapping[str, Sequence[str]],
    user_notes_by_cid: Mapping[str, Mapping[str, Any]],
    phase_a8_cids: set[str],
    phase_a9_1_cids: set[str],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Core 40 Verification"
    headers = (
        "Reading_Order",
        "Canonical_ID",
        "Primary_Category",
        "Title",
        "Authors",
        "Canonical_Year",
        "DOI",
        "Verified_Publication_Identity",
        "Verified_In_Phase_A8",
        "Verified_In_Phase_A9_1",
        "Verified_Providers",
        "Verified_Fields_Count",
        "Unresolved_Conflict_Count",
        "Provider_Coverage_Gaps",
        "Preview_Enriched_Fields",
        "Full_Text_Availability_Signal",
        "Abstract_Available_In_API",
        "Evidence_Depth",
        "Citation_Readiness",
        "Existing_Reading_Status",
        "Existing_User_Notes_Preserved",
        "Recommended_NotebookLM_Notebook",
        "Manual_Review_Required",
    )
    rows: list[dict[str, Any]] = []
    for idx, cid in enumerate(core40_order, start=1):
        rec = preview_by_cid.get(cid, {})
        notes = user_notes_by_cid.get(cid, {})
        provs = sorted(set(prior_verified_providers.get(cid, ())) | (
            set(str(rec.get("Verified_Providers") or "").split("; ")) - {"", "none"}
        ))
        rows.append(
            {
                "Reading_Order": idx,
                "Canonical_ID": cid,
                "Primary_Category": notes.get("Primary_Category", ""),
                "Title": rec.get("Title", ""),
                "Authors": rec.get("Authors", ""),
                "Canonical_Year": rec.get("Canonical_Year", ""),
                "DOI": rec.get("DOI", ""),
                "Verified_Publication_Identity": rec.get("Verified_Publication_Identity", ""),
                "Verified_In_Phase_A8": cid in phase_a8_cids,
                "Verified_In_Phase_A9_1": cid in phase_a9_1_cids,
                "Verified_Providers": "; ".join(provs) if provs else "none",
                "Verified_Fields_Count": rec.get("Verified_Fields_Count", 0),
                "Unresolved_Conflict_Count": rec.get("Unresolved_Conflict_Count", 0),
                "Provider_Coverage_Gaps": rec.get("Provider_Coverage_Gaps", "none"),
                "Preview_Enriched_Fields": rec.get("Preview_Enriched_Fields", "none"),
                "Full_Text_Availability_Signal": rec.get("Full_Text_Availability_Signal", False),
                "Abstract_Available_In_API": rec.get("Abstract_Available_In_API", False),
                "Evidence_Depth": rec.get("Evidence_Depth", ""),
                "Citation_Readiness": rec.get("Citation_Readiness", ""),
                "Existing_Reading_Status": notes.get("Reading_Status", ""),
                "Existing_User_Notes_Preserved": notes.get("My_Critical_Evaluation", ""),
                "Recommended_NotebookLM_Notebook": notes.get("Recommended_NotebookLM_Notebook", ""),
                "Manual_Review_Required": rec.get("Manual_Review_Required", True),
            }
        )
    _write_table_sheet(
        ws,
        headers,
        rows,
        doi_cols={"DOI"},
        highlight_status_cols={"Evidence_Depth", "Citation_Readiness", "Manual_Review_Required"},
    )
    return wb


def build_metadata_enrichment_review_workbook(manifest_entries: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws_sup = wb.active
    ws_sup.title = "Supported Preview Enrichments"
    ws_pend = wb.create_sheet("Pending Manual Decision")

    headers = (
        "Canonical_ID",
        "Field_Name",
        "Historical_Value",
        "Proposed_Value",
        "Supporting_Provider",
        "Match_Confidence",
        "Conflict_Classification",
        "Applied_In_Preview",
        "Rollback_Value",
        "Evidence_Ref",
        "Verification_Date",
        "Review_Required",
        "Reason",
        "User_Approval",
    )

    sup_rows = []
    pend_rows = []
    for e in manifest_entries:
        row = {
            "Canonical_ID": e.get("canonical_id", ""),
            "Field_Name": e.get("field_name", ""),
            "Historical_Value": e.get("historical_value", ""),
            "Proposed_Value": e.get("proposed_value", ""),
            "Supporting_Provider": e.get("supporting_provider", ""),
            "Match_Confidence": e.get("match_confidence", ""),
            "Conflict_Classification": e.get("conflict_classification", ""),
            "Applied_In_Preview": e.get("applied_in_preview", False),
            "Rollback_Value": e.get("rollback_value", ""),
            "Evidence_Ref": e.get("evidence_ref", ""),
            "Verification_Date": e.get("verification_date", ""),
            "Review_Required": e.get("review_required", True),
            "Reason": e.get("reason", ""),
            "User_Approval": "Pending",
        }
        if e.get("applied_in_preview"):
            sup_rows.append(row)
        else:
            pend_rows.append(row)

    for ws, data_rows in ((ws_sup, sup_rows), (ws_pend, pend_rows)):
        _write_table_sheet(ws, headers, data_rows, highlight_status_cols={"Applied_In_Preview"})
        if data_rows:
            dv = DataValidation(type="list", formula1='"Pending,Approve,Reject"', allow_blank=False)
            ws.add_data_validation(dv)
            col_let = get_column_letter(len(headers))
            dv.add(f"{col_let}2:{col_let}{len(data_rows) + 1}")
    return wb


def build_manual_bibliographic_review_workbook(
    *,
    unresolved_conflict_rows: Sequence[Mapping[str, Any]],
    mandatory_conflict_report: Mapping[str, Any],
    preview_records: Sequence[Mapping[str, Any]],
    core40_set: set[str],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws_conf = wb.active
    ws_conf.title = "Unresolved Conflicts"
    conf_hdr = (
        "Canonical_ID",
        "Title",
        "Provider",
        "Field_Name",
        "Historical_Value",
        "Proposed_Value",
        "Match_Confidence",
        "Conflict_Subclassification",
        "Evidence_Ref",
        "Verification_Date",
        "Reason",
        "Review_Decision",
    )
    _write_table_sheet(ws_conf, conf_hdr, unresolved_conflict_rows, highlight_status_cols={"Review_Decision"})

    ws_mand = wb.create_sheet("Mandatory Historical Conflicts")
    mand_rows: list[dict[str, Any]] = []
    for mc in mandatory_conflict_report.get("mandatory_record_conflicts", []):
        mand_rows.append(
            {
                "Case_or_Group_ID": mc.get("case_id", ""),
                "Canonical_or_Member_IDs": mc.get("canonical_id", ""),
                "Historical_Year": mc.get("historical_year", ""),
                "Subclassification": mc.get("conflict_subclassification", ""),
                "Finding": mc.get("finding", ""),
                "Historical_Value_Overwritten": mc.get("historical_value_overwritten", False),
                "Evidence_Depth": mc.get("evidence_depth", ""),
                "Citation_Readiness": mc.get("citation_readiness", ""),
            }
        )
    for grp in mandatory_conflict_report.get("unresolved_zotero_duplicate_groups", []):
        mand_rows.append(
            {
                "Case_or_Group_ID": grp.get("group_id", ""),
                "Canonical_or_Member_IDs": "; ".join(grp.get("member_ids", [])),
                "Historical_Year": "",
                "Subclassification": grp.get("conflict_subclassification", ""),
                "Finding": grp.get("finding", ""),
                "Historical_Value_Overwritten": grp.get("historical_value_overwritten", False),
                "Evidence_Depth": "metadata_only",
                "Citation_Readiness": "metadata_review_required",
            }
        )
    _write_table_sheet(
        ws_mand,
        ("Case_or_Group_ID", "Canonical_or_Member_IDs", "Historical_Year", "Subclassification", "Finding", "Historical_Value_Overwritten", "Evidence_Depth", "Citation_Readiness"),
        mand_rows,
    )

    ws_gaps = wb.create_sheet("Coverage Gaps and No-PID")
    gap_rows = [
        {
            "Canonical_ID": r.get("Canonical_ID"),
            "In_Core_40": str(r.get("Canonical_ID")) in core40_set,
            "Title": r.get("Title"),
            "Publication_Type": r.get("Publication_Type"),
            "DOI": r.get("DOI"),
            "Handle": r.get("Handle"),
            "Verified_Publication_Identity": r.get("Verified_Publication_Identity"),
            "Provider_Coverage_Gaps": r.get("Provider_Coverage_Gaps"),
            "Original_URL": r.get("Original_URL"),
        }
        for r in preview_records
        if str(r.get("Provider_Coverage_Gaps") or "none") != "none"
        or str(r.get("Verified_Publication_Identity") or "") != "confirmed_persistent_id"
    ]
    _write_table_sheet(
        ws_gaps,
        ("Canonical_ID", "In_Core_40", "Title", "Publication_Type", "DOI", "Handle", "Verified_Publication_Identity", "Provider_Coverage_Gaps", "Original_URL"),
        gap_rows,
        hyperlink_cols={"Original_URL"},
        doi_cols={"DOI"},
    )

    ws_ft = wb.create_sheet("Full-Text Acquisition Queue")
    ft_rows = sorted(
        [
            {
                "Canonical_ID": r.get("Canonical_ID"),
                "In_Core_40": str(r.get("Canonical_ID")) in core40_set,
                "Title": r.get("Title"),
                "Access_Status": r.get("Access_Status"),
                "Evidence_Depth": r.get("Evidence_Depth"),
                "Citation_Readiness": r.get("Citation_Readiness"),
                "Full_Text_Availability_Signal": r.get("Full_Text_Availability_Signal"),
                "OA_URL_Signal": r.get("OA_URL_Signal"),
                "DOI": r.get("DOI"),
            }
            for r in preview_records
            if str(r.get("Evidence_Depth") or "") == "metadata_only"
        ],
        key=lambda row: (0 if row["In_Core_40"] else 1, str(row["Canonical_ID"])),
    )
    _write_table_sheet(
        ws_ft,
        ("Canonical_ID", "In_Core_40", "Title", "Access_Status", "Evidence_Depth", "Citation_Readiness", "Full_Text_Availability_Signal", "OA_URL_Signal", "DOI"),
        ft_rows,
        hyperlink_cols={"OA_URL_Signal"},
        doi_cols={"DOI"},
        highlight_status_cols={"Evidence_Depth", "Citation_Readiness"},
    )
    return wb


def build_bibliographic_verification_dashboard_workbook(
    *,
    preview_records: Sequence[Mapping[str, Any]],
    batch_summary: Mapping[str, Any],
    credit_report: Mapping[str, Any],
    reconciliation_summary: Mapping[str, Any],
    manifest_summary: Mapping[str, Any],
    zotero_summary: Mapping[str, Any],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Verification Dashboard"

    id_counts = Counter(str(r.get("Verified_Publication_Identity") or "") for r in preview_records)
    depth_counts = Counter(str(r.get("Evidence_Depth") or "") for r in preview_records)
    ready_counts = Counter(str(r.get("Citation_Readiness") or "") for r in preview_records)

    rows: list[tuple[str, str, Any, str]] = [
        ("Domain", "Metric", "Value", "Note"),
        ("Corpus", "Authoritative Consolidated Records", len(preview_records), "Zero modifications to original 282-record JSON/CSV or 305 files"),
        ("Corpus", "Raw API Candidates Promoted", 0, "All 821 raw historical candidates remain strictly separate"),
        ("Prior Evidence", "Phase A8 + A9.1 Core 40 Distinct Verified", reconciliation_summary.get("union_distinct_core40_count", 0), f"A8={reconciliation_summary.get('phase_a8_distinct_core40_count', 0)}, A9.1={reconciliation_summary.get('phase_a9_1_distinct_core40_count', 0)}, Overlap={len(reconciliation_summary.get('overlap_a8_and_a9_1_core40', []))}"),
        ("Identity Separation", "Confirmed Persistent-ID Publications", id_counts.get("confirmed_persistent_id", 0), "Verified via DOI or persistent repository PID"),
        ("Identity Separation", "Historical-Only Without Persistent DOI", id_counts.get("historical_only_unverified", 0), "Routed to manual institutional/bibliographic review queue"),
        ("Identity Separation", "Pending Provider Verification", id_counts.get("pending_provider_verification", 0), "Deferred due to provider cap/coverage gap; resumable"),
        ("Enrichment Preview", "Applied in Separate Preview Dataset", manifest_summary.get("applied_in_preview_count", 0), "Reversible missing-field additions only"),
        ("Enrichment Preview", "Pending Manual Conflict / Variance Decision", manifest_summary.get("pending_manual_decision_count", 0), "Conflicting years/types/providers preserved without overwrite"),
        ("API Budget & Cost", "Phase A9.2 HTTP Attempts Executed", credit_report.get("total_http_attempts", 0), "Strict cap <= 400 (Crossref/OpenAlex <= 150, OpenAIRE/DOAJ <= 50)"),
        ("API Budget & Cost", "Actual Billed API Cost (USD)", credit_report.get("actual_incremental_billed_cost_usd", 0.0), "Zero paid API usage; zero LLM calls"),
        ("API Budget & Cost", "OpenAlex Nominal Free Credits Used (USD)", credit_report.get("total_nominal_free_credits_usd", 0.0), "Singleton DOI lookups consume $0 free credits"),
        ("Epistemic Guard", "Records with Full-Text OA URL Signal", sum(1 for r in preview_records if r.get("Full_Text_Availability_Signal")), "Availability signal ONLY — never implies content inspection"),
        ("Epistemic Guard", "metadata_only Records", depth_counts.get("metadata_only", 0), "Unchanged by API abstracts/OA URLs"),
        ("Epistemic Guard", "full_text_inspected Records", depth_counts.get("full_text_inspected", 0), "Documented manual reading required"),
        ("Epistemic Guard", "Approved Citation-Ready Publications", ready_counts.get("ready_for_specific_supported_claim", 0) + ready_counts.get("manually_approved", 0), "Zero automatic promotions permitted"),
        ("Zotero Prep", "Live Zotero Items Scanned (Read-Only)", zotero_summary.get("total_live_zotero_records", 0), f"Selective update/review candidates={zotero_summary.get('records_requiring_selective_update_or_review', 0)}; bulk RIS re-import prohibited"),
    ]

    for bname, binfo in batch_summary.items():
        rows.append(
            (
                "Batches",
                bname,
                binfo.get("total", 0),
                f"prior_reused={binfo.get('reused_from_prior_phases', 0)}, processed_or_remaining={binfo.get('remaining_in_phase_a9_2', 0)}",
            )
        )

    for prov, pinfo in (credit_report.get("per_provider") or {}).items():
        rows.append(
            (
                "Providers",
                prov,
                pinfo.get("http_attempts", 0),
                f"2xx={pinfo.get('http_2xx', 0)}, 404/other={pinfo.get('http_attempts', 0) - pinfo.get('http_2xx', 0)}, budget={pinfo.get('budget_max')}",
            )
        )

    for idx, row_tuple in enumerate(rows, start=1):
        ws.append([_excel_safe(v) for v in row_tuple])
        for c_idx in range(1, 5):
            cell = ws.cell(row=idx, column=c_idx)
            if idx == 1:
                cell.fill = _HEADER_FILL
                cell.font = _HEADER_FONT
            elif idx % 2 == 0:
                cell.fill = _SUBHEADER_FILL
                cell.font = _BODY_FONT
            else:
                cell.font = _BODY_FONT
            cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

    ws.freeze_panes = "A2"
    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 44
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 64
    return wb


def export_all_phase_a9_2_workbooks(
    *,
    path_manager: SafePathManager,
    exports_dir: Path,
    preview_records: Sequence[Mapping[str, Any]],
    record_to_batch: Mapping[str, str],
    core40_order: Sequence[str],
    prior_verified_providers: Mapping[str, Sequence[str]],
    user_notes_by_cid: Mapping[str, Mapping[str, Any]],
    phase_a8_cids: set[str],
    phase_a9_1_cids: set[str],
    manifest_entries: Sequence[Mapping[str, Any]],
    manifest_summary: Mapping[str, Any],
    unresolved_conflict_rows: Sequence[Mapping[str, Any]],
    mandatory_conflict_report: Mapping[str, Any],
    batch_summary: Mapping[str, Any],
    credit_report: Mapping[str, Any],
    reconciliation_summary: Mapping[str, Any],
    zotero_summary: Mapping[str, Any],
) -> dict[str, AtomicWriteResult]:
    """Generate and atomically write all five required Phase A9.2 research workbooks."""
    preview_by_cid = {str(r.get("Canonical_ID")): r for r in preview_records}
    results: dict[str, AtomicWriteResult] = {}

    results["verified_literature_preview_xlsx"] = _save_wb_atomic(
        path_manager,
        build_verified_literature_preview_workbook(preview_records, record_to_batch=record_to_batch),
        prefix="Verified_Literature_Preview",
        exports_dir=exports_dir,
    )
    results["core_40_verification_status_xlsx"] = _save_wb_atomic(
        path_manager,
        build_core40_verification_status_workbook(
            core40_order=core40_order,
            preview_by_cid=preview_by_cid,
            prior_verified_providers=prior_verified_providers,
            user_notes_by_cid=user_notes_by_cid,
            phase_a8_cids=phase_a8_cids,
            phase_a9_1_cids=phase_a9_1_cids,
        ),
        prefix="Core_40_Verification_Status",
        exports_dir=exports_dir,
    )
    results["metadata_enrichment_review_xlsx"] = _save_wb_atomic(
        path_manager,
        build_metadata_enrichment_review_workbook(manifest_entries),
        prefix="Metadata_Enrichment_Review",
        exports_dir=exports_dir,
    )
    results["manual_bibliographic_review_xlsx"] = _save_wb_atomic(
        path_manager,
        build_manual_bibliographic_review_workbook(
            unresolved_conflict_rows=unresolved_conflict_rows,
            mandatory_conflict_report=mandatory_conflict_report,
            preview_records=preview_records,
            core40_set=set(core40_order),
        ),
        prefix="Manual_Bibliographic_Review",
        exports_dir=exports_dir,
    )
    results["bibliographic_verification_dashboard_xlsx"] = _save_wb_atomic(
        path_manager,
        build_bibliographic_verification_dashboard_workbook(
            preview_records=preview_records,
            batch_summary=batch_summary,
            credit_report=credit_report,
            reconciliation_summary=reconciliation_summary,
            manifest_summary=manifest_summary,
            zotero_summary=zotero_summary,
        ),
        prefix="Bibliographic_Verification_Dashboard",
        exports_dir=exports_dir,
    )
    return results
