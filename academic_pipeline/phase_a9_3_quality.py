"""Phase A9.3 offline quality control, conflict normalization, enrichment audit, and Phase A10 inventory."""

from __future__ import annotations

import html
import re
import subprocess
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from academic_pipeline.bulk_enrichment import _has_persistent_field, _is_valid_doi, audit_tracked_source_privacy
from academic_pipeline.identifiers import normalize_multilingual_title
from academic_pipeline.schema_v2 import FieldSentinel

_SENTINEL_LOWER = {s.value.lower() for s in FieldSentinel}

_EQUIV_PUB_TYPE_MAP: dict[str, set[str]] = {
    "journal article": {"article", "journal-article", "publication"},
    "book chapter": {"book-chapter", "publication"},
    "book": {"monograph", "publication"},
    "phd thesis": {"dissertation", "publication"},
    "master's thesis": {"dissertation", "publication"},
    "official report": {"report"},
    "policy paper": {"report"},
}

_PUBLISHER_ALIASES: dict[str, str] = {
    "informa uk": "routledge",
    "informa uk limited": "routledge",
    "taylor & francis": "routledge",
    "cambridge university cup": "cambridge university",
    "sage publications": "sage",
    "sage publishing": "sage",
    "sciendo": "walter de gruyter",
    "de gruyter open": "walter de gruyter",
}

_BOOK_LIKE_TYPES = frozenset({"book", "book chapter", "edited book", "monograph"})


def _clean_text(raw: Any) -> str:
    txt = html.unescape(str(raw or ""))
    txt = unicodedata.normalize("NFC", txt)
    return " ".join(txt.split()).strip()


def _norm_publisher_key(raw: str) -> str:
    s = _clean_text(raw).lower()
    # Strip trailing parenthetical abbreviations or translations e.g. "(CUP)", "(Estonian Association...)"
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)
    s = s.replace("&", " and ")
    s = re.sub(r"\b(ebooks|e-books|publishers?|publishing|press|limited|ltd|gmbh|inc)\b", " ", s)
    s = re.sub(r"[,.;:/-]+", " ", s)
    s = " ".join(s.split()).strip()
    return _PUBLISHER_ALIASES.get(s, s)


def _norm_journal_key(raw: str) -> str:
    s = _clean_text(raw).lower()
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    s = s.replace("&", " and ")
    s = re.sub(r"[\u2010-\u2015-]+", " ", s)
    s = re.sub(r"[:,.;\"'“”‘’]+", " ", s)
    return " ".join(s.split()).strip()


def _norm_title_key(raw: str) -> str:
    _, nfc = normalize_multilingual_title(_clean_text(raw))
    s = nfc.lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[\u2010-\u2015-]+", " ", s)
    s = re.sub(r"[:,.;\"'“”‘’!?]+", " ", s)
    return " ".join(s.split()).strip()


def _norm_pages_key(raw: str) -> str:
    s = _clean_text(raw)
    return re.sub(r"\s*[\u2010-\u2015–—-]+\s*", "-", s).replace(" ", "")


def reconcile_full_verification_counts(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    preview_records: Sequence[Mapping[str, Any]],
    prior_reconciliation: Mapping[str, Any],
    batch_completion: Mapping[str, Any],
    core40_order: Sequence[str],
) -> dict[str, Any]:
    """Produce a crystal-clear accounting table separating processed, queried, matched, and verified."""
    total = len(consolidated_records)
    prev_by_id = {str(r["Canonical_ID"]): r for r in preview_records}

    prior_unique = int(prior_reconciliation.get("union_distinct_all_verified_count", 0))
    newly_queried = int(batch_completion.get("records_with_new_api_calls_in_a9_2", 0))
    deferred_no_pid = int(batch_completion.get("deferred_no_pid_count", 0))

    confirmed_ids = {
        str(r["Canonical_ID"])
        for r in preview_records
        if r.get("Verified_Publication_Identity") == "confirmed_persistent_id"
    }
    pending_404_ids = {
        str(r["Canonical_ID"])
        for r in preview_records
        if r.get("Verified_Publication_Identity") == "pending_provider_verification"
    }
    hist_only_ids = {
        str(r["Canonical_ID"])
        for r in preview_records
        if r.get("Verified_Publication_Identity") == "historical_only_unverified"
    }
    queried_unmatched_handles = [
        cid
        for cid in sorted(hist_only_ids)
        if _has_persistent_field(prev_by_id[cid].get("Handle")) and not _is_valid_doi(prev_by_id[cid].get("DOI"))
    ]

    core40_confirmed = [cid for cid in core40_order if cid in confirmed_ids]
    core40_unconfirmed = [cid for cid in core40_order if cid not in confirmed_ids]

    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_curated_records": total,
        "raw_api_candidates_promoted": 0,
        "phase_a8_distinct_verified": int(prior_reconciliation.get("phase_a8_distinct_verified_count", 0)),
        "phase_a8_distinct_core40": int(prior_reconciliation.get("phase_a8_distinct_core40_count", 0)),
        "phase_a9_1_distinct_core40": int(prior_reconciliation.get("phase_a9_1_distinct_core40_count", 0)),
        "prior_phases_union_distinct_verified": prior_unique,
        "prior_phases_union_core40": int(prior_reconciliation.get("union_distinct_core40_count", 0)),
        "phase_a9_2_newly_queried_with_doi_or_handle": newly_queried,
        "phase_a9_2_deferred_without_persistent_id": deferred_no_pid,
        "total_processed_through_pipeline": prior_unique + newly_queried + deferred_no_pid,
        "total_queried_against_apis_a8_to_a9_2": prior_unique + newly_queried,
        "total_matched_confirmed_persistent_id": len(confirmed_ids),
        "queried_handles_unmatched_or_400": len(queried_unmatched_handles),
        "queried_handles_unmatched_ids": queried_unmatched_handles,
        "queried_dois_not_found_404": len(pending_404_ids),
        "queried_dois_not_found_ids": sorted(pending_404_ids),
        "total_historical_only_unverified": len(hist_only_ids),
        "core40_total": len(core40_order),
        "core40_confirmed_persistent_id": len(core40_confirmed),
        "core40_unverified_ids": core40_unconfirmed,
        "fully_verified_citation_ready_count": 0,
        "identity_check_equation": (
            f"processed({prior_unique + newly_queried + deferred_no_pid}) = prior({prior_unique}) + queried({newly_queried}) + deferred({deferred_no_pid}); "
            f"unverified({len(hist_only_ids) + len(pending_404_ids)}) = deferred_no_pid({deferred_no_pid}) + unmatched_handles({len(queried_unmatched_handles)}) + not_found_dois({len(pending_404_ids)})"
        ),
    }


def classify_single_conflict_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Classify a single field-level conflict row as equivalent normalization or genuine conflict."""
    field = str(row.get("Field_Name") or "")
    hist_raw = str(row.get("Historical_Value") or "")
    prop_raw = str(row.get("Proposed_Value") or "")
    subcls = str(row.get("Conflict_Subclassification") or "")

    hist_clean = _clean_text(hist_raw)
    prop_clean = _clean_text(prop_raw)
    h_low = hist_clean.lower()
    p_low = prop_clean.lower()

    classification = "genuine_unresolved_conflict"
    norm_kind = "substantive_conflict"
    explanation = "Substantive difference requiring manual academic judgment."

    if subcls in {"book_review_not_original_book", "secondary_commentary_not_original_work"}:
        classification = "genuine_unresolved_conflict"
        norm_kind = subcls
        explanation = "Critical source-identity distinction (book review or secondary handbook commentary vs original monograph)."
    elif field == "Canonical_Year":
        classification = "genuine_unresolved_conflict"
        norm_kind = subcls or "year_difference"
        explanation = "Publication date difference (e.g. online-first vs issue date or print edition vs ebook deposit); preserve historical year under review."
    elif field == "Publication_Type":
        allowed = _EQUIV_PUB_TYPE_MAP.get(h_low, set())
        if p_low in allowed:
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_publication_type_label"
            explanation = f"Provider label {prop_clean!r} is an expected taxonomy equivalent of curated type {hist_clean!r}."
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "substantive_publication_type_mismatch"
            explanation = f"Non-interchangeable type conflict ({hist_clean!r} vs provider {prop_clean!r}) requires manual verification."
    elif field == "Publisher":
        if hist_clean != prop_clean and _norm_publisher_key(hist_raw) == _norm_publisher_key(prop_raw):
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_publisher_naming"
            explanation = "Publisher variation reflects imprint, abbreviation, parenthetical translation, or punctuation equivalence."
        elif hist_clean.lower() == _norm_journal_key(prop_raw):
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_publisher_punctuation"
            explanation = "Publisher naming differs only in punctuation or Unicode normalization."
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "distinct_publisher_or_container_name"
            explanation = f"Historical Publisher ({hist_clean!r}) differs substantively from provider ({prop_clean!r})."
    elif field == "Journal_Title":
        if _norm_journal_key(hist_raw) == _norm_journal_key(prop_raw):
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_journal_naming"
            explanation = "Journal title differs only in HTML entities (&amp;), hyphens/colons, Unicode NFC, or trailing publisher suffix."
        elif _norm_journal_key(hist_raw).startswith(_norm_journal_key(prop_raw)) or _norm_journal_key(prop_raw).startswith(_norm_journal_key(hist_raw)):
            # Bilingual appended subtitle vs monolingual core title (when >= 12 chars prefix overlap)
            short_len = min(len(_norm_journal_key(hist_raw)), len(_norm_journal_key(prop_raw)))
            if short_len >= 12:
                classification = "supported_normalization_candidate"
                norm_kind = "equivalent_journal_bilingual_suffix"
                explanation = "Provider journal name matches core journal title with/without bilingual subtitle."
            else:
                classification = "genuine_unresolved_conflict"
                norm_kind = "distinct_journal_or_container"
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "distinct_journal_or_container"
            explanation = f"Substantive venue mismatch ({hist_clean!r} vs {prop_clean!r}) requires manual verification."
    elif field == "Title":
        if subcls == "subtitle_split_variant" or _norm_title_key(hist_raw) == _norm_title_key(prop_raw):
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_title_formatting_or_unicode"
            explanation = "Title differs only in Unicode normalization, quotes, punctuation, '&', or subtitle splitting."
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "substantive_title_difference"
            explanation = f"Title wording differs beyond formatting ({hist_clean!r} vs {prop_clean!r}); preserve original title pending review."
    elif field == "Pages":
        if _norm_pages_key(hist_raw) == _norm_pages_key(prop_raw):
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_page_range_dash"
            explanation = "Page range differs only in dash character or spacing."
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "differing_page_range"
            explanation = f"Page numbers differ ({hist_clean!r} vs {prop_clean!r}); verify pagination against full text."
    elif field in {"Volume", "Issue"}:
        if h_low.lstrip("0") == p_low.lstrip("0") and h_low != "" and p_low != "":
            classification = "supported_normalization_candidate"
            norm_kind = "equivalent_numeric_formatting"
            explanation = "Volume/Issue number differs only in formatting or leading zero."
        else:
            classification = "genuine_unresolved_conflict"
            norm_kind = "differing_volume_or_issue"
            explanation = f"{field} differs ({hist_clean!r} vs {prop_clean!r}); check issue pagination."

    out = dict(row)
    out["Normalization_Category"] = classification
    out["Normalization_Kind"] = norm_kind
    out["Normalization_Explanation"] = explanation
    return out


def normalize_and_group_conflicts(
    *,
    raw_conflict_rows: Sequence[Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    core40_set: set[str],
    core40_order_map: Mapping[str, int],
) -> dict[str, Any]:
    """Normalize all saved conflict rows and collapse duplicate multi-provider rows per (Canonical_ID, Field_Name)."""
    classified_raw = [classify_single_conflict_row(r) for r in raw_conflict_rows]

    grouped_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in classified_raw:
        cid = str(row.get("Canonical_ID") or "")
        field = str(row.get("Field_Name") or "")
        grouped_map.setdefault((cid, field), []).append(row)

    category_a_rows: list[dict[str, Any]] = []
    category_c_rows: list[dict[str, Any]] = []
    all_grouped_rows: list[dict[str, Any]] = []

    def _sort_key(item: tuple[str, str]) -> tuple[int, int, str, str]:
        cid, field = item
        return (0 if cid in core40_set else 1, core40_order_map.get(cid, 9999), cid, field)

    for cid, field in sorted(grouped_map.keys(), key=_sort_key):
        rows = grouped_map[(cid, field)]
        rec = consolidated_by_id.get(cid, {})
        in_core = cid in core40_set
        has_genuine = any(r["Normalization_Category"] == "genuine_unresolved_conflict" for r in rows)

        providers = sorted({str(r.get("Provider") or "") for r in rows if r.get("Provider")})
        proposed_vals = list(dict.fromkeys(str(r.get("Proposed_Value") or "") for r in rows))
        evidence_refs = list(dict.fromkeys(str(r.get("Evidence_Ref") or "") for r in rows if r.get("Evidence_Ref")))
        kinds = sorted({str(r["Normalization_Kind"]) for r in rows})
        confs = sorted({str(r.get("Match_Confidence") or "") for r in rows if r.get("Match_Confidence")})
        dates = sorted({str(r.get("Verification_Date") or "") for r in rows if r.get("Verification_Date")})

        if has_genuine:
            review_cat = "Category_C_Genuine_Unresolved_Academic_Conflict"
            priority_tier = "P1_Core40_Conflict" if in_core else (
                "P2_Thesis_Year_or_Type_Conflict" if field in {"Canonical_Year", "Publication_Type", "Title"} else "P3_Standard_Conflict"
            )
            audit_status = "requires_manual_review"
            explanation = " | ".join(dict.fromkeys(r["Normalization_Explanation"] for r in rows if r["Normalization_Category"] == "genuine_unresolved_conflict"))
        else:
            review_cat = "Category_A_Supported_Normalization"
            priority_tier = "P2_Core40_Normalization" if in_core else "P4_Low_Friction_Normalization"
            audit_status = "equivalent_non_substantive"
            explanation = " | ".join(dict.fromkeys(r["Normalization_Explanation"] for r in rows))

        grouped_entry = {
            "Priority_Tier": priority_tier,
            "In_Core_40": in_core,
            "Canonical_ID": cid,
            "Title": rec.get("Title") or rows[0].get("Title") or "",
            "Field_Name": field,
            "Original_Value": str(rows[0].get("Historical_Value") or ""),
            "Proposed_Value": " | ".join(proposed_vals),
            "Supporting_Providers": ", ".join(providers),
            "Raw_Rows_Collapsed": len(rows),
            "Supporting_Evidence_Ref": "; ".join(evidence_refs[:4]),
            "Match_Confidence": ", ".join(confs),
            "Verification_Date": dates[-1] if dates else "",
            "Review_Category": review_cat,
            "Normalization_Kinds": "; ".join(kinds),
            "Audit_Status": audit_status,
            "Review_Reason": explanation,
            "Rollback_Value": str(rows[0].get("Historical_Value") or ""),
            "Approval_Decision": "Pending",
        }
        all_grouped_rows.append(grouped_entry)
        if has_genuine:
            category_c_rows.append(grouped_entry)
        else:
            category_a_rows.append(grouped_entry)

    return {
        "raw_590_classified": classified_raw,
        "raw_classification_counts": dict(Counter(r["Normalization_Category"] for r in classified_raw)),
        "raw_norm_kind_counts": dict(Counter(r["Normalization_Kind"] for r in classified_raw)),
        "grouped_total_count": len(all_grouped_rows),
        "category_a_count": len(category_a_rows),
        "category_c_count": len(category_c_rows),
        "all_grouped_rows": all_grouped_rows,
        "category_a_rows": category_a_rows,
        "category_c_rows": category_c_rows,
    }


def audit_preview_enrichments(
    *,
    manifest_entries: Sequence[Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    core40_set: set[str],
    core40_order_map: Mapping[str, int],
) -> dict[str, Any]:
    """Verify each of the 196 applied preview enrichments against authoritative records and provenance."""
    applied_entries = [dict(e) for e in manifest_entries if e.get("applied_in_preview")]
    pending_phase_a9_2 = [dict(e) for e in manifest_entries if not e.get("applied_in_preview")]

    audited_rows: list[dict[str, Any]] = []
    for entry in sorted(
        applied_entries,
        key=lambda e: (
            0 if str(e.get("canonical_id")) in core40_set else 1,
            core40_order_map.get(str(e.get("canonical_id")), 9999),
            str(e.get("canonical_id")),
            str(e.get("field_name")),
        ),
    ):
        cid = str(entry.get("canonical_id") or "")
        field = str(entry.get("field_name") or "")
        prop_val = str(entry.get("proposed_value") or "").strip()
        hist_in_manifest = str(entry.get("historical_value") or "")
        rollback_val = str(entry.get("rollback_value") or "")
        provs = str(entry.get("supporting_provider") or "")
        conf = str(entry.get("match_confidence") or "")

        auth_rec = consolidated_by_id.get(cid, {})
        auth_val = str(auth_rec.get(field) or "")
        ptype = str(auth_rec.get("Publication_Type") or "").strip().lower()
        in_core = cid in core40_set

        issues: list[str] = []
        if not auth_rec:
            issues.append("missing_authoritative_record")
        if auth_val.strip().lower() not in _SENTINEL_LOWER and auth_val.strip():
            issues.append("authoritative_field_not_missing")
        if auth_val.strip().lower() == FieldSentinel.NOT_APPLICABLE.value:
            issues.append("field_not_applicable")
        if rollback_val != hist_in_manifest or rollback_val != auth_val:
            issues.append("rollback_mismatch")
        if conf not in {"exact_doi", "verified_persistent_id"}:
            issues.append("unverified_identity_confidence")
        if field == "Pages" and ptype in _BOOK_LIKE_TYPES and "-" not in prop_val and "–" not in prop_val:
            issues.append("book_single_number_page_count_verify_if_range_needed")
        if field == "Publisher" and "journal" in prop_val.lower():
            issues.append("possible_journal_name_supplied_as_publisher")

        corroborated = "," in provs
        if issues:
            audit_status = "uncertain_requires_manual_check"
            priority_tier = "P1_Audit_Uncertain" if in_core else "P2_Audit_Uncertain"
            reason = f"Flagged during A9.3 audit: {'; '.join(issues)}."
        else:
            audit_status = "adequately_supported"
            priority_tier = "P1_Core40_Enrichment" if in_core else ("P2_Corroborated_Enrichment" if corroborated else "P3_Single_Provider_Verified")
            reason = f"Verified {conf} match ({provs}); original sentinel {auth_val!r}; rollback exact."

        audited_rows.append(
            {
                "Priority_Tier": priority_tier,
                "In_Core_40": in_core,
                "Canonical_ID": cid,
                "Title": auth_rec.get("Title") or "",
                "Field_Name": field,
                "Original_Value": auth_val,
                "Proposed_Value": prop_val,
                "Supporting_Providers": provs,
                "Supporting_Evidence_Ref": str(entry.get("evidence_ref") or ""),
                "Match_Confidence": conf,
                "Verification_Date": str(entry.get("verification_date") or ""),
                "Review_Category": "Category_B_Supported_Missing_Field_Enrichment",
                "Audit_Status": audit_status,
                "Corroboration": "multi_provider" if corroborated else "single_provider",
                "Review_Reason": reason,
                "Rollback_Value": rollback_val,
                "Approval_Decision": "Pending",
            }
        )

    return {
        "total_applied_in_preview": len(applied_entries),
        "pending_from_a9_2_count": len(pending_phase_a9_2),
        "adequately_supported_count": sum(1 for r in audited_rows if r["Audit_Status"] == "adequately_supported"),
        "uncertain_count": sum(1 for r in audited_rows if r["Audit_Status"] == "uncertain_requires_manual_check"),
        "audited_rows": audited_rows,
        "uncertain_rows": [r for r in audited_rows if r["Audit_Status"] == "uncertain_requires_manual_check"],
    }


def audit_core40_final_status(
    *,
    core40_order: Sequence[str],
    preview_by_cid: Mapping[str, Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    user_notes_by_cid: Mapping[str, Mapping[str, Any]],
    grouped_conflicts_by_cid: Mapping[str, list[Mapping[str, Any]]],
    category_b_by_cid: Mapping[str, list[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """Build final bibliographic review status for all 40 Core works, including CON_086 and CON_016."""
    rows: list[dict[str, Any]] = []
    for idx, cid in enumerate(core40_order, start=1):
        prev = preview_by_cid.get(cid, {})
        orig = consolidated_by_id.get(cid, {})
        notes = user_notes_by_cid.get(cid, {})
        id_status = str(prev.get("Verified_Publication_Identity") or "historical_only_unverified")
        c_confs = [c for c in grouped_conflicts_by_cid.get(cid, ()) if c.get("Review_Category") == "Category_C_Genuine_Unresolved_Academic_Conflict"]
        b_items = category_b_by_cid.get(cid, ())

        if id_status != "confirmed_persistent_id":
            action_plan = (
                f"No DOI/Handle in curated baseline. Verify manually via saved reference URL ({orig.get('Original_URL') or 'unavailable'}), "
                f"evidence_ref ({orig.get('Bibliographic_Evidence_Ref') or 'unavailable'}), and archival PDF/HTML capture; never fabricate a DOI."
            )
        elif c_confs:
            action_plan = f"Approve or retain historical value for {len(c_confs)} substantive conflict(s): {', '.join(str(x['Field_Name']) for x in c_confs)}."
        elif b_items:
            action_plan = f"Review and approve {len(b_items)} missing-field enrichment(s) in Final_Metadata_Approval.xlsx."
        else:
            action_plan = "Bibliographic metadata verified via persistent ID; proceed with manual full-text reading for Citation_Readiness."

        rows.append(
            {
                "Reading_Order": idx,
                "Canonical_ID": cid,
                "Primary_Category": notes.get("Primary_Category", ""),
                "Title": orig.get("Title", ""),
                "Authors": orig.get("Authors", ""),
                "Canonical_Year": orig.get("Canonical_Year", ""),
                "Publication_Type": orig.get("Publication_Type", ""),
                "DOI": orig.get("DOI", ""),
                "Original_URL": orig.get("Original_URL", ""),
                "Verified_Publication_Identity": id_status,
                "Verified_Providers": prev.get("Verified_Providers", "none"),
                "Category_B_Supported_Enrichments": len(b_items),
                "Category_C_Genuine_Conflicts": len(c_confs),
                "Full_Text_Availability_Signal": prev.get("Full_Text_Availability_Signal", False),
                "OA_URL_Signal": prev.get("OA_URL_Signal", ""),
                "Evidence_Depth": orig.get("Evidence_Depth", ""),
                "Citation_Readiness": orig.get("Citation_Readiness", ""),
                "Existing_Reading_Status": notes.get("Reading_Status", ""),
                "Existing_User_Notes_Preserved": notes.get("My_Critical_Evaluation", ""),
                "Bibliographic_Evidence_Ref": orig.get("Bibliographic_Evidence_Ref", ""),
                "Manual_Action_Plan": action_plan,
            }
        )
    return rows


def build_phase_a10_privacy_inventory(repo_root: Path) -> dict[str, Any]:
    """Inventory research-specific DOIs, paths, and Git history artifacts before Phase A10 publication."""
    tracked_audit = audit_tracked_source_privacy(repo_root)
    hist_files = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--all", "--name-only", "--pretty=format:"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    unique_hist = sorted({f.strip() for f in hist_files if f.strip()})
    private_ext_re = re.compile(r"\.(ris|xlsx|pdf|csv|zip)$", re.I)
    hist_private_data = [
        f
        for f in unique_hist
        if private_ext_re.search(f) and not f.startswith(("tests/fixtures/", "academic_pipeline/", "docs/"))
    ]
    hist_runtime_paths = [f for f in unique_hist if f.startswith(("runtime_data/", "03_Academic_Literature/"))]

    remediation_items: list[dict[str, Any]] = []
    for item in tracked_audit["findings"]["hardcoded_dois_in_production_modules"]:
        remediation_items.append(
            {
                "path": item["file"],
                "scope": "production_module",
                "issue": f"Contains {item['distinct_doi_count']} hardcoded thesis-specific DOIs (or research examples).",
                "action": "Move private canonical IDs / DOIs out of production code into runtime config or test-only synthetic fixtures.",
            }
        )
    for item in tracked_audit["findings"]["hardcoded_dois_in_docs"]:
        remediation_items.append(
            {
                "path": item["file"],
                "scope": "documentation",
                "issue": f"Contains {item['distinct_doi_count']} thesis-specific DOI examples.",
                "action": "Replace with reserved synthetic CrossRef example DOI prefixes.",
            }
        )
    for item in tracked_audit["findings"]["windows_user_paths"]:
        remediation_items.append(
            {
                "path": item["file"],
                "scope": "tests",
                "issue": "Contains synthetic Windows path test literal.",
                "action": "Ensure public test suite constructs OS paths via Path('tmp') rather than C:\\Users strings.",
            }
        )
    for item in tracked_audit["findings"]["cloud_folder_tokens"]:
        remediation_items.append(
            {
                "path": item["file"],
                "scope": "production_module",
                "issue": "Matches Turkish word or cloud-folder token in privacy scan.",
                "action": "Inspect and confirm benign vocabulary before Phase A10 mirror export.",
            }
        )

    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "tracked_files_scanned": tracked_audit["tracked_files_scanned"],
        "secret_tokens_in_working_tree": tracked_audit["secret_tokens_count"],
        "history_files_scanned": len(unique_hist),
        "history_private_binary_or_data_files": hist_private_data,
        "history_runtime_data_files": hist_runtime_paths,
        "remediation_required_count": len(remediation_items),
        "remediation_items": remediation_items,
        "sanitized_publication_plan": [
            "1. Keep this operational repository private and NEVER rewrite its local Git history.",
            "2. Create a separate clean publication directory / repository with fresh `git init` (independent commit history) during Phase A10.",
            "3. Parameterize `reading_calibration.py`, `reading_management.py`, `zotero_reconciliation.py`, `bibliographic_workflow.py`, and `live_acceptance/phase_a8_runner.py` so zero thesis DOIs or private record mappings remain in Python modules.",
            "4. Replace all private examples in tests and `docs/TURKISH_OPERATIONAL_GUIDE.md` with purely synthetic fixtures (`Sample Study`).",
            "5. Re-run `unittest discover` and strict regex privacy gates inside the new sanitized repo before adding any remote.",
        ],
    }
