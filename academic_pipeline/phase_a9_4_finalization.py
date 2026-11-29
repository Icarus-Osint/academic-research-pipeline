"""Phase A9.4 offline logic for conservative metadata finalization and versioned academic library prep."""

from __future__ import annotations

import copy
import html
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

ALLOWED_ENRICHMENT_FIELDS: frozenset[str] = frozenset({"Pages", "Volume", "Issue"})
BLOCKING_CONFLICT_FIELDS: frozenset[str] = frozenset(
    {"Title", "Canonical_Year", "Publication_Type", "Journal_Title", "Pages", "Volume", "Issue", "*"}
)
MISSING_SENTINELS: frozenset[str] = frozenset(
    {"", "unavailable", "unknown", "n/a", "none", "null", "not available", "missing"}
)
SERIAL_PUBLICATION_TYPES: frozenset[str] = frozenset({"journal article", "article"})
PAGES_APPLICABLE_TYPES: frozenset[str] = frozenset({"journal article", "article", "book chapter"})
GENERIC_FORBIDDEN_TYPES: frozenset[str] = frozenset({"publication", "other", "document", "text", "unknown"})
SPECIFIC_PROTECTED_TYPES: frozenset[str] = frozenset(
    {
        "journal article",
        "book chapter",
        "book",
        "edited volume",
        "phd thesis",
        "master's thesis",
        "policy paper",
        "working paper",
        "report",
    }
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PAGE_RANGE_RE = re.compile(r"^[A-Za-z]?\d+[A-Za-z]?[-–][A-Za-z]?\d+[A-Za-z]?$")
_ELOCATOR_RE = re.compile(r"^[eEsSaA]\d{2,}$")
_VOLUME_ISSUE_NUM_RE = re.compile(r"^\d+([-/]\d+)?$")
_ROMAN_NUMERAL_RE = re.compile(r"^(?=[IVXLCDM]+$)M{0,4}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _is_missing_value(val: Any) -> bool:
    return _clean_str(val).lower() in MISSING_SENTINELS


def contains_pipe_separator(value: str) -> bool:
    """Return True if a candidate value packs multiple alternatives with a pipe separator."""
    return "|" in _clean_str(value)


def contains_html_markup_or_entity(value: str) -> bool:
    """Return True if a candidate value contains raw HTML tags or encoded HTML entities."""
    cleaned = _clean_str(value)
    if not cleaned:
        return False
    if _HTML_TAG_RE.search(cleaned):
        return True
    return html.unescape(cleaned) != cleaned


def is_forbidden_type_downgrade(original_type: str, proposed_type: str) -> bool:
    """Reject generic 'publication' downgrades and thesis specificity loss."""
    orig = _clean_str(original_type).lower()
    prop = _clean_str(proposed_type).lower()
    if not orig or orig in MISSING_SENTINELS:
        return False
    if contains_pipe_separator(prop):
        parts = [p.strip().lower() for p in prop.split("|") if p.strip()]
        if any(p in GENERIC_FORBIDDEN_TYPES for p in parts):
            return True
    if prop in GENERIC_FORBIDDEN_TYPES and orig != prop:
        return True
    if orig in {"phd thesis", "master's thesis"} and prop != orig:
        return True
    if orig in SPECIFIC_PROTECTED_TYPES and prop in GENERIC_FORBIDDEN_TYPES:
        return True
    return False


def is_valid_field_value(field_name: str, value: Any, publication_type: str) -> tuple[bool, str]:
    """Check format safety, HTML/pipe hygiene, and publication-type applicability."""
    cleaned = _clean_str(value)
    pub_type = _clean_str(publication_type).lower()
    if _is_missing_value(cleaned):
        return False, "empty_or_sentinel_proposed_value"
    if contains_pipe_separator(cleaned):
        return False, "pipe_separated_value_forbidden"
    if contains_html_markup_or_entity(cleaned):
        return False, "html_markup_or_entity_forbidden"
    if cleaned in {"0", "0-0", "0–0"}:
        return False, "placeholder_zero_value_forbidden"

    if field_name in {"Volume", "Issue"}:
        if pub_type not in SERIAL_PUBLICATION_TYPES:
            return False, f"serial_field_not_applicable_to_{pub_type or 'unknown'}"
        if _VOLUME_ISSUE_NUM_RE.fullmatch(cleaned):
            return True, "valid_numeric_serial_identifier"
        if _ROMAN_NUMERAL_RE.fullmatch(cleaned.upper()):
            return True, "valid_roman_numeral_serial_identifier"
        return False, "invalid_volume_or_issue_format"

    if field_name == "Pages":
        if pub_type not in PAGES_APPLICABLE_TYPES:
            return False, f"pages_not_applicable_to_{pub_type or 'unknown'}"
        if _PAGE_RANGE_RE.fullmatch(cleaned):
            return True, "valid_page_range"
        if _ELOCATOR_RE.fullmatch(cleaned):
            return True, "valid_article_elocator"
        return False, "pages_requires_range_or_elocator"

    return False, "unsupported_enrichment_field"


def _parse_providers(raw: Any) -> list[str]:
    return sorted({p.strip().lower() for p in _clean_str(raw).split(",") if p.strip()})


def _index_saved_provider_evidence(
    saved_provider_proposals: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], list[tuple[str, str, str]]]:
    """Index non-null saved provider proposals as (provider, value, match_confidence) by (cid, field)."""
    indexed: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    for row in saved_provider_proposals:
        cid = _clean_str(row.get("canonical_id") or row.get("Canonical_ID"))
        fld = _clean_str(row.get("field_name") or row.get("Field_Name"))
        val = row.get("proposed_value") if "proposed_value" in row else row.get("Proposed_Value")
        if val is None or not cid or not fld:
            continue
        prov = _clean_str(row.get("provider") or row.get("supporting_provider") or row.get("Supporting_Providers")).lower()
        conf = _clean_str(row.get("match_confidence") or row.get("Match_Confidence")).lower()
        indexed[(cid, fld)].append((prov, _clean_str(val), conf))
    return indexed


def evaluate_conservative_enrichments(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    category_b_entries: Sequence[Mapping[str, Any]],
    category_c_entries: Sequence[Mapping[str, Any]],
    saved_provider_proposals: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Filter Category B proposals using all strict conservative bibliographic criteria."""
    records_by_id = {_clean_str(r.get("Canonical_ID")): r for r in consolidated_records}
    blocked_conflicts_by_id: dict[str, list[str]] = defaultdict(list)
    for c_entry in category_c_entries:
        cid = _clean_str(c_entry.get("Canonical_ID"))
        fld = _clean_str(c_entry.get("Field_Name"))
        if cid and fld in BLOCKING_CONFLICT_FIELDS:
            blocked_conflicts_by_id[cid].append(fld)

    saved_index = _index_saved_provider_evidence(saved_provider_proposals)

    approved_entries: list[dict[str, Any]] = []
    deferred_entries: list[dict[str, Any]] = []

    for entry in category_b_entries:
        cid = _clean_str(entry.get("Canonical_ID"))
        fld = _clean_str(entry.get("Field_Name"))
        proposed = _clean_str(entry.get("Proposed_Value"))
        orig_row_val = _clean_str(entry.get("Original_Value"))
        audit_status = _clean_str(entry.get("Audit_Status"))
        match_conf = _clean_str(entry.get("Match_Confidence"))
        providers = _parse_providers(entry.get("Supporting_Providers"))

        rec = records_by_id.get(cid)
        reasons: list[str] = []

        if audit_status != "adequately_supported":
            reasons.append(f"audit_status_not_supported:{audit_status}")
        if match_conf != "exact_doi":
            reasons.append(f"match_confidence_not_exact_doi:{match_conf}")
        if len(providers) < 2:
            reasons.append(f"fewer_than_two_providers:{len(providers)}")
        if fld not in ALLOWED_ENRICHMENT_FIELDS:
            reasons.append(f"field_not_in_allowed_set:{fld}")
        if not _is_missing_value(orig_row_val):
            reasons.append("approval_original_value_not_missing")
        if rec is None:
            reasons.append("canonical_record_not_found")
            pub_type = ""
            lib_orig_val = ""
        else:
            pub_type = _clean_str(rec.get("Publication_Type"))
            lib_orig_val = _clean_str(rec.get(fld))
            if not _is_missing_value(lib_orig_val):
                reasons.append("authoritative_library_field_not_missing")
            valid_val, val_note = is_valid_field_value(fld, proposed, pub_type)
            if not valid_val:
                reasons.append(val_note)

        blocking_fields = sorted(set(blocked_conflicts_by_id.get(cid, [])))
        if blocking_fields:
            reasons.append(f"unresolved_blocking_conflicts:{','.join(blocking_fields)}")

        # Cross-check raw saved provider evidence when available for this candidate.
        saved_obs = saved_index.get((cid, fld), [])
        agreeing_exact = {p for p, v, c in saved_obs if v == proposed and c == "exact_doi" and p}
        disagreeing_vals = {v for _, v, _ in saved_obs if v and v != proposed}
        if not saved_obs or len(agreeing_exact) < 2:
            reasons.append("saved_provider_evidence_lt_2_exact_doi_confirmations")
        if disagreeing_vals:
            reasons.append("saved_provider_evidence_conflicting_non_null_values")

        row_copy = dict(entry)
        row_copy["Publication_Type"] = pub_type
        if not reasons:
            row_copy["Approval_Decision"] = "Approved"
            row_copy["Saved_Exact_DOI_Confirmations"] = ", ".join(sorted(agreeing_exact))
            row_copy["Conservative_Validation_Note"] = (
                f"Approved {fld} on {pub_type} with {len(agreeing_exact)} exact_doi providers; zero blocking conflicts."
            )
            approved_entries.append(row_copy)
        else:
            row_copy["Approval_Decision"] = "Pending"
            row_copy["Deferral_Reasons"] = "; ".join(reasons)
            deferred_entries.append(row_copy)

    field_counts = dict(sorted(Counter(e["Field_Name"] for e in approved_entries).items()))
    pub_counts = len({e["Canonical_ID"] for e in approved_entries})
    core40_ids = sorted({e["Canonical_ID"] for e in approved_entries if str(e.get("In_Core_40")).lower() == "true"})
    pub_type_counts = dict(sorted(Counter(e["Publication_Type"] for e in approved_entries).items()))
    deferral_summary = dict(sorted(Counter(r for e in deferred_entries for r in e["Deferral_Reasons"].split("; ")).items()))

    return {
        "total_category_b_reviewed": len(category_b_entries),
        "approved_count": len(approved_entries),
        "approved_distinct_publications": pub_counts,
        "approved_by_field": field_counts,
        "approved_by_publication_type": pub_type_counts,
        "approved_core40_change_count": sum(1 for e in approved_entries if str(e.get("In_Core_40")).lower() == "true"),
        "approved_core40_distinct_publications": len(core40_ids),
        "approved_core40_ids": core40_ids,
        "deferred_count": len(deferred_entries),
        "deferral_reason_counts": deferral_summary,
        "approved_entries": approved_entries,
        "deferred_entries": deferred_entries,
    }


def apply_conservative_enrichments(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    approved_entries: Sequence[Mapping[str, Any]],
    applied_utc: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Create a deep-copied versioned library applying ONLY approved Pages/Volume/Issue fields."""
    timestamp = applied_utc or datetime.now(timezone.utc).isoformat()
    versioned_records = copy.deepcopy([dict(r) for r in consolidated_records])
    by_id = {_clean_str(r.get("Canonical_ID")): r for r in versioned_records}

    applied_manifest: list[dict[str, Any]] = []
    by_cid_changes: dict[str, dict[str, Any]] = defaultdict(dict)

    for entry in approved_entries:
        cid = _clean_str(entry.get("Canonical_ID"))
        fld = _clean_str(entry.get("Field_Name"))
        if fld not in ALLOWED_ENRICHMENT_FIELDS:
            raise ValueError(f"Refusing non-conservative enrichment field: {fld!r}")
        proposed = _clean_str(entry.get("Proposed_Value"))
        if contains_pipe_separator(proposed) or contains_html_markup_or_entity(proposed):
            raise ValueError(f"Refusing unsafe proposed value for {cid}.{fld}: {proposed!r}")

        rec = by_id[cid]
        prev_val = _clean_str(rec.get(fld))
        if not _is_missing_value(prev_val):
            raise ValueError(f"Refusing to overwrite non-missing field {cid}.{fld}={prev_val!r}")

        prev_prov_json = _clean_str(rec.get("Field_Provenance_Summary_JSON")) or "{}"
        rec[fld] = proposed
        by_cid_changes[cid][fld] = {
            "original_value": prev_val,
            "applied_value": proposed,
            "supporting_providers": _clean_str(entry.get("Supporting_Providers")),
            "evidence_ref": _clean_str(entry.get("Supporting_Evidence_Ref")),
            "match_confidence": _clean_str(entry.get("Match_Confidence")),
            "applied_utc": timestamp,
        }
        applied_manifest.append(
            {
                "canonical_id": cid,
                "in_core_40": str(entry.get("In_Core_40")).lower() == "true",
                "title": _clean_str(rec.get("Title")),
                "publication_type": _clean_str(rec.get("Publication_Type")),
                "field_name": fld,
                "original_value": prev_val,
                "applied_value": proposed,
                "rollback_value": _clean_str(entry.get("Rollback_Value") or prev_val),
                "rollback_provenance_summary_json": prev_prov_json,
                "supporting_providers": _clean_str(entry.get("Supporting_Providers")),
                "evidence_ref": _clean_str(entry.get("Supporting_Evidence_Ref")),
                "match_confidence": _clean_str(entry.get("Match_Confidence")),
                "applied_utc": timestamp,
            }
        )

    for cid, field_map in by_cid_changes.items():
        rec = by_id[cid]
        try:
            prov_obj = json.loads(_clean_str(rec.get("Field_Provenance_Summary_JSON")) or "{}")
            if not isinstance(prov_obj, dict):
                prov_obj = {"legacy_provenance": prov_obj}
        except json.JSONDecodeError:
            prov_obj = {"legacy_provenance_raw": _clean_str(rec.get("Field_Provenance_Summary_JSON"))}
        prov_obj["phase_a9_4_conservative_enrichments"] = field_map
        rec["Field_Provenance_Summary_JSON"] = json.dumps(prov_obj, ensure_ascii=False, sort_keys=True)

    return versioned_records, applied_manifest


def rollback_versioned_library(
    versioned_records: Sequence[Mapping[str, Any]],
    applied_manifest: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Restore every Phase A9.4 modified field and provenance JSON back to its rollback value."""
    restored = copy.deepcopy([dict(r) for r in versioned_records])
    by_id = {_clean_str(r.get("Canonical_ID")): r for r in restored}

    first_prov_by_cid: dict[str, str] = {}
    for item in applied_manifest:
        cid = _clean_str(item.get("canonical_id"))
        fld = _clean_str(item.get("field_name"))
        rec = by_id[cid]
        rec[fld] = item.get("rollback_value", "")
        if cid not in first_prov_by_cid and "rollback_provenance_summary_json" in item:
            first_prov_by_cid[cid] = str(item["rollback_provenance_summary_json"])

    for cid, raw_prov in first_prov_by_cid.items():
        by_id[cid]["Field_Provenance_Summary_JSON"] = raw_prov

    return restored


def reconcile_remaining_queues(
    *,
    applied_manifest: Sequence[Mapping[str, Any]],
    deferred_category_b: Sequence[Mapping[str, Any]],
    category_a_normalizations: Sequence[Mapping[str, Any]],
    category_c_conflicts: Sequence[Mapping[str, Any]],
    flagged_uncertain_items: Sequence[Mapping[str, Any]],
    phase_a9_2_manifest_entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Preserve and reconcile all unapplied queues, including the 154 Phase A9.2 pending decisions."""
    applied_keys = {(_clean_str(e["canonical_id"]), _clean_str(e["field_name"])) for e in applied_manifest}
    c_keys = {(_clean_str(e["Canonical_ID"]), _clean_str(e["Field_Name"])) for e in category_c_conflicts}
    c_cids = {_clean_str(e["Canonical_ID"]) for e in category_c_conflicts}

    pending_154 = [dict(e) for e in phase_a9_2_manifest_entries if not bool(e.get("applied_in_preview"))]
    reconciled_154: list[dict[str, Any]] = []
    overlap_with_applied = 0

    for entry in pending_154:
        cid = _clean_str(entry.get("canonical_id"))
        fld = _clean_str(entry.get("field_name"))
        is_applied = (cid, fld) in applied_keys
        if is_applied:
            overlap_with_applied += 1
        in_c_same_field = (cid, fld) in c_keys
        in_c_any = cid in c_cids
        status = (
            "Error_Applied_Overlap"
            if is_applied
            else (
                "Represented_In_Category_C_Same_Field"
                if in_c_same_field
                else (
                    "Preserved_Non_Conflict_or_Other_Field_Pending"
                    if not in_c_any
                    else "Preserved_Pending_Alongside_Record_C_Conflict"
                )
            )
        )
        reconciled_154.append(
            {
                "Canonical_ID": cid,
                "Field_Name": fld,
                "Historical_Value": _clean_str(entry.get("historical_value")),
                "Proposed_Value": _clean_str(entry.get("proposed_value")),
                "Supporting_Provider": _clean_str(entry.get("supporting_provider")),
                "Match_Confidence": _clean_str(entry.get("match_confidence")),
                "Conflict_Classification": _clean_str(entry.get("conflict_classification")),
                "Reconciliation_Status": status,
                "Reason": _clean_str(entry.get("reason")),
                "Evidence_Ref": _clean_str(entry.get("evidence_ref")),
                "Rollback_Value": _clean_str(entry.get("rollback_value")),
            }
        )

    prioritized_c = sorted(
        [dict(e) for e in category_c_conflicts],
        key=lambda e: (0 if str(e.get("In_Core_40")).lower() == "true" else 1, _clean_str(e.get("Canonical_ID")), _clean_str(e.get("Field_Name"))),
    )
    core40_c_count = sum(1 for e in prioritized_c if str(e.get("In_Core_40")).lower() == "true")

    unapplied_a = []
    for entry in category_a_normalizations:
        row = dict(entry)
        row["Application_Status"] = "Not_Applied_Comparison_Only"
        unapplied_a.append(row)

    return {
        "deferred_category_b_count": len(deferred_category_b),
        "unresolved_category_c_count": len(prioritized_c),
        "unresolved_core40_c_count": core40_c_count,
        "unapplied_category_a_count": len(unapplied_a),
        "flagged_uncertain_count": len(flagged_uncertain_items),
        "phase_a9_2_pending_count": len(reconciled_154),
        "phase_a9_2_pending_overlap_with_applied": overlap_with_applied,
        "phase_a9_2_pending_by_classification": dict(
            sorted(Counter(r["Conflict_Classification"] for r in reconciled_154).items())
        ),
        "phase_a9_2_pending_by_reconciliation_status": dict(
            sorted(Counter(r["Reconciliation_Status"] for r in reconciled_154).items())
        ),
        "deferred_category_b": [dict(e) for e in deferred_category_b],
        "unresolved_category_c": prioritized_c,
        "unapplied_category_a": unapplied_a,
        "flagged_uncertain": [dict(e) for e in flagged_uncertain_items],
        "reconciled_phase_a9_2_pending": reconciled_154,
    }
