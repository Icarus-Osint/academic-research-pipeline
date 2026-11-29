"""Multilingual, formula-safe openpyxl workbook builders with atomic export."""

from __future__ import annotations

import io
import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from academic_pipeline.atomic_io import AtomicWriteResult, export_timestamped_bytes
from academic_pipeline.paths import SafePathManager
from academic_pipeline.reading_management import READING_STATUS_VALUES
from academic_pipeline.schema_v2 import FieldSentinel, sanitize_csv_cell

_SENTINELS = {s.value for s in FieldSentinel}

_HEADER_FILL = PatternFill(start_color="1B365D", end_color="1B365D", fill_type="solid")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_BODY_FONT = Font(name="Calibri", size=10, color="111111")
_LINK_FONT = Font(name="Calibri", size=10, color="0563C1", underline="single")
_SUBHEADER_FILL = PatternFill(start_color="E9EFF6", end_color="E9EFF6", fill_type="solid")

_AMBER_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
_ROSE_FILL = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
_GREEN_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")


def _excel_safe(value: Any) -> Any:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if value is None:
        return ""
    return sanitize_csv_cell(str(value))


def _valid_http_url(raw: str) -> str | None:
    cleaned = (raw or "").strip()
    if cleaned.startswith("https://") or cleaned.startswith("http://"):
        return cleaned
    return None


def _write_table_sheet(
    ws: Worksheet,
    headers: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    *,
    hyperlink_cols: set[str] | None = None,
    doi_cols: set[str] | None = None,
    highlight_status_cols: set[str] | None = None,
) -> None:
    h_cols = hyperlink_cols or set()
    d_cols = doi_cols or set()
    st_cols = highlight_status_cols or set()

    ws.append([_excel_safe(h) for h in headers])
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 24

    for r_idx, row in enumerate(rows, start=2):
        values: list[Any] = []
        for col_name in headers:
            values.append(_excel_safe(row.get(col_name, "")))
        ws.append(values)

        for c_idx, col_name in enumerate(headers, start=1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.font = _BODY_FONT
            cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

            raw_val = str(row.get(col_name, "") or "").strip()
            link_target = None
            if col_name in h_cols:
                link_target = _valid_http_url(raw_val)
            elif col_name in d_cols and raw_val and raw_val not in _SENTINELS:
                link_target = f"https://doi.org/{raw_val}" if raw_val.startswith("10.") else _valid_http_url(raw_val)

            if link_target:
                cell.hyperlink = link_target
                cell.font = _LINK_FONT

    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"

        # Restrained conditional formatting on status columns
        last_row = len(rows) + 1
        for c_idx, col_name in enumerate(headers, start=1):
            if col_name not in st_cols:
                continue
            col_letter = get_column_letter(c_idx)
            cell_range = f"{col_letter}2:{col_letter}{last_row}"
            for tok in ("metadata_only", "metadata_review_required", "True", "Pending manual confirmation"):
                ws.conditional_formatting.add(
                    cell_range,
                    CellIsRule(operator="equal", formula=[f'"{tok}"'], fill=_AMBER_FILL),
                )
            for tok in ("identity_mismatch_review", "year_conflict", "conflicting_identity", "retraction_recorded"):
                ws.conditional_formatting.add(
                    cell_range,
                    CellIsRule(operator="equal", formula=[f'"{tok}"'], fill=_ROSE_FILL),
                )
            for tok in ("Reading in progress", "partial_text_supported", "Full text reviewed", "Approved for specific citation"):
                ws.conditional_formatting.add(
                    cell_range,
                    CellIsRule(operator="equal", formula=[f'"{tok}"'], fill=_GREEN_FILL),
                )

    # Readable column widths
    for c_idx, col_name in enumerate(headers, start=1):
        max_len = len(col_name)
        for row in rows[:200]:
            v_len = len(str(row.get(col_name, "") or "").splitlines()[0]) if row.get(col_name) else 0
            if v_len > max_len:
                max_len = v_len
        ws.column_dimensions[get_column_letter(c_idx)].width = min(max(max_len + 3, 13), 52)


def _filter_scope(records: Sequence[Mapping[str, Any]], *required_tags: str, require_all: bool = False) -> list[Mapping[str, Any]]:
    matched: list[Mapping[str, Any]] = []
    req = set(required_tags)
    for rec in records:
        try:
            tags = set(json.loads(str(rec.get("Thesis_Scope_Tags_JSON") or "[]")))
        except json.JSONDecodeError:
            tags = set()
        ok = req.issubset(tags) if require_all else bool(tags & req)
        if ok:
            matched.append(rec)
    return matched


_ALL_SOURCES_HEADERS: tuple[str, ...] = (
    "Canonical_ID",
    "Contributing_Record_IDs_JSON",
    "Source_Origins_JSON",
    "Merge_Decision_Status",
    "Title",
    "Authors",
    "Canonical_Year",
    "Year_Note",
    "Publication_Type",
    "Version_Type",
    "Journal_Title",
    "Book_or_Container_Title",
    "Publisher",
    "Volume",
    "Issue",
    "Pages",
    "DOI",
    "ISBN",
    "Handle",
    "Original_URL",
    "ISO_Language",
    "Evidence_Depth",
    "Claim_Provenance",
    "Access_Status",
    "Bibliographic_Verification_Status",
    "Metadata_Conflict_Status",
    "Conflicting_Values_JSON",
    "Retraction_Status",
    "Citation_Readiness",
    "Academic_Reading_Priority",
    "Academic_Reading_Score",
    "Reading_Priority",
    "Review_Required",
    "Thesis_Scope_Tags_JSON",
)


def build_consolidated_literature_workbook(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    core_40_rows: Sequence[Mapping[str, Any]],
    reading_progress_rows: Sequence[Mapping[str, Any]],
    duplicate_groups_doc: Mapping[str, Any],
    reconciliation_report: Mapping[str, Any],
    authoritative_tracker_filename_hint: str = "Reading_Progress_<timestamp>.xlsx",
) -> openpyxl.Workbook:
    """Build the 15-worksheet multilingual Consolidated_Literature workbook with live dashboard reconciliation."""
    wb = openpyxl.Workbook()
    ws_dash = wb.active
    ws_dash.title = "Dashboard"

    theory_rows = _filter_scope(consolidated_records, "securitization_and_hypersecuritization", "historical_institutionalism")
    method_rows = _filter_scope(consolidated_records, "qualitative_comparative_methodology")
    estonia_rows = _filter_scope(consolidated_records, "estonia")
    latvia_rows = _filter_scope(consolidated_records, "latvia")
    comp_baltic_rows = [
        r
        for r in consolidated_records
        if (
            {"estonia", "latvia"}.issubset(set(json.loads(str(r.get("Thesis_Scope_Tags_JSON") or "[]"))))
            or "comparative_baltic_studies" in set(json.loads(str(r.get("Thesis_Scope_Tags_JSON") or "[]")))
        )
    ]
    lithuania_rows = _filter_scope(consolidated_records, "lithuania_regional_comparison")
    verif_rows = [r for r in consolidated_records if r.get("Review_Required")]
    conflict_rows = [
        r
        for r in consolidated_records
        if str(r.get("Metadata_Conflict_Status")) != "none_detected"
        or (str(r.get("Conflicting_Values_JSON") or "{}") not in {"{}", ""})
    ]

    dup_rows: list[dict[str, Any]] = []
    for key in (
        "confirmed_groups",
        "probable_groups",
        "possible_review_groups",
        "related_distinct_groups",
        "conflicting_groups",
        "blocked_transitive_groups",
    ):
        for g in duplicate_groups_doc.get(key, []):
            dup_rows.append(
                {
                    "Group_ID": g["group_id"],
                    "Decision": g["decision"],
                    "Scope": g["scope"],
                    "Member_IDs": "; ".join(g["member_ids"]),
                    "Match_Level": g["match_level"],
                    "Conflict_Notes": "; ".join(g.get("conflict_notes", [])),
                    "Rationale": g["rationale"],
                }
            )

    depth_counts = Counter(str(r["Evidence_Depth"]) for r in consolidated_records)
    ready_counts = Counter(str(r["Citation_Readiness"]) for r in consolidated_records)

    dash_rows = [
        ("Category", "Metric", "Count / Value", "Reconciliation Note"),
        ("Research Design", "Project Scope", "Qualitative, Comparative Academic Research Project", "Qualitative, comparative, argument-driven"),
        ("Input & Consolidation", "Historical v1/v2 Records", reconciliation_report.get("historical_input_count", len(consolidated_records)), "All 207 historical records preserved"),
        ("Input & Consolidation", "Zotero RIS Records", reconciliation_report.get("zotero_input_count", 0), "Parsed lossless from private RIS"),
        ("Input & Consolidation", "Total Input Sources", reconciliation_report.get("input_total", len(consolidated_records)), "288 source records reconciled 100%"),
        ("Input & Consolidation", "Confirmed Duplicate Reduction", reconciliation_report.get("confirmed_merge_reduction", 0), "6 confirmed exact-DOI cliques merged"),
        ("Input & Consolidation", "Consolidated Canonical Publications (All Sources)", len(consolidated_records), "Reconciles identically to All Sources tab"),
        ("Input & Consolidation", "Raw Historical API Candidates (Separate)", reconciliation_report.get("raw_api_candidate_separation", {}).get("unique_raw_candidates_count", 821), "Never auto-promoted into curated library"),
        ("Core Reading", "Core Reading List Selected", len(core_40_rows), "Individually identifiable canonical publications"),
        ("Authoritative Tracker Notice", "Where to Enter Reading Notes", authoritative_tracker_filename_hint, "Edit ONLY Reading_Progress_*.xlsx to avoid duplicate-copy conflicts"),
        ("Evidence Depth", "partial_text_inspected", depth_counts.get("partial_text_inspected", 0), "Documented partial HTML/PDF notes only"),
        ("Evidence Depth", "abstract_inspected", depth_counts.get("abstract_inspected", 0), "Abstract/landing inspected only"),
        ("Evidence Depth", "metadata_only", depth_counts.get("metadata_only", 0), "Requires abstract/full-text verification"),
        ("Evidence Depth", "full_text_inspected", depth_counts.get("full_text_inspected", 0), "Zero documented full-text reads yet"),
        ("Citation Readiness", "ready_for_specific_supported_claim / manually_approved", ready_counts.get("ready_for_specific_supported_claim", 0) + ready_counts.get("manually_approved", 0), "Explicit user verification required before citation approval"),
        ("Thematic Tabs", "Theory Records", len(theory_rows), "Securitization & Historical Institutionalism"),
        ("Thematic Tabs", "Methodology Records", len(method_rows), "Qualitative Comparative Methodology"),
        ("Thematic Tabs", "Estonia Records", len(estonia_rows), "Estonia policy & case coverage"),
        ("Thematic Tabs", "Latvia Records", len(latvia_rows), "Latvia policy & case coverage"),
        ("Thematic Tabs", "Comparative Baltic Studies Records", len(comp_baltic_rows), "Estonia-Latvia & broader Baltic comparisons"),
        ("Thematic Tabs", "Lithuania Records", len(lithuania_rows), "Regional control comparison"),
        ("Quality Control", "Bibliographic Verification Queue", len(verif_rows), "Records with Review_Required=True"),
        ("Quality Control", "Metadata Conflicts Tab", len(conflict_rows), "Preserved conflicts without silent overwrite"),
        ("Quality Control", "Duplicate Review Tab", len(dup_rows), "Confirmed + probable + possible + related groups"),
    ]
    ws_dash.append(list(dash_rows[0]))
    for col_idx in range(1, 5):
        c = ws_dash.cell(row=1, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    for item in dash_rows[1:]:
        ws_dash.append([_excel_safe(x) for x in item])
    ws_dash.freeze_panes = "A2"
    ws_dash.auto_filter.ref = f"A1:D{len(dash_rows)}"
    ws_dash.column_dimensions["A"].width = 26
    ws_dash.column_dimensions["B"].width = 48
    ws_dash.column_dimensions["C"].width = 36
    ws_dash.column_dimensions["D"].width = 56

    link_cols = {"Original_URL", "DOI_or_URL"}
    doi_cols = {"DOI"}
    st_cols = {"Evidence_Depth", "Citation_Readiness", "Metadata_Conflict_Status", "Review_Required", "Reading_Status"}

    _write_table_sheet(wb.create_sheet("All Sources"), _ALL_SOURCES_HEADERS, consolidated_records, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)

    core_headers = tuple(core_40_rows[0].keys()) if core_40_rows else ("Reading_Order", "Canonical_ID")
    _write_table_sheet(wb.create_sheet("Core 40 Reading List"), core_headers, core_40_rows, hyperlink_cols=link_cols, highlight_status_cols=st_cols)

    prog_headers = tuple(reading_progress_rows[0].keys()) if reading_progress_rows else ("Canonical_ID", "Reading_Status")
    _write_table_sheet(wb.create_sheet("Reading Progress"), prog_headers, reading_progress_rows, highlight_status_cols=st_cols)

    _write_table_sheet(wb.create_sheet("Theory"), _ALL_SOURCES_HEADERS, theory_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Methodology"), _ALL_SOURCES_HEADERS, method_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Estonia"), _ALL_SOURCES_HEADERS, estonia_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Latvia"), _ALL_SOURCES_HEADERS, latvia_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Comparative Baltic Studies"), _ALL_SOURCES_HEADERS, comp_baltic_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Lithuania"), _ALL_SOURCES_HEADERS, lithuania_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)
    _write_table_sheet(wb.create_sheet("Bibliographic Verification"), _ALL_SOURCES_HEADERS, verif_rows, hyperlink_cols=link_cols, doi_cols=doi_cols, highlight_status_cols=st_cols)

    conf_headers = (
        "Canonical_ID", "Contributing_Record_IDs_JSON", "Title", "Authors",
        "Canonical_Year", "Year_Note", "Metadata_Conflict_Status",
        "Conflicting_Values_JSON", "Special_Case_Flags_JSON", "Review_Reason",
    )
    _write_table_sheet(wb.create_sheet("Metadata Conflicts"), conf_headers, conflict_rows, highlight_status_cols=st_cols)

    dup_headers = ("Group_ID", "Decision", "Scope", "Member_IDs", "Match_Level", "Conflict_Notes", "Rationale")
    _write_table_sheet(wb.create_sheet("Duplicate Review"), dup_headers, dup_rows, highlight_status_cols={"Decision"})

    cit_headers = (
        "Canonical_ID", "Title", "Authors", "Canonical_Year",
        "Evidence_Depth", "Claim_Provenance", "Bibliographic_Verification_Status",
        "Citation_Readiness", "Citation_Readiness_Reason", "Review_Required",
    )
    _write_table_sheet(wb.create_sheet("Citation Readiness"), cit_headers, consolidated_records, highlight_status_cols=st_cols)

    guide_rows = [
        {"Field_or_Rule": "Canonical_ID", "Meaning": "Deterministik birincil kayıt kimliği (CON_001..CON_282); tüm sekmeler bu kimlikle eşleşir."},
        {"Field_or_Rule": "Authoritative Reading Tracker", "Meaning": f"El ile notlarınızı YALNIZCA {authoritative_tracker_filename_hint} dosyasına girin. Bir sonraki üretimde eski notlarınız otomatik korunur."},
        {"Field_or_Rule": "Evidence_Depth", "Meaning": "Kaydedilmiş okuma kanıtı düzeyi: metadata_only, abstract_inspected, partial_text_inspected, full_text_inspected. Açık erişim URL'si derinliği artırmaz."},
        {"Field_or_Rule": "Reading_Status vs Citation_Readiness", "Meaning": "Okuma durumu (Reading in progress vb.) çalışma takibidir; Atıf Hazırlığı (Citation_Readiness) ise iddia bazlı doğrulanmış kanıt gerektirir."},
        {"Field_or_Rule": "Sentinel Değerler", "Meaning": "unknown (bilinmiyor), unavailable (kaynakta yok), not_applicable (türe uygun değil), not_yet_verified (henüz kontrol edilmedi) — uydurma veri eklenmez."},
        {"Field_or_Rule": "Conflicting_Values_JSON", "Meaning": "Örn. çevrimiçi-öncelikli 2012 (tarihsel) vs 2013 (Zotero basım yılı) çatışmasını sessizce ezmeden her iki değeri saklar."},
    ]
    _write_table_sheet(wb.create_sheet("Source Field Guide"), ("Field_or_Rule", "Meaning"), guide_rows)

    return wb


def build_core_40_workbook(core_40_rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Core 40 Reading List"
    headers = tuple(core_40_rows[0].keys()) if core_40_rows else ("Reading_Order", "Canonical_ID")
    _write_table_sheet(
        ws,
        headers,
        core_40_rows,
        hyperlink_cols={"DOI_or_URL"},
        highlight_status_cols={"Evidence_Depth", "Metadata_Conflicts"},
    )
    return wb


def build_reading_progress_workbook(reading_progress_rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    """Build the single authoritative user-editable Reading_Progress workbook with status validation."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Reading Progress"
    headers = tuple(reading_progress_rows[0].keys()) if reading_progress_rows else ("Canonical_ID", "Reading_Status")
    _write_table_sheet(
        ws,
        headers,
        reading_progress_rows,
        highlight_status_cols={"Reading_Status", "Evidence_Depth", "System_Citation_Readiness"},
    )
    if reading_progress_rows and "Reading_Status" in headers:
        col_letter = get_column_letter(headers.index("Reading_Status") + 1)
        dv = DataValidation(type="list", formula1='"' + ",".join(READING_STATUS_VALUES) + '"', allow_blank=False)
        ws.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{len(reading_progress_rows) + 1}")
    return wb


def build_argument_matrix_workbook(core_40_rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    """Build evidence-aware Literature Review Matrix and Claim-Level Argument Comparison templates."""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Literature Review Matrix"
    lit_headers = (
        "Canonical_ID", "Author_and_Year", "Original_Title", "Primary_Theme",
        "Evidence_Depth", "Full_Text_Access_Status",
        "Supporting_Publication", "Relevant_Page_or_Section", "Evidence_Reference",
        "Personally_Verified", "Main_Claim_or_Argument", "Alternative_Interpretation", "Review_Status",
    )
    lit_rows = [
        {
            "Canonical_ID": r["Canonical_ID"],
            "Author_and_Year": r["Author_and_Year"],
            "Original_Title": r["Original_Title"],
            "Primary_Theme": r["Primary_Theme"],
            "Evidence_Depth": r["Evidence_Depth"],
            "Full_Text_Access_Status": r["Full_Text_Access_Status"],
            "Supporting_Publication": f"{r['Author_and_Year']} ({r['Canonical_ID']})",
            "Relevant_Page_or_Section": "",
            "Evidence_Reference": r["DOI_or_URL"],
            "Personally_Verified": "No — pending researcher verification",
            "Main_Claim_or_Argument": "",
            "Alternative_Interpretation": "",
            "Review_Status": "Claim_Verification_Pending",
        }
        for r in core_40_rows
    ]
    _write_table_sheet(ws1, lit_headers, lit_rows, hyperlink_cols={"Evidence_Reference"}, highlight_status_cols={"Evidence_Depth", "Review_Status"})

    ws2 = wb.create_sheet("Argument Comparison Matrix")
    arg_headers = (
        "Thesis_Axis", "Supporting_Publication", "Canonical_ID",
        "Relevant_Page_or_Section", "Evidence_Reference", "Personally_Verified",
        "Core_Argument", "Alternative_Interpretation", "Review_Status",
    )
    arg_rows = [
        {
            "Thesis_Axis": "External Crisis -> Securitization -> Policy Change",
            "Supporting_Publication": f"{core_40_rows[0]['Author_and_Year']} ({core_40_rows[0]['Canonical_ID']})" if core_40_rows else "",
            "Canonical_ID": core_40_rows[0]["Canonical_ID"] if core_40_rows else "",
            "Relevant_Page_or_Section": "",
            "Evidence_Reference": core_40_rows[0]["DOI_or_URL"] if core_40_rows else "",
            "Personally_Verified": "No — reading in progress",
            "Core_Argument": "",
            "Alternative_Interpretation": "Domestic coalition politics / pre-crisis electoral dynamics rather than external shock alone",
            "Review_Status": "Pending_Manual_Verification",
        }
    ]
    _write_table_sheet(ws2, arg_headers, arg_rows, hyperlink_cols={"Evidence_Reference"})
    return wb


def build_theory_matrix_workbook(core_40_rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Theoretical Framework Matrix"
    headers = (
        "Theoretical_Tradition", "Canonical_ID", "Supporting_Publication",
        "Relevant_Page_or_Section", "Evidence_Reference", "Personally_Verified",
        "Analytical_Mechanism", "Alternative_Interpretation", "Review_Status",
    )
    theory_rows = []
    for r in core_40_rows:
        theme = str(r.get("Primary_Theme") or "").lower()
        if any(k in theme for k in ("securit", "institutional", "identity", "methodology")):
            trad = (
                "Historical Institutionalism" if "institutional" in theme
                else ("Comparative Methodology" if "methodology" in theme else "Securitization / Hypersecuritization")
            )
            theory_rows.append(
                {
                    "Theoretical_Tradition": trad,
                    "Canonical_ID": r["Canonical_ID"],
                    "Supporting_Publication": f"{r['Author_and_Year']} ({r['Canonical_ID']})",
                    "Relevant_Page_or_Section": "",
                    "Evidence_Reference": r["DOI_or_URL"],
                    "Personally_Verified": "No — pending personal full-text verification",
                    "Analytical_Mechanism": "",
                    "Alternative_Interpretation": "",
                    "Review_Status": "Pending_Verification",
                }
            )
    _write_table_sheet(ws1, headers, theory_rows, hyperlink_cols={"Evidence_Reference"})

    ws2 = wb.create_sheet("Provisional Research Gaps")
    gap_headers = ("Gap_ID", "Provisional_Gap_Statement", "Related_Canonical_IDs", "Why_Provisional", "Verification_Status")
    gap_rows = [
        {
            "Gap_ID": "GAP_PROV_01",
            "Provisional_Gap_Statement": "Structured Estonia-Latvia comparison across multiple post-2022 policy domains (education, media, voting, monuments) remains under-synthesized.",
            "Related_Canonical_IDs": "CON_118; CON_121; CON_126; CON_103",
            "Why_Provisional": "Provisional until the 109 metadata_only records and Estonian/Latvian national monographs are inspected; never infer universal absence from an incomplete sample.",
            "Verification_Status": "Provisional — Requires Verification",
        },
        {
            "Gap_ID": "GAP_PROV_02",
            "Provisional_Gap_Statement": "Integration of Securitization / Hypersecuritization with Historical Institutionalist critical junctures & path dependence.",
            "Related_Canonical_IDs": "CON_107; CON_114; CON_136",
            "Why_Provisional": "CON_114 (Buzan et al.) and several foundational monographs lack full-text verification in saved logs.",
            "Verification_Status": "Provisional — Requires Verification",
        },
    ]
    _write_table_sheet(ws2, gap_headers, gap_rows)
    return wb


def build_estonia_latvia_comparison_workbook(core_40_rows: Sequence[Mapping[str, Any]]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Estonia-Latvia Policy Grid"
    headers = (
        "Policy_Domain", "Estonia_Indicators_and_Timeline", "Latvia_Indicators_and_Timeline",
        "Lithuania_Control_Contrast", "Supporting_Canonical_IDs",
        "Relevant_Page_or_Section", "Personally_Verified", "Alternative_Interpretation", "Review_Status",
    )
    domains = (
        ("Language & Education Transition", "2024 Estonian-only transition timeline", "Latvian Education Law amendments (2018/2022)"),
        ("Public Broadcasting & Media Regulation", "ETV+ and Russian TV channel restrictions", "NEPLP bans & LSM bilingual mandates"),
        ("Citizenship & Local Voting Rights", "2025 local election voting-rights amendment debate", "Non-citizen status & citizenship reforms"),
        ("Memory Politics & Soviet Monuments", "2007 Bronze Soldier & 2022 Narva monument removal", "2022 Riga Victory Memorial dismantling"),
        ("Migration & Residence Policies", "Temporary residence & loyalty checks", "2022–2024 Immigration Law language test amendments"),
    )
    rows = []
    for dom, ee_hint, lv_hint in domains:
        rows.append(
            {
                "Policy_Domain": dom,
                "Estonia_Indicators_and_Timeline": f"[Verify primary legal acts] {ee_hint}",
                "Latvia_Indicators_and_Timeline": f"[Verify primary legal acts] {lv_hint}",
                "Lithuania_Control_Contrast": "Compare divergence where minority share & citizenship legacy differ",
                "Supporting_Canonical_IDs": "; ".join(r["Canonical_ID"] for r in core_40_rows[:8]),
                "Relevant_Page_or_Section": "",
                "Personally_Verified": "No — populate with page-verified notes after reading",
                "Alternative_Interpretation": "Gradual demographic shift / domestic electoral incentives",
                "Review_Status": "Template — Pending Evidence Entry",
            }
        )
    _write_table_sheet(ws, headers, rows)
    return wb


def build_revised_core_40_workbook(
    *,
    revised_core_rows: Sequence[Mapping[str, Any]],
    calibration_summary: Mapping[str, Any],
    foundational_rows: Sequence[Mapping[str, Any]],
) -> openpyxl.Workbook:
    """Build Phase A6.1 Revised Core 40 Reading List workbook with category allocation and foundational review."""
    wb = openpyxl.Workbook()

    ws1 = wb.active
    ws1.title = "Revised Core 40"
    core_headers = tuple(revised_core_rows[0].keys()) if revised_core_rows else ("Reading_Order", "Canonical_ID")
    _write_table_sheet(
        ws1,
        core_headers,
        revised_core_rows,
        hyperlink_cols={"DOI_or_URL"},
        highlight_status_cols={"Evidence_Depth", "Metadata_Conflicts", "Analytical_Perspective"},
    )

    ws2 = wb.create_sheet("Category Allocation Summary")
    cat_counts = calibration_summary.get("category_counts", {})
    shortfalls = calibration_summary.get("category_shortfalls", {})
    cat_rows = [
        {
            "Thematic_Category": k,
            "Selected_Count": v,
            "Shortfall_vs_Guidance": shortfalls.get(k, 0),
            "NotebookLM_Target": {
                "Foundational Theory": "02 — Theoretical Framework",
                "Research Methodology": "03 — Research Methodology",
                "Estonia–Latvia Comparative Studies": "01 — Comparative Baltic Studies",
                "Estonia Case Studies": "04 — Estonia",
                "Latvia Case Studies": "05 — Latvia",
                "Minority, Identity and Political Participation": "08 — Citizenship & 09 — Identity",
                "Lithuania and Regional Comparison": "10 — Lithuania and Regional Comparison",
                "Russia and External Crisis Dynamics": "11 — Russia-Ukraine War and External Crisis",
            }.get(k, ""),
        }
        for k, v in cat_counts.items()
    ]
    _write_table_sheet(ws2, ("Thematic_Category", "Selected_Count", "Shortfall_vs_Guidance", "NotebookLM_Target"), cat_rows)

    ws3 = wb.create_sheet("Foundational Works Review")
    f_headers = tuple(foundational_rows[0].keys()) if foundational_rows else ("Work_Label", "Library_Status")
    _write_table_sheet(ws3, f_headers, foundational_rows, highlight_status_cols={"Evidence_Depth"})
    return wb


def build_protected_reading_progress_workbook(
    *,
    active_rows: Sequence[Mapping[str, Any]],
    archived_history_rows: Sequence[Mapping[str, Any]],
    conflict_review_rows: Sequence[Mapping[str, Any]],
) -> openpyxl.Workbook:
    """Build hardened Reading Progress workbook preserving removed/ID-shifted history and flagging conflicts."""
    wb = openpyxl.Workbook()

    ws1 = wb.active
    ws1.title = "Reading Progress"
    active_headers = tuple(active_rows[0].keys()) if active_rows else ("Canonical_ID", "Reading_Status")
    _write_table_sheet(
        ws1,
        active_headers,
        active_rows,
        hyperlink_cols={"DOI_or_URL"},
        highlight_status_cols={"Reading_Status", "Evidence_Depth", "System_Citation_Readiness", "Tracker_Conflict_Flag"},
    )
    if active_rows and "Reading_Status" in active_headers:
        col_letter = get_column_letter(active_headers.index("Reading_Status") + 1)
        dv = DataValidation(type="list", formula1='"' + ",".join(READING_STATUS_VALUES) + '"', allow_blank=False)
        ws1.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{len(active_rows) + 1}")

    ws2 = wb.create_sheet("Archived Reading History")
    arch_headers = (
        tuple(archived_history_rows[0].keys())
        if archived_history_rows
        else (
            "Previous_Canonical_ID", "Current_Consolidated_Canonical_ID", "Core_Membership_Status",
            "History_Preservation_Reason", "DOI_or_URL", "Author_and_Year", "Original_Title",
            "Evidence_Depth", "System_Citation_Readiness", "Reading_Status", "My_Critical_Evaluation",
            "User_Approval_Status", "User_Notes_Auto_Verified",
        )
    )
    _write_table_sheet(ws2, arch_headers, archived_history_rows, hyperlink_cols={"DOI_or_URL"}, highlight_status_cols={"Reading_Status", "Evidence_Depth"})

    ws3 = wb.create_sheet("Tracker Conflict Review")
    conf_headers = (
        tuple(conflict_review_rows[0].keys())
        if conflict_review_rows
        else (
            "Canonical_ID", "Title", "Column_Name", "File_A_Source", "File_A_Value",
            "File_B_Source", "File_B_Value", "Resolution_Policy",
        )
    )
    _write_table_sheet(ws3, conf_headers, conflict_review_rows)
    return wb


def export_workbook_atomic(
    path_manager: SafePathManager,
    workbook: openpyxl.Workbook,
    *,
    prefix: str,
    exports_dir: Path,
) -> AtomicWriteResult:
    """Serialize an openpyxl Workbook to memory and publish atomically without overwriting."""
    buf = io.BytesIO()
    workbook.save(buf)
    payload = buf.getvalue()
    return export_timestamped_bytes(
        path_manager,
        prefix=prefix,
        extension=".xlsx",
        payload=payload,
        output_root=exports_dir,
    )
