"""Phase A9.2 controlled bulk bibliographic verification runner (disabled by default; <=400 HTTP attempts)."""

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
from academic_pipeline.backup_integrity import compute_sha256
from academic_pipeline.bibliographic_workflow import (
    audit_mandatory_conflicts,
    build_enrichment_proposals,
    build_six_academic_queues,
    evaluate_epistemic_tiers,
    select_best_validated_candidate,
    summarize_credit_and_cost_ledger,
)
from academic_pipeline.bulk_enrichment import (
    _has_persistent_field,
    _is_valid_doi,
    assign_bulk_verification_batches,
    build_reversible_preview_dataset,
    build_zotero_correction_recommendations,
    reconcile_prior_verification_evidence,
)
from academic_pipeline.config import is_placeholder_value, load_config
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ReliableHttpClient,
)
from academic_pipeline.identifiers import normalize_doi
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_2_workbooks import (
    export_all_phase_a9_2_workbooks,
    read_existing_reading_notes_readonly,
)
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderRecord,
)
from academic_pipeline.verification import MatchConfidence, reconcile_retraction_statuses
from live_acceptance.stdlib_https_transport import APPROVED_LIVE_HOSTS, StdlibHttpsTransport

PROVIDER_REQUEST_BUDGETS_A9_2: dict[str, int] = {
    "crossref": 150,
    "openalex": 150,
    "openaire": 50,
    "doaj": 50,
}
GLOBAL_MAX_REQUESTS_A9_2: int = 400
CHECKPOINT_INTERVAL_A9_2: int = 10


@dataclass(frozen=True)
class PhaseA92BulkResult:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _read_core40_order(core40_xlsx_path: Path | None, consolidated_records: Sequence[Mapping[str, Any]]) -> list[str]:
    if core40_xlsx_path and core40_xlsx_path.exists():
        wb = openpyxl.load_workbook(core40_xlsx_path, read_only=True, data_only=True)
        try:
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            if rows and "Canonical_ID" in rows[0]:
                cid_i = list(rows[0]).index("Canonical_ID")
                return [str(r[cid_i]) for r in rows[1:] if len(r) > cid_i and r[cid_i]]
        finally:
            wb.close()
    return [str(r["Canonical_ID"]) for r in consolidated_records if r.get("Reading_Priority") == "P1_Critical"][:40]


def _load_latest_a9_2_checkpoint(checkpoints_dir: Path) -> dict[str, Any] | None:
    if not checkpoints_dir.exists():
        return None
    files = sorted(checkpoints_dir.glob("Phase_A9_2_Checkpoint_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def _save_a9_2_checkpoint(path_manager: SafePathManager, checkpoints_dir: Path, state: Mapping[str, Any]) -> AtomicWriteResult:
    payload = dict(state)
    payload["saved_utc"] = datetime.now(timezone.utc).isoformat()
    return export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Checkpoint",
        data=payload,
        output_root=checkpoints_dir,
    )


def _should_isolate_provider(
    *,
    last_ledger_slice: Sequence[Mapping[str, Any]],
    last_gaps: Sequence[Any],
    consecutive_429_5xx: int,
    parse_errors_so_far: int,
    openalex_remaining_usd: float | None,
) -> tuple[bool, str | None, int]:
    for entry in last_ledger_slice:
        sc = entry.get("status_code")
        err = entry.get("error_type")
        if err is not None:
            return True, f"Transport error ({err})", consecutive_429_5xx
        if sc in (401, 402, 403, 451):
            return True, f"HTTP {sc} auth/payment/access gate encountered; isolated immediately", consecutive_429_5xx
        if sc == 429 or (isinstance(sc, int) and 500 <= sc < 600):
            consecutive_429_5xx += 1
            if consecutive_429_5xx >= 2:
                return True, f"Two consecutive HTTP {sc} responses; isolated safely", consecutive_429_5xx
        else:
            consecutive_429_5xx = 0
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
            return True, f"Safety gate ({g.reason_code}): {g.detail}", consecutive_429_5xx
    if parse_errors_so_far >= 3:
        return True, f"Repeated schema/parse errors ({parse_errors_so_far} >= 3)", consecutive_429_5xx
    if openalex_remaining_usd is not None and openalex_remaining_usd <= 0.0:
        return True, "OpenAlex free daily credit balance exhausted (<= $0.00)", consecutive_429_5xx
    return False, None, consecutive_429_5xx


def run_phase_a9_2_bulk_verification(
    *,
    repo_root: Path,
    consolidated_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    checkpoints_dir: Path,
    core40_xlsx_path: Path | None = None,
    core40_order_override: Sequence[str] | None = None,
    reading_progress_xlsx_path: Path | None = None,
    zotero_ris_path: Path | None = None,
    duplicate_queue_json_path: Path | None = None,
    phase_a8_comparison_path: Path | None = None,
    phase_a8_snapshots_path: Path | None = None,
    phase_a9_1_proposals_path: Path | None = None,
    phase_a9_1_core40_path: Path | None = None,
    allow_live_network: bool = False,
    resume_from_checkpoint: bool = True,
    max_records_this_run: int | None = None,
    finalize_outputs: bool = True,
    transport_override: Callable[[HttpRequest], HttpRawResponse] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> PhaseA92BulkResult:
    """Execute controlled bulk bibliographic verification within cumulative <=400 HTTP limits."""
    if not allow_live_network:
        raise LiveNetworkDisabledError(
            "Phase A9.2 bulk verification requires explicit allow_live_network=True; offline default preserved."
        )

    config_path = path_manager.resolve_readonly_input(repo_root / "config" / "pipeline.example.json", base_root=repo_root)
    env_path = repo_root / ".env" if (repo_root / ".env").exists() else repo_root / ".env.example"
    cfg = load_config(config_path, env_path=env_path, workspace_root=repo_root)

    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    auth_sha256 = compute_sha256(con_in)
    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))

    core40_order = (
        list(core40_order_override)
        if core40_order_override is not None
        else _read_core40_order(core40_xlsx_path, consolidated_records)
    )
    core40_set = set(core40_order)

    dup_groups: list[dict[str, Any]] = []
    if duplicate_queue_json_path and duplicate_queue_json_path.exists():
        dup_in = path_manager.resolve_readonly_input(duplicate_queue_json_path, base_root=duplicate_queue_json_path.parent)
        dup_groups = list(json.loads(dup_in.read_text(encoding="utf-8")).get("groups", []))

    prior = reconcile_prior_verification_evidence(
        consolidated_records=consolidated_records,
        core40_ids=core40_order,
        phase_a8_comparison_path=phase_a8_comparison_path,
        phase_a8_snapshots_path=phase_a8_snapshots_path,
        phase_a9_1_proposals_path=phase_a9_1_proposals_path,
        phase_a9_1_core40_path=phase_a9_1_core40_path,
    )
    reconciliation_summary = prior["reconciliation_summary"]
    prior_verified_providers = dict(prior["prior_verified_providers_by_cid"])
    prior_verified_cids = set(prior_verified_providers.keys())
    reused_by_cid_prov: dict[tuple[str, str], ProviderRecord] = dict(prior["reused_records_by_cid_provider"])
    prior_proposals = list(prior["prior_proposals"])

    batch_info = assign_bulk_verification_batches(
        consolidated_records,
        core40_ids=core40_order,
        prior_verified_cids=prior_verified_cids,
    )
    batches = batch_info["batches"]
    record_to_batch = batch_info["record_to_batch"]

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

    # Restore cumulative checkpoint state (NEVER reset budgets on resume!)
    cp = _load_latest_a9_2_checkpoint(checkpoints_dir) if resume_from_checkpoint else None
    processed_cids: list[str] = []
    completed_ops: set[tuple[str, str]] = set()
    prior_ledger: list[dict[str, Any]] = []
    prior_gaps: list[dict[str, Any]] = []
    a92_proposals: list[dict[str, Any]] = []
    oa_signals_by_cid: dict[str, dict[str, Any]] = {}
    verified_providers_a92: dict[str, list[str]] = {}
    prior_prov_used: dict[str, int] = {p: 0 for p in PROVIDER_REQUEST_BUDGETS_A9_2}
    stopped_providers: dict[str, str] = {}
    deferred_records: list[dict[str, Any]] = []

    if cp and cp.get("phase_id") == "phase_a9_2_bulk":
        processed_cids = list(cp.get("processed_cids") or [])
        completed_ops = {(str(x[0]), str(x[1])) for x in cp.get("completed_ops", [])}
        prior_ledger = list(cp.get("ledger_entries") or [])
        prior_gaps = list(cp.get("coverage_gaps") or [])
        a92_proposals = list(cp.get("proposals") or [])
        oa_signals_by_cid = dict(cp.get("oa_signals_by_cid") or {})
        verified_providers_a92 = {k: list(v) for k, v in (cp.get("verified_providers_a92") or {}).items()}
        prior_prov_used = {
            p: int((cp.get("provider_requests_used") or {}).get(p, 0)) for p in PROVIDER_REQUEST_BUDGETS_A9_2
        }
        stopped_providers = dict(cp.get("stopped_providers") or {})
        deferred_records = list(cp.get("deferred_records") or [])

    processed_set = set(processed_cids)
    # Seed OA signals from Phase A8 reused records
    for (cid, _prov), pr in reused_by_cid_prov.items():
        if pr.is_oa or pr.oa_url or pr.abstract_text:
            sig = oa_signals_by_cid.setdefault(cid, {"is_oa": False, "oa_url": None, "oa_status": None, "abstract_present": False})
            sig["is_oa"] = bool(sig["is_oa"] or pr.is_oa)
            sig["oa_url"] = sig["oa_url"] or pr.oa_url
            sig["oa_status"] = sig["oa_status"] or pr.oa_status
            sig["abstract_present"] = bool(sig["abstract_present"] or pr.abstract_text)

    remaining_prov_caps = {
        p: max(0, cap - prior_prov_used.get(p, 0)) for p, cap in PROVIDER_REQUEST_BUDGETS_A9_2.items()
    }
    remaining_global_cap = max(0, GLOBAL_MAX_REQUESTS_A9_2 - sum(prior_prov_used.values()))

    # Keep anonymous OpenAIRE safely below 60 req/hr unauthenticated burst cap if no token present
    openaire_effective_cap = remaining_prov_caps["openaire"] if openaire_token else min(remaining_prov_caps["openaire"], max(0, 48 - prior_prov_used.get("openaire", 0)))

    active_caps = {p: c for p, c in remaining_prov_caps.items() if c > 0}
    policy = HttpPolicy(
        timeout_seconds=10.0,
        max_response_bytes=5 * 1024 * 1024,
        max_retries=1,
        base_backoff_seconds=1.0,
        max_retry_after_seconds=30.0,
        provider_min_interval_seconds={"crossref": 0.20, "openalex": 0.15, "openaire": 0.60, "doaj": 0.60},
        allowed_hosts=APPROVED_LIVE_HOSTS,
        max_requests_per_session=max(1, remaining_global_cap),
        provider_max_requests=active_caps or {"crossref": 1},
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
    consec_429_5xx = {p: 0 for p in PROVIDER_REQUEST_BUDGETS_A9_2}
    parse_err_cnt = {p: 0 for p in PROVIDER_REQUEST_BUDGETS_A9_2}
    checkpoints_written = 0

    def _can_call(prov: str) -> bool:
        if prov in stopped_providers:
            return False
        if (prior_prov_used.get(prov, 0) + client.provider_requests_used.get(prov, 0)) >= PROVIDER_REQUEST_BUDGETS_A9_2[prov]:
            return False
        if prov == "openaire" and (prior_prov_used.get("openaire", 0) + client.provider_requests_used.get("openaire", 0)) >= (prior_prov_used.get("openaire", 0) + openaire_effective_cap):
            return False
        if (sum(prior_prov_used.values()) + client.requests_used) >= GLOBAL_MAX_REQUESTS_A9_2:
            return False
        return True

    def _run_provider_lookup(prov: str, ident: str, rec: Mapping[str, Any]) -> tuple[ProviderRecord | None, int | None, bool]:
        cid = str(rec["Canonical_ID"])
        if (cid, prov) in completed_ops:
            return None, None, False
        if not _can_call(prov):
            deferred_records.append(
                {
                    "canonical_id": cid,
                    "provider": prov,
                    "identifier": ident,
                    "reason": stopped_providers.get(prov, "Provider or session HTTP budget reached"),
                }
            )
            return None, None, False

        adapter = adapters[prov]
        l_before = len(client.request_ledger)
        g_before = len(client.coverage_gaps)
        qres = adapter.fetch_doi_lookup(ident, checked_utc=checked_utc)
        l_slice = client.request_ledger[l_before:]
        g_slice = client.coverage_gaps[g_before:]
        parse_err_cnt[prov] += qres.malformed_count
        last_e = l_slice[-1] if l_slice else {}
        sc = last_e.get("status_code")

        best_cand, match_conf, rej_notes = select_best_validated_candidate(rec, qres.records)
        props = build_enrichment_proposals(
            rec,
            best_cand,
            match_confidence=match_conf,
            provider_name=prov,
            checked_utc=checked_utc,
            rejection_notes=rej_notes,
        )
        a92_proposals.extend(p.to_dict() for p in props)

        _ = evaluate_epistemic_tiers(
            status_code=sc,
            parsed_count=len(qres.records),
            malformed_count=qres.malformed_count,
            match_confidence=match_conf,
            field_proposals=props,
            provider_record=best_cand,
            historical_v2=rec,
        )

        if best_cand is not None and match_conf.value in {"exact_doi", "verified_persistent_id"}:
            verified_providers_a92.setdefault(cid, [])
            if prov not in verified_providers_a92[cid]:
                verified_providers_a92[cid].append(prov)
            if best_cand.is_oa or best_cand.oa_url or best_cand.abstract_text:
                sig = oa_signals_by_cid.setdefault(cid, {"is_oa": False, "oa_url": None, "oa_status": None, "abstract_present": False})
                sig["is_oa"] = bool(sig["is_oa"] or best_cand.is_oa)
                sig["oa_url"] = sig["oa_url"] or best_cand.oa_url
                sig["oa_status"] = sig["oa_status"] or best_cand.oa_status
                sig["abstract_present"] = bool(sig["abstract_present"] or best_cand.abstract_text)

        rem_usd = None
        if prov == "openalex":
            for k, v in (last_e.get("rate_limit_headers") or {}).items():
                if k.lower() == "x-ratelimit-remaining-usd":
                    try:
                        rem_usd = float(v)
                    except ValueError:
                        rem_usd = None

        stop_now, stop_msg, consec_429_5xx[prov] = _should_isolate_provider(
            last_ledger_slice=l_slice,
            last_gaps=g_slice,
            consecutive_429_5xx=consec_429_5xx[prov],
            parse_errors_so_far=parse_err_cnt[prov],
            openalex_remaining_usd=rem_usd,
        )
        if stop_now and stop_msg:
            stopped_providers[prov] = stop_msg

        completed_ops.add((cid, prov))
        return best_cand, sc, True

    def _save_cp() -> None:
        nonlocal checkpoints_written
        total_prov = {
            p: prior_prov_used.get(p, 0) + client.provider_requests_used.get(p, 0)
            for p in PROVIDER_REQUEST_BUDGETS_A9_2
        }
        _save_a9_2_checkpoint(
            path_manager,
            checkpoints_dir,
            {
                "phase_id": "phase_a9_2_bulk",
                "processed_cids": processed_cids,
                "completed_ops": sorted(completed_ops),
                "provider_requests_used": total_prov,
                "ledger_entries": prior_ledger + list(client.request_ledger),
                "coverage_gaps": prior_gaps + [asdict(g) for g in client.coverage_gaps],
                "proposals": a92_proposals,
                "oa_signals_by_cid": oa_signals_by_cid,
                "verified_providers_a92": verified_providers_a92,
                "stopped_providers": stopped_providers,
                "deferred_records": deferred_records,
            },
        )
        checkpoints_written += 1

    # Ordered queue across Batches 1 -> 2 -> 3 -> 4 (skipping already-checked records!)
    ordered_queue: list[tuple[str, Mapping[str, Any]]] = []
    for bname in (
        "batch_1_core_and_critical",
        "batch_2_doi_journal_articles",
        "batch_3_books_chapters_pids",
        "batch_4_no_pid_institutional",
    ):
        for rec in batches[bname]:
            cid = str(rec["Canonical_ID"])
            if cid in prior_verified_cids or cid in processed_set:
                continue
            ordered_queue.append((bname, rec))

    records_this_run = 0
    for bname, rec in ordered_queue:
        if max_records_this_run is not None and records_this_run >= max_records_this_run:
            break

        cid = str(rec["Canonical_ID"])
        raw_doi = str(rec.get("DOI") or "").strip()
        raw_handle = str(rec.get("Handle") or "").strip()
        ptype_l = str(rec.get("Publication_Type") or "").strip().lower()
        has_doi = _is_valid_doi(raw_doi)
        has_handle = _has_persistent_field(raw_handle)
        norm_doi = normalize_doi(raw_doi).normalized if has_doi else None

        if norm_doi:
            # 1. Crossref & OpenAlex exact DOI lookups
            _, cr_sc, _ = _run_provider_lookup("crossref", norm_doi, rec)
            oa_cand, _, _ = _run_provider_lookup("openalex", norm_doi, rec)

            # 2. OpenAIRE pid= fallback on Crossref 404 or Core 40 priority
            if (cr_sc == 404 or cid in core40_set) and _can_call("openaire"):
                _run_provider_lookup("openaire", norm_doi, rec)

            # 3. DOAJ exact DOI lookup when OA signal or open-access journal indicator present
            oa_hint = bool(oa_cand and oa_cand.is_oa) or (
                str(rec.get("Access_Status") or "").strip().lower().startswith("open access") and "article" in ptype_l
            )
            if oa_hint and bname in {"batch_1_core_and_critical", "batch_2_doi_journal_articles"} and _can_call("doaj"):
                _run_provider_lookup("doaj", norm_doi, rec)

        elif has_handle:
            # 4. Handle repository lookup via OpenAIRE pid=
            _run_provider_lookup("openaire", raw_handle, rec)
        else:
            # 5. No DOI/Handle -> defer cleanly without unanchored keyword spend
            deferred_records.append(
                {
                    "canonical_id": cid,
                    "batch": bname,
                    "reason": "no_doi_or_handle_requires_manual_bibliographic_or_repository_verification",
                }
            )

        processed_cids.append(cid)
        processed_set.add(cid)
        records_this_run += 1
        if records_this_run % CHECKPOINT_INTERVAL_A9_2 == 0:
            _save_cp()

    # Final checkpoint for this run
    _save_cp()

    total_prov_used = {
        p: prior_prov_used.get(p, 0) + client.provider_requests_used.get(p, 0)
        for p in PROVIDER_REQUEST_BUDGETS_A9_2
    }
    total_attempts = sum(total_prov_used.values())
    assert total_attempts <= GLOBAL_MAX_REQUESTS_A9_2
    for p, cap in PROVIDER_REQUEST_BUDGETS_A9_2.items():
        assert total_prov_used[p] <= cap

    all_ledger = prior_ledger + list(client.request_ledger)
    all_gaps = prior_gaps + [asdict(g) for g in client.coverage_gaps]

    if not finalize_outputs:
        credit_preview = summarize_credit_and_cost_ledger(all_ledger, provider_budgets=PROVIDER_REQUEST_BUDGETS_A9_2)
        summary_stage = {
            "generated_utc": checked_utc,
            "finalized": False,
            "records_processed_this_run": records_this_run,
            "total_processed_in_a9_2": len(processed_cids),
            "remaining_in_queue": max(0, len(ordered_queue) - records_this_run),
            "global_requests_used": total_attempts,
            "provider_requests_used": total_prov_used,
            "actual_incremental_billed_cost_usd": credit_preview["actual_incremental_billed_cost_usd"],
            "nominal_free_credits_used_usd": credit_preview["total_nominal_free_credits_usd"],
            "stopped_providers": stopped_providers,
            "checkpoints_written_this_run": checkpoints_written,
            "live_network_restored_disabled": True,
        }
        return PhaseA92BulkResult(summary=summary_stage, exports={})

    # Combine all verified providers & proposals (A8/A9.1 reused + A9.2 new)
    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}
    covered_prior_pairs = {(str(p.get("canonical_id")), str(p.get("provider"))) for p in prior_proposals}
    reused_a8_proposals: list[dict[str, Any]] = []
    for (cid, prov), pr in sorted(reused_by_cid_prov.items()):
        if (cid, prov) in covered_prior_pairs or cid not in con_by_id:
            continue
        props = build_enrichment_proposals(
            con_by_id[cid],
            pr,
            match_confidence=MatchConfidence.EXACT_DOI,
            provider_name=prov,
            checked_utc=pr.checked_utc or checked_utc,
        )
        reused_a8_proposals.extend(p.to_dict() for p in props)

    merged_verified_providers: dict[str, list[str]] = {}
    for cid in {r["Canonical_ID"] for r in consolidated_records}:
        provs = set(prior_verified_providers.get(cid, ())) | set(verified_providers_a92.get(cid, ()))
        if provs:
            merged_verified_providers[cid] = sorted(provs)

    all_proposals = prior_proposals + reused_a8_proposals + a92_proposals
    preview_bundle = build_reversible_preview_dataset(
        consolidated_records,
        all_proposals=all_proposals,
        prior_verified_providers_by_cid=merged_verified_providers,
        coverage_gaps=all_gaps,
        oa_signals_by_cid=oa_signals_by_cid,
        authoritative_library_sha256=auth_sha256,
    )
    preview_records = preview_bundle["preview_records"]
    manifest_doc = preview_bundle["reversible_change_manifest"]
    unresolved_conflict_rows = preview_bundle["unresolved_conflict_rows"]

    mandatory_conflicts = audit_mandatory_conflicts(
        consolidated_records,
        duplicate_groups=dup_groups,
    )
    queues = build_six_academic_queues(
        consolidated_records,
        core40_order=core40_order,
        mandatory_conflict_report=mandatory_conflicts,
    )
    credit_report = summarize_credit_and_cost_ledger(all_ledger, provider_budgets=PROVIDER_REQUEST_BUDGETS_A9_2)

    if zotero_ris_path and zotero_ris_path.exists():
        zot_in = path_manager.resolve_readonly_input(zotero_ris_path, base_root=zotero_ris_path.parent)
        zotero_recs = build_zotero_correction_recommendations(
            zot_in,
            consolidated_records=consolidated_records,
            preview_records=preview_records,
            enrichment_manifest_entries=manifest_doc["entries"],
            unresolved_conflict_rows=unresolved_conflict_rows,
            duplicate_groups=dup_groups,
        )
    else:
        zotero_recs = {
            "generated_utc": checked_utc,
            "zotero_inventory_filename": "not_supplied",
            "total_live_zotero_records": 0,
            "records_requiring_selective_update_or_review": 0,
            "unmatched_live_zotero_records_count": 0,
            "unresolved_zotero_duplicate_groups_count": len(dup_groups),
            "bulk_ris_reimport_prohibited": True,
            "reconciliation_procedure": [],
            "recommendations": [],
            "unmatched_zotero_records": [],
            "duplicate_groups": dup_groups,
        }

    # Build Core 40 summary & batch completion summary
    core40_summary_items: list[dict[str, Any]] = []
    preview_by_cid = {str(r["Canonical_ID"]): r for r in preview_records}
    a8_core_set = set(reconciliation_summary.get("phase_a8_distinct_verified_core40") or [])
    a91_core_set = set(reconciliation_summary.get("phase_a9_1_distinct_core40") or [])
    for order_i, cid in enumerate(core40_order, start=1):
        pr = preview_by_cid.get(cid, {})
        core40_summary_items.append(
            {
                "reading_order": order_i,
                "canonical_id": cid,
                "doi": pr.get("DOI"),
                "verified_publication_identity": pr.get("Verified_Publication_Identity"),
                "verified_providers": pr.get("Verified_Providers"),
                "verified_in_phase_a8": cid in a8_core_set,
                "verified_in_phase_a9_1": cid in a91_core_set,
                "verified_in_phase_a9_2": cid in verified_providers_a92,
                "preview_enriched_fields": pr.get("Preview_Enriched_Fields"),
                "unresolved_conflict_count": pr.get("Unresolved_Conflict_Count"),
                "coverage_gaps": pr.get("Provider_Coverage_Gaps"),
                "evidence_depth": pr.get("Evidence_Depth"),
                "citation_readiness": pr.get("Citation_Readiness"),
            }
        )

    core40_confirmed = sum(
        1 for x in core40_summary_items if x["verified_publication_identity"] == "confirmed_persistent_id"
    )
    batch_completion = {
        "generated_utc": checked_utc,
        "authoritative_total_records": len(consolidated_records),
        "reconciled_prior_phases_count": len(prior_verified_cids),
        "processed_in_phase_a9_2_count": len(processed_cids),
        "records_with_new_api_calls_in_a9_2": sum(
            1 for cid in processed_cids if _is_valid_doi(preview_by_cid[cid].get("DOI")) or _has_persistent_field(preview_by_cid[cid].get("Handle"))
        ),
        "deferred_no_pid_count": len([d for d in deferred_records if "no_doi_or_handle" in d.get("reason", "")]),
        "batches": batch_info["summary"],
        "deferred_records": deferred_records,
    }

    full_text_queue = [
        {
            "canonical_id": r["Canonical_ID"],
            "in_core_40": str(r["Canonical_ID"]) in core40_set,
            "title": r.get("Title"),
            "access_status": r.get("Access_Status"),
            "evidence_depth": r.get("Evidence_Depth"),
            "full_text_availability_signal": r.get("Full_Text_Availability_Signal"),
            "oa_url_signal": r.get("OA_URL_Signal"),
            "doi": r.get("DOI"),
        }
        for r in preview_records
        if str(r.get("Evidence_Depth")) == "metadata_only"
    ]

    user_notes = read_existing_reading_notes_readonly(reading_progress_xlsx_path)

    # Export all 5 Excel workbooks + private JSON/MD reports
    exports: dict[str, AtomicWriteResult] = {}
    exports.update(
        export_all_phase_a9_2_workbooks(
            path_manager=path_manager,
            exports_dir=exports_dir,
            preview_records=preview_records,
            record_to_batch=record_to_batch,
            core40_order=core40_order,
            prior_verified_providers=merged_verified_providers,
            user_notes_by_cid=user_notes,
            phase_a8_cids=a8_core_set,
            phase_a9_1_cids=a91_core_set,
            manifest_entries=manifest_doc["entries"],
            manifest_summary=manifest_doc,
            unresolved_conflict_rows=unresolved_conflict_rows,
            mandatory_conflict_report=mandatory_conflicts,
            batch_summary=batch_info["summary"],
            credit_report=credit_report,
            reconciliation_summary=reconciliation_summary,
            zotero_summary=zotero_recs,
        )
    )

    exports["verified_literature_preview_json"] = export_timestamped_json(
        path_manager,
        prefix="Verified_Literature_Preview",
        data={"generated_utc": checked_utc, "authoritative_sha256": auth_sha256, "records": preview_records},
        output_root=exports_dir,
    )
    exports["reversible_change_manifest_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Reversible_Change_Manifest",
        data=manifest_doc,
        output_root=exports_dir,
    )
    exports["provider_request_ledger_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Provider_Request_Ledger",
        data={"generated_utc": checked_utc, "total_http_attempts": total_attempts, "provider_attempts": total_prov_used, "entries": all_ledger, "gaps": all_gaps},
        output_root=exports_dir,
    )
    exports["credit_cost_report_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Credit_And_Cost_Report",
        data=credit_report,
        output_root=exports_dir,
    )
    exports["batch_completion_summary_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Batch_Completion_Summary",
        data=batch_completion,
        output_root=exports_dir,
    )
    exports["updated_queues_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Updated_Verification_Queues",
        data={"generated_utc": checked_utc, "queue_counts": {k: len(v) for k, v in queues.items()}, "queues": queues},
        output_root=exports_dir,
    )
    exports["unresolved_conflicts_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Unresolved_Conflicts",
        data={"generated_utc": checked_utc, "unresolved_field_conflicts_count": len(unresolved_conflict_rows), "unresolved_field_conflicts": unresolved_conflict_rows, "mandatory_and_zotero": mandatory_conflicts},
        output_root=exports_dir,
    )
    exports["full_text_acquisition_queue_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Full_Text_Acquisition_Queue",
        data={"generated_utc": checked_utc, "count": len(full_text_queue), "items": full_text_queue},
        output_root=exports_dir,
    )
    exports["core40_summary_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Core40_Verification_Summary",
        data={
            "generated_utc": checked_utc,
            "reconciliation_summary": reconciliation_summary,
            "core40_confirmed_persistent_id_count": core40_confirmed,
            "core40_unverified_no_doi_count": len(core40_summary_items) - core40_confirmed,
            "items": core40_summary_items,
        },
        output_root=exports_dir,
    )
    exports["zotero_correction_recommendations_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A9_2_Zotero_Correction_Recommendations",
        data=zotero_recs,
        output_root=exports_dir,
    )

    id_dist = dict(Counter(str(r.get("Verified_Publication_Identity") or "") for r in preview_records))
    summary = {
        "generated_utc": checked_utc,
        "finalized": True,
        "total_records": len(consolidated_records),
        "reconciled_prior_phases": reconciliation_summary,
        "global_requests_used": total_attempts,
        "global_request_budget": GLOBAL_MAX_REQUESTS_A9_2,
        "provider_requests_used": total_prov_used,
        "provider_request_budgets": dict(PROVIDER_REQUEST_BUDGETS_A9_2),
        "actual_incremental_billed_cost_usd": credit_report["actual_incremental_billed_cost_usd"],
        "nominal_free_credits_used_usd": credit_report["total_nominal_free_credits_usd"],
        "llm_requests_executed": 0,
        "identity_distribution": id_dist,
        "core40_confirmed_persistent_id_count": core40_confirmed,
        "applied_in_preview_count": manifest_doc["applied_in_preview_count"],
        "pending_manual_decision_count": manifest_doc["pending_manual_decision_count"],
        "unresolved_field_conflicts_count": len(unresolved_conflict_rows),
        "coverage_gaps_count": len(all_gaps),
        "full_text_acquisition_queue_count": len(full_text_queue),
        "zotero_selective_update_count": zotero_recs["records_requiring_selective_update_or_review"],
        "stopped_providers": stopped_providers,
        "checkpoints_written_this_run": checkpoints_written,
        "authoritative_library_mutated": False,
        "citation_ready_approved_count": 0,
        "live_network_restored_disabled": True,
    }

    report_lines = [
        "# Faz A9.2 Kontrollü Toplu Bibliyografik Doğrulama ve Geri Döndürülebilir Zenginleştirme Raporu",
        "",
        f"- **Oluşturulma (UTC):** `{checked_utc}`",
        f"- **Toplam Kayıt:** **{len(consolidated_records)}** (`confirmed_persistent_id`: **{id_dist.get('confirmed_persistent_id', 0)}**, `historical_only_unverified`: **{id_dist.get('historical_only_unverified', 0)}**, `pending_provider_verification`: **{id_dist.get('pending_provider_verification', 0)}**)",
        f"- **Core 40 Doğrulama Kapsamı:** **{core40_confirmed} / {len(core40_order)}** (Önceki Faz A8+A9.1 tekil birleşimi: `{reconciliation_summary['union_distinct_core40_count']}`)",
        f"- **Toplam Faz A9.2 HTTP Denemesi:** **{total_attempts} / {GLOBAL_MAX_REQUESTS_A9_2}** (`{total_prov_used}`)",
        f"- **Gerçek Faturalanan Maliyet:** **${credit_report['actual_incremental_billed_cost_usd']:.2f} USD** | **OpenAlex Nominal Ücretsiz Kredi:** `${credit_report['total_nominal_free_credits_usd']:.6f}` | **LLM Çağrısı:** `0`",
        f"- **Ön İzlemede Uygulanan Güvenli Alan Zenginleştirmesi:** **{manifest_doc['applied_in_preview_count']}** | **Manuel Onay Bekleyen:** **{manifest_doc['pending_manual_decision_count']}** | **Çözülmemiş Çakışma Satırı:** **{len(unresolved_conflict_rows)}**",
        f"- **Zotero Seçici Güncelleme / İnceleme Önerisi:** **{zotero_recs['records_requiring_selective_update_or_review']}** (Toplu RIS üzerine yazma **YASAK**)",
    ]
    exports["bulk_verification_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A9_2_Bulk_Verification_Report",
        extension=".md",
        text="\n".join(report_lines) + "\n",
        output_root=exports_dir,
    )
    return PhaseA92BulkResult(summary=summary, exports=exports)
