"""Bulk bibliographic evidence reconciliation, batching, reversible preview enrichment, and Zotero sync prep."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from academic_pipeline.bibliographic_workflow import (
    ProposalClassification,
    _dict_to_provider_record,
)
from academic_pipeline.identifiers import normalize_doi, normalize_multilingual_title, normalize_url
from academic_pipeline.providers.base import ProviderRecord
from academic_pipeline.schema_v2 import FieldSentinel, validate_v2_record
from academic_pipeline.zotero_ris import parse_ris_text

_SENTINEL_LOWER = {s.value.lower() for s in FieldSentinel}
_SAFE_ENRICHMENT_FIELDS = frozenset({"Volume", "Issue", "Pages", "Article_Number", "Publisher", "Journal_Title"})
_PROVIDER_PRECEDENCE = {"crossref": 0, "openalex": 1, "doaj": 2, "openaire": 3}
_NON_JOURNAL_TYPES = frozenset(
    {
        "book",
        "book chapter",
        "edited book",
        "monograph",
        "phd thesis",
        "master's thesis",
        "thesis",
        "dissertation",
        "think tank report",
        "official report",
        "policy paper",
    }
)


def _is_valid_doi(val: Any) -> bool:
    s = str(val or "").strip()
    if not s or s.lower() in _SENTINEL_LOWER:
        return False
    res = normalize_doi(s)
    return bool(res.syntax_valid and res.normalized and res.normalized.startswith("10."))


def _has_persistent_field(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s) and s.lower() not in _SENTINEL_LOWER


def _norm_title_simple(val: str | None) -> str:
    if not val:
        return ""
    _, nfc = normalize_multilingual_title(val)
    return re.sub(r"\s+", " ", nfc).strip(" .\"'“”‘’").lower()


def reconcile_prior_verification_evidence(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    core40_ids: Sequence[str],
    phase_a8_comparison_path: Path | None = None,
    phase_a8_snapshots_path: Path | None = None,
    phase_a9_1_proposals_path: Path | None = None,
    phase_a9_1_core40_path: Path | None = None,
) -> dict[str, Any]:
    """Reconcile distinct verified canonical IDs and reusable snapshots across Phase A8 and Phase A9.1."""
    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}
    core_set = set(core40_ids)

    a8_confirmed_by_cid: dict[str, set[str]] = {}
    a8_snapshots_by_doi_prov: dict[tuple[str, str], ProviderRecord] = {}
    a8_failed_targets: list[dict[str, Any]] = []

    if phase_a8_snapshots_path and phase_a8_snapshots_path.exists():
        snap_doc = json.loads(phase_a8_snapshots_path.read_text(encoding="utf-8"))
        ts = str(snap_doc.get("generated_utc") or "")
        for prov, items in (snap_doc.get("snapshots_by_provider") or {}).items():
            for raw in items:
                pr = _dict_to_provider_record(raw, checked_utc=ts)
                if pr.doi:
                    d_res = normalize_doi(pr.doi)
                    if d_res.syntax_valid and d_res.normalized:
                        a8_snapshots_by_doi_prov.setdefault((d_res.normalized, prov), pr)

    if phase_a8_comparison_path and phase_a8_comparison_path.exists():
        comp_doc = json.loads(phase_a8_comparison_path.read_text(encoding="utf-8"))
        for comp in comp_doc.get("comparisons") or []:
            cid = str(comp.get("canonical_id") or "")
            prov = str(comp.get("provider") or "")
            conf = str(comp.get("match_confidence") or "")
            if cid in con_by_id and conf in {"exact_doi", "verified_persistent_id"}:
                a8_confirmed_by_cid.setdefault(cid, set()).add(prov)
            elif cid:
                a8_failed_targets.append({"canonical_id": cid, "provider": prov, "match_confidence": conf})

    reused_records: dict[tuple[str, str], ProviderRecord] = {}
    for cid, provs in a8_confirmed_by_cid.items():
        rec = con_by_id.get(cid)
        if not rec:
            continue
        raw_doi = str(rec.get("DOI") or "")
        if _is_valid_doi(raw_doi):
            norm_d = normalize_doi(raw_doi).normalized
            for p in provs:
                if norm_d and (norm_d, p) in a8_snapshots_by_doi_prov:
                    reused_records[(cid, p)] = a8_snapshots_by_doi_prov[(norm_d, p)]

    a91_checked_by_cid: dict[str, set[str]] = {}
    a91_proposals: list[dict[str, Any]] = []
    if phase_a9_1_proposals_path and phase_a9_1_proposals_path.exists():
        p91_doc = json.loads(phase_a9_1_proposals_path.read_text(encoding="utf-8"))
        a91_proposals = list(p91_doc.get("proposals") or [])
        for p in a91_proposals:
            cid = str(p.get("canonical_id") or "")
            prov = str(p.get("provider") or "")
            conf = str(p.get("match_confidence") or "")
            if cid in con_by_id and conf in {"exact_doi", "verified_persistent_id"}:
                a91_checked_by_cid.setdefault(cid, set()).add(prov)

    if phase_a9_1_core40_path and phase_a9_1_core40_path.exists():
        c91_doc = json.loads(phase_a9_1_core40_path.read_text(encoding="utf-8"))
        for item in c91_doc.get("items") or []:
            cid = str(item.get("canonical_id") or "")
            if item.get("phase_a9_1_pilot_checked"):
                for p in item.get("pilot_providers") or []:
                    a91_checked_by_cid.setdefault(cid, set()).add(str(p))

    a8_distinct_all = sorted(a8_confirmed_by_cid.keys())
    a8_distinct_core40 = sorted(set(a8_distinct_all) & core_set)
    a91_distinct_core40 = sorted(set(a91_checked_by_cid.keys()) & core_set)
    union_core40 = sorted(set(a8_distinct_core40) | set(a91_distinct_core40))
    union_all = sorted(set(a8_distinct_all) | set(a91_checked_by_cid.keys()))
    overlap_core40 = sorted(set(a8_distinct_core40) & set(a91_distinct_core40))

    prior_verified_providers_by_cid: dict[str, set[str]] = {}
    for cid in union_all:
        prior_verified_providers_by_cid[cid] = set(a8_confirmed_by_cid.get(cid, set())) | set(
            a91_checked_by_cid.get(cid, set())
        )

    return {
        "reconciliation_summary": {
            "phase_a8_distinct_verified_all": a8_distinct_all,
            "phase_a8_distinct_verified_core40": a8_distinct_core40,
            "phase_a8_distinct_verified_count": len(a8_distinct_all),
            "phase_a8_distinct_core40_count": len(a8_distinct_core40),
            "phase_a8_unverified_or_rejected": a8_failed_targets,
            "phase_a9_1_distinct_core40": a91_distinct_core40,
            "phase_a9_1_distinct_core40_count": len(a91_distinct_core40),
            "overlap_a8_and_a9_1_core40": overlap_core40,
            "union_distinct_core40_verified": union_core40,
            "union_distinct_core40_count": len(union_core40),
            "union_distinct_all_verified_count": len(union_all),
            "remaining_core40_count": len(core_set - set(union_core40)),
        },
        "reused_records_by_cid_provider": reused_records,
        "prior_verified_providers_by_cid": {k: sorted(v) for k, v in prior_verified_providers_by_cid.items()},
        "prior_proposals": a91_proposals,
    }


def assign_bulk_verification_batches(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    core40_ids: Sequence[str],
    prior_verified_cids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Deterministically partition all curated records into four mutually exclusive batches."""
    core_pos = {cid: idx for idx, cid in enumerate(core40_ids, start=1)}
    batches: dict[str, list[dict[str, Any]]] = {
        "batch_1_core_and_critical": [],
        "batch_2_doi_journal_articles": [],
        "batch_3_books_chapters_pids": [],
        "batch_4_no_pid_institutional": [],
    }
    record_to_batch: dict[str, str] = {}

    # Preserve Core 40 order inside Batch 1, then deterministic Canonical_ID order
    ordered = sorted(
        consolidated_records,
        key=lambda r: (
            0 if str(r.get("Canonical_ID") or "") in core_pos else 1,
            core_pos.get(str(r.get("Canonical_ID") or ""), 9999),
            str(r.get("Canonical_ID") or ""),
        ),
    )

    for rec in ordered:
        cid = str(rec.get("Canonical_ID") or "")
        conf = str(rec.get("Metadata_Conflict_Status") or "none_detected")
        bib = str(rec.get("Bibliographic_Verification_Status") or "")
        ptype = str(rec.get("Publication_Type") or "").strip().lower()
        has_doi = _is_valid_doi(rec.get("DOI"))
        has_handle = _has_persistent_field(rec.get("Handle"))
        has_isbn = _has_persistent_field(rec.get("ISBN"))
        has_urn = _has_persistent_field(rec.get("URN"))

        if (
            cid in core_pos
            or conf in {"year_conflict", "identity_mismatch_review", "multiple_conflicts", "author_duplication"}
            or bib == "Not verified"
        ):
            batch_name = "batch_1_core_and_critical"
        elif has_doi and ("article" in ptype or "journal" in ptype):
            batch_name = "batch_2_doi_journal_articles"
        elif "book" in ptype or "chapter" in ptype or has_isbn or has_handle or has_urn or has_doi:
            batch_name = "batch_3_books_chapters_pids"
        else:
            batch_name = "batch_4_no_pid_institutional"

        batches[batch_name].append(dict(rec))
        record_to_batch[cid] = batch_name

    summary: dict[str, dict[str, int]] = {}
    for bname, items in batches.items():
        already = sum(1 for item in items if str(item.get("Canonical_ID") or "") in prior_verified_cids)
        rem_items = [item for item in items if str(item.get("Canonical_ID") or "") not in prior_verified_cids]
        summary[bname] = {
            "total": len(items),
            "reused_from_prior_phases": already,
            "remaining_in_phase_a9_2": len(rem_items),
            "remaining_with_doi": sum(1 for item in rem_items if _is_valid_doi(item.get("DOI"))),
            "remaining_with_handle": sum(1 for item in rem_items if _has_persistent_field(item.get("Handle"))),
            "remaining_with_isbn": sum(1 for item in rem_items if _has_persistent_field(item.get("ISBN"))),
        }

    return {
        "batches": batches,
        "record_to_batch": record_to_batch,
        "summary": summary,
        "total_assigned": sum(len(v) for v in batches.values()),
    }


def build_reversible_preview_dataset(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    all_proposals: Sequence[Mapping[str, Any]],
    prior_verified_providers_by_cid: Mapping[str, Sequence[str]],
    coverage_gaps: Sequence[Mapping[str, Any]] = (),
    oa_signals_by_cid: Mapping[str, Mapping[str, Any]] | None = None,
    authoritative_library_sha256: str = "",
) -> dict[str, Any]:
    """Create a separate, non-destructive preview dataset and complete reversible change manifest."""
    oa_sigs = oa_signals_by_cid or {}
    props_by_cid_field: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    props_by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for p in all_proposals:
        cid = str(p.get("canonical_id") or "")
        fname = str(p.get("field_name") or "")
        props_by_cid.setdefault(cid, []).append(p)
        props_by_cid_field.setdefault((cid, fname), []).append(p)

    gaps_by_target: dict[str, list[str]] = {}
    for g in coverage_gaps:
        tref = str(g.get("target_ref") or "").lower()
        code = f"{g.get('provider')}:{g.get('reason_code')}"
        gaps_by_target.setdefault(tref, []).append(code)

    preview_records: list[dict[str, Any]] = []
    manifest_entries: list[dict[str, Any]] = []
    enrichment_review_rows: list[dict[str, Any]] = []
    unresolved_conflict_rows: list[dict[str, Any]] = []

    for orig in consolidated_records:
        rec = copy.deepcopy(dict(orig))
        cid = str(rec.get("Canonical_ID") or "")
        ptype_lower = str(rec.get("Publication_Type") or "").strip().lower()
        orig_doi = str(rec.get("DOI") or "").strip().lower()
        verified_provs = sorted(set(prior_verified_providers_by_cid.get(cid, ())))
        rec_props = props_by_cid.get(cid, [])

        # Determine verified providers from proposals too
        for p in rec_props:
            if p.get("match_confidence") in {"exact_doi", "verified_persistent_id"} and p.get("provider"):
                if str(p.get("provider")) not in verified_provs:
                    verified_provs.append(str(p.get("provider")))
        verified_provs = sorted(set(verified_provs))

        applied_fields: list[str] = []
        cid_conflicts: list[Mapping[str, Any]] = []

        # Collect conflicts and consistent field count
        consistent_fields: set[str] = set()
        for p in rec_props:
            cls = str(p.get("classification") or "")
            fn = str(p.get("field_name") or "")
            if cls == ProposalClassification.CONSISTENT_EXISTING_METADATA.value and fn != "*":
                consistent_fields.add(fn)
            elif cls in {
                ProposalClassification.UNRESOLVED_CONFLICT.value,
                ProposalClassification.IDENTITY_MISMATCH.value,
            }:
                cid_conflicts.append(p)
                unresolved_conflict_rows.append(
                    {
                        "Canonical_ID": cid,
                        "Title": rec.get("Title"),
                        "Provider": p.get("provider"),
                        "Field_Name": fn,
                        "Historical_Value": p.get("original_value"),
                        "Proposed_Value": p.get("proposed_value"),
                        "Match_Confidence": p.get("match_confidence"),
                        "Conflict_Subclassification": p.get("conflict_subclassification"),
                        "Evidence_Ref": p.get("supporting_response_ref"),
                        "Verification_Date": p.get("verification_date"),
                        "Reason": p.get("reason"),
                        "Review_Decision": "Pending manual confirmation",
                    }
                )

        # Evaluate safe missing-field enrichments field by field
        for fname in sorted(_SAFE_ENRICHMENT_FIELDS):
            candidates = props_by_cid_field.get((cid, fname), [])
            supported = [
                c
                for c in candidates
                if str(c.get("classification")) == ProposalClassification.SUPPORTED_ENRICHMENT_CANDIDATE.value
                and str(c.get("match_confidence")) in {"exact_doi", "verified_persistent_id"}
                and c.get("proposed_value") is not None
            ]
            if not supported:
                continue

            hist_val = str(rec.get(fname) or "")
            # Guard 1: never overwrite non-sentinel historical values or non-applicable book/thesis Journal_Title
            if hist_val.strip().lower() not in _SENTINEL_LOWER and hist_val.strip():
                continue
            if fname == "Journal_Title" and hist_val.strip().lower() == FieldSentinel.NOT_APPLICABLE.value:
                for c in supported:
                    manifest_entries.append(
                        {
                            "canonical_id": cid,
                            "field_name": fname,
                            "historical_value": hist_val,
                            "proposed_value": c.get("proposed_value"),
                            "supporting_provider": c.get("provider"),
                            "evidence_ref": c.get("supporting_response_ref"),
                            "match_confidence": c.get("match_confidence"),
                            "verification_date": c.get("verification_date"),
                            "conflict_classification": "non_journal_container_not_applicable",
                            "review_required": True,
                            "applied_in_preview": False,
                            "rollback_value": hist_val,
                            "reason": f"Skipped Journal_Title enrichment on Publication_Type={rec.get('Publication_Type')!r} (preserved not_applicable).",
                        }
                    )
                continue
            if fname == "Journal_Title" and ptype_lower in _NON_JOURNAL_TYPES:
                continue

            # Guard 2: filter out placeholder zero/empty numeric strings
            distinct_vals: dict[str, list[Mapping[str, Any]]] = {}
            rejected_placeholders: list[Mapping[str, Any]] = []
            for c in supported:
                pv = " ".join(str(c.get("proposed_value") or "").split()).strip()
                if not pv or (fname in {"Volume", "Issue"} and pv == "0") or pv.lower() in _SENTINEL_LOWER:
                    rejected_placeholders.append(c)
                    continue
                distinct_vals.setdefault(pv.lower(), []).append(c)

            for rc in rejected_placeholders:
                entry = {
                    "canonical_id": cid,
                    "field_name": fname,
                    "historical_value": hist_val,
                    "proposed_value": rc.get("proposed_value"),
                    "supporting_provider": rc.get("provider"),
                    "evidence_ref": rc.get("supporting_response_ref"),
                    "match_confidence": rc.get("match_confidence"),
                    "verification_date": rc.get("verification_date"),
                    "conflict_classification": "placeholder_zero_value_requires_review",
                    "review_required": True,
                    "applied_in_preview": False,
                    "rollback_value": hist_val,
                    "reason": "Provider returned placeholder value ('0'); held for manual confirmation instead of preview enrichment.",
                }
                manifest_entries.append(entry)
                enrichment_review_rows.append(entry)

            if not distinct_vals:
                continue

            if len(distinct_vals) > 1:
                # Guard 3: multi-provider variance -> hold ALL for manual review!
                for grp in distinct_vals.values():
                    c0 = grp[0]
                    entry = {
                        "canonical_id": cid,
                        "field_name": fname,
                        "historical_value": hist_val,
                        "proposed_value": c0.get("proposed_value"),
                        "supporting_provider": ", ".join(sorted({str(x.get("provider")) for x in grp})),
                        "evidence_ref": c0.get("supporting_response_ref"),
                        "match_confidence": c0.get("match_confidence"),
                        "verification_date": c0.get("verification_date"),
                        "conflict_classification": "multi_provider_value_variance",
                        "review_required": True,
                        "applied_in_preview": False,
                        "rollback_value": hist_val,
                        "reason": "Providers supplied differing normalized values for this missing field; human selection required.",
                    }
                    manifest_entries.append(entry)
                    enrichment_review_rows.append(entry)
                continue

            # Single agreed value across supporting providers -> safe conservative preview enrichment!
            agreed_list = list(distinct_vals.values())[0]
            agreed_sorted = sorted(
                agreed_list,
                key=lambda x: _PROVIDER_PRECEDENCE.get(str(x.get("provider") or ""), 99),
            )
            chosen = agreed_sorted[0]
            new_val = " ".join(str(chosen.get("proposed_value") or "").split()).strip()
            corroborating = ", ".join(sorted({str(x.get("provider")) for x in agreed_sorted}))

            # Apply ONLY on separate preview copy
            rec[fname] = new_val
            applied_fields.append(fname)
            entry = {
                "canonical_id": cid,
                "field_name": fname,
                "historical_value": hist_val,
                "proposed_value": new_val,
                "supporting_provider": corroborating,
                "evidence_ref": str(chosen.get("supporting_response_ref") or ""),
                "match_confidence": str(chosen.get("match_confidence") or ""),
                "verification_date": str(chosen.get("verification_date") or ""),
                "conflict_classification": "supported_missing_field_enrichment",
                "review_required": True,
                "applied_in_preview": True,
                "rollback_value": hist_val,
                "reason": f"Missing {fname} supplied under verified {chosen.get('match_confidence')} ({corroborating}) without conflicting provider values.",
            }
            manifest_entries.append(entry)
            enrichment_review_rows.append(entry)

        # Ensure v2 schema validation still passes with zero relaxed guards
        errs = validate_v2_record(rec)
        if errs:
            raise ValueError(f"Preview record {cid} failed v2 validation: {errs}")

        # Collect coverage gap notes tied to this record's DOI or URL
        rec_gaps: list[str] = []
        for t_url, codes in gaps_by_target.items():
            if orig_doi and orig_doi in t_url:
                rec_gaps.extend(codes)
        oa_sig = oa_sigs.get(cid) or {}

        missing_summary = [
            f
            for f in ("DOI", "Volume", "Issue", "Pages", "Publisher")
            if str(rec.get(f) or "").strip().lower() in _SENTINEL_LOWER or not str(rec.get(f) or "").strip()
        ]

        rec["Verified_Publication_Identity"] = "confirmed_persistent_id" if verified_provs else (
            "historical_only_unverified" if not _is_valid_doi(rec.get("DOI")) else "pending_provider_verification"
        )
        rec["Verified_Providers"] = "; ".join(verified_provs) if verified_provs else "none"
        rec["Verified_Fields_Count"] = len(consistent_fields) + len(applied_fields)
        rec["Missing_Fields_Summary"] = "; ".join(missing_summary) if missing_summary else "none"
        rec["Unresolved_Conflict_Count"] = len(cid_conflicts)
        rec["Provider_Coverage_Gaps"] = "; ".join(sorted(set(rec_gaps))) if rec_gaps else "none"
        rec["Full_Text_Availability_Signal"] = bool(oa_sig.get("is_oa"))
        rec["OA_URL_Signal"] = str(oa_sig.get("oa_url") or "")
        rec["Abstract_Available_In_API"] = bool(oa_sig.get("abstract_present"))
        rec["Preview_Enriched_Fields"] = "; ".join(applied_fields) if applied_fields else "none"
        rec["Manual_Review_Required"] = bool(
            rec.get("Review_Required") or cid_conflicts or applied_fields or not verified_provs
        )
        preview_records.append(rec)

    return {
        "preview_records": preview_records,
        "reversible_change_manifest": {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "authoritative_library_mutated": False,
            "authoritative_library_sha256": authoritative_library_sha256,
            "total_manifest_entries": len(manifest_entries),
            "applied_in_preview_count": sum(1 for e in manifest_entries if e["applied_in_preview"]),
            "pending_manual_decision_count": sum(1 for e in manifest_entries if not e["applied_in_preview"]),
            "entries": manifest_entries,
        },
        "enrichment_review_rows": enrichment_review_rows,
        "unresolved_conflict_rows": unresolved_conflict_rows,
    }


def build_zotero_correction_recommendations(
    zotero_ris_path: Path,
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    preview_records: Sequence[Mapping[str, Any]],
    enrichment_manifest_entries: Sequence[Mapping[str, Any]],
    unresolved_conflict_rows: Sequence[Mapping[str, Any]],
    duplicate_groups: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Identify existing Zotero records needing selective metadata updates without mutating Zotero."""
    ris_text = zotero_ris_path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_ris_text(ris_text, source_ref=zotero_ris_path.name)

    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}
    prev_by_id = {str(r["Canonical_ID"]): r for r in preview_records}

    by_doi: dict[str, list[str]] = {}
    by_url: dict[str, list[str]] = {}
    by_title: dict[str, list[str]] = {}
    for r in consolidated_records:
        cid = str(r["Canonical_ID"])
        d_raw = str(r.get("DOI") or "").strip()
        if _is_valid_doi(d_raw):
            norm_d = normalize_doi(d_raw).normalized
            if norm_d:
                by_doi.setdefault(norm_d, []).append(cid)
        u_raw = str(r.get("Original_URL") or "").strip()
        if u_raw and u_raw.lower() not in _SENTINEL_LOWER:
            u_res = normalize_url(u_raw)
            if u_res.syntax_valid and u_res.normalized:
                by_url.setdefault(u_res.normalized, []).append(cid)
        t_norm = _norm_title_simple(str(r.get("Title") or ""))
        if t_norm:
            by_title.setdefault(t_norm, []).append(cid)

    applied_by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for e in enrichment_manifest_entries:
        if e.get("applied_in_preview"):
            applied_by_cid.setdefault(str(e["canonical_id"]), []).append(e)

    conflicts_by_cid: dict[str, list[Mapping[str, Any]]] = {}
    for c in unresolved_conflict_rows:
        conflicts_by_cid.setdefault(str(c["Canonical_ID"]), []).append(c)

    recommendations: list[dict[str, Any]] = []
    unmatched_zotero: list[dict[str, Any]] = []

    for zr in parsed.records:
        matched_cids: list[str] = []
        match_method = "unmatched"
        if zr.doi:
            d_res = normalize_doi(zr.doi)
            if d_res.syntax_valid and d_res.normalized and d_res.normalized in by_doi:
                matched_cids = by_doi[d_res.normalized]
                match_method = "exact_doi"
        if not matched_cids and zr.url:
            u_res = normalize_url(zr.url)
            if u_res.syntax_valid and u_res.normalized and u_res.normalized in by_url:
                matched_cids = by_url[u_res.normalized]
                match_method = "url_match"
        if not matched_cids and zr.title:
            t_norm = _norm_title_simple(zr.title)
            if t_norm in by_title:
                matched_cids = by_title[t_norm]
                match_method = "exact_title"

        if not matched_cids:
            unmatched_zotero.append(
                {
                    "zotero_record_index": zr.record_index,
                    "title": zr.title,
                    "doi": zr.doi,
                    "year": zr.publication_year,
                }
            )
            continue

        cid = matched_cids[0]
        hist_rec = con_by_id.get(cid, {})
        prev_rec = prev_by_id.get(cid, {})

        field_updates: list[dict[str, Any]] = []
        # Check Volume, Issue, Pages between current Zotero RIS and verified preview record
        z_map = {
            "Volume": zr.volume or "",
            "Issue": zr.issue or "",
            "Pages": f"{zr.start_page}-{zr.end_page}" if (zr.start_page and zr.end_page) else (zr.start_page or ""),
            "Publisher": zr.publisher or "",
            "DOI": zr.doi or "",
        }
        for fname, z_val in z_map.items():
            p_val = str(prev_rec.get(fname) or "")
            if (not z_val.strip()) and p_val and p_val.lower() not in _SENTINEL_LOWER:
                supporting = [
                    x.get("supporting_provider") for x in applied_by_cid.get(cid, []) if x.get("field_name") == fname
                ]
                field_updates.append(
                    {
                        "field": fname,
                        "current_zotero_value": "(missing)",
                        "recommended_value": p_val,
                        "source": supporting[0] if supporting else "consolidated_library_or_verified_preview",
                    }
                )

        cid_confs = conflicts_by_cid.get(cid, [])
        year_diff = bool(
            zr.publication_year
            and str(hist_rec.get("Canonical_Year") or "").isdigit()
            and zr.publication_year != str(hist_rec.get("Canonical_Year"))
        )

        if field_updates or cid_confs or year_diff:
            recommendations.append(
                {
                    "zotero_record_index": zr.record_index,
                    "zotero_key_present": bool(zr.zotero_item_key_raw),
                    "canonical_id": cid,
                    "title": zr.title,
                    "match_method": match_method,
                    "suggested_selective_field_updates": field_updates,
                    "year_variance_note": (
                        f"Zotero year={zr.publication_year} vs Consolidated={hist_rec.get('Canonical_Year')}"
                        if year_diff
                        else None
                    ),
                    "unresolved_provider_conflicts": [
                        f"{c['Provider']}:{c['Field_Name']} ({c['Historical_Value']} vs {c['Proposed_Value']})"
                        for c in cid_confs[:6]
                    ],
                    "action": "Update specific fields manually in Zotero or review conflict; DO NOT overwrite by bulk RIS re-import.",
                }
            )

    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "zotero_inventory_filename": zotero_ris_path.name,
        "total_live_zotero_records": len(parsed.records),
        "records_requiring_selective_update_or_review": len(recommendations),
        "unmatched_live_zotero_records_count": len(unmatched_zotero),
        "unresolved_zotero_duplicate_groups_count": len(duplicate_groups),
        "bulk_ris_reimport_prohibited": True,
        "reconciliation_procedure": [
            "1. DO NOT import Consolidated_Literature_*.ris or Verified_Literature_Preview over existing Zotero items (bulk re-import creates duplicate items and orphans PDFs/notes/collections).",
            "2. First resolve the internal Zotero duplicate stubs in Zotero Duplicate Items (especially GRP_PROB_001 and GRP_POSS_001) using Zotero's built-in Merge Items so attachments and collections stay unified.",
            "3. For records listed with suggested_selective_field_updates (missing Volume/Issue/Pages/Publisher/DOI), copy only the verified missing fields into the matching existing Zotero item without replacing existing Year/Type/Notes.",
            "4. After selective edits, export a fresh Zotero_Current_Inventory.ris and re-run python -m academic_pipeline.zotero_reconciliation (or updated reconciliation script) before importing any net-new New_Zotero_Sources_*.ris items.",
        ],
        "recommendations": recommendations,
        "unmatched_zotero_records": unmatched_zotero,
        "duplicate_groups": list(duplicate_groups),
    }


def audit_tracked_source_privacy(repo_root: Path) -> dict[str, Any]:
    """Scan Git-tracked files for personal paths, emails, credentials, and hardcoded thesis DOIs."""
    tracked = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    win_path_re = re.compile("C:[/\\\\]{1,2}" + "Users[/\\\\][^\\s\"'`]+", re.I)
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    secret_re = re.compile(r"(AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})")
    doi_re = re.compile(r"10\.\d{4,9}/[A-Za-z0-9._()/-]+")
    cloud_re = re.compile("(" + "one" + "drive" + "|" + "belge" + "ler" + ")", re.I)

    findings: dict[str, list[dict[str, Any]]] = {
        "windows_user_paths": [],
        "email_literals": [],
        "secret_tokens": [],
        "cloud_folder_tokens": [],
        "hardcoded_dois_in_production_modules": [],
        "hardcoded_dois_in_docs": [],
        "hardcoded_dois_in_tests_or_fixtures": [],
    }

    for rel in tracked:
        p = repo_root / rel
        if not p.is_file():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        if win_path_re.search(txt):
            findings["windows_user_paths"].append({"file": rel})
        emails = sorted(set(email_re.findall(txt)))
        if emails:
            # Exclude clearly synthetic documentation/test example domains
            non_example = [e for e in emails if not e.endswith(("@example.org", "@example.com", "@uni-test.edu", "@test.edu", "@uni.edu"))]
            if non_example:
                findings["email_literals"].append({"file": rel, "emails": non_example})
        if secret_re.search(txt):
            findings["secret_tokens"].append({"file": rel})
        if cloud_re.search(txt):
            findings["cloud_folder_tokens"].append({"file": rel})
        dois = sorted(set(doi_re.findall(txt)))
        if dois:
            item = {"file": rel, "distinct_doi_count": len(dois), "sample": dois[:3]}
            if rel.startswith(("academic_pipeline/", "live_acceptance/")):
                findings["hardcoded_dois_in_production_modules"].append(item)
            elif rel.startswith(("docs/", "README")):
                findings["hardcoded_dois_in_docs"].append(item)
            else:
                findings["hardcoded_dois_in_tests_or_fixtures"].append(item)

    return {
        "tracked_files_scanned": len(tracked),
        "windows_user_paths_count": len(findings["windows_user_paths"]),
        "non_example_email_count": len(findings["email_literals"]),
        "secret_tokens_count": len(findings["secret_tokens"]),
        "cloud_token_count": len(findings["cloud_folder_tokens"]),
        "production_modules_with_hardcoded_dois_count": len(findings["hardcoded_dois_in_production_modules"]),
        "docs_with_hardcoded_dois_count": len(findings["hardcoded_dois_in_docs"]),
        "findings": findings,
    }
