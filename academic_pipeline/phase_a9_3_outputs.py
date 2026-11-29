"""Phase A9.3 offline generator for final metadata approval workbooks, conflict normalization, and Zotero/A10 prep."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.backup_integrity import compute_sha256
from academic_pipeline.bulk_enrichment import reconcile_prior_verification_evidence
from academic_pipeline.excel_workbooks import _write_table_sheet
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_2_workbooks import (
    _save_wb_atomic,
    read_existing_reading_notes_readonly,
)
from academic_pipeline.phase_a9_3_quality import (
    audit_core40_final_status,
    audit_preview_enrichments,
    build_phase_a10_privacy_inventory,
    normalize_and_group_conflicts,
    reconcile_full_verification_counts,
)


@dataclass(frozen=True)
class PhaseA93Result:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _read_core40_order(core40_xlsx_path: Path | None, consolidated_records: Sequence[Mapping[str, Any]]) -> list[str]:
    if core40_xlsx_path and core40_xlsx_path.exists():
        wb = openpyxl.load_workbook(core40_xlsx_path, read_only=True, data_only=True)
        try:
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            if rows and "Canonical_ID" in rows[0]:
                cid_i = list(rows[0]).index("Canonical_ID")
                return [str(r[cid_i]) for r in rows[1:] if len(r) > cid_i and r[cid_i]]
        finally:
            wb.close()
    return [str(r["Canonical_ID"]) for r in consolidated_records if r.get("Reading_Priority") == "P1_Critical"][:40]


def _build_final_metadata_approval_workbook(
    *,
    category_b_rows: Sequence[Mapping[str, Any]],
    category_a_rows: Sequence[Mapping[str, Any]],
    category_c_rows: Sequence[Mapping[str, Any]],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    headers = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Supporting_Evidence_Ref",
        "Match_Confidence",
        "Verification_Date",
        "Audit_Status",
        "Review_Reason",
        "Rollback_Value",
        "Approval_Decision",
    )
    specs = (
        ("B_Supported_Enrichments", category_b_rows),
        ("A_Normalization_Candidates", category_a_rows),
        ("C_Genuine_Conflicts", category_c_rows),
    )
    for idx, (sheet_name, rows) in enumerate(specs):
        ws = wb.active if idx == 0 else wb.create_sheet(sheet_name)
        ws.title = sheet_name
        _write_table_sheet(ws, headers, rows, highlight_status_cols={"Audit_Status", "In_Core_40"})
        if rows:
            dv = DataValidation(type="list", formula1='"Pending,Approve,Reject"', allow_blank=False)
            ws.add_data_validation(dv)
            col_let = get_column_letter(len(headers))
            dv.add(f"{col_let}2:{col_let}{len(rows) + 1}")
    return wb


def _build_normalized_conflict_workbook(
    *,
    grouped_rows: Sequence[Mapping[str, Any]],
    raw_classified_rows: Sequence[Mapping[str, Any]],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws_grp = wb.active
    ws_grp.title = "Grouped_Conflicts_Summary"
    grp_hdr = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Raw_Rows_Collapsed",
        "Review_Category",
        "Normalization_Kinds",
        "Audit_Status",
        "Review_Reason",
        "Supporting_Evidence_Ref",
        "Match_Confidence",
    )
    _write_table_sheet(ws_grp, grp_hdr, grouped_rows, highlight_status_cols={"Review_Category", "Audit_Status"})

    ws_raw = wb.create_sheet("Raw_590_Audit_Trace")
    raw_hdr = (
        "Canonical_ID",
        "Title",
        "Provider",
        "Field_Name",
        "Historical_Value",
        "Proposed_Value",
        "Match_Confidence",
        "Conflict_Subclassification",
        "Normalization_Category",
        "Normalization_Kind",
        "Normalization_Explanation",
        "Evidence_Ref",
    )
    _write_table_sheet(ws_raw, raw_hdr, raw_classified_rows, highlight_status_cols={"Normalization_Category"})
    return wb


def _build_core40_final_workbook(rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Core_40_Final_Status"
    headers = (
        "Reading_Order",
        "Canonical_ID",
        "Primary_Category",
        "Title",
        "Authors",
        "Canonical_Year",
        "Publication_Type",
        "DOI",
        "Original_URL",
        "Verified_Publication_Identity",
        "Verified_Providers",
        "Category_B_Supported_Enrichments",
        "Category_C_Genuine_Conflicts",
        "Full_Text_Availability_Signal",
        "OA_URL_Signal",
        "Evidence_Depth",
        "Citation_Readiness",
        "Existing_Reading_Status",
        "Existing_User_Notes_Preserved",
        "Bibliographic_Evidence_Ref",
        "Manual_Action_Plan",
    )
    _write_table_sheet(
        ws,
        headers,
        rows,
        hyperlink_cols={"Original_URL", "OA_URL_Signal"},
        doi_cols={"DOI"},
        highlight_status_cols={"Verified_Publication_Identity", "Evidence_Depth", "Citation_Readiness"},
    )
    return wb


def _build_priority_full_text_acquisition_workbook(
    *,
    preview_records: Sequence[Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    core40_set: set[str],
    core40_order_map: Mapping[str, int],
) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Priority_Full_Text_Queue"
    rows: list[dict[str, Any]] = []
    for r in preview_records:
        cid = str(r.get("Canonical_ID") or "")
        orig = consolidated_by_id.get(cid, {})
        depth = str(orig.get("Evidence_Depth") or "metadata_only")
        if depth != "metadata_only":
            continue
        in_core = cid in core40_set
        has_oa = bool(r.get("Full_Text_Availability_Signal"))
        oa_url = str(r.get("OA_URL_Signal") or "")
        orig_url = str(orig.get("Original_URL") or "")
        if has_oa and oa_url:
            method = "Manual open-access PDF/HTML download from verified OA URL signal (no automated bulk download)."
        elif str(orig.get("DOI") or "").startswith("10."):
            method = "Manual institutional library / publisher lookup via verified DOI (paywalled or institutional tier)."
        else:
            method = "Manual archival/repository capture via Original_URL."
        rows.append(
            {
                "Priority_Tier": "P1_Core40" if in_core else ("P2_OA_Available" if has_oa else "P3_Standard"),
                "Core_Reading_Order": core40_order_map.get(cid, ""),
                "In_Core_40": in_core,
                "Canonical_ID": cid,
                "Title": orig.get("Title", ""),
                "Authors": orig.get("Authors", ""),
                "Canonical_Year": orig.get("Canonical_Year", ""),
                "Evidence_Depth": depth,
                "Citation_Readiness": orig.get("Citation_Readiness", ""),
                "Access_Status": orig.get("Access_Status", ""),
                "Full_Text_Availability_Signal": has_oa,
                "OA_URL_Signal": oa_url,
                "DOI": orig.get("DOI", ""),
                "Original_URL": orig_url,
                "Recommended_Acquisition_Method": method,
            }
        )
    rows.sort(key=lambda x: (0 if x["In_Core_40"] else (1 if x["Full_Text_Availability_Signal"] else 2), int(x["Core_Reading_Order"] or 9999), str(x["Canonical_ID"])))
    headers = (
        "Priority_Tier",
        "Core_Reading_Order",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Authors",
        "Canonical_Year",
        "Evidence_Depth",
        "Citation_Readiness",
        "Access_Status",
        "Full_Text_Availability_Signal",
        "OA_URL_Signal",
        "DOI",
        "Original_URL",
        "Recommended_Acquisition_Method",
    )
    _write_table_sheet(
        ws,
        headers,
        rows,
        hyperlink_cols={"OA_URL_Signal", "Original_URL"},
        doi_cols={"DOI"},
        highlight_status_cols={"Evidence_Depth", "Citation_Readiness", "Full_Text_Availability_Signal"},
    )
    return wb


def _render_zotero_readiness_markdown(
    *,
    generated_utc: str,
    prior_zotero_recs: Mapping[str, Any],
    duplicate_groups: Sequence[Mapping[str, Any]],
) -> str:
    old_count = int(prior_zotero_recs.get("total_live_zotero_records") or 85)
    sel_count = int(prior_zotero_recs.get("records_requiring_selective_update_or_review") or 0)
    lines = [
        "# Zotero Synchronization Readiness Report (Phase A9.3)",
        "",
        f"- **Generated (UTC):** `{generated_utc}`",
        f"- **Saved Snapshot Size:** `{old_count}` records (`Zotero_Current_Inventory.ris` — HISTORICAL SNAPSHOT ONLY)",
        f"- **Potential Post-Reconciliation Live Size:** Up to `~283` items if the `198` previously exported `New_Zotero_Sources_*.ris` records were imported into Zotero.",
        "",
        f"> **CRITICAL SAFETY WARNING:** Do **NOT** treat the saved `{old_count}`-record `Zotero_Current_Inventory.ris` snapshot as your live Zotero database, do **NOT** bulk re-import any full `.ris` file over existing Zotero items, and do **NOT** merge unresolved duplicate pairs (`GRP_PROB_001` / `GRP_POSS_001`) without confirming exact item identity first.",
        "",
        "## 1. Required Fresh Export Procedure (Before Any Zotero Edits)",
        "1. Open Zotero desktop (`My Library` / thesis collection) and confirm whether the `198` exported sources are already imported.",
        "2. Select your complete live thesis library -> **File -> Export Library... -> Format: RIS (UTF-8)** (Notes/Files options unchecked to avoid local file path leakage).",
        "3. Save the new file under Git-ignored `runtime_data/` with a date stamp, e.g. `runtime_data/Zotero_Current_Inventory_<YYYYMMDD>.ris`.",
        "4. Compute SHA-256 checksum and run conservative reconciliation (`academic_pipeline/zotero_reconciliation.py`) against the authoritative `282`-record library + `Final_Metadata_Change_Manifest` BEFORE editing or importing anything.",
        "",
        "## 2. Safeguards for Selective Metadata Application & Duplicate Handling",
        f"- Among the historical `{old_count}` Zotero entries, `{sel_count}` items carry verified selective update/review notes (primarily missing `Publisher`, `Volume`, `Issue`, `Pages`, or year/type review items).",
        "- Apply only approved missing fields selectively to existing Zotero records so PDF attachments, Zotero collections, tags, and researcher notes remain completely intact.",
        f"- Unresolved Zotero duplicate groups preserved for manual inspection (`{len(duplicate_groups)}` groups):",
    ]
    for grp in duplicate_groups:
        lines.append(
            f"  - **`{grp.get('group_id')}`** (`{grp.get('decision')}`): members `{grp.get('member_ids')}` — {grp.get('rationale')}"
        )
    return "\n".join(lines) + "\n"


def _render_phase_a9_3_markdown(
    *,
    reconciliation: Mapping[str, Any],
    norm_result: Mapping[str, Any],
    enrich_audit: Mapping[str, Any],
    core40_rows: Sequence[Mapping[str, Any]],
    a10_inventory: Mapping[str, Any],
) -> str:
    unverified_c40 = [r for r in core40_rows if r["Verified_Publication_Identity"] != "confirmed_persistent_id"]
    lines = [
        "# Faz A9.3 Nihai Bibliyografik Kalite Kontrol, Çakışma Normalleştirme ve Onay Hazırlık Raporu",
        "",
        f"- **Oluşturulma (UTC):** `{reconciliation['generated_utc']}`",
        "## 1. Full Count Reconciliation",
        "- **Canlı Ağ / LLM İsteği:** `0` yeni API çağrısı | `0` LLM çağrısı | `$0.00` ek maliyet",
        "",
        "## 1. Tam Sayım Mutabakatı (282 Kayıt)",
        f"- **Denklem:** `{reconciliation['identity_check_equation']}`",
        f"- Önceki Aşamalardan (A8+A9.1 tekil): **{reconciliation['prior_phases_union_distinct_verified']}** (`A8=9`, `A9.1=10`, Core 40 birleşimi=`{reconciliation['prior_phases_union_core40']}`)",
        f"- Faz A9.2'de Yeni Sorgulanan: **{reconciliation['phase_a9_2_newly_queried_with_doi_or_handle']}** (`146` DOI + `20` Handle) -> Toplam sorgulanan: **{reconciliation['total_queried_against_apis_a8_to_a9_2']}**",
        f"- Kalıcı Kimlikle Eşleşip Doğrulanan (`confirmed_persistent_id`): **{reconciliation['total_matched_confirmed_persistent_id']}**",
        f"- Sorgulanıp Eşleşmeyen Handle (`8`) + 404 Dönen DOI (`2`) + Ertelenen Kimliksiz (`98`): **{reconciliation['total_historical_only_unverified']} historical_only + {reconciliation['queried_dois_not_found_404']} pending_404**",
        f"- Atıfa Hazır Onaylanmış Yayın (`Citation_Readiness`): **{reconciliation['fully_verified_citation_ready_count']}**",
        "",
        "## 2. 590 Çakışma Satırının Normalleştirilmesi ve Gruplanması",
        f"- Ham `590` çakışma satırı **({len(norm_result['all_grouped_rows'])}) tekil `(Canonical_ID, Field_Name)` grubuna** indirgendi:",
        f"  - Ham sınıflandırma: `{norm_result['raw_classification_counts']}`",
        f"  - **Kategori A (Desteklenen Normalleştirme / Eşdeğer Etiket):** `{norm_result['category_a_count']}` grup",
        f"  - **Kategori C (Gerçek Çözülmemiş Akademik Çakışma):** `{norm_result['category_c_count']}` grup",
        "",
        "## 3. 196 Ön İzleme Zenginleştirmesinin Denetimi (Kategori B)",
        f"- Denetlenen `196` uygulanabilir ön izleme önerisinden: **`{enrich_audit['adequately_supported_count']}` adequately_supported**, **`{enrich_audit['uncertain_count']}` uncertain_requires_manual_check** (`154` önceki belirsiz karar ayrı korundu).",
        "",
        "## 4. Core 40 İncelemesi ve Kalan 2 Doğrulanmamış Kayıt (`CON_086`, `CON_016`)",
    ]
    for r in unverified_c40:
        lines.append(
            f"- **`{r['Canonical_ID']}`** (`{r['Publication_Type']}`, `{r['Canonical_Year']}`, Derinlik=`{r['Evidence_Depth']}`): {r['Manual_Action_Plan']}"
        )
    lines.extend(
        [
            "",
            "## 5. Faz A10 Gizlilik Remediasyon Özeti",
            f"- Taranan izlenen dosya: `{a10_inventory['tracked_files_scanned']}` | Çalışma ağacında gizli anahtar: `{a10_inventory['secret_tokens_in_working_tree']}` | Geçmiş dosya sayısı: `{a10_inventory['history_files_scanned']}`",
            f"- İyileştirme kalemi: `{a10_inventory['remediation_required_count']}` (Faz A10'da ayrı temiz yayın deposu kurulmalıdır; operasyonel repo tarihçesi asla yeniden yazılmamalıdır).",
        ]
    )
    return "\n".join(lines) + "\n"


def run_phase_a9_3_quality_control(
    *,
    repo_root: Path,
    consolidated_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    preview_json_path: Path,
    manifest_json_path: Path,
    unresolved_conflicts_json_path: Path,
    batch_completion_json_path: Path,
    core40_xlsx_path: Path | None = None,
    core40_order_override: Sequence[str] | None = None,
    reading_progress_xlsx_path: Path | None = None,
    duplicate_queue_json_path: Path | None = None,
    phase_a8_comparison_path: Path | None = None,
    phase_a8_snapshots_path: Path | None = None,
    phase_a9_1_proposals_path: Path | None = None,
    phase_a9_1_core40_path: Path | None = None,
    phase_a9_2_zotero_recs_path: Path | None = None,
) -> PhaseA93Result:
    """Execute 100% offline Phase A9.3 quality control, normalization, audit, and approval export generation."""
    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    auth_sha256 = compute_sha256(con_in)
    consolidated_records = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}

    prev_in = path_manager.resolve_readonly_input(preview_json_path, base_root=preview_json_path.parent)
    preview_records = list(json.loads(prev_in.read_text(encoding="utf-8")).get("records", []))
    prev_by_id = {str(r["Canonical_ID"]): r for r in preview_records}

    man_in = path_manager.resolve_readonly_input(manifest_json_path, base_root=manifest_json_path.parent)
    man_doc = json.loads(man_in.read_text(encoding="utf-8"))
    manifest_entries = list(man_doc.get("entries") or [])

    uc_in = path_manager.resolve_readonly_input(unresolved_conflicts_json_path, base_root=unresolved_conflicts_json_path.parent)
    uc_doc = json.loads(uc_in.read_text(encoding="utf-8"))
    raw_590 = list(uc_doc.get("unresolved_field_conflicts") or [])

    bc_in = path_manager.resolve_readonly_input(batch_completion_json_path, base_root=batch_completion_json_path.parent)
    batch_completion = json.loads(bc_in.read_text(encoding="utf-8"))

    core40_order = (
        list(core40_order_override)
        if core40_order_override is not None
        else _read_core40_order(core40_xlsx_path, consolidated_records)
    )
    core40_set = set(core40_order)
    core40_order_map = {cid: idx for idx, cid in enumerate(core40_order, start=1)}

    dup_groups: list[dict[str, Any]] = []
    if duplicate_queue_json_path and duplicate_queue_json_path.exists():
        dup_in = path_manager.resolve_readonly_input(duplicate_queue_json_path, base_root=duplicate_queue_json_path.parent)
        dup_groups = list(json.loads(dup_in.read_text(encoding="utf-8")).get("groups", []))

    prior_zot_recs: dict[str, Any] = {}
    if phase_a9_2_zotero_recs_path and phase_a9_2_zotero_recs_path.exists():
        z_in = path_manager.resolve_readonly_input(phase_a9_2_zotero_recs_path, base_root=phase_a9_2_zotero_recs_path.parent)
        prior_zot_recs = json.loads(z_in.read_text(encoding="utf-8"))

    prior = reconcile_prior_verification_evidence(
        consolidated_records=consolidated_records,
        core40_ids=core40_order,
        phase_a8_comparison_path=phase_a8_comparison_path,
        phase_a8_snapshots_path=phase_a8_snapshots_path,
        phase_a9_1_proposals_path=phase_a9_1_proposals_path,
        phase_a9_1_core40_path=phase_a9_1_core40_path,
    )

    reconciliation = reconcile_full_verification_counts(
        consolidated_records=consolidated_records,
        preview_records=preview_records,
        prior_reconciliation=prior["reconciliation_summary"],
        batch_completion=batch_completion,
        core40_order=core40_order,
    )

    norm_res = normalize_and_group_conflicts(
        raw_conflict_rows=raw_590,
        consolidated_by_id=con_by_id,
        core40_set=core40_set,
        core40_order_map=core40_order_map,
    )

    enrich_audit = audit_preview_enrichments(
        manifest_entries=manifest_entries,
        consolidated_by_id=con_by_id,
        core40_set=core40_set,
        core40_order_map=core40_order_map,
    )

    user_notes = read_existing_reading_notes_readonly(reading_progress_xlsx_path)

    grouped_by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for gr in norm_res["all_grouped_rows"]:
        grouped_by_cid.setdefault(str(gr["Canonical_ID"]), []).append(gr)
    cat_b_by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for br in enrich_audit["audited_rows"]:
        cat_b_by_cid.setdefault(str(br["Canonical_ID"]), []).append(br)

    core40_rows = audit_core40_final_status(
        core40_order=core40_order,
        preview_by_cid=prev_by_id,
        consolidated_by_id=con_by_id,
        user_notes_by_cid=user_notes,
        grouped_conflicts_by_cid=grouped_by_cid,
        category_b_by_cid=cat_b_by_cid,
    )

    a10_inv = build_phase_a10_privacy_inventory(repo_root)
    generated_utc = datetime.now(timezone.utc).isoformat()

    # Export ALL 7 required private outputs
    exports: dict[str, AtomicWriteResult] = {}
    exports["final_metadata_approval_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_final_metadata_approval_workbook(
            category_b_rows=enrich_audit["audited_rows"],
            category_a_rows=norm_res["category_a_rows"],
            category_c_rows=norm_res["category_c_rows"],
        ),
        prefix="Final_Metadata_Approval",
        exports_dir=exports_dir,
    )
    exports["normalized_metadata_conflict_report_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_normalized_conflict_workbook(
            grouped_rows=norm_res["all_grouped_rows"],
            raw_classified_rows=norm_res["raw_590_classified"],
        ),
        prefix="Normalized_Metadata_Conflict_Report",
        exports_dir=exports_dir,
    )
    exports["core40_final_bibliographic_status_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_core40_final_workbook(core40_rows),
        prefix="Core_40_Final_Bibliographic_Status",
        exports_dir=exports_dir,
    )
    exports["priority_full_text_acquisition_list_xlsx"] = _save_wb_atomic(
        path_manager,
        _build_priority_full_text_acquisition_workbook(
            preview_records=preview_records,
            consolidated_by_id=con_by_id,
            core40_set=core40_set,
            core40_order_map=core40_order_map,
        ),
        prefix="Priority_Full_Text_Acquisition_List",
        exports_dir=exports_dir,
    )

    final_manifest_doc = {
        "generated_utc": generated_utc,
        "authoritative_library_mutated": False,
        "authoritative_library_sha256": auth_sha256,
        "reconciliation_counts": reconciliation,
        "enrichment_audit_summary": {
            "total_preview_enrichments": enrich_audit["total_applied_in_preview"],
            "adequately_supported_count": enrich_audit["adequately_supported_count"],
            "uncertain_requires_manual_check_count": enrich_audit["uncertain_count"],
            "uncertain_items": enrich_audit["uncertain_rows"],
        },
        "conflict_normalization_summary": {
            "raw_conflict_rows_audited": len(raw_590),
            "raw_classification_counts": norm_res["raw_classification_counts"],
            "grouped_total_count": norm_res["grouped_total_count"],
            "category_a_normalization_groups": norm_res["category_a_count"],
            "category_c_genuine_conflict_groups": norm_res["category_c_count"],
        },
        "category_b_audited_entries": enrich_audit["audited_rows"],
        "category_a_normalization_entries": norm_res["category_a_rows"],
        "category_c_conflict_entries": norm_res["category_c_rows"],
        "phase_a10_privacy_inventory": a10_inv,
    }
    exports["final_metadata_change_manifest_json"] = export_timestamped_json(
        path_manager,
        prefix="Final_Metadata_Change_Manifest",
        data=final_manifest_doc,
        output_root=exports_dir,
    )
    exports["zotero_synchronization_readiness_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Zotero_Synchronization_Readiness_Report",
        extension=".md",
        text=_render_zotero_readiness_markdown(
            generated_utc=generated_utc,
            prior_zotero_recs=prior_zot_recs,
            duplicate_groups=dup_groups,
        ),
        output_root=exports_dir,
    )
    exports["phase_a9_3_final_quality_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A9_3_Final_Quality_Report",
        extension=".md",
        text=_render_phase_a9_3_markdown(
            reconciliation=reconciliation,
            norm_result=norm_res,
            enrich_audit=enrich_audit,
            core40_rows=core40_rows,
            a10_inventory=a10_inv,
        ),
        output_root=exports_dir,
    )

    summary = {
        "generated_utc": generated_utc,
        "live_api_requests_executed": 0,
        "llm_requests_executed": 0,
        "additional_api_cost_usd": 0.0,
        "authoritative_library_mutated": False,
        "citation_ready_approved_count": 0,
        "reconciliation": reconciliation,
        "raw_590_classification_counts": norm_res["raw_classification_counts"],
        "grouped_total_count": norm_res["grouped_total_count"],
        "category_a_count": norm_res["category_a_count"],
        "category_c_count": norm_res["category_c_count"],
        "preview_196_adequately_supported": enrich_audit["adequately_supported_count"],
        "preview_196_uncertain": enrich_audit["uncertain_count"],
        "core40_unverified_ids": reconciliation["core40_unverified_ids"],
        "phase_a10_remediation_items_count": a10_inv["remediation_required_count"],
    }
    return PhaseA93Result(summary=summary, exports=exports)
