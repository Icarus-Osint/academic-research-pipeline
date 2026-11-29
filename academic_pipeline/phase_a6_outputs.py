"""Phase A6 orchestrator generating Excel workbooks, Zotero RIS/BibTeX exports, NotebookLM manifest, and guides."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.bib_exports import (
    build_citation_readiness_report_markdown,
    filter_citation_ready_records,
    filter_new_zotero_sources,
    render_bibtex,
    render_ris,
)
from academic_pipeline.excel_workbooks import (
    build_argument_matrix_workbook,
    build_consolidated_literature_workbook,
    build_core_40_workbook,
    build_estonia_latvia_comparison_workbook,
    build_reading_progress_workbook,
    build_theory_matrix_workbook,
    export_workbook_atomic,
)
from academic_pipeline.notebooklm_prep import (
    build_claim_evidence_register_csv,
    build_notebooklm_manifest,
    build_notebooklm_prompts_markdown,
    build_notebooklm_source_groups_markdown,
    build_start_here_markdown,
    build_zotero_reading_note_template_markdown,
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.reading_management import (
    build_four_week_reading_plan_markdown,
    build_reading_progress_rows,
    load_existing_reading_progress,
    select_core_40_reading_list,
)


@dataclass(frozen=True)
class PhaseA6RunResult:
    summary: dict[str, Any]
    core_40_rows: tuple[dict[str, Any], ...]
    exports: dict[str, AtomicWriteResult]


def run_phase_a6_outputs(
    *,
    consolidated_json_path: Path,
    duplicate_groups_json_path: Path,
    reconciliation_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    existing_reading_progress_path: Path | None = None,
    target_core_count: int = 40,
) -> PhaseA6RunResult:
    """Generate all non-overwriting private Phase A6 Excel, Zotero, NotebookLM, and workflow outputs."""
    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    dup_in = path_manager.resolve_readonly_input(duplicate_groups_json_path, base_root=duplicate_groups_json_path.parent)
    rec_in = path_manager.resolve_readonly_input(reconciliation_json_path, base_root=reconciliation_json_path.parent)

    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    duplicate_groups_doc = json.loads(dup_in.read_text(encoding="utf-8"))
    reconciliation_report = json.loads(rec_in.read_text(encoding="utf-8"))
    consolidated_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}

    core_40_rows, core_summary = select_core_40_reading_list(consolidated_records, target_count=target_core_count)

    existing_progress = {}
    if existing_reading_progress_path is not None and existing_reading_progress_path.exists():
        rp_in = path_manager.resolve_readonly_input(
            existing_reading_progress_path, base_root=existing_reading_progress_path.parent
        )
        existing_progress = load_existing_reading_progress(rp_in)

    reading_progress_rows = build_reading_progress_rows(
        core_40_rows=core_40_rows,
        consolidated_by_id=consolidated_by_id,
        existing_progress=existing_progress,
    )
    reading_progress_by_id = {str(r["Canonical_ID"]): r for r in reading_progress_rows}

    manual_dup_groups = [
        *duplicate_groups_doc.get("probable_groups", []),
        *duplicate_groups_doc.get("possible_review_groups", []),
        *duplicate_groups_doc.get("conflicting_groups", []),
        *duplicate_groups_doc.get("blocked_transitive_groups", []),
    ]
    new_zotero_records, quarantined_ids = filter_new_zotero_sources(consolidated_records, manual_dup_groups)
    biblio_review_records = [dict(r) for r in consolidated_records if r.get("Review_Required")]
    citation_ready_records = filter_citation_ready_records(consolidated_records)
    core_records_full = [consolidated_by_id[str(r["Canonical_ID"])] for r in core_40_rows]

    exports: dict[str, AtomicWriteResult] = {}

    # 1. Reading_Progress.xlsx FIRST so we can reference exact authoritative filename inside Dashboard & START_HERE
    wb_progress = build_reading_progress_workbook(reading_progress_rows)
    exports["reading_progress_xlsx"] = export_workbook_atomic(
        path_manager, wb_progress, prefix="Reading_Progress", exports_dir=exports_dir
    )

    wb_consolidated = build_consolidated_literature_workbook(
        consolidated_records=consolidated_records,
        core_40_rows=core_40_rows,
        reading_progress_rows=reading_progress_rows,
        duplicate_groups_doc=duplicate_groups_doc,
        reconciliation_report=reconciliation_report,
        authoritative_tracker_filename_hint=exports["reading_progress_xlsx"].path.name,
    )
    exports["consolidated_xlsx"] = export_workbook_atomic(
        path_manager, wb_consolidated, prefix="Consolidated_Literature", exports_dir=exports_dir
    )

    exports["core_40_xlsx"] = export_workbook_atomic(
        path_manager, build_core_40_workbook(core_40_rows), prefix="Core_40_Reading_List", exports_dir=exports_dir
    )
    exports["argument_matrix_xlsx"] = export_workbook_atomic(
        path_manager, build_argument_matrix_workbook(core_40_rows), prefix="Argument_Matrix", exports_dir=exports_dir
    )
    exports["theory_matrix_xlsx"] = export_workbook_atomic(
        path_manager, build_theory_matrix_workbook(core_40_rows), prefix="Theory_Matrix", exports_dir=exports_dir
    )
    exports["estonia_latvia_comparison_xlsx"] = export_workbook_atomic(
        path_manager,
        build_estonia_latvia_comparison_workbook(core_40_rows),
        prefix="Estonia_Latvia_Comparison",
        exports_dir=exports_dir,
    )

    exports["four_week_plan_md"] = export_timestamped_text(
        path_manager,
        prefix="Four_Week_Reading_Plan",
        extension=".md",
        text=build_four_week_reading_plan_markdown(core_40_rows),
        output_root=exports_dir,
    )

    # 2. Portable Zotero RIS & BibTeX exports
    exports["consolidated_ris"] = export_timestamped_text(
        path_manager,
        prefix="Consolidated_Literature",
        extension=".ris",
        text=render_ris(consolidated_records),
        output_root=exports_dir,
    )
    exports["consolidated_bib"] = export_timestamped_text(
        path_manager,
        prefix="Consolidated_Literature",
        extension=".bib",
        text=render_bibtex(consolidated_records),
        output_root=exports_dir,
    )
    exports["core_reading_ris"] = export_timestamped_text(
        path_manager,
        prefix="Core_Reading_List",
        extension=".ris",
        text=render_ris(core_records_full),
        output_root=exports_dir,
    )
    exports["new_zotero_ris"] = export_timestamped_text(
        path_manager,
        prefix="New_Zotero_Sources",
        extension=".ris",
        text=render_ris(new_zotero_records),
        output_root=exports_dir,
    )
    exports["biblio_review_ris"] = export_timestamped_text(
        path_manager,
        prefix="Bibliographic_Review_Sources",
        extension=".ris",
        text=render_ris(biblio_review_records),
        output_root=exports_dir,
    )
    if citation_ready_records:
        exports["citation_ready_ris"] = export_timestamped_text(
            path_manager,
            prefix="Citation_Ready_Sources",
            extension=".ris",
            text=render_ris(citation_ready_records),
            output_root=exports_dir,
        )

    exports["citation_readiness_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Citation_Readiness_Report",
        extension=".md",
        text=build_citation_readiness_report_markdown(consolidated_records),
        output_root=exports_dir,
    )

    # 3. NotebookLM Manifest, Source Groups, Prompts, Templates & START_HERE
    manifest = build_notebooklm_manifest(
        core_40_rows=core_40_rows,
        consolidated_by_id=consolidated_by_id,
        reading_progress_by_id=reading_progress_by_id,
    )
    exports["notebooklm_manifest_json"] = export_timestamped_json(
        path_manager, prefix="NotebookLM_Source_Manifest", data=manifest, output_root=exports_dir
    )
    exports["notebooklm_groups_md"] = export_timestamped_text(
        path_manager,
        prefix="NotebookLM_Source_Groups",
        extension=".md",
        text=build_notebooklm_source_groups_markdown(manifest),
        output_root=exports_dir,
    )
    exports["notebooklm_prompts_md"] = export_timestamped_text(
        path_manager,
        prefix="NotebookLM_Reading_Prompts",
        extension=".md",
        text=build_notebooklm_prompts_markdown(),
        output_root=exports_dir,
    )
    exports["zotero_note_template_md"] = export_timestamped_text(
        path_manager,
        prefix="Zotero_Reading_Note_Template",
        extension=".md",
        text=build_zotero_reading_note_template_markdown(),
        output_root=exports_dir,
    )
    exports["claim_evidence_csv"] = export_timestamped_text(
        path_manager,
        prefix="Claim_Evidence_Register",
        extension=".csv",
        text=build_claim_evidence_register_csv(core_40_rows),
        output_root=exports_dir,
    )

    exported_names = {k: v.path.name for k, v in exports.items()}
    exports["start_here_md"] = export_timestamped_text(
        path_manager,
        prefix="START_HERE",
        extension=".md",
        text=build_start_here_markdown(
            exported_names=exported_names,
            core_40_rows=core_40_rows,
            new_zotero_count=len(new_zotero_records),
            quarantined_ids=quarantined_ids,
        ),
        output_root=exports_dir,
    )

    summary = {
        "consolidated_total": len(consolidated_records),
        "core_selection": core_summary,
        "consolidated_xlsx_worksheets": wb_consolidated.sheetnames,
        "zotero_exports_counts": {
            "consolidated_ris": len(consolidated_records),
            "consolidated_bib": len(consolidated_records),
            "core_reading_ris": len(core_records_full),
            "new_zotero_ris": len(new_zotero_records),
            "quarantined_uncertain_canonical_ids": quarantined_ids,
            "bibliographic_review_ris": len(biblio_review_records),
            "citation_ready_count": len(citation_ready_records),
        },
        "notebooklm_manifest_stats": {
            "core_sources_count": manifest["core_sources_count"],
            "lawful_oa_full_text_documented_count": manifest["lawful_oa_full_text_documented_count"],
            "files_needing_manual_acquisition_or_check": manifest["files_needing_manual_acquisition_or_check"],
        },
        "manual_progress_preserved_count": len(existing_progress),
        "exported_file_count": len(exports),
    }

    return PhaseA6RunResult(summary=summary, core_40_rows=tuple(core_40_rows), exports=exports)
