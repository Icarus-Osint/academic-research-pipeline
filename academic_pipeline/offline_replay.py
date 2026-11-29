"""Private offline replay of saved search-log snapshots through modular Phase A4 provider adapters."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from academic_pipeline.atomic_io import AtomicWriteResult, export_timestamped_json
from academic_pipeline.config import EndpointConfig
from academic_pipeline.http_client import HttpPolicy, ReliableHttpClient, disabled_live_transport
from academic_pipeline.identifiers import normalize_handle, normalize_multilingual_title, normalize_url
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderRecord,
)
from academic_pipeline.verification import (
    MatchConfidence,
    assert_no_optimistic_evidence_upgrade,
    build_field_provenance,
    classify_match_confidence,
    reconcile_retraction_statuses,
)


@dataclass(frozen=True)
class OfflineReplayResult:
    replay_report: dict[str, Any]
    identity_match_audit: dict[str, Any]
    replay_report_export: AtomicWriteResult
    identity_audit_export: AtomicWriteResult
    field_provenance_export: AtomicWriteResult


def _title_key(title: str | None) -> str:
    if not title:
        return ""
    _, nfc = normalize_multilingual_title(title)
    return nfc.lower().strip(" .\"'“”‘’")


def _default_endpoint(name: str, base_url: str, *, req_email: bool = False) -> EndpointConfig:
    return EndpointConfig(
        name=name,
        base_url=base_url,
        enabled=False,
        requires_contact_email=req_email,
        requests_per_second=1.0,
        max_response_bytes=5 * 1024 * 1024,
        adapter_status="implemented_offline_phase_a4",
        in_historical_baseline=True,
    )


def run_offline_replay(
    *,
    baseline_dir: Path,
    latest_v2_json: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
) -> OfflineReplayResult:
    """Replay saved API snapshots using the 4 modular adapters and audit all 207 historical v2 records."""
    logs_dir = baseline_dir / "08_Search_Logs"
    resume_dir = logs_dir / "raw_api_results_resume"
    v2_path = path_manager.resolve_readonly_input(latest_v2_json, base_root=latest_v2_json.parent)
    v2_doc = json.loads(v2_path.read_text(encoding="utf-8"))
    v2_records: list[dict[str, Any]] = list(v2_doc.get("records", []))

    offline_client = ReliableHttpClient(
        policy=HttpPolicy(
            allow_live_network=False,
            allowed_hosts=frozenset({"api.crossref.org", "api.openalex.org", "api.openaire.eu", "doaj.org"}),
        ),
        transport=disabled_live_transport,
    )
    adapters = {
        "crossref": CrossrefAdapter(
            endpoint=_default_endpoint("crossref", "https://api.crossref.org", req_email=True),
            http_client=offline_client,
        ),
        "openalex": OpenAlexAdapter(
            endpoint=_default_endpoint("openalex", "https://api.openalex.org", req_email=True),
            http_client=offline_client,
        ),
        "openaire": OpenAIREAdapter(
            endpoint=_default_endpoint("openaire", "https://api.openaire.eu/graph"),
            http_client=offline_client,
        ),
        "doaj": DOAJAdapter(
            endpoint=_default_endpoint("doaj", "https://doaj.org/api/v4"),
            http_client=offline_client,
        ),
    }

    parsed_by_provider: Counter[str] = Counter()
    malformed_by_provider: Counter[str] = Counter()
    missing_fields_counts: Counter[str] = Counter()
    all_provider_records: list[ProviderRecord] = []
    files_replayed: list[str] = []
    replay_ts = datetime.now(timezone.utc).isoformat()

    if resume_dir.exists():
        for prov_name, adapter in adapters.items():
            for path in sorted(resume_dir.glob(f"{prov_name}_*.json")):
                rel_ref = f"08_Search_Logs/raw_api_results_resume/{path.name}"
                files_replayed.append(rel_ref)
                payload = json.loads(path.read_text(encoding="utf-8"))
                page_res = adapter.parse_saved_snapshot(payload, source_ref=rel_ref, checked_utc=replay_ts)
                parsed_by_provider[prov_name] += len(page_res.records)
                malformed_by_provider[prov_name] += page_res.malformed_count
                all_provider_records.extend(page_res.records)

    # Also replay saved phase4_verified_api_records.json and merged_api_candidates.json through matching provider adapters
    p4v_path = logs_dir / "phase4_verified_api_records.json"
    if p4v_path.exists():
        p4v_doc = json.loads(p4v_path.read_text(encoding="utf-8"))
        files_replayed.append("08_Search_Logs/phase4_verified_api_records.json")
        vr = p4v_doc.get("verified_records", {}) if isinstance(p4v_doc, Mapping) else {}
        for item in vr.values():
            if not isinstance(item, Mapping):
                continue
            prov_raw = str(item.get("source_api") or "openalex").lower()
            prov_key = next((p for p in adapters if p in prov_raw), "")
            adapter = adapters.get(prov_key)
            if adapter is None:
                continue
            page_res = adapter.parse_saved_snapshot(
                [item],
                source_ref="08_Search_Logs/phase4_verified_api_records.json",
                checked_utc=replay_ts,
            )
            parsed_by_provider[f"{prov_key}_phase4"] += len(page_res.records)
            malformed_by_provider[f"{prov_key}_phase4"] += page_res.malformed_count
            all_provider_records.extend(page_res.records)

    merged_path = resume_dir / "merged_api_candidates.json"
    if merged_path.exists():
        merged_items = json.loads(merged_path.read_text(encoding="utf-8"))
        files_replayed.append("08_Search_Logs/raw_api_results_resume/merged_api_candidates.json")
        if isinstance(merged_items, list):
            for item in merged_items:
                if not isinstance(item, Mapping):
                    continue
                prov_raw = str(item.get("api") or "").lower()
                prov_key = next((p for p in adapters if p in prov_raw), "")
                adapter = adapters.get(prov_key)
                if adapter is None:
                    continue
                page_res = adapter.parse_saved_snapshot(
                    [item],
                    source_ref="08_Search_Logs/raw_api_results_resume/merged_api_candidates.json",
                    checked_utc=replay_ts,
                )
                parsed_by_provider[f"{prov_key}_merged"] += len(page_res.records)
                malformed_by_provider[f"{prov_key}_merged"] += page_res.malformed_count
                all_provider_records.extend(page_res.records)

    # Track missing fields across replayed provider records
    for pr in all_provider_records:
        if not pr.doi:
            missing_fields_counts["doi"] += 1
        if not pr.authors:
            missing_fields_counts["authors"] += 1
        if pr.publication_year is None:
            missing_fields_counts["publication_year"] += 1
        if not pr.abstract_text:
            missing_fields_counts["abstract_text"] += 1
        if not pr.volume:
            missing_fields_counts["volume_snapshot_omitted"] += 1
        if not pr.issue:
            missing_fields_counts["issue_snapshot_omitted"] += 1
        if not pr.pages:
            missing_fields_counts["pages_snapshot_omitted"] += 1

    # Index parsed ProviderRecords cleanly
    by_doi: dict[str, list[ProviderRecord]] = {}
    by_handle: dict[str, list[ProviderRecord]] = {}
    by_url: dict[str, list[ProviderRecord]] = {}
    by_title: dict[str, list[ProviderRecord]] = {}

    for pr in all_provider_records:
        if pr.doi:
            by_doi.setdefault(pr.doi.lower(), []).append(pr)
        if pr.handle:
            by_handle.setdefault(pr.handle, []).append(pr)
        elif pr.url:
            h = normalize_handle(pr.url)
            if h.syntax_valid and h.normalized:
                by_handle.setdefault(h.normalized, []).append(pr)
        for u in (pr.url, pr.oa_url):
            if u:
                by_url.setdefault(u, []).append(pr)
        tk = _title_key(pr.title)
        if tk:
            by_title.setdefault(tk, []).append(pr)

    confidence_rank = {
        MatchConfidence.EXACT_DOI: 0,
        MatchConfidence.VERIFIED_PERSISTENT_ID: 1,
        MatchConfidence.URL_MATCH: 2,
        MatchConfidence.TITLE_ONLY_CANDIDATE: 3,
        MatchConfidence.NO_MATCH: 4,
    }

    best_match_counts: Counter[str] = Counter()
    retraction_summary_counts: Counter[str] = Counter()
    conflict_field_counts: Counter[str] = Counter()
    identity_audit_rows: list[dict[str, Any]] = []
    field_provenance_rows: list[dict[str, Any]] = []
    review_flags_preserved = True

    for rec in v2_records:
        rid = rec["Record_ID"]
        # Safeguard evidence dimensions unconditionally
        assert_no_optimistic_evidence_upgrade(
            rec,
            proposed_evidence_depth=rec["Evidence_Depth"],
            proposed_citation_readiness=rec["Citation_Readiness"],
        )
        if rec["Evidence_Depth"] == "metadata_only" and not rec["Review_Required"]:
            review_flags_preserved = False
        if rid in {"ACAD_178", "ACAD_179"} and rec["Metadata_Conflict_Status"] != "identity_mismatch_review":
            review_flags_preserved = False

        cands: list[ProviderRecord] = []
        seen_sig: set[tuple[str, str, str | None, str | None]] = set()

        def _add_cands(items: list[ProviderRecord]) -> None:
            for item in items:
                sig = (item.provider, item.source_ref, item.doi, item.title)
                if sig not in seen_sig:
                    seen_sig.add(sig)
                    cands.append(item)

        doi = rec.get("DOI", "")
        if doi and doi not in {"unknown", "unavailable", "not_applicable", "not_yet_verified"}:
            _add_cands(by_doi.get(doi.lower(), []))
        hdl = rec.get("Handle", "")
        if hdl and hdl not in {"unknown", "unavailable", "not_applicable", "not_yet_verified"}:
            _add_cands(by_handle.get(hdl, []))
        orig_url = rec.get("Original_URL", "")
        if orig_url:
            u_norm = normalize_url(orig_url)
            if u_norm.syntax_valid and u_norm.normalized:
                _add_cands(by_url.get(u_norm.normalized, []))
        tk = _title_key(rec.get("Title", ""))
        if tk:
            _add_cands(by_title.get(tk, []))

        best_conf = MatchConfidence.NO_MATCH
        classified_pairs: list[tuple[ProviderRecord, MatchConfidence]] = []
        for cand in cands:
            conf = classify_match_confidence(rec, cand)
            if conf != MatchConfidence.NO_MATCH:
                classified_pairs.append((cand, conf))
                if confidence_rank[conf] < confidence_rank[best_conf]:
                    best_conf = conf

        best_match_counts[best_conf.value] += 1
        matched_prs = [p for p, _ in classified_pairs]
        ret_info = reconcile_retraction_statuses(matched_prs)
        retraction_summary_counts[ret_info["status"]] += 1

        prov_entries_dicts: list[dict[str, Any]] = []
        if classified_pairs:
            # Build field provenance for the strongest-matched provider representative
            top_pr, top_conf = sorted(classified_pairs, key=lambda pair: confidence_rank[pair[1]])[0]
            f_records = build_field_provenance(rec, top_pr, match_confidence=top_conf)
            for fr in f_records:
                conflict_field_counts[fr.conflict_status] += 1
                prov_entries_dicts.append(asdict(fr))

        if prov_entries_dicts:
            field_provenance_rows.append(
                {
                    "Record_ID": rid,
                    "Best_Match_Confidence": best_conf.value,
                    "Retraction_Reconciliation": ret_info,
                    "Fields": prov_entries_dicts,
                }
            )

        identity_audit_rows.append(
            {
                "Record_ID": rid,
                "Publication_Type": rec["Publication_Type"],
                "DOI": rec["DOI"],
                "Best_Match_Confidence": best_conf.value,
                "Matched_Providers": sorted({p.provider for p in matched_prs}),
                "Missing_DOI_Legitimate_Non_Journal": (
                    rec["DOI"] in {"unavailable", "unknown"} and rec["Publication_Type"] != "Journal Article"
                ),
                "Retraction_Status": ret_info["status"],
                "Review_Required": rec["Review_Required"],
            }
        )

    replay_report = {
        "generated_utc": replay_ts,
        "live_network_used": False,
        "files_replayed_count": len(files_replayed),
        "total_provider_records_parsed": len(all_provider_records),
        "parsed_records_by_provider": dict(sorted(parsed_by_provider.items())),
        "malformed_records_by_provider": dict(sorted(malformed_by_provider.items())),
        "missing_fields_across_snapshots": dict(sorted(missing_fields_counts.items())),
        "v2_records_audited": len(v2_records),
        "identity_match_confidence_counts": dict(best_match_counts),
        "retraction_reconciliation_counts": dict(retraction_summary_counts),
        "field_provenance_status_counts": dict(conflict_field_counts),
        "metadata_only_and_identity_flags_preserved": review_flags_preserved,
        "provider_parsing_limitations": {
            "crossref_saved_snapshot": "Saved raw JSON omits volume, issue, pages, and article-number; stores update_to as boolean False.",
            "openalex_saved_snapshot": "Saved raw JSON pre-flattened abstracts and omitted institutions, is_retracted, and biblio blocks (supported on official live schema).",
            "openaire_saved_snapshot": "Saved v2/flat snapshot uses url and oa_status fields rather than full graph pids/instances/rels.",
            "doaj_saved_snapshot": "Saved snapshot uses flat keys instead of nested bibjson (both supported in DOAJAdapter).",
        },
    }

    identity_audit_doc = {
        "generated_utc": replay_ts,
        "total_audited": len(identity_audit_rows),
        "identity_match_confidence_counts": dict(best_match_counts),
        "rows": identity_audit_rows,
    }

    rpt_res = export_timestamped_json(
        path_manager,
        prefix="phase_a4_offline_replay_report",
        data=replay_report,
        output_root=exports_dir,
    )
    id_res = export_timestamped_json(
        path_manager,
        prefix="phase_a4_identity_match_audit",
        data=identity_audit_doc,
        output_root=exports_dir,
    )
    fp_res = export_timestamped_json(
        path_manager,
        prefix="phase_a4_field_provenance",
        data={"total_with_provider_match": len(field_provenance_rows), "records": field_provenance_rows},
        output_root=exports_dir,
    )

    return OfflineReplayResult(
        replay_report=replay_report,
        identity_match_audit=identity_audit_doc,
        replay_report_export=rpt_res,
        identity_audit_export=id_res,
        field_provenance_export=fp_res,
    )
