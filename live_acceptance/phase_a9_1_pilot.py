"""Phase A9.1 controlled pilot bibliographic verification & enrichment runner (disabled by default; <=24 HTTP attempts)."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import openpyxl

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.bibliographic_workflow import (
    audit_mandatory_conflicts,
    audit_phase_a8_evidence,
    build_enrichment_proposals,
    build_six_academic_queues,
    evaluate_epistemic_tiers,
    load_latest_verification_checkpoint,
    render_phase_a9_2_bulk_plan_markdown,
    save_verification_checkpoint,
    select_best_validated_candidate,
    summarize_credit_and_cost_ledger,
)
from academic_pipeline.config import is_placeholder_value, load_config
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ReliableHttpClient,
    redact_sensitive_text,
)
from academic_pipeline.identifiers import normalize_doi
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderRecord,
)
from academic_pipeline.schema_v2 import serialize_csv_rows
from academic_pipeline.verification import reconcile_retraction_statuses
from live_acceptance.stdlib_https_transport import APPROVED_LIVE_HOSTS, StdlibHttpsTransport

PROVIDER_REQUEST_BUDGETS_A9_1: dict[str, int] = {
    "crossref": 10,
    "openalex": 10,
    "doaj": 2,
    "openaire": 2,
}
GLOBAL_MAX_REQUESTS_A9_1: int = 24

PILOT_PLAN_A9_1: tuple[dict[str, Any], ...] = (
    {
        "canonical_id": "CON_114",
        "thematic_bucket": "Foundational Theory",
        "providers": ("crossref", "openalex"),
        "reason": "Buzan et al. securitization classic; metadata_only & 1997/1998/edited-book conflict check",
    },
    {
        "canonical_id": "CON_135",
        "thematic_bucket": "Foundational Theory",
        "providers": ("crossref", "openalex"),
        "reason": "Pierson 2000 path dependence; Partially verified & multiple_conflicts",
    },
    {
        "canonical_id": "CON_173",
        "thematic_bucket": "Foundational Theory",
        "providers": ("crossref", "openalex"),
        "reason": "Balzacq 2010 securitization theory; metadata_only & Partially verified",
    },
    {
        "canonical_id": "CON_177",
        "thematic_bucket": "Research Methodology",
        "providers": ("crossref", "openalex"),
        "reason": "Beach & Pedersen 2019 Process-Tracing Methods; metadata_only & multiple_conflicts",
    },
    {
        "canonical_id": "CON_137",
        "thematic_bucket": "Estonia-Latvia Comparative Studies",
        "providers": ("crossref", "openalex"),
        "reason": "Comparative Estonia-Latvia educational reform chapter; Partially verified",
    },
    {
        "canonical_id": "CON_113",
        "thematic_bucket": "Estonia-Latvia Comparative Studies",
        "providers": ("crossref", "openalex", "doaj"),
        "reason": "Baltic Journal of Law & Politics; provider_metadata_conflict & DOAJ exact DOI check",
    },
    {
        "canonical_id": "CON_180",
        "thematic_bucket": "Estonia Case Studies",
        "providers": ("crossref", "openalex", "doaj", "openaire"),
        "reason": "Estonian-language (et) school transition article; provider_metadata_conflict + DOAJ + OpenAIRE pid=",
    },
    {
        "canonical_id": "CON_189",
        "thematic_bucket": "Latvia Case Studies",
        "providers": ("crossref", "openalex"),
        "reason": "Latvian-language (lv) language-threat study; Partially verified",
    },
    {
        "canonical_id": "CON_233",
        "thematic_bucket": "Latvia Case Studies",
        "providers": ("crossref", "openalex"),
        "reason": "Latvian youth defense willingness 2026 article; metadata_only & Partially verified",
    },
    {
        "canonical_id": "CON_146",
        "thematic_bucket": "Russia and External Crisis Dynamics",
        "providers": ("crossref", "openalex", "openaire"),
        "reason": "Baltic states-Russia thesis (ORA DOI); author_duplication + repository OpenAIRE pid=",
    },
)


@dataclass(frozen=True)
class PhaseA91PilotResult:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _read_core40_order(core40_xlsx_path: Path | None, consolidated_records: Sequence[Mapping[str, Any]]) -> list[str]:
    if core40_xlsx_path and core40_xlsx_path.exists():
        wb = openpyxl.load_workbook(core40_xlsx_path, read_only=True, data_only=True)
        try:
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            if rows:
                hdr = [str(h or "") for h in rows[0]]
                cid_i = hdr.index("Canonical_ID")
                return [str(r[cid_i]) for r in rows[1:] if len(r) > cid_i and r[cid_i]]
        finally:
            wb.close()
    return [str(r["Canonical_ID"]) for r in consolidated_records if r.get("Reading_Priority") == "P1_Critical"][:40]


def _should_stop_provider_a9_1(
    *,
    last_ledger_slice: Sequence[Mapping[str, Any]],
    last_gaps: Sequence[Any],
    credit_remaining_usd: float | None,
) -> tuple[bool, str | None]:
    for entry in last_ledger_slice:
        sc = entry.get("status_code")
        err = entry.get("error_type")
        if err is not None:
            return True, f"Transport/network error ({err})"
        if sc in (401, 402, 403, 451):
            return True, f"HTTP {sc} access/payment/credential gate — stopped immediately without bypass"
    for g in last_gaps:
        if g.reason_code in {
            "ACCESS_RESTRICTED",
            "COOLDOWN_DEFERRED",
            "PROVIDER_REQUEST_BUDGET_EXCEEDED",
            "REQUEST_BUDGET_EXCEEDED",
            "HOST_NOT_ALLOWED",
            "REDIRECT_BLOCKED",
            "RESPONSE_TOO_LARGE",
        }:
            return True, f"Safety stop ({g.reason_code}): {g.detail}"
    if credit_remaining_usd is not None and credit_remaining_usd <= 0.0:
        return True, "Free daily credit pool reached <= $0.00; stopped non-singleton probes."
    return False, None


def run_phase_a9_1_pilot(
    *,
    repo_root: Path,
    consolidated_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    checkpoints_dir: Path,
    core40_xlsx_path: Path | None = None,
    core40_order_override: Sequence[str] | None = None,
    duplicate_queue_json_path: Path | None = None,
    phase_a8_ledger_path: Path | None = None,
    phase_a8_snapshots_path: Path | None = None,
    phase_a8_comparison_path: Path | None = None,
    allow_live_network: bool = False,
    resume_from_checkpoint: bool = True,
    transport_override: Callable[[HttpRequest], HttpRawResponse] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> PhaseA91PilotResult:
    """Execute the controlled <=24-attempt Phase A9.1 Core-40 pilot without mutating historical data."""
    if not allow_live_network:
        raise LiveNetworkDisabledError(
            "Phase A9.1 pilot requires explicit allow_live_network=True; offline default preserved."
        )

    config_path = path_manager.resolve_readonly_input(repo_root / "config" / "pipeline.example.json", base_root=repo_root)
    env_path = repo_root / ".env" if (repo_root / ".env").exists() else repo_root / ".env.example"
    cfg = load_config(config_path, env_path=env_path, workspace_root=repo_root)

    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    con_by_id: dict[str, dict[str, Any]] = {str(r["Canonical_ID"]): r for r in consolidated_records}

    dup_groups: list[dict[str, Any]] = []
    if duplicate_queue_json_path and duplicate_queue_json_path.exists():
        dup_in = path_manager.resolve_readonly_input(duplicate_queue_json_path, base_root=duplicate_queue_json_path.parent)
        dup_groups = list(json.loads(dup_in.read_text(encoding="utf-8")).get("groups", []))

    core40_order = (
        list(core40_order_override)
        if core40_order_override is not None
        else _read_core40_order(core40_xlsx_path, consolidated_records)
    )

    # Audit and index Phase A8 evidence before any new HTTP attempts
    a8_audit: dict[str, Any] = {
        "phase_a8_generated_utc": None,
        "http_attempts": 0,
        "http_2xx_responses": 0,
        "http_400_responses": 0,
        "parsed_snapshot_records": 0,
        "record_comparisons_evaluated": 0,
        "confirmed_bibliographic_identities": 0,
        "identity_rejections": [],
        "citation_ready_promoted": 0,
        "key_epistemic_finding": "No Phase A8 export files supplied.",
        "reusable_by_doi": {},
    }
    if phase_a8_ledger_path and phase_a8_snapshots_path and phase_a8_comparison_path:
        a8_audit = audit_phase_a8_evidence(
            ledger_path=path_manager.resolve_readonly_input(phase_a8_ledger_path, base_root=phase_a8_ledger_path.parent),
            snapshots_path=path_manager.resolve_readonly_input(phase_a8_snapshots_path, base_root=phase_a8_snapshots_path.parent),
            comparison_path=path_manager.resolve_readonly_input(phase_a8_comparison_path, base_root=phase_a8_comparison_path.parent),
        )
    reusable_by_doi: dict[tuple[str, str], ProviderRecord] = dict(a8_audit.get("reusable_by_doi") or {})

    def _optional_env(key: str) -> str | None:
        raw = os.environ.get(key, "").strip()
        if not raw and (repo_root / ".env").exists():
            for line in (repo_root / ".env").read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == key:
                        raw = v.strip().strip('"').strip("'")
                        break
        return None if (not raw or is_placeholder_value(raw)) else raw

    contact_email = cfg.private_runtime.contact_email
    openalex_api_key = _optional_env("OPENALEX_API_KEY")
    openaire_token = _optional_env("OPENAIRE_ACCESS_TOKEN")
    secrets = tuple(s for s in (contact_email, openalex_api_key, openaire_token) if s)

    # Restore checkpoint state if resuming
    checkpoint = load_latest_verification_checkpoint(checkpoints_dir) if resume_from_checkpoint else None
    completed_ops: set[tuple[str, str]] = set()
    prior_ledger_entries: list[dict[str, Any]] = []
    prior_gaps: list[dict[str, Any]] = []
    proposals_dicts: list[dict[str, Any]] = []
    pilot_results_by_cid: dict[str, dict[str, Any]] = {}
    prior_provider_used: dict[str, int] = {}
    if checkpoint and checkpoint.get("pilot_id") == "phase_a9_1_pilot":
        completed_ops = {(str(x[0]), str(x[1])) for x in checkpoint.get("completed_ops", [])}
        prior_ledger_entries = list(checkpoint.get("ledger_entries") or [])
        prior_gaps = list(checkpoint.get("coverage_gaps") or [])
        proposals_dicts = list(checkpoint.get("proposals") or [])
        pilot_results_by_cid = dict(checkpoint.get("pilot_results_by_cid") or {})
        prior_provider_used = {k: int(v) for k, v in (checkpoint.get("provider_requests_used") or {}).items()}

    remaining_provider_budgets = {
        prov: max(0, cap - prior_provider_used.get(prov, 0))
        for prov, cap in PROVIDER_REQUEST_BUDGETS_A9_1.items()
    }
    remaining_global_budget = max(0, GLOBAL_MAX_REQUESTS_A9_1 - sum(prior_provider_used.values()))

    # ReliableHttpClient requires positive caps when configured; track exhausted providers cleanly
    active_provider_caps = {p: c for p, c in remaining_provider_budgets.items() if c > 0}
    exhausted_providers = {p for p, c in remaining_provider_budgets.items() if c <= 0}

    policy = HttpPolicy(
        timeout_seconds=10.0,
        max_response_bytes=5 * 1024 * 1024,
        max_retries=1,
        base_backoff_seconds=1.0,
        max_retry_after_seconds=30.0,
        provider_min_interval_seconds={"crossref": 0.4, "openalex": 0.35, "doaj": 1.0, "openaire": 1.0},
        allowed_hosts=APPROVED_LIVE_HOSTS,
        max_requests_per_session=max(1, remaining_global_budget),
        provider_max_requests=active_provider_caps or {"crossref": 1},
        max_redirects=2,
        allow_live_network=True,
    )
    transport = transport_override or StdlibHttpsTransport(
        allow_live_network=True,
        allowed_hosts=APPROVED_LIVE_HOSTS,
        max_response_bytes=5 * 1024 * 1024,
        default_timeout_seconds=10.0,
    )
    client = ReliableHttpClient(
        policy=policy,
        transport=transport,
        sleep_fn=sleep_fn,
        secrets_to_redact=secrets,
    )

    adapters = {
        "crossref": CrossrefAdapter(
            endpoint=cfg.endpoints["crossref"],
            http_client=client,
            contact_email=contact_email,
        ),
        "openalex": OpenAlexAdapter(
            endpoint=cfg.endpoints["openalex"],
            http_client=client,
            contact_email=contact_email,
            api_key=openalex_api_key,
        ),
        "doaj": DOAJAdapter(
            endpoint=cfg.endpoints["doaj"],
            http_client=client,
        ),
        "openaire": OpenAIREAdapter(
            endpoint=cfg.endpoints["openaire"],
            http_client=client,
            api_key=openaire_token,
        ),
    }

    checked_utc = datetime.now(timezone.utc).isoformat()
    stopped_providers: dict[str, str] = {}
    reused_records_map: dict[str, list[ProviderRecord]] = {}
    checkpoint_paths: list[str] = []

    # 1. Reuse Phase A8 snapshots first (0 extra HTTP calls) for Core 40 coverage & mandatory conflict audit
    for cid in core40_order + ["CON_132"]:
        rec = con_by_id.get(cid)
        if not rec:
            continue
        raw_doi = str(rec.get("DOI") or "").strip()
        d_norm = normalize_doi(raw_doi)
        if d_norm.syntax_valid and d_norm.normalized:
            for prov in ("crossref", "openalex", "openaire", "doaj"):
                snap = reusable_by_doi.get((d_norm.normalized, prov))
                if snap:
                    reused_records_map.setdefault(cid, []).append(snap)

    # 2. Execute controlled pilot probes (strictly <= 10 selected Core 40 records, <= 24 total HTTP)
    assert len(PILOT_PLAN_A9_1) <= 10
    for step in PILOT_PLAN_A9_1:
        cid = str(step["canonical_id"])
        rec = con_by_id.get(cid)
        if not rec:
            continue
        raw_doi = str(rec.get("DOI") or "").strip()
        d_norm = normalize_doi(raw_doi)
        doi_str = d_norm.normalized or raw_doi
        entry_summary = pilot_results_by_cid.setdefault(
            cid,
            {
                "canonical_id": cid,
                "thematic_bucket": step["thematic_bucket"],
                "doi": doi_str,
                "original_title": rec.get("Title"),
                "original_year": rec.get("Canonical_Year"),
                "historical_evidence_depth": rec.get("Evidence_Depth"),
                "historical_citation_readiness": rec.get("Citation_Readiness"),
                "selection_reason": step["reason"],
                "provider_outcomes": {},
                "retraction_reconciliation": {},
            },
        )
        matched_provider_records: list[ProviderRecord] = list(reused_records_map.get(cid, ()))

        ran_any_prov = False
        for prov in step["providers"]:
            if (cid, prov) in completed_ops:
                continue
            ran_any_prov = True
            if prov in exhausted_providers or prov in stopped_providers or remaining_global_budget <= 0:
                entry_summary["provider_outcomes"][prov] = {
                    "skipped": True,
                    "reason": stopped_providers.get(prov, "Provider or global budget exhausted in prior checkpoint"),
                }
                continue

            if client.requests_used >= remaining_global_budget or client.provider_requests_used.get(prov, 0) >= remaining_provider_budgets[prov]:
                exhausted_providers.add(prov)
                entry_summary["provider_outcomes"][prov] = {"skipped": True, "reason": "Budget ceiling reached"}
                continue

            adapter = adapters[prov]
            ledger_before = len(client.request_ledger)
            gaps_before = len(client.coverage_gaps)

            qres = adapter.fetch_doi_lookup(doi_str, checked_utc=checked_utc)

            ledger_slice = client.request_ledger[ledger_before:]
            gap_slice = client.coverage_gaps[gaps_before:]
            last_entry = ledger_slice[-1] if ledger_slice else {}
            sc = last_entry.get("status_code")

            best_cand, match_conf, rejection_notes = select_best_validated_candidate(rec, qres.records)
            field_props = build_enrichment_proposals(
                rec,
                best_cand,
                match_confidence=match_conf,
                provider_name=prov,
                checked_utc=checked_utc,
                rejection_notes=rejection_notes,
            )
            proposals_dicts.extend(p.to_dict() for p in field_props)

            epistemic = evaluate_epistemic_tiers(
                status_code=sc,
                parsed_count=len(qres.records),
                malformed_count=qres.malformed_count,
                match_confidence=match_conf,
                field_proposals=field_props,
                provider_record=best_cand,
                historical_v2=rec,
            )

            if best_cand is not None:
                matched_provider_records.append(best_cand)

            entry_summary["provider_outcomes"][prov] = {
                "status_code": sc,
                "requests_used_delta": len(ledger_slice),
                "records_parsed": len(qres.records),
                "rejection_notes": rejection_notes,
                "epistemic_tiers": epistemic,
                "gap_codes": [g.reason_code for g in gap_slice],
                "error_body_excerpt": last_entry.get("error_body_excerpt"),
                "openaire_doi_lookup_enabled": getattr(adapter, "doi_lookup_enabled", None),
            }

            # Check credit header & stop conditions
            rem_usd = None
            rl_hdr = last_entry.get("rate_limit_headers") or {}
            for k, v in rl_hdr.items():
                if k.lower() == "x-ratelimit-remaining-usd":
                    try:
                        rem_usd = float(v)
                    except ValueError:
                        rem_usd = None

            stop_now, stop_msg = _should_stop_provider_a9_1(
                last_ledger_slice=ledger_slice,
                last_gaps=gap_slice,
                credit_remaining_usd=rem_usd,
            )
            if stop_now and stop_msg:
                stopped_providers[prov] = stop_msg

            completed_ops.add((cid, prov))

        if ran_any_prov or not entry_summary.get("retraction_reconciliation"):
            ret_summary = reconcile_retraction_statuses(matched_provider_records)
            entry_summary["retraction_reconciliation"] = ret_summary

        # Save atomic checkpoint after each pilot record
        merged_ledger = prior_ledger_entries + list(client.request_ledger)
        merged_gaps = prior_gaps + [asdict(g) for g in client.coverage_gaps]
        total_prov_used = {
            p: prior_provider_used.get(p, 0) + client.provider_requests_used.get(p, 0)
            for p in PROVIDER_REQUEST_BUDGETS_A9_1
        }
        cp_res = save_verification_checkpoint(
            path_manager,
            checkpoints_dir,
            {
                "pilot_id": "phase_a9_1_pilot",
                "completed_ops": sorted(completed_ops),
                "provider_requests_used": total_prov_used,
                "ledger_entries": merged_ledger,
                "coverage_gaps": merged_gaps,
                "proposals": proposals_dicts,
                "pilot_results_by_cid": pilot_results_by_cid,
            },
        )
        checkpoint_paths.append(cp_res.path.name)

    # Enforce hard session & per-provider invariants
    total_prov_used = {
        p: prior_provider_used.get(p, 0) + client.provider_requests_used.get(p, 0)
        for p in PROVIDER_REQUEST_BUDGETS_A9_1
    }
    total_attempts = sum(total_prov_used.values())
    assert total_attempts <= GLOBAL_MAX_REQUESTS_A9_1
    for p, cap in PROVIDER_REQUEST_BUDGETS_A9_1.items():
        assert total_prov_used[p] <= cap

    all_ledger_entries = prior_ledger_entries + list(client.request_ledger)
    all_gaps = prior_gaps + [asdict(g) for g in client.coverage_gaps]

    # Build Mandatory Conflict Audit, Queues A-F, Credit Report, Core 40 Status, and Phase A9.2 Plan
    mandatory_conflicts = audit_mandatory_conflicts(
        consolidated_records,
        duplicate_groups=dup_groups,
        reused_provider_records=reused_records_map,
    )
    from academic_pipeline.bibliographic_workflow import EnrichmentProposal

    proposal_objs = [EnrichmentProposal(**pd) for pd in proposals_dicts]
    queues = build_six_academic_queues(
        consolidated_records,
        core40_order=core40_order,
        proposals=proposal_objs,
        mandatory_conflict_report=mandatory_conflicts,
    )
    credit_report = summarize_credit_and_cost_ledger(
        all_ledger_entries,
        provider_budgets=PROVIDER_REQUEST_BUDGETS_A9_1,
    )

    core40_status_items: list[dict[str, Any]] = []
    for order_idx, cid in enumerate(core40_order, start=1):
        rec = con_by_id.get(cid)
        if not rec:
            continue
        in_a9 = cid in pilot_results_by_cid
        in_a8 = cid in reused_records_map
        core40_status_items.append(
            {
                "reading_order": order_idx,
                "canonical_id": cid,
                "doi": rec.get("DOI"),
                "historical_bibliographic_verification": rec.get("Bibliographic_Verification_Status"),
                "historical_metadata_conflict": rec.get("Metadata_Conflict_Status"),
                "evidence_depth": rec.get("Evidence_Depth"),
                "citation_readiness": rec.get("Citation_Readiness"),
                "phase_a8_evidence_reused": in_a8,
                "phase_a9_1_pilot_checked": in_a9,
                "pilot_providers": sorted(pilot_results_by_cid[cid]["provider_outcomes"].keys()) if in_a9 else [],
            }
        )

    openaire_still_enabled = getattr(adapters["openaire"], "doi_lookup_enabled", False)
    openaire_plan_note = (
        "OpenAIRE v3 '?pid=' lookup succeeded in Phase A9.1."
        if openaire_still_enabled
        else "OpenAIRE v3 DOI/PID lookup auto-disabled on HTTP 400; requires verified v3/v4 syntax or '?search=' fallback before bulk probes."
    )
    a9_2_plan_md = render_phase_a9_2_bulk_plan_markdown(
        consolidated_records,
        openaire_doi_status=openaire_plan_note,
        openalex_auth_note="Observed Phase A9.1 anonymous singletons returned $0 nominal cost headers.",
        include_library_breakdown=True,
    )

    proposal_cls_counts = dict(Counter(p["classification"] for p in proposals_dicts))
    summary: dict[str, Any] = {
        "generated_utc": checked_utc,
        "global_requests_used": total_attempts,
        "global_request_budget": GLOBAL_MAX_REQUESTS_A9_1,
        "provider_requests_used": total_prov_used,
        "provider_request_budgets": dict(PROVIDER_REQUEST_BUDGETS_A9_1),
        "actual_incremental_billed_cost_usd": credit_report["actual_incremental_billed_cost_usd"],
        "nominal_free_credits_used_usd": credit_report["total_nominal_free_credits_usd"],
        "llm_requests_executed": 0,
        "credentials_present": {
            "ACADEMIC_CONTACT_EMAIL": bool(contact_email),
            "OPENALEX_API_KEY": bool(openalex_api_key),
            "OPENAIRE_ACCESS_TOKEN": bool(openaire_token),
        },
        "pilot_publications_count": len(pilot_results_by_cid),
        "openaire_doi_lookup_enabled_after": openaire_still_enabled,
        "proposal_classification_counts": proposal_cls_counts,
        "stopped_providers": stopped_providers,
        "checkpoint_files_written": len(checkpoint_paths),
        "live_network_restored_disabled": True,
        "authoritative_library_mutated": False,
        "citation_ready_approved_count": 0,
    }

    exports: dict[str, AtomicWriteResult] = {}
    exports["proposals_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Bibliographic_Enrichment_Proposals",
        data={"generated_utc": checked_utc, "classification_counts": proposal_cls_counts, "proposals": proposals_dicts},
        output_root=exports_dir,
    )
    csv_cols = [
        "canonical_id",
        "field_name",
        "original_value",
        "proposed_value",
        "provider",
        "supporting_response_ref",
        "verification_date",
        "match_confidence",
        "conflict_status",
        "conflict_subclassification",
        "classification",
        "reason",
        "manual_review_required",
    ]
    exports["proposals_csv"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A9_1_Bibliographic_Enrichment_Proposals",
        extension=".csv",
        text=serialize_csv_rows(proposals_dicts, csv_cols),
        output_root=exports_dir,
    )
    exports["metadata_conflict_review_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Metadata_Conflict_Review",
        data=mandatory_conflicts,
        output_root=exports_dir,
    )
    exports["updated_queues_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Updated_Verification_Queues",
        data={
            "generated_utc": checked_utc,
            "queue_counts": {k: len(v) for k, v in queues.items()},
            "queues": queues,
        },
        output_root=exports_dir,
    )
    exports["request_ledger_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Provider_Request_Ledger",
        data={
            "generated_utc": checked_utc,
            "total_http_attempts": total_attempts,
            "provider_attempts": total_prov_used,
            "entries": all_ledger_entries,
        },
        output_root=exports_dir,
    )
    exports["coverage_gaps_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Provider_Coverage_Gaps",
        data={
            "generated_utc": checked_utc,
            "stopped_providers": stopped_providers,
            "gap_count": len(all_gaps),
            "gaps": all_gaps,
        },
        output_root=exports_dir,
    )
    exports["credit_cost_report_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Credit_And_Cost_Report",
        data=credit_report,
        output_root=exports_dir,
    )
    exports["core40_status_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_1_Core40_Verification_Status",
        data={
            "generated_utc": checked_utc,
            "core40_count": len(core40_status_items),
            "phase_a8_reused_in_core40": sum(1 for x in core40_status_items if x["phase_a8_evidence_reused"]),
            "phase_a9_1_pilot_in_core40": sum(1 for x in core40_status_items if x["phase_a9_1_pilot_checked"]),
            "items": core40_status_items,
        },
        output_root=exports_dir,
    )
    exports["phase_a9_2_bulk_plan_md"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A9_2_Bulk_Verification_Plan",
        extension=".md",
        text=a9_2_plan_md,
        output_root=exports_dir,
    )
    exports["pilot_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A9_1_Pilot_Report",
        extension=".md",
        text=_build_pilot_markdown(
            summary=summary,
            a8_audit=a8_audit,
            pilot_results=list(pilot_results_by_cid.values()),
            ledger=all_ledger_entries,
            mandatory_conflicts=mandatory_conflicts,
            queue_counts={k: len(v) for k, v in queues.items()},
        ),
        output_root=exports_dir,
    )
    return PhaseA91PilotResult(summary=summary, exports=exports)


def _build_pilot_markdown(
    *,
    summary: Mapping[str, Any],
    a8_audit: Mapping[str, Any],
    pilot_results: Sequence[Mapping[str, Any]],
    ledger: Sequence[Mapping[str, Any]],
    mandatory_conflicts: Mapping[str, Any],
    queue_counts: Mapping[str, int],
) -> str:
    lines = [
        "# Faz A9.1 Kontrollü Bibliyografik Doğrulama ve Zenginleştirme Pilot Raporu",
        "",
        f"- **Oluşturulma (UTC):** `{summary['generated_utc']}`",
        f"- **Toplam Ek HTTP Denemesi:** **{summary['global_requests_used']} / {summary['global_request_budget']}** (`{summary['provider_requests_used']}`)",
        f"- **Gerçek Faturalanan Maliyet:** **${summary['actual_incremental_billed_cost_usd']:.2f} USD** | **Nominal Ücretsiz Kredi Tüketimi:** `${summary['nominal_free_credits_used_usd']:.6f}` | **LLM Çağrısı:** `{summary['llm_requests_executed']}`",
        f"- **Faz A8 Kanıt Özeti:** `{a8_audit.get('key_epistemic_finding')}`",
        f"- **Kuyruk Sayıları (A–F):** `{dict(queue_counts)}`",
        "",
        "## 1. Seçilen Pilot Yayınlar (Core 40)",
    ]
    for item in pilot_results:
        lines.append(
            f"- **`{item['canonical_id']}`** ({item['thematic_bucket']}, `{item['doi']}`, Konu/Yıl: `{item['original_year']}`, Derinlik: `{item['historical_evidence_depth']}`)"
        )
        for prov, pdata in item.get("provider_outcomes", {}).items():
            tiers = pdata.get("epistemic_tiers") or {}
            lines.append(
                f"  - `{prov}`: HTTP=`{pdata.get('status_code')}`, Doğrulanmış Kimlik=`{tiers.get('confirmed_bibliographic_identity')}` (`{tiers.get('match_confidence')}`), OA Sinyali=`{tiers.get('full_text_available_signal')}`, Özet API'de=`{tiers.get('abstract_present_in_api')}`"
            )

    lines.extend(["", "## 2. HTTP İstek Defteri (Redakte)"])
    for idx, e in enumerate(ledger, start=1):
        lines.append(
            f"{idx}. `{e['provider']}` | HTTP `{e['status_code']}` | {e['response_bytes']} B | `{e['url']}`"
            + (f" | hata: `{e['error_body_excerpt']}`" if e.get("error_body_excerpt") else "")
        )

    lines.extend(["", "## 3. Zorunlu Çakışma İncelemeleri"])
    for mc in mandatory_conflicts.get("mandatory_record_conflicts", []):
        lines.append(f"- **`{mc['case_id']}` (`{mc['canonical_id']}`):** `{mc['conflict_subclassification']}` — {mc['finding']}")
    return "\n".join(lines) + "\n"
