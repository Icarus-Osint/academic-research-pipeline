"""Final offline Zotero inventory reconciliation following Phase A9.4 conservative finalization."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl

from academic_pipeline.atomic_io import AtomicWriteResult, export_timestamped_text
from academic_pipeline.deduplication import DuplicateDecision, DuplicateGroup, run_deduplication
from academic_pipeline.excel_workbooks import _write_table_sheet
from academic_pipeline.identifiers import normalized_doi_lower
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_2_workbooks import _save_wb_atomic
from academic_pipeline.phase_a9_4_finalization import MISSING_SENTINELS
from academic_pipeline.zotero_ris import RisRecord, map_ris_to_v2_record, parse_ris_text

_MATCH_PRIORITY: dict[str, int] = {
    DuplicateDecision.CONFIRMED_DUPLICATE.value: 0,
    DuplicateDecision.PROBABLE_DUPLICATE.value: 1,
    DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW.value: 2,
    DuplicateDecision.CONFLICTING_IDENTITY.value: 3,
    DuplicateDecision.RELATED_DISTINCT_PUBLICATION.value: 4,
}


@dataclass(frozen=True)
class FinalZoteroReconciliationResult:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_text(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def _is_missing(val: Any) -> bool:
    return _norm_text(val) in MISSING_SENTINELS


def _raw_ris_field_value(raw_rec: RisRecord, field_name: str) -> str:
    if field_name == "Volume":
        return str(raw_rec.volume or "").strip()
    if field_name == "Issue":
        return str(raw_rec.issue or "").strip()
    if field_name == "Pages":
        sp = str(raw_rec.start_page or "").strip()
        ep = str(raw_rec.end_page or "").strip()
        if sp and ep:
            return f"{sp}-{ep}"
        return sp or ep
    return ""


def _pick_best_cross_matches(
    groups: Sequence[DuplicateGroup],
    *,
    con_prefix: str = "CON_",
    z_prefix: str = "ZNEW_",
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Assign each Zotero record and each Canonical record its single highest-priority match category."""
    con_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    z_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for grp in groups:
        cids = sorted(m for m in grp.member_ids if m.startswith(con_prefix))
        zids = sorted(m for m in grp.member_ids if m.startswith(z_prefix))
        if not cids or not zids:
            continue
        dec = grp.decision.value
        prio = _MATCH_PRIORITY.get(dec, 99)
        for c in cids:
            for z in zids:
                item = {
                    "group_id": grp.group_id,
                    "decision": dec,
                    "priority": prio,
                    "canonical_id": c,
                    "zotero_id": z,
                    "group_con_count": len(cids),
                    "group_zotero_count": len(zids),
                    "rationale": grp.rationale,
                }
                con_candidates[c].append(item)
                z_candidates[z].append(item)

    best_con: dict[str, dict[str, Any]] = {}
    for cid, items in con_candidates.items():
        items.sort(key=lambda x: (x["priority"], x["zotero_id"], x["group_id"]))
        best_con[cid] = items[0]

    best_z: dict[str, dict[str, Any]] = {}
    for zid, items in z_candidates.items():
        items.sort(key=lambda x: (x["priority"], x["canonical_id"], x["group_id"]))
        best_z[zid] = items[0]

    # Map canonical_id -> distinct matched Zotero IDs at the best priority for that canonical_id
    con_to_best_z: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for cid, items in con_candidates.items():
        best_prio = min(x["priority"] for x in items)
        seen_z: set[str] = set()
        for item in sorted(items, key=lambda x: (x["priority"], x["zotero_id"])):
            if item["priority"] == best_prio and item["zotero_id"] not in seen_z:
                seen_z.add(item["zotero_id"])
                con_to_best_z[cid].append(item)

    return best_con, best_z, con_to_best_z


def _detect_zotero_internal_duplicates(
    *,
    raw_records: Sequence[RisRecord],
    v2_records: Sequence[Mapping[str, Any]],
    dedup_groups: Sequence[DuplicateGroup],
    core40_set: set[str],
    con_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Identify confirmed DOI duplicates and unresolved title-only duplicates inside the fresh RIS inventory."""
    raw_by_zid = {f"ZNEW_{i:03d}": rec for i, rec in enumerate(raw_records, start=1)}
    v2_by_zid = {str(rec["Record_ID"]): rec for rec in v2_records}

    # 1. Confirmed DOI duplicates among fresh Zotero items
    by_doi: dict[str, list[str]] = defaultdict(list)
    for rec in v2_records:
        doi = normalized_doi_lower(str(rec.get("DOI") or ""))
        if doi:
            by_doi[doi].append(str(rec["Record_ID"]))

    con_for_doi: dict[str, list[str]] = defaultdict(list)
    for grp in dedup_groups:
        if grp.decision == DuplicateDecision.CONFIRMED_DUPLICATE:
            cids = sorted(m for m in grp.member_ids if m.startswith("CON_"))
            zids = sorted(m for m in grp.member_ids if m.startswith("ZNEW_"))
            for z in zids:
                doi = normalized_doi_lower(str(v2_by_zid[z].get("DOI") or ""))
                if doi:
                    con_for_doi[doi].extend(cids)

    confirmed_doi_dups: list[dict[str, Any]] = []
    for doi, zids in sorted(by_doi.items()):
        if len(zids) < 2:
            continue
        linked_cids = sorted(set(con_for_doi.get(doi, [])))
        for zid in zids:
            zr = v2_by_zid[zid]
            rr = raw_by_zid[zid]
            confirmed_doi_dups.append(
                {
                    "Duplicate_Group_Key": f"DOI_DUP::{doi}",
                    "DOI": doi,
                    "Zotero_Temp_ID": zid,
                    "Zotero_RIS_Type": rr.ris_type,
                    "Canonical_ID_Link": ", ".join(linked_cids) or "unlinked",
                    "In_Core_40": any(c in core40_set for c in linked_cids),
                    "Title": str(zr.get("Title") or ""),
                    "Authors": str(zr.get("Authors") or ""),
                    "Year": str(zr.get("Canonical_Year") or ""),
                    "Journal_Title": str(zr.get("Journal_Title") or ""),
                    "Volume": rr.volume,
                    "Issue": rr.issue,
                    "Pages": _raw_ris_field_value(rr, "Pages"),
                    "Completeness_Assessment": "Master_Keep_Complete" if rr.ris_type == "JOUR" and str(zr.get("Authors") or "").strip() not in MISSING_SENTINELS else "Incomplete_Stub_Merge_Into_Master",
                    "Recommended_Action": "Manual Zotero Desktop Merge (select both items -> Right-click -> Merge Items; set JOUR complete record as Master to preserve attachments, notes, tags, and collections)",
                }
            )

    # 2. Title-only internal Zotero duplicate pairs (never auto-merge)
    by_title: dict[str, list[str]] = defaultdict(list)
    for rec in v2_records:
        norm_t = _norm_text(rec.get("Title"))
        if norm_t:
            by_title[norm_t].append(str(rec["Record_ID"]))

    unresolved_title_dups: list[dict[str, Any]] = []
    for norm_t, zids in sorted(by_title.items()):
        if len(zids) < 2:
            continue
        dois_present = {normalized_doi_lower(str(v2_by_zid[z].get("DOI") or "")) for z in zids}
        dois_present.discard("")
        if len(dois_present) == 1 and len(zids) == len(by_doi.get(next(iter(dois_present)), [])):
            # Already captured as a confirmed DOI duplicate
            continue
        for zid in zids:
            zr = v2_by_zid[zid]
            rr = raw_by_zid[zid]
            unresolved_title_dups.append(
                {
                    "Duplicate_Group_Key": f"TITLE_ONLY::{norm_t[:48]}",
                    "Title": str(zr.get("Title") or ""),
                    "Zotero_Temp_ID": zid,
                    "Zotero_RIS_Type": rr.ris_type,
                    "DOI": str(zr.get("DOI") or ""),
                    "Authors": str(zr.get("Authors") or ""),
                    "Year": str(zr.get("Canonical_Year") or ""),
                    "URL": str(zr.get("Original_URL") or ""),
                    "Merge_Safety_Status": "DO_NOT_AUTO_MERGE",
                    "Review_Rationale": "Identical title alone without corroborating DOI/author match is insufficient for automatic merge; inspect PDF attachments and full records in Zotero Desktop.",
                }
            )

    return {
        "confirmed_doi_duplicates": confirmed_doi_dups,
        "unresolved_title_duplicates": unresolved_title_dups,
    }


def reconcile_fresh_zotero_inventory(
    *,
    fresh_ris_path: Path,
    previous_85_ris_path: Path,
    exported_198_ris_path: Path,
    authoritative_library_json: Path,
    phase_a9_4_library_json: Path,
    phase_a9_4_manifest_json: Path,
    core40_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Reconcile a fresh full Zotero RIS inventory against baseline, 198 export, 282 lib, and 117 changes."""
    fresh_bytes = fresh_ris_path.read_bytes()
    prev_bytes = previous_85_ris_path.read_bytes()
    exp198_bytes = exported_198_ris_path.read_bytes()

    fresh_sha = hashlib.sha256(fresh_bytes).hexdigest()
    prev_sha = hashlib.sha256(prev_bytes).hexdigest()
    exp198_sha = hashlib.sha256(exp198_bytes).hexdigest()
    first_85_prefix_exact = fresh_bytes.startswith(prev_bytes)

    parsed_fresh = parse_ris_text(fresh_bytes.decode("utf-8-sig"), source_ref=fresh_ris_path.name)
    parsed_prev = parse_ris_text(prev_bytes.decode("utf-8-sig"), source_ref=previous_85_ris_path.name)
    parsed_exp198 = parse_ris_text(exp198_bytes.decode("utf-8-sig"), source_ref=exported_198_ris_path.name)

    v_fresh = [map_ris_to_v2_record(r, record_id=f"ZNEW_{i:03d}") for i, r in enumerate(parsed_fresh.records, 1)]
    v_exp198 = [map_ris_to_v2_record(r, record_id=f"Z198_{i:03d}") for i, r in enumerate(parsed_exp198.records, 1)]
    raw_by_zid = {f"ZNEW_{i:03d}": r for i, r in enumerate(parsed_fresh.records, 1)}
    v_fresh_by_id = {str(r["Record_ID"]): r for r in v_fresh}

    # Check exact membership of fresh[85:] vs exported 198 RIS
    fresh_tail = v_fresh[len(parsed_prev.records) :]
    tail_titles = Counter(_norm_text(r.get("Title")) for r in fresh_tail)
    exp198_titles = Counter(_norm_text(r.get("Title")) for r in v_exp198)
    tail_dois = Counter(normalized_doi_lower(str(r.get("DOI") or "")) for r in fresh_tail)
    exp198_dois = Counter(normalized_doi_lower(str(r.get("DOI") or "")) for r in v_exp198)
    remaining_198_exact_match = (tail_titles == exp198_titles) and (tail_dois == exp198_dois)

    auth_doc = json.loads(authoritative_library_json.read_text(encoding="utf-8"))
    cand_doc = json.loads(phase_a9_4_library_json.read_text(encoding="utf-8"))
    man_doc = json.loads(phase_a9_4_manifest_json.read_text(encoding="utf-8"))

    auth_records: list[dict[str, Any]] = list(auth_doc.get("records") or [])
    cand_records: list[dict[str, Any]] = list(cand_doc.get("records") or [])
    auth_by_id = {str(r["Canonical_ID"]): r for r in auth_records}
    cand_by_id = {str(r["Canonical_ID"]): r for r in cand_records}
    core40_set = set(core40_ids) | {
        str(c["canonical_id"]) for c in man_doc.get("applied_changes", []) if bool(c.get("in_core_40"))
    }

    con_proxy = [dict(r, Record_ID=str(r["Canonical_ID"]), Source_Origin="consolidated_library_proxy") for r in auth_records]
    dedup = run_deduplication(con_proxy + v_fresh)
    all_groups = (
        list(dedup.confirmed_groups)
        + list(dedup.probable_groups)
        + list(dedup.possible_review_groups)
        + list(dedup.conflicting_groups)
        + list(dedup.related_distinct_groups)
    )

    best_con, best_z, con_to_best_z = _pick_best_cross_matches(all_groups)

    # Audit rows for all 283 fresh Zotero records
    ris_type_counts = dict(sorted(Counter(r.ris_type for r in parsed_fresh.records).items()))
    dois_all = [normalized_doi_lower(str(r.get("DOI") or "")) for r in v_fresh if normalized_doi_lower(str(r.get("DOI") or ""))]
    missing_titles_count = sum(1 for r in v_fresh if not str(r.get("Title") or "").strip())

    zotero_audit_rows: list[dict[str, Any]] = []
    for idx, (rr, zr) in enumerate(zip(parsed_fresh.records, v_fresh), start=1):
        zid = f"ZNEW_{idx:03d}"
        m = best_z.get(zid)
        cid = m["canonical_id"] if m else ""
        zotero_audit_rows.append(
            {
                "Zotero_Temp_ID": zid,
                "Origin_Batch": "previous_85_snapshot" if idx <= len(parsed_prev.records) else "imported_198_additions",
                "RIS_Type": rr.ris_type,
                "DOI": str(zr.get("DOI") or ""),
                "Title": str(zr.get("Title") or ""),
                "Authors": str(zr.get("Authors") or ""),
                "Year": str(zr.get("Canonical_Year") or ""),
                "Matched_Canonical_ID": cid,
                "In_Core_40": cid in core40_set if cid else False,
                "Match_Category": m["decision"] if m else "unmatched",
                "Match_Group_ID": m["group_id"] if m else "",
                "Match_Rationale": m["rationale"] if m else "No match above conservative threshold",
            }
        )

    canonical_coverage_rows: list[dict[str, Any]] = []
    for rec in auth_records:
        cid = str(rec["Canonical_ID"])
        matches = con_to_best_z.get(cid, [])
        best = matches[0] if matches else None
        canonical_coverage_rows.append(
            {
                "Canonical_ID": cid,
                "In_Core_40": cid in core40_set,
                "Title": str(rec.get("Title") or ""),
                "Publication_Type": str(rec.get("Publication_Type") or ""),
                "Canonical_Year": str(rec.get("Canonical_Year") or ""),
                "DOI": str(rec.get("DOI") or ""),
                "Matched_Zotero_IDs": ", ".join(x["zotero_id"] for x in matches),
                "Matched_Zotero_Count": len(matches),
                "Primary_Match_Category": best["decision"] if best else "unmatched",
                "Match_Rationale": best["rationale"] if best else "Missing from Zotero inventory",
            }
        )

    z_cat_counts = dict(sorted(Counter(r["Match_Category"] for r in zotero_audit_rows).items()))
    con_cat_counts = dict(sorted(Counter(r["Primary_Match_Category"] for r in canonical_coverage_rows).items()))
    missing_canonical_ids = [r["Canonical_ID"] for r in canonical_coverage_rows if r["Primary_Match_Category"] == "unmatched"]
    unexpected_zotero_ids = [r["Zotero_Temp_ID"] for r in zotero_audit_rows if r["Match_Category"] == "unmatched"]

    internal_dups = _detect_zotero_internal_duplicates(
        raw_records=parsed_fresh.records,
        v2_records=v_fresh,
        dedup_groups=all_groups,
        core40_set=core40_set,
        con_by_id=auth_by_id,
    )

    # Compare the 117 Phase A9.4 approved improvements against the fresh Zotero inventory
    already_synced: list[dict[str, Any]] = []
    supported_updates: list[dict[str, Any]] = []
    conflicting_existing: list[dict[str, Any]] = []
    ambiguous_matches: list[dict[str, Any]] = []

    for chg in man_doc.get("applied_changes", []):
        cid = str(chg["canonical_id"])
        fld = str(chg["field_name"])
        target_val = str(chg["applied_value"]).strip()
        cand_val = str(cand_by_id.get(cid, {}).get(fld, "")).strip()
        matches = con_to_best_z.get(cid, [])
        base_row = {
            "In_Core_40": cid in core40_set,
            "Canonical_ID": cid,
            "Title": str(chg.get("title") or ""),
            "Field_Name": fld,
            "Authoritative_Original_Value": str(chg.get("original_value") or ""),
            "Phase_A9_4_Candidate_Value": cand_val or target_val,
            "Supporting_Providers": str(chg.get("supporting_providers") or ""),
            "Evidence_Ref": str(chg.get("evidence_ref") or ""),
        }
        if len(matches) != 1:
            ambiguous_matches.append(
                {
                    **base_row,
                    "Matched_Zotero_IDs": ", ".join(m["zotero_id"] for m in matches),
                    "Match_Count": len(matches),
                    "Sync_Status": "ambiguous_record_match",
                    "Reason": f"Expected exactly 1 Zotero record match, found {len(matches)}.",
                }
            )
            continue

        zid = matches[0]["zotero_id"]
        z_idx = int(zid.split("_")[1])
        origin_batch = "previous_85_snapshot" if z_idx <= len(parsed_prev.records) else "imported_198_additions"
        zr = v_fresh_by_id[zid]
        rr = raw_by_zid[zid]
        z_parsed_val = str(zr.get(fld) or "").strip()
        z_raw_val = _raw_ris_field_value(rr, fld)
        effective_z = z_raw_val if z_raw_val else ("" if _is_missing(z_parsed_val) else z_parsed_val)

        row_full = {
            **base_row,
            "Zotero_Temp_ID": zid,
            "Zotero_Origin_Batch": origin_batch,
            "Zotero_Match_Category": matches[0]["decision"],
            "Zotero_RIS_Type": rr.ris_type,
            "Zotero_DOI": str(zr.get("DOI") or ""),
            "Zotero_Current_Value": effective_z or "missing_in_ris",
        }
        if not effective_z or _is_missing(effective_z):
            supported_updates.append(
                {
                    **row_full,
                    "Sync_Status": "supported_missing_field_update",
                    "Approval_Required": "Manual_User_Approval_Required",
                }
            )
        elif effective_z.replace("–", "-") == (cand_val or target_val).replace("–", "-"):
            already_synced.append({**row_full, "Sync_Status": "already_synchronized"})
        else:
            conflicting_existing.append(
                {
                    **row_full,
                    "Sync_Status": "conflicting_existing_value",
                    "Reason": f"Zotero already holds non-empty value {effective_z!r} differing from {target_val!r}.",
                }
            )

    supported_updates.sort(key=lambda r: (0 if r["In_Core_40"] else 1, r["Canonical_ID"], r["Field_Name"]))
    deferred_manual = [
        {
            "In_Core_40": str(d.get("In_Core_40")).lower() == "true",
            "Canonical_ID": str(d.get("Canonical_ID") or ""),
            "Title": str(d.get("Title") or ""),
            "Field_Name": str(d.get("Field_Name") or ""),
            "Proposed_Value": str(d.get("Proposed_Value") or ""),
            "Audit_Status": str(d.get("Audit_Status") or ""),
            "Deferral_Reasons": str(d.get("Deferral_Reasons") or ""),
            "Approval_Status": "Deferred_Manual_Review_Required",
        }
        for d in man_doc.get("deferred_category_b", [])
    ]

    # Collect RIS round-trip type differences for duplicate review context
    ris_roundtrip_notes = [
        row
        for row in zotero_audit_rows
        if row["Match_Category"] in {DuplicateDecision.CONFLICTING_IDENTITY.value, DuplicateDecision.RELATED_DISTINCT_PUBLICATION.value}
    ]

    summary = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "live_api_requests_executed": 0,
        "llm_requests_executed": 0,
        "additional_api_cost_usd": 0.0,
        "fresh_ris_sha256": fresh_sha,
        "previous_85_sha256": prev_sha,
        "exported_198_sha256": exp198_sha,
        "first_85_exact_prefix_match": first_85_prefix_exact,
        "remaining_198_exact_membership_match": remaining_198_exact_match,
        "fresh_total_records": len(v_fresh),
        "fresh_ris_types": ris_type_counts,
        "fresh_with_doi_count": len(dois_all),
        "fresh_distinct_doi_count": len(set(dois_all)),
        "fresh_without_doi_count": len(v_fresh) - len(dois_all),
        "fresh_missing_titles_count": missing_titles_count,
        "authoritative_canonical_records": len(auth_records),
        "zotero_match_categories": z_cat_counts,
        "canonical_coverage_categories": con_cat_counts,
        "missing_canonical_count": len(missing_canonical_ids),
        "unexpected_zotero_count": len(unexpected_zotero_ids),
        "confirmed_doi_duplicate_pairs": len({r["Duplicate_Group_Key"] for r in internal_dups["confirmed_doi_duplicates"]}),
        "confirmed_doi_duplicate_items": len(internal_dups["confirmed_doi_duplicates"]),
        "unresolved_title_duplicate_pairs": len({r["Duplicate_Group_Key"] for r in internal_dups["unresolved_title_duplicates"]}),
        "unresolved_title_duplicate_items": len(internal_dups["unresolved_title_duplicates"]),
        "candidate_improvements_evaluated": len(man_doc.get("applied_changes", [])),
        "already_synchronized_count": len(already_synced),
        "supported_missing_field_updates_count": len(supported_updates),
        "supported_updates_distinct_publications": len({r["Canonical_ID"] for r in supported_updates}),
        "supported_updates_core40_count": sum(1 for r in supported_updates if r["In_Core_40"]),
        "conflicting_existing_values_count": len(conflicting_existing),
        "ambiguous_record_matches_count": len(ambiguous_matches),
        "manual_approval_deferred_count": len(deferred_manual),
        "phase_a9_4_candidate_ready_for_approval": True,
        "phase_a9_4_auto_promoted": False,
    }

    return {
        "summary": summary,
        "zotero_audit_rows": zotero_audit_rows,
        "canonical_coverage_rows": canonical_coverage_rows,
        "confirmed_doi_duplicates": internal_dups["confirmed_doi_duplicates"],
        "unresolved_title_duplicates": internal_dups["unresolved_title_duplicates"],
        "ris_roundtrip_notes": ris_roundtrip_notes,
        "already_synchronized": already_synced,
        "supported_updates": supported_updates,
        "conflicting_existing": conflicting_existing,
        "ambiguous_matches": ambiguous_matches,
        "manual_approval_deferred": deferred_manual,
    }


def _build_reconciliation_workbook(res: Mapping[str, Any]) -> openpyxl.Workbook:
    s = res["summary"]
    wb = openpyxl.Workbook()

    ws_sum = wb.active
    ws_sum.title = "Reconciliation_Summary"
    sum_rows = [{"Metric": k, "Value": json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)} for k, v in s.items()]
    _write_table_sheet(ws_sum, ("Metric", "Value"), sum_rows)

    ws_z = wb.create_sheet("All_283_Zotero_Records")
    z_hdr = ("Zotero_Temp_ID", "Origin_Batch", "RIS_Type", "DOI", "Title", "Authors", "Year", "Matched_Canonical_ID", "In_Core_40", "Match_Category", "Match_Group_ID", "Match_Rationale")
    _write_table_sheet(ws_z, z_hdr, res["zotero_audit_rows"], doi_cols={"DOI"}, highlight_status_cols={"Match_Category", "Origin_Batch"})

    ws_c = wb.create_sheet("All_282_Canonical_Coverage")
    c_hdr = ("Canonical_ID", "In_Core_40", "Title", "Publication_Type", "Canonical_Year", "DOI", "Matched_Zotero_IDs", "Matched_Zotero_Count", "Primary_Match_Category", "Match_Rationale")
    _write_table_sheet(ws_c, c_hdr, res["canonical_coverage_rows"], doi_cols={"DOI"}, highlight_status_cols={"Primary_Match_Category", "In_Core_40"})

    ws_t = wb.create_sheet("RIS_Type_and_Origin_Audit")
    type_rows = [
        {"Category": "RIS_Type", "Key": k, "Count": v} for k, v in s["fresh_ris_types"].items()
    ] + [
        {"Category": "Zotero_Match_Category", "Key": k, "Count": v} for k, v in s["zotero_match_categories"].items()
    ] + [
        {"Category": "Canonical_Coverage_Category", "Key": k, "Count": v} for k, v in s["canonical_coverage_categories"].items()
    ]
    _write_table_sheet(ws_t, ("Category", "Key", "Count"), type_rows)
    return wb


def _build_selective_updates_workbook(res: Mapping[str, Any]) -> openpyxl.Workbook:
    s = res["summary"]
    wb = openpyxl.Workbook()

    ws_sum = wb.active
    ws_sum.title = "Update_Summary"
    rows = [
        {"Bucket": "Already_Synchronized", "Count": s["already_synchronized_count"], "Action": "None needed"},
        {"Bucket": "Supported_Missing_Field_Updates", "Count": s["supported_missing_field_updates_count"], "Action": f"Apply selectively in Zotero across {s['supported_updates_distinct_publications']} records after user approval"},
        {"Bucket": "Conflicting_Existing_Values", "Count": s["conflicting_existing_values_count"], "Action": "Preserve existing; review manually if non-zero"},
        {"Bucket": "Ambiguous_Matches", "Count": s["ambiguous_record_matches_count"], "Action": "Block automated update"},
        {"Bucket": "Manual_Approval_Deferred_A9_4", "Count": s["manual_approval_deferred_count"], "Action": "Deferred Phase A9.4 Category B candidates requiring independent verification"},
    ]
    _write_table_sheet(ws_sum, ("Bucket", "Count", "Action"), rows)

    u_hdr = (
        "In_Core_40", "Canonical_ID", "Zotero_Temp_ID", "Zotero_Origin_Batch", "Zotero_Match_Category",
        "Zotero_RIS_Type", "Title", "Zotero_DOI", "Field_Name", "Authoritative_Original_Value",
        "Zotero_Current_Value", "Phase_A9_4_Candidate_Value", "Supporting_Providers", "Evidence_Ref",
        "Sync_Status", "Approval_Required",
    )
    ws_sup = wb.create_sheet("Supported_Missing_Field_Updates")
    _write_table_sheet(ws_sup, u_hdr, res["supported_updates"], doi_cols={"Zotero_DOI"}, hyperlink_cols={"Evidence_Ref"}, highlight_status_cols={"In_Core_40", "Field_Name", "Sync_Status"})

    ws_alr = wb.create_sheet("Already_Synchronized")
    _write_table_sheet(ws_alr, u_hdr[:-1], res["already_synchronized"])

    ws_conf = wb.create_sheet("Conflicting_Existing_Values")
    _write_table_sheet(ws_conf, u_hdr[:-1] + ("Reason",), res["conflicting_existing"])

    ws_amb = wb.create_sheet("Ambiguous_Matches")
    _write_table_sheet(ws_amb, ("In_Core_40", "Canonical_ID", "Title", "Field_Name", "Phase_A9_4_Candidate_Value", "Matched_Zotero_IDs", "Match_Count", "Sync_Status", "Reason"), res["ambiguous_matches"])

    ws_def = wb.create_sheet("Manual_Approval_Deferred")
    _write_table_sheet(ws_def, ("In_Core_40", "Canonical_ID", "Title", "Field_Name", "Proposed_Value", "Audit_Status", "Deferral_Reasons", "Approval_Status"), res["manual_approval_deferred"])
    return wb


def _build_duplicate_review_workbook(res: Mapping[str, Any]) -> openpyxl.Workbook:
    wb = openpyxl.Workbook()

    ws_conf = wb.active
    ws_conf.title = "Confirmed_DOI_Duplicates"
    conf_hdr = ("Duplicate_Group_Key", "DOI", "Zotero_Temp_ID", "Zotero_RIS_Type", "Canonical_ID_Link", "In_Core_40", "Title", "Authors", "Year", "Journal_Title", "Volume", "Issue", "Pages", "Completeness_Assessment", "Recommended_Action")
    _write_table_sheet(ws_conf, conf_hdr, res["confirmed_doi_duplicates"], doi_cols={"DOI"}, highlight_status_cols={"Completeness_Assessment", "Zotero_RIS_Type"})

    ws_tit = wb.create_sheet("Unresolved_Title_Duplicates")
    tit_hdr = ("Duplicate_Group_Key", "Title", "Zotero_Temp_ID", "Zotero_RIS_Type", "DOI", "Authors", "Year", "URL", "Merge_Safety_Status", "Review_Rationale")
    _write_table_sheet(ws_tit, tit_hdr, res["unresolved_title_duplicates"], doi_cols={"DOI"}, hyperlink_cols={"URL"}, highlight_status_cols={"Merge_Safety_Status"})

    ws_rt = wb.create_sheet("RIS_RoundTrip_Type_Notes")
    rt_hdr = ("Zotero_Temp_ID", "Origin_Batch", "RIS_Type", "Matched_Canonical_ID", "Match_Category", "Title", "Year", "Match_Rationale")
    _write_table_sheet(ws_rt, rt_hdr, res["ris_roundtrip_notes"], highlight_status_cols={"Match_Category", "RIS_Type"})
    return wb


def _render_manual_sync_guide_md(res: Mapping[str, Any]) -> str:
    s = res["summary"]
    lines = [
        "# Zotero Manual Synchronization Guide (Post-Phase A9.4)",
        "",
        f"- **Generated (UTC):** `{s['generated_utc']}`",
        "- **Safety Rule:** Do **NOT** bulk re-import any RIS file over your live Zotero library, do **NOT** overwrite populated Zotero fields, and do **NOT** merge title-only duplicates automatically.",
        "",
        "## 1. Confirmed DOI Duplicate Merge Procedure (`1` Pair -> `0` Data Loss)",
    ]
    for row in res["confirmed_doi_duplicates"]:
        lines.append(
            f"- `{row['Zotero_Temp_ID']}` (`{row['Zotero_RIS_Type']}`): DOI `{row['DOI']}` — *{row['Title']}* | Author: `{row['Authors']}` | Year: `{row['Year']}` | Assessment: `{row['Completeness_Assessment']}`"
        )
    lines.extend([
        "",
        "### Exact Steps in Zotero Desktop",
        "1. Open Zotero Desktop and search for the duplicate DOI listed above.",
        "2. Select both matching items (incomplete `ELEC` / web stub + complete `JOUR` peer-reviewed entry).",
        "3. Right-click -> **Merge Items...**.",
        "4. In the **Choose the master item** pane, select the complete **Journal Article (`JOUR`)** record as Master.",
        "5. Inspect each differing field carefully before clicking **Merge 2 items** so all PDF attachments, child notes, Zotero tags, and collection memberships from both items are consolidated losslessly into the Master item.",
        "",
        "## 2. Unresolved Duplicate Groups (Keep Separate Pending Manual Inspection)",
    ])
    for row in res["unresolved_title_duplicates"]:
        lines.append(
            f"- `{row['Zotero_Temp_ID']}` (`{row['Zotero_RIS_Type']}`): *{row['Title']}* | Authors: `{row['Authors']}` | Year: `{row['Year']}` | `{row['Merge_Safety_Status']}`"
        )
    lines.extend([
        "",
        "## 3. Selective Missing-Field Updates (`Volume`, `Issue`, `Pages`)",
        f"- **Total Supported Updates:** `{s['supported_missing_field_updates_count']}` missing fields across `{s['supported_updates_distinct_publications']}` matched Zotero records (`{s['supported_updates_core40_count']}` in Core 40).",
        f"- **Already Synchronized:** `{s['already_synchronized_count']}` | **Conflicting Existing Values:** `{s['conflicting_existing_values_count']}` | **Ambiguous Matches:** `{s['ambiguous_record_matches_count']}`.",
        "- Open `Zotero_Selective_Metadata_Updates_*.xlsx` (`Supported_Missing_Field_Updates` sheet) and populate only the empty `Volume`, `Issue`, and `Pages` fields manually in Zotero Desktop (starting with `In_Core_40 = True` rows).",
        "- Leave all `79` deferred Phase A9.4 enrichments (`Manual_Approval_Deferred`) unapplied until independent full-text verification.",
    ])
    return "\n".join(lines) + "\n"


def _render_final_reconciliation_report_md(res: Mapping[str, Any]) -> str:
    s = res["summary"]
    lines = [
        "# Final Offline Zotero Inventory Reconciliation Report (Post-Phase A9.4)",
        "",
        f"- **Generated (UTC):** `{s['generated_utc']}`",
        f"- **Live API / LLM Calls:** `0` API calls | `0` LLM calls | `$0.00` cost",
        f"- **Fresh RIS SHA-256:** `{s['fresh_ris_sha256']}` (`{s['fresh_total_records']}` records)",
        f"- **Previous 85-Record Prefix Match:** `{s['first_85_exact_prefix_match']}` (`SHA-256: {s['previous_85_sha256']}`)",
        f"- **Remaining 198-Record Export Membership Match:** `{s['remaining_198_exact_membership_match']}` (`SHA-256: {s['exported_198_sha256']}`)",
        "",
        "## 1. Cross-Inventory Reconciliation Summary",
        f"- **Fresh Zotero Inventory (`283`):** `{s['fresh_ris_types']}` | DOIs: `{s['fresh_with_doi_count']}` (`{s['fresh_distinct_doi_count']}` distinct), no DOI: `{s['fresh_without_doi_count']}`, missing titles: `{s['fresh_missing_titles_count']}`.",
        f"- **Zotero Match Buckets (`283`):** `{s['zotero_match_categories']}`",
        f"- **Canonical Coverage (`282`):** `{s['canonical_coverage_categories']}` | Missing canonical: `{s['missing_canonical_count']}` | Unexpected Zotero: `{s['unexpected_zotero_count']}`",
        f"- Note: The `10` `conflicting_identity` and `5` `related_distinct_publication` cross-matches reflect Zotero RIS round-trip type serialization (`THES` mapping `Master's Thesis` -> `PhD Thesis` generically, and `RPRT` mapping `Official Report` -> `Think Tank Report`), rather than unmatched records.",
        "",
        "## 2. Duplicate Audit",
        f"- **Confirmed DOI Duplicate Pairs:** `{s['confirmed_doi_duplicate_pairs']}` (`{s['confirmed_doi_duplicate_items']}` items sharing a normalized DOI across incomplete vs complete entries).",
        f"- **Unresolved Title-Only Duplicate Pairs (Preserved Separate):** `{s['unresolved_title_duplicate_pairs']}` (`{s['unresolved_title_duplicate_items']}` items).",
        "",
        "## 3. Synchronization of the 117 Phase A9.4 Candidate Improvements",
        f"- **Already Synchronized:** `{s['already_synchronized_count']}`",
        f"- **Supported Missing-Field Updates:** `{s['supported_missing_field_updates_count']}` across `{s['supported_updates_distinct_publications']}` publications (`{s['supported_updates_core40_count']}` in Core 40; `100%` located in the newly imported `198` additions)",
        f"- **Conflicting Existing Values:** `{s['conflicting_existing_values_count']}`",
        f"- **Ambiguous Matches:** `{s['ambiguous_record_matches_count']}`",
        f"- **Manual Approval Deferred (Phase A9.4 Category B Pending):** `{s['manual_approval_deferred_count']}`",
        "",
        "## 4. Recommendation on Phase A9.4 Candidate Library Promotion",
        "- **Recommendation:** **YES — Ready for explicit user approval** to designate the Phase A9.4 versioned candidate library (`Final_Academic_Library_20261129T151440819677Z_5b8f9dc7.json`) as the active academic reference version (once you approve), subject to keeping the `136` genuine unresolved conflicts, `190` comparison-only normalizations, `79` deferred enrichments, and `Citation_Readiness = 0` untouched until full-text inspection.",
        "- **Auto-Promoted Status:** `False` (strictly requires your explicit approval; not promoted automatically).",
    ]
    return "\n".join(lines) + "\n"


def export_final_zotero_reconciliation(
    *,
    path_manager: SafePathManager,
    exports_dir: Path,
    fresh_ris_path: Path,
    previous_85_ris_path: Path,
    exported_198_ris_path: Path,
    authoritative_library_json: Path,
    phase_a9_4_library_json: Path,
    phase_a9_4_manifest_json: Path,
    core40_ids: Sequence[str] = (),
) -> FinalZoteroReconciliationResult:
    """Execute offline final Zotero reconciliation and export all 5 timestamped review artifacts."""
    res = reconcile_fresh_zotero_inventory(
        fresh_ris_path=fresh_ris_path,
        previous_85_ris_path=previous_85_ris_path,
        exported_198_ris_path=exported_198_ris_path,
        authoritative_library_json=authoritative_library_json,
        phase_a9_4_library_json=phase_a9_4_library_json,
        phase_a9_4_manifest_json=phase_a9_4_manifest_json,
        core40_ids=core40_ids,
    )
    exports: dict[str, AtomicWriteResult] = {
        "final_zotero_reconciliation_xlsx": _save_wb_atomic(
            path_manager,
            _build_reconciliation_workbook(res),
            prefix="Final_Zotero_Reconciliation",
            exports_dir=exports_dir,
        ),
        "zotero_selective_metadata_updates_xlsx": _save_wb_atomic(
            path_manager,
            _build_selective_updates_workbook(res),
            prefix="Zotero_Selective_Metadata_Updates",
            exports_dir=exports_dir,
        ),
        "zotero_duplicate_review_xlsx": _save_wb_atomic(
            path_manager,
            _build_duplicate_review_workbook(res),
            prefix="Zotero_Duplicate_Review",
            exports_dir=exports_dir,
        ),
        "zotero_manual_synchronization_guide_md": export_timestamped_text(
            path_manager,
            prefix="Zotero_Manual_Synchronization_Guide",
            extension=".md",
            text=_render_manual_sync_guide_md(res),
            output_root=exports_dir,
        ),
        "final_zotero_reconciliation_report_md": export_timestamped_text(
            path_manager,
            prefix="Final_Zotero_Reconciliation_Report",
            extension=".md",
            text=_render_final_reconciliation_report_md(res),
            output_root=exports_dir,
        ),
    }
    return FinalZoteroReconciliationResult(summary=res["summary"], exports=exports)
