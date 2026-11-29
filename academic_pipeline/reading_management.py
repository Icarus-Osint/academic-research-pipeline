"""Core 40 academic reading selection, editable progress preservation, and 4-week reading plan."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl

from academic_pipeline.identifiers import normalize_doi
from academic_pipeline.schema_v2 import FieldSentinel, MetadataConflictStatus

_SENTINELS = {s.value for s in FieldSentinel}
_LEGAL_TITLE_RE = re.compile(
    r"\b(constitution|constitutional court|court judgment|judgment|ruling|statute|parliamentary act|"
    r"education act|language act|citizenship act|immigration act|legal act|decree|riigikogu act|saeima act)\b"
)

READING_STATUS_VALUES: tuple[str, ...] = (
    "Not started",
    "Abstract reviewed",
    "Reading in progress",
    "Relevant sections reviewed",
    "Full text reviewed",
    "Notes completed",
    "Claim verification pending",
    "Approved for specific citation",
)

NOTEBOOKLM_NOTEBOOKS: tuple[str, ...] = (
    "00 — Thesis Research Hub",
    "01 — Comparative Baltic Studies",
    "02 — Theoretical Framework",
    "03 — Research Methodology",
    "04 — Estonia",
    "05 — Latvia",
    "06 — Language and Education Policies",
    "07 — Media and Public Broadcasting",
    "08 — Citizenship and Political Participation",
    "09 — Memory and Identity Politics",
    "10 — Lithuania and Regional Comparison",
    "11 — Russia-Ukraine War and External Crisis",
    "12 — Official Documents and Legislation",
)

USER_EDITABLE_READING_COLUMNS: tuple[str, ...] = (
    "Reading_Status",
    "Reading_Date",
    "Pages_Inspected",
    "Research_Question",
    "Main_Argument",
    "Theoretical_Framework",
    "Methodology",
    "Findings",
    "Limitations",
    "Alternative_Explanations",
    "Relevant_Quotations_and_Pages",
    "My_Critical_Evaluation",
    "Thesis_Section",
    "User_Approval_Status",
)

_DEFAULT_PRIORITY_ANCHOR_DOIS: tuple[str, ...] = ()


def _estimate_reading_effort(pub_type: str) -> str:
    pt = (pub_type or "").lower()
    if "book" == pt or "thesis" in pt:
        return "High (4-8 hrs; selected-section reading recommended)"
    if "chapter" in pt:
        return "Medium (60-90 min detailed chapter reading)"
    if "report" in pt or "policy" in pt or "working" in pt:
        return "Short-Medium (45-75 min focused section reading)"
    return "Medium (60-90 min detailed reading)"


def recommend_primary_notebook(rec: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Recommend primary and optional secondary NotebookLM notebooks cleanly from scope tags."""
    try:
        tags = set(json.loads(str(rec.get("Thesis_Scope_Tags_JSON") or "[]")))
    except json.JSONDecodeError:
        tags = set()
    pub_type = str(rec.get("Publication_Type") or "")
    title_l = str(rec.get("Title") or "").lower()

    secondary: list[str] = ["00 — Thesis Research Hub"]

    if pub_type in {"Primary Legislation", "Court Judgment", "Official Policy Document", "Statute"} or (
        pub_type not in {"Journal Article", "Book", "Book Chapter", "PhD Thesis", "Master's Thesis", "Think Tank Report", "Policy Paper", "Official Report", "Working Paper", "Conference Paper"}
        and _LEGAL_TITLE_RE.search(title_l)
    ):
        primary = "12 — Official Documents and Legislation"
    elif "lithuania_regional_comparison" in tags and not ("estonia" in tags or "latvia" in tags):
        primary = "10 — Lithuania and Regional Comparison"
    elif "estonia" in tags and "latvia" in tags:
        primary = "01 — Comparative Baltic Studies"
    elif "qualitative_comparative_methodology" in tags and not ("estonia" in tags or "latvia" in tags):
        primary = "03 — Research Methodology"
    elif "securitization_and_hypersecuritization" in tags or "historical_institutionalism" in tags:
        primary = "02 — Theoretical Framework"
    elif "language_and_education" in tags:
        primary = "06 — Language and Education Policies"
    elif "public_broadcasting_and_media" in tags:
        primary = "07 — Media and Public Broadcasting"
    elif "local_voting_rights_and_political_participation" in tags or "migration_and_residence_policies" in tags:
        primary = "08 — Citizenship and Political Participation"
    elif "soviet_monuments" in tags or "identity_and_minority_politics" in tags:
        primary = "09 — Memory and Identity Politics"
    elif "external_crises_and_domestic_politics" in tags:
        primary = "11 — Russia-Ukraine War and External Crisis"
    elif "estonia" in tags:
        primary = "04 — Estonia"
    elif "latvia" in tags:
        primary = "05 — Latvia"
    else:
        primary = "00 — Thesis Research Hub"

    tag_to_nb = (
        ("estonia", "04 — Estonia"),
        ("latvia", "05 — Latvia"),
        ("securitization_and_hypersecuritization", "02 — Theoretical Framework"),
        ("historical_institutionalism", "02 — Theoretical Framework"),
        ("qualitative_comparative_methodology", "03 — Research Methodology"),
        ("language_and_education", "06 — Language and Education Policies"),
        ("public_broadcasting_and_media", "07 — Media and Public Broadcasting"),
        ("local_voting_rights_and_political_participation", "08 — Citizenship and Political Participation"),
        ("soviet_monuments", "09 — Memory and Identity Politics"),
        ("lithuania_regional_comparison", "10 — Lithuania and Regional Comparison"),
        ("external_crises_and_domestic_politics", "11 — Russia-Ukraine War and External Crisis"),
    )
    for tag, nb in tag_to_nb:
        if tag in tags and nb != primary and nb not in secondary:
            secondary.append(nb)

    return primary, tuple(secondary[:4])


def _relevant_thesis_section(rec: Mapping[str, Any], tags: set[str]) -> str:
    if "qualitative_comparative_methodology" in tags and not ("estonia" in tags or "latvia" in tags):
        return "Chapter 2 — Methodology & Comparative Research Design"
    if ("securitization_and_hypersecuritization" in tags or "historical_institutionalism" in tags) and not (
        "estonia" in tags and "latvia" in tags
    ):
        return "Chapter 1 — Theoretical Framework"
    if "lithuania_regional_comparison" in tags and not ("estonia" in tags or "latvia" in tags):
        return "Chapter 4 — Regional Comparison (Lithuania)"
    if "language_and_education" in tags:
        return "Chapter 3.1 — Language & Education Policy"
    if "public_broadcasting_and_media" in tags:
        return "Chapter 3.2 — Public Broadcasting & Media Regulation"
    if "local_voting_rights_and_political_participation" in tags or "migration_and_residence_policies" in tags:
        return "Chapter 3.3 — Citizenship, Residence & Local Voting Rights"
    if "soviet_monuments" in tags:
        return "Chapter 3.4 — Memory Politics & Soviet Monuments"
    return "Chapter 3 — Comparative Crisis & Domestic Policy Analysis"


def _is_thesis_relevant(rec: Mapping[str, Any], tags: set[str]) -> bool:
    rating = str(rec.get("Relevance_Rating") or "").strip().upper()
    if rating in {"IRRELEVANT", "D"}:
        return False
    if str(rec.get("Metadata_Conflict_Status") or "") == MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value:
        return False
    return bool(tags) or rating in {"A", "B"}


def select_core_40_reading_list(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    target_count: int = 40,
    active_reading_doi: str | None = None,
    priority_anchor_dois: Sequence[str] = _DEFAULT_PRIORITY_ANCHOR_DOIS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select up to target_count individually identifiable core readings prioritized by thesis fit."""
    eligible: list[tuple[Mapping[str, Any], set[str]]] = []
    for rec in consolidated_records:
        try:
            tags = set(json.loads(str(rec.get("Thesis_Scope_Tags_JSON") or "[]")))
        except json.JSONDecodeError:
            tags = set()
        if _is_thesis_relevant(rec, tags):
            eligible.append((rec, tags))

    selected_pairs: list[tuple[Mapping[str, Any], set[str], str]] = []
    used_ids: set[str] = set()

    def _add(rec: Mapping[str, Any], tags: set[str], reason: str) -> None:
        cid = str(rec["Canonical_ID"])
        if cid in used_ids or len(selected_pairs) >= target_count:
            return
        used_ids.add(cid)
        selected_pairs.append((rec, tags, reason))

    # 1. Place explicitly configured active reading item first when provided
    if active_reading_doi:
        target_doi = active_reading_doi.strip().lower()
        for rec, tags in eligible:
            if str(rec.get("DOI") or "").strip().lower() == target_doi:
                _add(
                    rec,
                    tags,
                    "Configured active reading assignment: links external crisis, securitization framing, and domestic policy.",
                )
                break

    # 2. Place explicitly configured high-centrality anchor DOIs when provided
    for anchor_doi in priority_anchor_dois:
        for rec, tags in eligible:
            if str(rec.get("DOI") or "").lower() == anchor_doi.lower() and str(rec["Canonical_ID"]) not in used_ids:
                _add(
                    rec,
                    tags,
                    "Configured priority pillar: core comparative crisis, hypersecuritization, or minority-policy analysis.",
                )
                break

    # 3. Balanced quota fill across all thesis-proposal pillars
    pillar_rules: list[tuple[str, str]] = [
        ("estonia_latvia_core", "Core Estonia-Latvia comparative analysis"),
        ("securitization_and_hypersecuritization", "Securitization & hypersecuritization theory"),
        ("historical_institutionalism", "Historical institutionalism & path dependence"),
        ("qualitative_comparative_methodology", "Qualitative comparative & process-tracing methodology"),
        ("language_and_education", "Language & education policy reform"),
        ("public_broadcasting_and_media", "Public broadcasting & media regulation"),
        ("local_voting_rights_and_political_participation", "Local voting rights & political participation"),
        ("soviet_monuments", "Soviet monuments & mnemonic security"),
        ("migration_and_residence_policies", "Citizenship, non-citizen & residence policy"),
        ("external_crises_and_domestic_politics", "2014/2022 external crises & domestic politics"),
        ("lithuania_regional_comparison", "Lithuania regional comparison control case"),
        ("identity_and_minority_politics", "Russian-speaking minority identity politics"),
    ]

    # Sort eligible deterministically by qualitative thesis-fit richness + Rating + partial/abstract availability
    def _sort_key(pair: tuple[Mapping[str, Any], set[str]]) -> tuple[int, int, int, str]:
        rec, tags = pair
        rating = str(rec.get("Relevance_Rating") or "").upper()
        r_bonus = 2 if rating == "A" else (1 if rating == "B" else 0)
        both_ee_lv = 1 if ("estonia" in tags and "latvia" in tags) else 0
        depth_bonus = 2 if rec.get("Evidence_Depth") == "partial_text_inspected" else (
            1 if rec.get("Evidence_Depth") == "abstract_inspected" else 0
        )
        return (-(both_ee_lv * 3 + r_bonus * 2 + len(tags)), -depth_bonus, 0, str(rec["Canonical_ID"]))

    sorted_eligible = sorted(eligible, key=_sort_key)

    # Round-robin across pillars (up to 3 passes) so every core thesis sub-domain gets fair coverage
    for _pass in range(4):
        if len(selected_pairs) >= target_count:
            break
        for pillar_key, pillar_reason in pillar_rules:
            if len(selected_pairs) >= target_count:
                break
            for rec, tags in sorted_eligible:
                if str(rec["Canonical_ID"]) in used_ids:
                    continue
                matches = (
                    ("estonia" in tags and "latvia" in tags)
                    if pillar_key == "estonia_latvia_core"
                    else (pillar_key in tags)
                )
                if matches:
                    _add(rec, tags, pillar_reason)
                    break

    # Final fill from remaining genuinely thesis-relevant items (never adding irrelevant items)
    for rec, tags in sorted_eligible:
        if len(selected_pairs) >= target_count:
            break
        if str(rec["Canonical_ID"]) not in used_ids:
            _add(rec, tags, "Supporting Baltic comparative, crisis, or minority-policy evidence")

    rows: list[dict[str, Any]] = []
    for order, (rec, tags, reason) in enumerate(selected_pairs, start=1):
        doi = str(rec.get("DOI") or "")
        url = str(rec.get("Original_URL") or "")
        if doi and doi not in _SENTINELS:
            doi_or_url = f"https://doi.org/{doi}"
        elif url:
            doi_or_url = url
        else:
            doi_or_url = FieldSentinel.UNAVAILABLE.value

        primary_nb, secondary_nbs = recommend_primary_notebook(rec)
        conflict_status = str(rec.get("Metadata_Conflict_Status") or "none_detected")
        conflict_detail = conflict_status
        if conflict_status != "none_detected" and str(rec.get("Year_Note") or "") not in _SENTINELS:
            conflict_detail = f"{conflict_status}: {rec['Year_Note']}"

        rows.append(
            {
                "Reading_Order": order,
                "Canonical_ID": str(rec["Canonical_ID"]),
                "Author_and_Year": f"{rec['Authors']} ({rec['Canonical_Year']})",
                "Original_Title": str(rec["Title"]),
                "DOI_or_URL": doi_or_url,
                "Publication_Type": str(rec["Publication_Type"]),
                "Primary_Theme": "; ".join(sorted(tags)[:3]) if tags else str(rec.get("Research_Theme") or "unknown"),
                "Reason_for_Selection": reason,
                "Relevant_Thesis_Section": _relevant_thesis_section(rec, tags),
                "Evidence_Depth": str(rec["Evidence_Depth"]),
                "Full_Text_Access_Status": str(rec["Access_Status"]),
                "Metadata_Conflicts": conflict_detail,
                "Estimated_Reading_Effort": _estimate_reading_effort(str(rec["Publication_Type"])),
                "Recommended_NotebookLM_Notebook": primary_nb,
                "Secondary_NotebookLM_Notebooks": "; ".join(secondary_nbs),
            }
        )

    summary = {
        "target_count": target_count,
        "selected_count": len(rows),
        "shortfall": max(0, target_count - len(rows)),
        "eligible_pool_count": len(eligible),
    }
    return rows, summary


def load_existing_reading_progress(xlsx_path: Path | None) -> dict[str, dict[str, str]]:
    """Safely read manually edited user notes from an existing Reading_Progress workbook by Canonical_ID."""
    if xlsx_path is None or not xlsx_path.exists():
        return {}
    wb = openpyxl.load_workbook(xlsx_path, data_only=False, read_only=True)
    try:
        ws = wb["Reading Progress"] if "Reading Progress" in wb.sheetnames else wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(h).strip() if h is not None else "" for h in next(rows_iter, ())]
        if "Canonical_ID" not in headers:
            return {}
        cid_idx = headers.index("Canonical_ID")
        col_indices = {col: headers.index(col) for col in USER_EDITABLE_READING_COLUMNS if col in headers}
        saved: dict[str, dict[str, str]] = {}
        for row_vals in rows_iter:
            if cid_idx >= len(row_vals) or not row_vals[cid_idx]:
                continue
            cid = str(row_vals[cid_idx]).strip()
            if not cid:
                continue
            entry: dict[str, str] = {}
            for col, idx in col_indices.items():
                if idx < len(row_vals) and row_vals[idx] is not None:
                    val = str(row_vals[idx]).strip()
                    if val:
                        entry[col] = val
            if entry:
                saved[cid] = entry
        return saved
    finally:
        wb.close()


@dataclass(frozen=True)
class ReadingProgressLoadResult:
    entries_by_cid: dict[str, dict[str, Any]]
    entries_by_doi: dict[str, dict[str, Any]]
    entries_by_fingerprint: dict[str, dict[str, Any]]
    entries_by_title_author: dict[str, dict[str, Any]]
    all_loaded_entries: list[dict[str, Any]]
    tracker_conflicts: list[dict[str, Any]]
    source_files_inspected: list[str]


def _extract_norm_doi(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt or txt.lower() in _SENTINELS:
        return ""
    if "doi.org/" in txt.lower():
        txt = txt.split("doi.org/", 1)[1]
    return (normalize_doi(txt).normalized or "").lower()


def _norm_title_author_key(title: str, author: str) -> str:
    t = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    a_first = re.sub(r"[^a-z0-9]+", " ", (author or "").lower().split(",")[0].split(";")[0]).strip()
    return f"{t}||{a_first}" if t else ""


def _has_meaningful_user_edits(entry: Mapping[str, str]) -> bool:
    note_fields = (
        "Reading_Date",
        "Pages_Inspected",
        "Research_Question",
        "Main_Argument",
        "Theoretical_Framework",
        "Methodology",
        "Findings",
        "Limitations",
        "Alternative_Explanations",
        "Relevant_Quotations_and_Pages",
        "My_Critical_Evaluation",
    )
    if any(str(entry.get(f) or "").strip() for f in note_fields):
        return True
    status = str(entry.get("Reading_Status") or "").strip()
    if status and status != "Not started":
        return True
    approval = str(entry.get("User_Approval_Status") or "").strip()
    if approval and not approval.lower().startswith("pending"):
        return True
    return False


def load_reading_progress_files(xlsx_paths: Sequence[Path]) -> ReadingProgressLoadResult:
    """Load both active and archived sheets across one or more Reading_Progress workbooks with conflict detection."""
    entries_by_cid: dict[str, dict[str, Any]] = {}
    entries_by_doi: dict[str, dict[str, Any]] = {}
    entries_by_fingerprint: dict[str, dict[str, Any]] = {}
    entries_by_title_author: dict[str, dict[str, Any]] = {}
    all_entries: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    inspected: list[str] = []

    for path in xlsx_paths:
        if not path.exists():
            continue
        inspected.append(path.name)
        wb = openpyxl.load_workbook(path, data_only=False, read_only=True)
        try:
            sheet_names = [s for s in ("Reading Progress", "Archived Reading History") if s in wb.sheetnames]
            if not sheet_names:
                sheet_names = [wb.active.title]
            for sname in sheet_names:
                ws = wb[sname]
                rows_iter = ws.iter_rows(values_only=True)
                headers = [str(h).strip() if h is not None else "" for h in next(rows_iter, ())]
                if "Canonical_ID" not in headers and "Original_Title" not in headers:
                    continue
                idx_map = {h: i for i, h in enumerate(headers) if h}
                for vals in rows_iter:
                    if not vals or not any(vals):
                        continue

                    def _cell(col: str) -> str:
                        i = idx_map.get(col)
                        if i is None or i >= len(vals) or vals[i] is None:
                            return ""
                        return str(vals[i]).strip()

                    cid = _cell("Canonical_ID")
                    title = _cell("Original_Title") or _cell("Title")
                    author_yr = _cell("Author_and_Year")
                    doi = _extract_norm_doi(_cell("DOI") or _cell("DOI_or_URL"))
                    fp = _cell("Stable_Fingerprint")
                    ta_key = _norm_title_author_key(title, author_yr)
                    if not cid and not title and not doi:
                        continue

                    editable: dict[str, str] = {}
                    for col in USER_EDITABLE_READING_COLUMNS:
                        val = _cell(col)
                        if val:
                            editable[col] = val

                    record_identity_key = doi or (f"cid:{cid}" if cid else ta_key)
                    new_obj = {
                        "Canonical_ID": cid,
                        "Author_and_Year": author_yr,
                        "Original_Title": title,
                        "DOI": doi,
                        "DOI_or_URL": _cell("DOI_or_URL"),
                        "Stable_Fingerprint": fp,
                        "Publication_Type": _cell("Publication_Type"),
                        "Source_File": f"{path.name}#{sname}",
                        "Identity_Key": record_identity_key,
                        "Editable": editable,
                        "Has_User_Edits": _has_meaningful_user_edits(editable),
                    }

                    existing = (
                        entries_by_doi.get(doi) if doi else None
                    ) or (
                        entries_by_cid.get(cid) if cid else None
                    ) or (
                        entries_by_title_author.get(ta_key) if ta_key else None
                    )

                    if existing is not None:
                        prev_ed = existing["Editable"]
                        for col, new_val in editable.items():
                            old_val = prev_ed.get(col, "")
                            if old_val and old_val != new_val:
                                # Ignore benign Thesis_Section re-labeling if user never entered custom notes/status
                                if col == "Thesis_Section" and not _has_meaningful_user_edits(editable) and not _has_meaningful_user_edits(prev_ed):
                                    continue
                                conflicts.append(
                                    {
                                        "Canonical_ID": cid or existing["Canonical_ID"],
                                        "Title": title or existing["Original_Title"],
                                        "Column_Name": col,
                                        "File_A_Source": existing["Source_File"],
                                        "File_A_Value": old_val,
                                        "File_B_Source": new_obj["Source_File"],
                                        "File_B_Value": new_val,
                                        "Resolution_Policy": "Explicit manual review required — newer non-empty value shown provisionally; prior value retained here without silent deletion.",
                                    }
                                )
                        # Merge conservatively preferring newer file on non-empty, preserving older non-empty fields absent in newer
                        merged_ed = dict(prev_ed)
                        merged_ed.update(editable)
                        existing["Editable"] = merged_ed
                        existing["Has_User_Edits"] = existing["Has_User_Edits"] or new_obj["Has_User_Edits"]
                        existing["Source_File"] = f"{existing['Source_File']} + {new_obj['Source_File']}"
                    else:
                        all_entries.append(new_obj)
                        if cid:
                            entries_by_cid[cid] = new_obj
                        if doi:
                            entries_by_doi[doi] = new_obj
                        if fp:
                            entries_by_fingerprint[fp] = new_obj
                        if ta_key:
                            entries_by_title_author[ta_key] = new_obj
        finally:
            wb.close()

    return ReadingProgressLoadResult(
        entries_by_cid=entries_by_cid,
        entries_by_doi=entries_by_doi,
        entries_by_fingerprint=entries_by_fingerprint,
        entries_by_title_author=entries_by_title_author,
        all_loaded_entries=all_entries,
        tracker_conflicts=conflicts,
        source_files_inspected=inspected,
    )


def build_protected_reading_progress_tables(
    *,
    revised_core_rows: Sequence[Mapping[str, Any]],
    consolidated_records: Sequence[Mapping[str, Any]],
    loaded_progress: ReadingProgressLoadResult,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Protect user notes across Core 40 changes, ID shifts, and tracker versions without auto-verifying claims."""
    consolidated_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}
    consolidated_by_doi = {
        _extract_norm_doi(str(r.get("DOI") or "")): r
        for r in consolidated_records
        if _extract_norm_doi(str(r.get("DOI") or ""))
    }
    consolidated_by_fp = {
        str(r.get("Stable_Fingerprint") or ""): r
        for r in consolidated_records
        if str(r.get("Stable_Fingerprint") or "") not in _SENTINELS and r.get("Stable_Fingerprint")
    }
    consolidated_by_ta = {
        _norm_title_author_key(str(r.get("Title") or ""), str(r.get("Authors") or "")): r
        for r in consolidated_records
        if _norm_title_author_key(str(r.get("Title") or ""), str(r.get("Authors") or ""))
    }

    conflict_ids = {str(c.get("Canonical_ID") or "") for c in loaded_progress.tracker_conflicts}
    matched_entry_ids: set[int] = set()

    active_rows: list[dict[str, Any]] = []
    for core in revised_core_rows:
        cid = str(core["Canonical_ID"])
        rec = consolidated_by_id[cid]
        doi = _extract_norm_doi(str(rec.get("DOI") or core.get("DOI_or_URL") or ""))
        fp = str(rec.get("Stable_Fingerprint") or "")
        ta_key = _norm_title_author_key(str(core["Original_Title"]), str(core["Author_and_Year"]))

        matched_entry = None
        match_method = "fresh_entry"
        if cid in loaded_progress.entries_by_cid:
            matched_entry = loaded_progress.entries_by_cid[cid]
            match_method = "canonical_id_exact"
        elif doi and doi in loaded_progress.entries_by_doi:
            matched_entry = loaded_progress.entries_by_doi[doi]
            old_cid = matched_entry.get("Canonical_ID") or "unknown"
            match_method = f"doi_fallback_canonical_id_changed ({old_cid} -> {cid})"
        elif fp and fp in loaded_progress.entries_by_fingerprint:
            matched_entry = loaded_progress.entries_by_fingerprint[fp]
            old_cid = matched_entry.get("Canonical_ID") or "unknown"
            match_method = f"fingerprint_fallback_canonical_id_changed ({old_cid} -> {cid})"
        elif ta_key and ta_key in loaded_progress.entries_by_title_author:
            matched_entry = loaded_progress.entries_by_title_author[ta_key]
            old_cid = matched_entry.get("Canonical_ID") or "unknown"
            match_method = f"title_author_fallback_canonical_id_changed ({old_cid} -> {cid})"

        if matched_entry is not None:
            matched_entry_ids.add(id(matched_entry))
            user_row = matched_entry["Editable"]
        else:
            user_row = {}

        default_status = "Reading in progress" if core.get("Reading_Order") == 1 else "Not started"
        reading_status = user_row.get("Reading_Status", default_status)
        if reading_status not in READING_STATUS_VALUES:
            reading_status = default_status

        has_conflict = cid in conflict_ids or (matched_entry is not None and matched_entry.get("Canonical_ID") in conflict_ids)

        active_rows.append(
            {
                "Reading_Order": core["Reading_Order"],
                "Canonical_ID": cid,
                "DOI_or_URL": core["DOI_or_URL"],
                "Stable_Fingerprint": fp if fp not in _SENTINELS else "",
                "Author_and_Year": core["Author_and_Year"],
                "Original_Title": core["Original_Title"],
                "Publication_Type": core["Publication_Type"],
                "Primary_Category": core.get("Primary_Category", ""),
                "Evidence_Depth": str(rec["Evidence_Depth"]),
                "System_Citation_Readiness": str(rec["Citation_Readiness"]),
                "Recommended_NotebookLM_Notebook": core["Recommended_NotebookLM_Notebook"],
                "Reading_Status": reading_status,
                "Reading_Date": user_row.get("Reading_Date", ""),
                "Pages_Inspected": user_row.get("Pages_Inspected", ""),
                "Research_Question": user_row.get("Research_Question", ""),
                "Main_Argument": user_row.get("Main_Argument", ""),
                "Theoretical_Framework": user_row.get("Theoretical_Framework", ""),
                "Methodology": user_row.get("Methodology", ""),
                "Findings": user_row.get("Findings", ""),
                "Limitations": user_row.get("Limitations", ""),
                "Alternative_Explanations": user_row.get("Alternative_Explanations", ""),
                "Relevant_Quotations_and_Pages": user_row.get("Relevant_Quotations_and_Pages", ""),
                "My_Critical_Evaluation": user_row.get("My_Critical_Evaluation", ""),
                "Thesis_Section": user_row.get("Thesis_Section", core.get("Primary_Category", "")),
                "User_Approval_Status": user_row.get("User_Approval_Status", "Pending manual confirmation"),
                "Identity_Match_Method": match_method,
                "Tracker_Conflict_Flag": "CONFLICT_REVIEW_REQUIRED" if has_conflict else "none",
                "User_Notes_Auto_Verified": "No — manual notes are NEVER treated as system-verified claims",
            }
        )

    # Archived Reading History: preserve ANY previously annotated / non-default publication dropped from Revised Core 40
    # or any unmatched orphan Canonical_ID so user work is never lost!
    archived_rows: list[dict[str, Any]] = []
    for entry in loaded_progress.all_loaded_entries:
        if id(entry) in matched_entry_ids:
            continue
        if not entry["Has_User_Edits"]:
            continue
        old_cid = entry.get("Canonical_ID") or "unknown"
        doi = entry.get("DOI") or ""
        fp = entry.get("Stable_Fingerprint") or ""
        ta_key = _norm_title_author_key(entry.get("Original_Title", ""), entry.get("Author_and_Year", ""))

        resolved_rec = (
            consolidated_by_id.get(old_cid)
            or (consolidated_by_doi.get(doi) if doi else None)
            or (consolidated_by_fp.get(fp) if fp else None)
            or (consolidated_by_ta.get(ta_key) if ta_key else None)
        )
        if resolved_rec is not None:
            current_cid = str(resolved_rec["Canonical_ID"])
            depth = str(resolved_rec["Evidence_Depth"])
            readiness = str(resolved_rec["Citation_Readiness"])
            reason = (
                "Removed from Revised Core 40; reading notes & status preserved permanently in Archived Reading History."
                if current_cid == old_cid
                else f"Canonical ID shifted ({old_cid} -> {current_cid}) and outside Revised Core 40; reading history preserved."
            )
            membership = "Removed_from_Core_40_History_Preserved"
        else:
            current_cid = "UNMATCHED_REQUIRES_MANUAL_REVIEW"
            depth = "unknown"
            readiness = "metadata_review_required"
            reason = f"Previous Canonical_ID ({old_cid}) not found in current consolidated library; preserved for manual reconciliation."
            membership = "Unmatched_Requires_Manual_Review"

        ed = entry["Editable"]
        archived_rows.append(
            {
                "Previous_Canonical_ID": old_cid,
                "Current_Consolidated_Canonical_ID": current_cid,
                "Core_Membership_Status": membership,
                "History_Preservation_Reason": reason,
                "DOI_or_URL": entry.get("DOI_or_URL", ""),
                "Author_and_Year": entry.get("Author_and_Year", ""),
                "Original_Title": entry.get("Original_Title", ""),
                "Evidence_Depth": depth,
                "System_Citation_Readiness": readiness,
                "Reading_Status": ed.get("Reading_Status", "Not started"),
                "Reading_Date": ed.get("Reading_Date", ""),
                "Pages_Inspected": ed.get("Pages_Inspected", ""),
                "Research_Question": ed.get("Research_Question", ""),
                "Main_Argument": ed.get("Main_Argument", ""),
                "Theoretical_Framework": ed.get("Theoretical_Framework", ""),
                "Methodology": ed.get("Methodology", ""),
                "Findings": ed.get("Findings", ""),
                "Limitations": ed.get("Limitations", ""),
                "Alternative_Explanations": ed.get("Alternative_Explanations", ""),
                "Relevant_Quotations_and_Pages": ed.get("Relevant_Quotations_and_Pages", ""),
                "My_Critical_Evaluation": ed.get("My_Critical_Evaluation", ""),
                "Thesis_Section": ed.get("Thesis_Section", ""),
                "User_Approval_Status": ed.get("User_Approval_Status", "Pending manual confirmation"),
                "User_Notes_Auto_Verified": "No — archived notes never auto-promote system claim verification",
            }
        )

    return active_rows, archived_rows, list(loaded_progress.tracker_conflicts)


def build_reading_progress_rows(
    *,
    core_40_rows: Sequence[Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    existing_progress: Mapping[str, Mapping[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Build reusable reading-progress rows without overwriting manual edits or inventing findings."""
    prior = existing_progress or {}
    out: list[dict[str, Any]] = []

    for core in core_40_rows:
        cid = str(core["Canonical_ID"])
        rec = consolidated_by_id[cid]
        user_row = prior.get(cid, {})

        default_status = "Reading in progress" if core["Reading_Order"] == 1 else "Not started"
        reading_status = user_row.get("Reading_Status", default_status)
        if reading_status not in READING_STATUS_VALUES:
            reading_status = default_status

        row: dict[str, Any] = {
            "Reading_Order": core["Reading_Order"],
            "Canonical_ID": cid,
            "Author_and_Year": core["Author_and_Year"],
            "Original_Title": core["Original_Title"],
            "Publication_Type": core["Publication_Type"],
            "Evidence_Depth": str(rec["Evidence_Depth"]),
            "System_Citation_Readiness": str(rec["Citation_Readiness"]),
            "Recommended_NotebookLM_Notebook": core["Recommended_NotebookLM_Notebook"],
            "Reading_Status": reading_status,
            "Reading_Date": user_row.get("Reading_Date", ""),
            "Pages_Inspected": user_row.get("Pages_Inspected", ""),
            "Research_Question": user_row.get("Research_Question", ""),
            "Main_Argument": user_row.get("Main_Argument", ""),
            "Theoretical_Framework": user_row.get("Theoretical_Framework", ""),
            "Methodology": user_row.get("Methodology", ""),
            "Findings": user_row.get("Findings", ""),
            "Limitations": user_row.get("Limitations", ""),
            "Alternative_Explanations": user_row.get("Alternative_Explanations", ""),
            "Relevant_Quotations_and_Pages": user_row.get("Relevant_Quotations_and_Pages", ""),
            "My_Critical_Evaluation": user_row.get("My_Critical_Evaluation", ""),
            "Thesis_Section": user_row.get("Thesis_Section", core["Relevant_Thesis_Section"]),
            "User_Approval_Status": user_row.get("User_Approval_Status", "Pending manual confirmation"),
        }
        out.append(row)

    return out


def build_four_week_reading_plan_markdown(core_40_rows: Sequence[Mapping[str, Any]]) -> str:
    """Create a realistic 4-week, 5-days/week Turkish academic reading schedule."""
    lines = [
        "# 4 Haftalık Akademik Okuma ve Doğrulama Planı (Esnek Çalışma Programı)",
        "",
        "> **Temel İlke:** Bu plan **282 yayının tamamını bitirmeyi zorunlu kılmaz**. Haftada 5 çalışma günü ve günde 1–2 yönetilebilir görev öngörür. Kitaplar ve doktora tezleri makalelerle aynı sürede okunmaz; bu eserler için **Seçilmiş Bölüm Okuması** uygulanır.",
        "",
        "## Okuma Türleri Rehberi",
        "- **Detaylı Okuma:** Hakemli çekirdek makaleler için tam metin + argüman çıkarımı.",
        "- **Seçilmiş Bölüm Okuması:** Kitaplar ve doktora tezleri için kuramsal/metodolojik giriş + ilgili vaka bölümleri.",
        "- **Özet Taraması:** `metadata_only` kaynakların tam metnini edinmeye değer olup olmadığını belirlemek için özet/künye kontrolü.",
        "- **Bibliyografik Doğrulama:** Kimlik/yıl çatışması veya özeti eksik olan kayıtların tam metin ve Zotero kontrolü.",
        "- **Haftalık Sentez:** O hafta okunanların `Reading_Progress` ve `Estonia_Latvia_Comparison` tablolarına işlenmesi.",
        "",
    ]

    # Distribute top Core 40 across 4 weeks cleanly
    items = list(core_40_rows)

    def _fmt(idx: int) -> str:
        if idx >= len(items):
            return "Esnek telafi / bibliyografik doğrulama çalışması"
        r = items[idx]
        return f"`{r['Canonical_ID']}` — {r['Author_and_Year']}: *{r['Original_Title']}* ({r['Publication_Type']} | `{r['Evidence_Depth']}` | {r['Estimated_Reading_Effort']})"

    weeks = [
        (
            "1. Hafta — Çekirdek Karşılaştırmalı Güvenlikleştirme ve Kriz Çerçevesi",
            [
                ("1. Gün (Detaylı Okuma)", [_fmt(0), "Zotero not şablonunu açıp çerçeve-politika bağını kaydetme"]),
                ("2. Gün (Detaylı Okuma)", [_fmt(1), _fmt(2)]),
                ("3. Gün (Detaylı Okuma)", [_fmt(3), _fmt(4)]),
                ("4. Gün (Özet Taraması + Bibliyografik Doğrulama)", ["İlk 5 yayındaki eksik tam metin/PDF dosyalarını hukuki açık erişimden indirme", _fmt(5)]),
                ("5. Gün (Haftalık Sentez)", ["`Reading_Progress.xlsx` güncelleme ve vaka ülkeleri ilk argüman haritası çıkarma"]),
            ],
        ),
        (
            "2. Hafta — Kuram (Güvenlikleştirme, Tarihsel Kurumsalcılık) ve Nitel Karşılaştırmalı Yöntem",
            [
                ("1. Gün (Seçilmiş Bölüm Okuması)", [_fmt(6), _fmt(7)]),
                ("2. Gün (Detaylı / Seçilmiş Bölüm Okuması)", [_fmt(8), _fmt(9)]),
                ("3. Gün (Detaylı Okuma)", [_fmt(10), _fmt(11)]),
                ("4. Gün (Bibliyografik Doğrulama)", ["İkincil yorumlar yerine birincil yöntem kitaplarını doğrulama", _fmt(12)]),
                ("5. Gün (Haftalık Sentez)", ["`Theory_Matrix.xlsx` ve `02/03` NotebookLM klasörlerine not ekleme"]),
            ],
        ),
        (
            "3. Hafta — Politika Alanları I: Dil, Eğitim, Medya ve Kamu Yayıncılığı",
            [
                ("1. Gün (Detaylı Okuma)", [_fmt(13), _fmt(14)]),
                ("2. Gün (Seçilmiş Bölüm Okuması)", [_fmt(15), _fmt(16)]),
                ("3. Gün (Detaylı Okuma)", [_fmt(17), _fmt(18)]),
                ("4. Gün (Özet Taraması)", [_fmt(19), _fmt(20)]),
                ("5. Gün (Haftalık Sentez)", ["Karşılaştırma çalışma kitabındaki dil/eğitim ve medya satırlarını doldurma"]),
            ],
        ),
        (
            "4. Hafta — Politika Alanları II: Vatandaşlık, Yerel Oy Hakkı, Anıtlar ve Bölgesel Kontrol Vakası",
            [
                ("1. Gün (Detaylı Okuma)", [_fmt(21), _fmt(22)]),
                ("2. Gün (Detaylı / Seçilmiş Bölüm Okuması)", [_fmt(23), _fmt(24)]),
                ("3. Gün (Bölgesel Kontrol Karşılaştırması)", [_fmt(25), _fmt(26)]),
                ("4. Gün (Bibliyografik Doğrulama + Zotero Senkronizasyonu)", ["Zotero'daki olası çiftleri ve çevrimiçi/basılı yıl farklarını inceleme", _fmt(27)]),
                ("5. Gün (Aylık Sentez ve Atıf Denetimi)", ["`Claim_Evidence_Register.csv` üzerinde doğrulanmış iddiaları gözden geçirme ve taslak planını güncelleme"]),
            ],
        ),
    ]

    for w_title, days in weeks:
        lines.append(f"## {w_title}")
        for d_title, tasks in days:
            lines.append(f"### {d_title}")
            for t in tasks:
                lines.append(f"- {t}")
        lines.append("")

    if len(items) > 28:
        lines.append("## Ek Esnek Havuz (4 Hafta Sonrası veya Konu Derinleştirme İçin: #29–#40)")
        for idx in range(28, len(items)):
            lines.append(f"- **#{items[idx]['Reading_Order']}:** {_fmt(idx)}")
        lines.append("")

    return "\n".join(lines)
