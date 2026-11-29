"""Canonical consolidation, dual thesis-reading vs verification priorities, and private Phase A5 exports."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.deduplication import (
    DeduplicationResult,
    DuplicateGroup,
    _norm_title,
    run_deduplication,
)
from academic_pipeline.identifiers import normalize_doi
from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import (
    V2_SCHEMA_COLUMNS,
    CitationReadiness,
    FieldSentinel,
    MetadataConflictStatus,
    ReadingPriority,
    serialize_csv_rows,
    validate_v2_record,
)
from academic_pipeline.zotero_ris import RisParseResult, map_ris_to_v2_record, parse_ris_text

_SENTINELS = {s.value for s in FieldSentinel}

_THESIS_SCOPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("external_crises_and_domestic_politics", ("crisis", "crises", "war", "invasion", "crimea", "2014", "2022", "ukraine", "external", "kriz")),
    ("securitization_and_hypersecuritization", ("securit", "hypersecurit", "threat", "existential", "desecurit", "güvenlikleştirme", "buzan")),
    ("historical_institutionalism", ("institutionalis", "path depend", "critical juncture", "historical institutional", "pierson", "capoccia")),
    ("identity_and_minority_politics", ("identity", "minorit", "russian-speak", "russophon", "compatriot", "kin-state", "belonging", "kimlik", "azınlık")),
    ("estonia", ("estonia", "eesti", "tallinn", "narva", "estony")),
    ("latvia", ("latvia", "latvij", "riga", "daugavpils", "letony")),
    ("comparative_baltic_studies", ("baltic", "estonia and latvia", "latvia and estonia", "estonia & latvia", "baltics")),
    ("lithuania_regional_comparison", ("lithuania", "lietuva", "vilnius", "litvany")),
    ("language_and_education", ("language", "school", "education", "bilingual", "keeleseadus", "valodas", "izglīt", "dil", "eğitim")),
    ("public_broadcasting_and_media", ("media", "broadcast", "tv ", "television", "disinformation", "propaganda", "medya", "yayın")),
    ("local_voting_rights_and_political_participation", ("voting", "franchise", "electoral", "municipal", "local election", "participation", "oy hakkı", "saeima", "riigikogu")),
    ("soviet_monuments", ("monument", "bronze soldier", "memorial", "mnemonic", "memory politics", "anıtsal", "anıt")),
    ("migration_and_residence_policies", ("migration", "residence permit", "stateless", "non-citizen", "nepilsoņ", "hallipassi", "citizenship", "vatandaşlık")),
    ("qualitative_comparative_methodology", ("process tracing", "case stud", "comparative", "qualitative", "frame", "discourse", "nitel", "karşılaştırmalı")),
)


CONSOLIDATED_EXTRA_COLUMNS: tuple[str, ...] = (
    "Canonical_ID",
    "Contributing_Record_IDs_JSON",
    "Source_Origins_JSON",
    "Merge_Decision_Status",
    "Merge_Decision_Rationale",
    "Field_Provenance_Summary_JSON",
    "Conflicting_Values_JSON",
    "Thesis_Scope_Tags_JSON",
    "Academic_Reading_Priority",
    "Academic_Reading_Score",
    "Reading_Priority_Group",
    "Provisional_Relevance_Only",
)

CONSOLIDATED_COLUMNS: tuple[str, ...] = CONSOLIDATED_EXTRA_COLUMNS[:6] + V2_SCHEMA_COLUMNS + CONSOLIDATED_EXTRA_COLUMNS[6:]


@dataclass(frozen=True)
class ConsolidationRunResult:
    ris_parse_result: RisParseResult
    deduplication_result: DeduplicationResult
    consolidated_records: tuple[dict[str, Any], ...]
    source_to_canonical_map: tuple[dict[str, Any], ...]
    reconciliation_report: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _classify_thesis_scope(rec: Mapping[str, Any]) -> tuple[str, ...]:
    blob = " ".join(
        str(rec.get(k, "")).lower()
        for k in (
            "Title",
            "Abstract_or_Description",
            "Geographic_Focus",
            "Research_Theme",
            "Theoretical_Framework",
            "Research_Method",
            "Thesis_Relevance",
            "Keywords_Tags_JSON",
        )
    )
    matched: list[str] = []
    for tag, markers in _THESIS_SCOPE_RULES:
        if any(m in blob for m in markers):
            matched.append(tag)
    return tuple(matched)


def _rank_academic_reading(rec: Mapping[str, Any], scope_tags: tuple[str, ...]) -> tuple[int, str, str]:
    """Rank strictly by thesis-proposal academic fit (separate from verification gaps)."""
    score = len(scope_tags) * 10
    rating = str(rec.get("Relevance_Rating") or "").strip().upper()
    if rating == "A":
        score += 30
    elif rating == "B":
        score += 15
    has_ee = "estonia" in scope_tags
    has_lv = "latvia" in scope_tags
    if has_ee and has_lv:
        score += 20
    if "securitization_and_hypersecuritization" in scope_tags or "historical_institutionalism" in scope_tags:
        score += 10
    if "qualitative_comparative_methodology" in scope_tags:
        score += 10

    if "qualitative_comparative_methodology" in scope_tags or (
        "securitization_and_hypersecuritization" in scope_tags and not (has_ee and has_lv)
    ) or "historical_institutionalism" in scope_tags:
        group = "Theory_and_Methodology_List"
    elif has_ee and has_lv:
        group = "Estonia_Latvia_Comparative_Group"
    elif "lithuania_regional_comparison" in scope_tags and not (has_ee or has_lv):
        group = "Lithuania_Regional_Comparison_Group"
    elif has_ee:
        group = "Estonia_Country_Studies"
    elif has_lv:
        group = "Latvia_Country_Studies"
    else:
        group = "Broader_External_and_Theoretical_Context"

    if score >= 75:
        tier = "Core_Reading_Tier_1"
    elif score >= 45:
        tier = "Core_Reading_Tier_2"
    else:
        tier = "Supporting_Reading_Tier_3"
    return score, tier, group


def _consolidate_group(
    *,
    canonical_id: str,
    members: Sequence[Mapping[str, Any]],
    group: DuplicateGroup | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Deterministically build one consolidated canonical record without silently overwriting conflicts."""
    ordered = sorted(
        members,
        key=lambda r: (0 if str(r.get("Source_Origin")) != "zotero_ris_export" else 1, str(r["Record_ID"])),
    )
    primary = dict(ordered[0])
    conflicts: dict[str, Any] = {}
    field_decisions: dict[str, Any] = {}

    if len(ordered) == 1:
        merge_status = "singleton_record"
        merge_rationale = "Single source record; preserved intact without merging."
    else:
        merge_status = group.decision.value if group else "confirmed_duplicate"
        merge_rationale = group.rationale if group else "Confirmed duplicate cluster."
        secondaries = ordered[1:]

        supplemental_fields = (
            "Journal_Title",
            "Book_or_Container_Title",
            "Publisher",
            "Volume",
            "Issue",
            "Pages",
            "Article_Number",
            "ISBN",
            "Handle",
            "DOI",
            "Local_Attachment_Ref",
            "Zotero_Source_Key",
            "Original_URL",
        )
        for sec in secondaries:
            sec_id = str(sec["Record_ID"])
            sec_origin = str(sec["Source_Origin"])

            # Check year differences explicitly (e.g. online-first 2012 vs print 2013) without overwriting historical value
            py_prim = str(primary.get("Canonical_Year") or "")
            py_sec = str(sec.get("Canonical_Year") or "")
            if py_prim in _SENTINELS and py_sec not in _SENTINELS and py_sec:
                primary["Canonical_Year"] = py_sec
                field_decisions["Canonical_Year"] = f"filled_from_{sec_id} ({sec_origin})"
            elif py_prim not in _SENTINELS and py_sec not in _SENTINELS and py_prim != py_sec:
                conflicts["Canonical_Year"] = {
                    "primary_preserved": py_prim,
                    "primary_id": primary["Record_ID"],
                    "conflicting_value": py_sec,
                    "conflicting_id": sec_id,
                    "policy": "Preserved historical value without silent overwrite; added to Year_Note and Review_Required.",
                }
                existing_yn = str(primary.get("Year_Note") or "")
                note_addition = f"Cross-source year variance: {primary['Record_ID']}={py_prim}, {sec_id}={py_sec}"
                if existing_yn in _SENTINELS or not existing_yn:
                    primary["Year_Note"] = note_addition
                elif note_addition not in existing_yn:
                    primary["Year_Note"] = f"{existing_yn}; {note_addition}"

                if primary["Metadata_Conflict_Status"] == MetadataConflictStatus.NONE_DETECTED.value:
                    primary["Metadata_Conflict_Status"] = MetadataConflictStatus.YEAR_CONFLICT.value
                elif primary["Metadata_Conflict_Status"] != MetadataConflictStatus.YEAR_CONFLICT.value:
                    primary["Metadata_Conflict_Status"] = MetadataConflictStatus.MULTIPLE_CONFLICTS.value
                primary["Review_Required"] = True
                old_reason = str(primary.get("Review_Reason") or "")
                if "year_variance" not in old_reason:
                    primary["Review_Reason"] = f"{old_reason}; cross_source_year_variance".strip("; ")

            # Check Publication_Type differences cleanly without overwriting primary
            pt_prim = str(primary.get("Publication_Type") or "")
            pt_sec = str(sec.get("Publication_Type") or "")
            if pt_prim != pt_sec:
                conflicts["Publication_Type"] = {
                    "primary_preserved": pt_prim,
                    "conflicting_value": pt_sec,
                    "conflicting_id": sec_id,
                }

            # Fill missing/sentinel bibliographic metadata conservatively from secondary confirmed match
            for fld in supplemental_fields:
                cur_val = str(primary.get(fld) or "")
                sec_val = str(sec.get(fld) or "")
                cur_missing = not cur_val or cur_val in _SENTINELS
                sec_present = bool(sec_val) and sec_val not in _SENTINELS
                if cur_missing and sec_present:
                    primary[fld] = sec_val
                    field_decisions[fld] = f"supplemented_from_{sec_id} ({sec_origin})"
                elif not cur_missing and sec_present and cur_val.lower() != sec_val.lower() and fld in {"Volume", "Issue", "Pages", "Journal_Title", "ISBN"}:
                    conflicts[fld] = {
                        "primary_preserved": cur_val,
                        "secondary_value": sec_val,
                        "secondary_id": sec_id,
                    }

            # Merge Keywords_Tags_JSON & Additional_Identifiers_JSON deterministically without losing items
            for json_col in ("Keywords_Tags_JSON", "Additional_Identifiers_JSON"):
                try:
                    l1 = json.loads(str(primary.get(json_col) or "[]"))
                    l2 = json.loads(str(sec.get(json_col) or "[]"))
                except json.JSONDecodeError:
                    l1, l2 = [], []
                merged_list = list(dict.fromkeys([*(x for x in l1 if x), *(x for x in l2 if x)]))
                if merged_list != l1:
                    primary[json_col] = json.dumps(merged_list, ensure_ascii=False)
                    field_decisions[json_col] = f"union_with_{sec_id}"

            # Preserve historical abstract intact; store Zotero abstract provenance if historical empty
            if not str(primary.get("Abstract_or_Description") or "").strip() and str(sec.get("Abstract_or_Description") or "").strip():
                primary["Abstract_or_Description"] = sec["Abstract_or_Description"]
                field_decisions["Abstract_or_Description"] = f"copied_metadata_only_from_{sec_id} (uninspected)"

            # Preserve provenance trace in Bibliographic_Evidence_Ref
            ref_a = str(primary.get("Bibliographic_Evidence_Ref") or "")
            ref_b = str(sec.get("Bibliographic_Evidence_Ref") or "")
            if ref_b and ref_b not in _SENTINELS and ref_b not in ref_a:
                primary["Bibliographic_Evidence_Ref"] = f"{ref_a}; {ref_b}".strip("; ")

            # If citation readiness was abstract/partial without conflict, flag year conflict for claim review
            if "Canonical_Year" in conflicts and primary["Citation_Readiness"] in {
                CitationReadiness.ABSTRACT_BASED_LIMITED_USE.value,
                CitationReadiness.PARTIAL_TEXT_SUPPORTED.value,
            }:
                primary["Citation_Readiness"] = CitationReadiness.CLAIM_LEVEL_REVIEW_REQUIRED.value
                primary["Citation_Readiness_Reason"] = (
                    f"{primary.get('Citation_Readiness_Reason', '')} Year variance ({py_prim} vs {py_sec}) requires review."
                ).strip()

    errs = validate_v2_record(primary)
    if errs:
        raise ValueError(f"Consolidated record {canonical_id} failed v2 validation: {errs}")

    scope_tags = _classify_thesis_scope(primary)
    reading_score, reading_tier, reading_group = _rank_academic_reading(primary, scope_tags)
    provisional_only = primary["Evidence_Depth"] == "metadata_only"

    primary["Canonical_ID"] = canonical_id
    primary["Contributing_Record_IDs_JSON"] = json.dumps([str(m["Record_ID"]) for m in ordered], ensure_ascii=False)
    primary["Source_Origins_JSON"] = json.dumps(
        sorted({str(m["Source_Origin"]) for m in ordered}), ensure_ascii=False
    )
    primary["Merge_Decision_Status"] = merge_status
    primary["Merge_Decision_Rationale"] = merge_rationale
    primary["Field_Provenance_Summary_JSON"] = json.dumps(field_decisions, ensure_ascii=False)
    primary["Conflicting_Values_JSON"] = json.dumps(conflicts, ensure_ascii=False)
    primary["Thesis_Scope_Tags_JSON"] = json.dumps(list(scope_tags), ensure_ascii=False)
    primary["Academic_Reading_Priority"] = reading_tier
    primary["Academic_Reading_Score"] = reading_score
    primary["Reading_Priority_Group"] = reading_group
    primary["Provisional_Relevance_Only"] = provisional_only

    mappings: list[dict[str, Any]] = []
    for m in ordered:
        mappings.append(
            {
                "Source_Record_ID": str(m["Record_ID"]),
                "Source_Origin": str(m["Source_Origin"]),
                "Original_Record_Reference": str(m["Original_Record_Reference"]),
                "Stable_Fingerprint": str(m["Stable_Fingerprint"]),
                "Canonical_ID": canonical_id,
                "Merge_Decision_Status": merge_status,
                "Duplicate_Group_ID": group.group_id if group else "SINGLETON",
                "Title": str(m["Title"]),
                "Canonical_Year": str(m["Canonical_Year"]),
            }
        )

    return primary, mappings


def _serialize_csv(rows: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> str:
    return serialize_csv_rows(rows, columns)


def run_phase_a5_consolidation(
    *,
    latest_v2_json: Path,
    ris_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    raw_merged_candidates_json: Path | None = None,
    phase4_replay_observations_count: int = 1847,
) -> ConsolidationRunResult:
    """Run full Phase A5 RIS import, conservative deduplication, consolidation, and private reporting."""
    v2_in = path_manager.resolve_readonly_input(latest_v2_json, base_root=latest_v2_json.parent)
    ris_in = path_manager.resolve_readonly_input(ris_path, base_root=ris_path.parent)

    v2_doc = json.loads(v2_in.read_text(encoding="utf-8"))
    historical_records: list[dict[str, Any]] = list(v2_doc.get("records", []))

    ris_text = ris_in.read_text(encoding="utf-8-sig")
    ris_res = parse_ris_text(ris_text, source_ref=ris_in.name)
    zotero_v2_records = [
        map_ris_to_v2_record(ris_rec, record_id=f"ZOT_{ris_rec.record_index:03d}")
        for ris_rec in ris_res.records
    ]

    all_input_records = historical_records + zotero_v2_records
    by_id = {str(r["Record_ID"]): r for r in all_input_records}
    dedup = run_deduplication(all_input_records)

    # Build canonical records cleanly: confirmed cliques first, then singletons
    record_to_confirmed_group: dict[str, DuplicateGroup] = {}
    for g in dedup.confirmed_groups:
        for mid in g.member_ids:
            record_to_confirmed_group[mid] = g

    seen_confirmed_gids: set[str] = set()
    cluster_items: list[tuple[list[dict[str, Any]], DuplicateGroup | None]] = []
    for rec in sorted(all_input_records, key=lambda r: (0 if str(r["Record_ID"]).startswith("ACAD_") else 1, str(r["Record_ID"]))):
        rid = str(rec["Record_ID"])
        grp = record_to_confirmed_group.get(rid)
        if grp is not None:
            if grp.group_id in seen_confirmed_gids:
                continue
            seen_confirmed_gids.add(grp.group_id)
            cluster_items.append(([by_id[mid] for mid in grp.member_ids], grp))
        else:
            cluster_items.append(([rec], None))

    consolidated_records: list[dict[str, Any]] = []
    source_mappings: list[dict[str, Any]] = []
    for idx, (members, grp) in enumerate(cluster_items, start=1):
        cid = f"CON_{idx:03d}"
        con_rec, maps = _consolidate_group(canonical_id=cid, members=members, group=grp)
        consolidated_records.append(con_rec)
        source_mappings.extend(maps)

    # Reconciliation check: account for 100% of historical + Zotero records
    mapped_source_ids = {m["Source_Record_ID"] for m in source_mappings}
    if len(source_mappings) != len(all_input_records) or mapped_source_ids != set(by_id):
        raise AssertionError("Input-output accounting mismatch during consolidation!")

    # Identify unmatched Zotero records (no cross_library duplicate/conflict link with historical)
    cross_linked_zot = {
        mid
        for p in dedup.all_flagged_pairs
        if p.scope == "cross_library"
        for mid in (p.record_id_a, p.record_id_b)
        if mid.startswith("ZOT_")
    }
    unmatched_zotero = [z for z in zotero_v2_records if str(z["Record_ID"]) not in cross_linked_zot]

    # Separate raw API candidate pool check (read-only, zero promotion!)
    raw_pool_stats: dict[str, Any] = {
        "raw_api_observations_phase4_replay": phase4_replay_observations_count,
        "unique_raw_candidates_count": 0,
        "overlap_with_consolidated_by_doi_or_title": 0,
        "unpromoted_raw_only_candidates": 0,
        "promoted_to_curated_library": 0,
    }
    if raw_merged_candidates_json is not None and raw_merged_candidates_json.exists():
        raw_cand_in = path_manager.resolve_readonly_input(
            raw_merged_candidates_json, base_root=raw_merged_candidates_json.parent
        )
        raw_cands = json.loads(raw_cand_in.read_text(encoding="utf-8"))
        con_dois = {r["DOI"].lower() for r in consolidated_records if r["DOI"] not in _SENTINELS}
        con_titles = {_norm_title(r["Title"]) for r in consolidated_records if r["Title"]}
        overlap_cnt = 0
        for item in raw_cands:
            d_raw = str(item.get("doi") or "").strip()
            d_norm = normalize_doi(d_raw).normalized if d_raw else None
            t_norm = _norm_title(str(item.get("title") or ""))
            if (d_norm and d_norm.lower() in con_dois) or (t_norm and t_norm in con_titles):
                overlap_cnt += 1
        raw_pool_stats["unique_raw_candidates_count"] = len(raw_cands)
        raw_pool_stats["overlap_with_consolidated_by_doi_or_title"] = overlap_cnt
        raw_pool_stats["unpromoted_raw_only_candidates"] = len(raw_cands) - overlap_cnt

    # Queues: A (Reading Priority) vs B (Verification Priority)
    reading_queue = sorted(
        [
            {
                "Canonical_ID": r["Canonical_ID"],
                "Contributing_Record_IDs": r["Contributing_Record_IDs_JSON"],
                "Academic_Reading_Priority": r["Academic_Reading_Priority"],
                "Academic_Reading_Score": r["Academic_Reading_Score"],
                "Reading_Priority_Group": r["Reading_Priority_Group"],
                "Provisional_Relevance_Only": r["Provisional_Relevance_Only"],
                "Thesis_Scope_Tags": json.loads(r["Thesis_Scope_Tags_JSON"]),
                "Title": r["Title"],
                "Authors": r["Authors"],
                "Canonical_Year": r["Canonical_Year"],
                "Evidence_Depth": r["Evidence_Depth"],
                "Citation_Readiness": r["Citation_Readiness"],
            }
            for r in consolidated_records
        ],
        key=lambda x: (-int(x["Academic_Reading_Score"]), str(x["Canonical_ID"])),
    )

    prio_rank = {
        ReadingPriority.P1_CRITICAL.value: 0,
        ReadingPriority.P2_HIGH.value: 1,
        ReadingPriority.P3_MEDIUM.value: 2,
        ReadingPriority.P4_STANDARD.value: 3,
    }
    verification_queue = sorted(
        [
            {
                "Canonical_ID": r["Canonical_ID"],
                "Contributing_Record_IDs": r["Contributing_Record_IDs_JSON"],
                "Reading_Priority": r["Reading_Priority"],
                "Evidence_Depth": r["Evidence_Depth"],
                "Claim_Provenance": r["Claim_Provenance"],
                "Citation_Readiness": r["Citation_Readiness"],
                "Metadata_Conflict_Status": r["Metadata_Conflict_Status"],
                "Review_Required": r["Review_Required"],
                "Review_Reason": r["Review_Reason"],
                "Title": r["Title"],
                "Canonical_Year": r["Canonical_Year"],
            }
            for r in consolidated_records
            if r["Review_Required"] or r["Evidence_Depth"] != "full_text_inspected"
        ],
        key=lambda x: (prio_rank.get(str(x["Reading_Priority"]), 9), str(x["Canonical_ID"])),
    )

    manual_dup_queue = [
        asdict(g)
        for g in (
            *dedup.probable_groups,
            *dedup.possible_review_groups,
            *dedup.conflicting_groups,
            *dedup.blocked_transitive_groups,
        )
    ]

    conflicts_report = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_records_with_cross_source_or_internal_conflicts": sum(
            1
            for r in consolidated_records
            if r["Metadata_Conflict_Status"] != MetadataConflictStatus.NONE_DETECTED.value
            or json.loads(r["Conflicting_Values_JSON"])
        ),
        "records": [
            {
                "Canonical_ID": r["Canonical_ID"],
                "Contributing_Record_IDs": json.loads(r["Contributing_Record_IDs_JSON"]),
                "Title": r["Title"],
                "Metadata_Conflict_Status": r["Metadata_Conflict_Status"],
                "Year_Note": r["Year_Note"],
                "Conflicting_Values": json.loads(r["Conflicting_Values_JSON"]),
                "Special_Case_Flags": json.loads(r["Special_Case_Flags_JSON"]),
            }
            for r in consolidated_records
            if r["Metadata_Conflict_Status"] != MetadataConflictStatus.NONE_DETECTED.value
            or json.loads(r["Conflicting_Values_JSON"])
        ],
    }

    duplicate_groups_doc = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "scope_pair_counts": dedup.scope_pair_counts,
        "confirmed_groups": [asdict(g) for g in dedup.confirmed_groups],
        "probable_groups": [asdict(g) for g in dedup.probable_groups],
        "possible_review_groups": [asdict(g) for g in dedup.possible_review_groups],
        "related_distinct_groups": [asdict(g) for g in dedup.related_distinct_groups],
        "conflicting_groups": [asdict(g) for g in dedup.conflicting_groups],
        "blocked_transitive_groups": [asdict(g) for g in dedup.blocked_transitive_groups],
        "unique_record_ids_count": len(dedup.unique_record_ids),
    }

    zot_reconciliation_doc = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "ris_source": ris_res.source_ref,
        "parsed_ris_records": len(ris_res.records),
        "rejected_ris_blocks": [asdict(b) for b in ris_res.rejected_blocks],
        "multiline_continuations": ris_res.multiline_continuations,
        "ty_distribution": ris_res.ty_distribution,
        "records_with_parse_warnings": sum(1 for r in ris_res.records if r.parse_warnings),
        "matched_or_cross_linked_with_historical": len(cross_linked_zot),
        "unmatched_zotero_records_count": len(unmatched_zotero),
        "raw_api_candidate_separation": raw_pool_stats,
        "counts_by_evidence_depth_consolidated": dict(Counter(r["Evidence_Depth"] for r in consolidated_records)),
        "counts_by_claim_provenance_consolidated": dict(Counter(r["Claim_Provenance"] for r in consolidated_records)),
        "counts_by_citation_readiness_consolidated": dict(Counter(r["Citation_Readiness"] for r in consolidated_records)),
        "counts_by_reading_priority_tier": dict(Counter(r["Academic_Reading_Priority"] for r in consolidated_records)),
        "counts_by_verification_priority": dict(Counter(r["Reading_Priority"] for r in consolidated_records)),
        "input_total": len(all_input_records),
        "historical_input_count": len(historical_records),
        "zotero_input_count": len(zotero_v2_records),
        "confirmed_merge_reduction": len(all_input_records) - len(consolidated_records),
        "exact_consolidated_count": len(consolidated_records),
        "source_mappings_count": len(source_mappings),
    }

    exports: dict[str, AtomicWriteResult] = {}
    exports["consolidated_json"] = export_timestamped_json(
        path_manager,
        prefix="consolidated_academic_library",
        data={"columns": list(CONSOLIDATED_COLUMNS), "records": consolidated_records},
        output_root=exports_dir,
    )
    exports["consolidated_csv"] = export_timestamped_text(
        path_manager,
        prefix="consolidated_academic_library",
        extension=".csv",
        text=_serialize_csv(consolidated_records, CONSOLIDATED_COLUMNS),
        output_root=exports_dir,
    )
    exports["zotero_reconciliation_json"] = export_timestamped_json(
        path_manager,
        prefix="zotero_import_reconciliation_report",
        data=zot_reconciliation_doc,
        output_root=exports_dir,
    )
    exports["duplicate_groups_json"] = export_timestamped_json(
        path_manager,
        prefix="duplicate_groups_report",
        data=duplicate_groups_doc,
        output_root=exports_dir,
    )
    exports["manual_dup_queue_json"] = export_timestamped_json(
        path_manager,
        prefix="manual_duplicate_review_queue",
        data={"total": len(manual_dup_queue), "groups": manual_dup_queue},
        output_root=exports_dir,
    )
    manual_dup_cols = ("group_id", "decision", "member_ids", "scope", "match_level", "rationale", "conflict_notes", "blocked_reason")
    exports["manual_dup_queue_csv"] = export_timestamped_text(
        path_manager,
        prefix="manual_duplicate_review_queue",
        extension=".csv",
        text=_serialize_csv(
            [
                {
                    **g,
                    "member_ids": "; ".join(g["member_ids"]),
                    "conflict_notes": "; ".join(g["conflict_notes"]),
                }
                for g in manual_dup_queue
            ],
            manual_dup_cols,
        ),
        output_root=exports_dir,
    )
    exports["metadata_conflicts_json"] = export_timestamped_json(
        path_manager,
        prefix="metadata_conflicts_report",
        data=conflicts_report,
        output_root=exports_dir,
    )
    exports["source_map_json"] = export_timestamped_json(
        path_manager,
        prefix="source_to_canonical_merge_map",
        data={"total_sources": len(source_mappings), "mappings": source_mappings},
        output_root=exports_dir,
    )
    map_cols = (
        "Source_Record_ID",
        "Source_Origin",
        "Original_Record_Reference",
        "Stable_Fingerprint",
        "Canonical_ID",
        "Merge_Decision_Status",
        "Duplicate_Group_ID",
        "Title",
        "Canonical_Year",
    )
    exports["source_map_csv"] = export_timestamped_text(
        path_manager,
        prefix="source_to_canonical_merge_map",
        extension=".csv",
        text=_serialize_csv(source_mappings, map_cols),
        output_root=exports_dir,
    )
    exports["unmatched_zotero_json"] = export_timestamped_json(
        path_manager,
        prefix="unmatched_zotero_records",
        data={"total": len(unmatched_zotero), "records": unmatched_zotero},
        output_root=exports_dir,
    )
    exports["unmatched_zotero_csv"] = export_timestamped_text(
        path_manager,
        prefix="unmatched_zotero_records",
        extension=".csv",
        text=_serialize_csv(unmatched_zotero, V2_SCHEMA_COLUMNS),
        output_root=exports_dir,
    )
    ver_cols = tuple(verification_queue[0].keys()) if verification_queue else ("Canonical_ID",)
    exports["verification_queue_json"] = export_timestamped_json(
        path_manager,
        prefix="updated_bibliographic_verification_queue",
        data={"total": len(verification_queue), "queue": verification_queue},
        output_root=exports_dir,
    )
    exports["verification_queue_csv"] = export_timestamped_text(
        path_manager,
        prefix="updated_bibliographic_verification_queue",
        extension=".csv",
        text=_serialize_csv(verification_queue, ver_cols),
        output_root=exports_dir,
    )
    read_cols = (
        "Canonical_ID",
        "Contributing_Record_IDs",
        "Academic_Reading_Priority",
        "Academic_Reading_Score",
        "Reading_Priority_Group",
        "Provisional_Relevance_Only",
        "Thesis_Scope_Tags",
        "Title",
        "Authors",
        "Canonical_Year",
        "Evidence_Depth",
        "Citation_Readiness",
    )
    exports["reading_queue_json"] = export_timestamped_json(
        path_manager,
        prefix="preliminary_academic_reading_priority_queue",
        data={"total": len(reading_queue), "queue": reading_queue},
        output_root=exports_dir,
    )
    exports["reading_queue_csv"] = export_timestamped_text(
        path_manager,
        prefix="preliminary_academic_reading_priority_queue",
        extension=".csv",
        text=_serialize_csv(
            [{**r, "Thesis_Scope_Tags": "; ".join(r["Thesis_Scope_Tags"])} for r in reading_queue],
            read_cols,
        ),
        output_root=exports_dir,
    )

    return ConsolidationRunResult(
        ris_parse_result=ris_res,
        deduplication_result=dedup,
        consolidated_records=tuple(consolidated_records),
        source_to_canonical_map=tuple(source_mappings),
        reconciliation_report=zot_reconciliation_doc,
        exports=exports,
    )
