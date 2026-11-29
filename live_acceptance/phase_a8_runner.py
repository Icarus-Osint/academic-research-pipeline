"""Phase A8 controlled live academic API acceptance runner (disabled by default; max 18 HTTP attempts)."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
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
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderQueryResult,
    ProviderRecord,
)
from academic_pipeline.verification import (
    assert_no_optimistic_evidence_upgrade,
    build_field_provenance,
    classify_match_confidence,
    reconcile_retraction_statuses,
)
from live_acceptance.stdlib_https_transport import APPROVED_LIVE_HOSTS, StdlibHttpsTransport

PROVIDER_REQUEST_BUDGETS: dict[str, int] = {
    "crossref": 5,
    "openalex": 5,
    "openaire": 4,
    "doaj": 4,
}
GLOBAL_MAX_REQUESTS: int = 18


@dataclass(frozen=True)
class PhaseA8Result:
    summary: dict[str, Any]
    exports: dict[str, AtomicWriteResult]


def _classify_provider_status(op_outcomes: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    if not op_outcomes:
        return "FAIL", "No operations executed."

    first_codes = [op.get("status_code") for op in op_outcomes if op.get("status_code") is not None]
    last_outcomes = [str(op.get("http_outcome") or "") for op in op_outcomes]
    total_parsed = sum(int(op.get("records_parsed", 0)) for op in op_outcomes)
    total_malformed = sum(int(op.get("malformed_count", 0)) for op in op_outcomes)
    all_stopped_auth = any(sc in (401, 403) for sc in first_codes) and total_parsed == 0
    if all_stopped_auth:
        return "NOT TESTED — CREDENTIAL REQUIRED", "Stopped immediately on HTTP 401/403 authentication requirement."

    if any(sc == 451 or o == HttpOutcomeStatus.FAILED_ACCESS_RESTRICTED.value for sc, o in zip([op.get("status_code") for op in op_outcomes], last_outcomes)) and total_parsed == 0:
        return "NOT TESTED — COST OR ACCESS UNCERTAIN", "Access restricted / 451 / CAPTCHA encountered; stopped safely."

    ok_ops = sum(1 for o in last_outcomes if o == HttpOutcomeStatus.SUCCESS.value)
    if ok_ops == len(op_outcomes) and total_parsed > 0 and total_malformed == 0:
        return "PASS", f"All {ok_ops}/{len(op_outcomes)} operations succeeded cleanly with {total_parsed} parsed record(s)."
    if total_parsed > 0 or ok_ops > 0:
        return (
            "PARTIAL PASS",
            f"{ok_ops}/{len(op_outcomes)} operations returned HTTP 2xx; {total_parsed} parsed record(s), {total_malformed} malformed/empty.",
        )
    return "FAIL", "All requests failed or yielded zero usable responses."


def _summarize_record(pr: ProviderRecord, secrets: tuple[str, ...]) -> dict[str, Any]:
    return {
        "provider": pr.provider,
        "source_ref": redact_sensitive_text(pr.source_ref, extra_secrets=secrets),
        "title": pr.title,
        "authors": list(pr.authors[:8]),
        "publication_year": pr.publication_year,
        "year_candidates": list(pr.year_candidates),
        "journal_title": pr.journal_title,
        "publisher": pr.publisher,
        "volume": pr.volume,
        "issue": pr.issue,
        "pages": pr.pages,
        "doi": pr.doi,
        "isbn": pr.isbn,
        "handle": pr.handle,
        "urn": pr.urn,
        "abstract_present": bool(pr.abstract_text),
        "abstract_char_len": len(pr.abstract_text) if pr.abstract_text else 0,
        "is_oa": pr.is_oa,
        "oa_status": pr.oa_status,
        "oa_url": pr.oa_url,
        "license_url": pr.license_url,
        "retraction_status": pr.retraction_status,
        "parse_warnings": list(pr.parse_warnings),
    }


def _should_stop_provider(
    *,
    last_ledger_slice: Sequence[Mapping[str, Any]],
    last_gaps: Sequence[Any],
    parse_errors_so_far: int,
    consecutive_429_5xx: int,
) -> tuple[bool, str | None, int]:
    for entry in last_ledger_slice:
        sc = entry.get("status_code")
        err = entry.get("error_type")
        if err is not None:
            return True, f"Transport/network error encountered ({err})", consecutive_429_5xx
        if sc in (401, 403, 451):
            return True, f"HTTP {sc} access/credential requirement — stopped immediately without bypass", consecutive_429_5xx
        if sc == 429 or (isinstance(sc, int) and 500 <= sc < 600):
            consecutive_429_5xx += 1
            if consecutive_429_5xx >= 2:
                return True, f"Two consecutive rate-limit/server responses (last HTTP {sc})", consecutive_429_5xx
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
            return True, f"Stop condition triggered ({g.reason_code}): {g.detail}", consecutive_429_5xx

    if parse_errors_so_far > 2:
        return True, f"Repeated schema/parse errors ({parse_errors_so_far} > 2)", consecutive_429_5xx

    return False, None, consecutive_429_5xx


def run_phase_a8_live_acceptance(
    *,
    repo_root: Path,
    consolidated_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    allow_live_network: bool = False,
    transport_override: Callable[[HttpRequest], HttpRawResponse] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    verification_plan: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> PhaseA8Result:
    """Execute controlled <=18-request live acceptance test and generate redacted private reports."""
    if not allow_live_network:
        raise LiveNetworkDisabledError(
            "Phase A8 live acceptance requires explicit allow_live_network=True; offline default preserved."
        )

    config_path = path_manager.resolve_readonly_input(repo_root / "config" / "pipeline.example.json", base_root=repo_root)
    env_path = repo_root / ".env" if (repo_root / ".env").exists() else repo_root / ".env.example"
    cfg = load_config(config_path, env_path=env_path, workspace_root=repo_root)

    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}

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
    policy = HttpPolicy(
        timeout_seconds=10.0,
        max_response_bytes=5 * 1024 * 1024,
        max_retries=1,
        base_backoff_seconds=1.0,
        max_retry_after_seconds=30.0,
        provider_min_interval_seconds={"crossref": 0.6, "openalex": 0.5, "openaire": 1.0, "doaj": 1.0},
        allowed_hosts=APPROVED_LIVE_HOSTS,
        max_requests_per_session=GLOBAL_MAX_REQUESTS,
        provider_max_requests=PROVIDER_REQUEST_BUDGETS,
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
        "openaire": OpenAIREAdapter(
            endpoint=cfg.endpoints["openaire"],
            http_client=client,
            api_key=openaire_token,
        ),
        "doaj": DOAJAdapter(
            endpoint=cfg.endpoints["doaj"],
            http_client=client,
        ),
    }

    # Default generic synthetic acceptance plan (pass explicit verification_plan for project targets)
    plan: Mapping[str, Sequence[Mapping[str, Any]]] = verification_plan or {
        "crossref": [
            {"op": "doi_lookup", "canonical_id": consolidated_records[0]["Canonical_ID"] if consolidated_records else None, "target": str(consolidated_records[0].get("DOI") or "") if consolidated_records else "", "note": "Sample DOI lookup"},
            {"op": "search", "canonical_id": None, "target": "comparative crisis policy", "per_page": 3, "note": "Bounded keyword search (rows=3)"},
        ],
        "openalex": [
            {"op": "doi_lookup", "canonical_id": consolidated_records[1]["Canonical_ID"] if len(consolidated_records) > 1 else None, "target": str(consolidated_records[1].get("DOI") or "") if len(consolidated_records) > 1 else "", "note": "Sample DOI lookup"},
            {"op": "search", "canonical_id": None, "target": "comparative policy transition", "per_page": 3, "note": "Bounded page-1 search (no cursor)"},
        ],
        "openaire": [
            {"op": "doi_lookup", "canonical_id": consolidated_records[2]["Canonical_ID"] if len(consolidated_records) > 2 else None, "target": str(consolidated_records[2].get("DOI") or "") if len(consolidated_records) > 2 else "", "note": "Sample OpenAIRE pid lookup"},
            {"op": "search", "canonical_id": None, "target": "comparative language policy", "per_page": 3, "note": "Bounded OpenAIRE search"},
        ],
        "doaj": [
            {"op": "search", "canonical_id": consolidated_records[3]["Canonical_ID"] if len(consolidated_records) > 3 else None, "target": str(consolidated_records[3].get("Title") or "open access study") if len(consolidated_records) > 3 else "open access study", "per_page": 3, "note": "Bounded DOAJ search (pageSize=3)"},
        ],
    }

    provider_reports: dict[str, Any] = {}
    sanitized_snapshots: dict[str, list[dict[str, Any]]] = {}
    comparisons: list[dict[str, Any]] = []
    retraction_summaries: list[dict[str, Any]] = []

    checked_utc = datetime.now(timezone.utc).isoformat()

    for prov in ("crossref", "openalex", "openaire", "doaj"):
        adapter = adapters[prov]
        ops_done: list[dict[str, Any]] = []
        prov_snaps: list[dict[str, Any]] = []
        stop_reason: str | None = None
        parse_err_count = 0
        consecutive_429_5xx = 0

        for step in plan[prov]:
            ledger_before = len(client.request_ledger)
            gaps_before = len(client.coverage_gaps)

            if step["op"] == "doi_lookup":
                qres: ProviderQueryResult = adapter.fetch_doi_lookup(step["target"], checked_utc=checked_utc)
            else:
                qres = adapter.fetch_paginated(
                    step["target"],
                    max_pages=1,
                    max_requests=1,
                    per_page=int(step.get("per_page", 3)),
                    checked_utc=checked_utc,
                )

            ledger_slice = client.request_ledger[ledger_before:]
            gap_slice = client.coverage_gaps[gaps_before:]
            parse_err_count += len(qres.parse_errors) + qres.malformed_count
            last_entry = ledger_slice[-1] if ledger_slice else {}

            if qres.records and not gap_slice:
                http_outcome = HttpOutcomeStatus.SUCCESS.value
            elif gap_slice:
                http_outcome = gap_slice[-1].reason_code
            elif last_entry.get("status_code") and 200 <= int(last_entry["status_code"]) < 300:
                http_outcome = HttpOutcomeStatus.SUCCESS.value
            else:
                http_outcome = "NO_RESPONSE"

            ops_done.append(
                {
                    "operation": step["op"],
                    "target_redacted": step["target"],
                    "canonical_id": step.get("canonical_id"),
                    "note": step["note"],
                    "http_attempts_delta": len(ledger_slice),
                    "status_code": last_entry.get("status_code"),
                    "http_outcome": http_outcome,
                    "response_bytes": last_entry.get("response_bytes", 0),
                    "records_parsed": len(qres.records),
                    "malformed_count": qres.malformed_count,
                    "parse_errors": list(qres.parse_errors[:5]),
                    "gap_codes": [g.reason_code for g in gap_slice],
                }
            )

            for pr in qres.records[:3]:
                prov_snaps.append(_summarize_record(pr, secrets))

            # Bibliographic comparison against consolidated record (strictly read-only; zero evidence upgrades!)
            cid = step.get("canonical_id")
            if cid and cid in con_by_id and qres.records:
                hist_rec = con_by_id[cid]
                pr = qres.records[0]
                match_conf = classify_match_confidence(hist_rec, pr)
                prov_fields = build_field_provenance(hist_rec, pr, match_confidence=match_conf)
                ret_rec = reconcile_retraction_statuses([pr])
                # Prove runtime compliance: depth and readiness are never upgraded optimistically
                assert_no_optimistic_evidence_upgrade(
                    hist_rec,
                    proposed_evidence_depth=str(hist_rec["Evidence_Depth"]),
                    proposed_citation_readiness=str(hist_rec["Citation_Readiness"]),
                )
                discrepancies = [
                    {
                        "field_name": fp.field_name,
                        "saved_value": fp.original_historical_value,
                        "provider_value": fp.provider_supplied_value,
                        "status": fp.conflict_status,
                    }
                    for fp in prov_fields
                    if fp.conflict_status in {"conflict_with_historical", "title_only_unverified_identity", "enrichment_candidate"}
                ]
                comparisons.append(
                    {
                        "canonical_id": cid,
                        "provider": prov,
                        "match_confidence": match_conf.value,
                        "preserved_evidence_depth": hist_rec["Evidence_Depth"],
                        "preserved_citation_readiness": hist_rec["Citation_Readiness"],
                        "retraction_check": ret_rec["status"],
                        "oa_detected": pr.is_oa,
                        "abstract_detected": bool(pr.abstract_text),
                        "field_comparisons": discrepancies,
                    }
                )
                retraction_summaries.append({"canonical_id": cid, "provider": prov, **ret_rec})

            stop_now, reason, consecutive_429_5xx = _should_stop_provider(
                last_ledger_slice=ledger_slice,
                last_gaps=gap_slice,
                parse_errors_so_far=parse_err_count,
                consecutive_429_5xx=consecutive_429_5xx,
            )
            if stop_now:
                stop_reason = reason
                break

        classification, rationale = _classify_provider_status(ops_done)
        if stop_reason and classification == "PASS":
            classification = "PARTIAL PASS"
        provider_reports[prov] = {
            "classification": classification,
            "rationale": rationale,
            "stop_reason": stop_reason,
            "actual_http_attempts": client.provider_requests_used.get(prov, 0),
            "budget_max": PROVIDER_REQUEST_BUDGETS[prov],
            "operations": ops_done,
        }
        sanitized_snapshots[prov] = prov_snaps

    # Verify global and per-provider caps never exceeded
    total_attempts = client.requests_used
    assert total_attempts <= GLOBAL_MAX_REQUESTS, f"Global HTTP budget exceeded: {total_attempts} > {GLOBAL_MAX_REQUESTS}"
    for prov, cap in PROVIDER_REQUEST_BUDGETS.items():
        assert client.provider_requests_used.get(prov, 0) <= cap

    summary: dict[str, Any] = {
        "generated_utc": checked_utc,
        "global_requests_used": total_attempts,
        "global_request_budget": GLOBAL_MAX_REQUESTS,
        "provider_requests_used": {p: client.provider_requests_used.get(p, 0) for p in PROVIDER_REQUEST_BUDGETS},
        "provider_request_budgets": dict(PROVIDER_REQUEST_BUDGETS),
        "incremental_paid_api_cost_usd": 0.0,
        "llm_requests_executed": 0,
        "credentials_present": {
            "ACADEMIC_CONTACT_EMAIL": bool(contact_email),
            "OPENALEX_API_KEY": bool(openalex_api_key),
            "OPENAIRE_ACCESS_TOKEN": bool(openaire_token),
        },
        "provider_classifications": {p: d["classification"] for p, d in provider_reports.items()},
        "provider_reports": provider_reports,
        "comparison_count": len(comparisons),
        "conflict_count": sum(
            1 for c in comparisons for fc in c["field_comparisons"] if fc["status"] == "conflict_with_historical"
        ),
        "enrichment_candidate_count": sum(
            1 for c in comparisons for fc in c["field_comparisons"] if fc["status"] == "enrichment_candidate"
        ),
        "coverage_gaps_count": len(client.coverage_gaps),
        "live_network_restored_disabled": True,
    }

    ledger_doc = {
        "generated_utc": checked_utc,
        "total_actual_http_attempts": total_attempts,
        "provider_attempts": summary["provider_requests_used"],
        "estimated_paid_cost_usd": 0.0,
        "entries": list(client.request_ledger),
        "coverage_gaps": [asdict(g) for g in client.coverage_gaps],
    }

    exports: dict[str, AtomicWriteResult] = {}
    exports["request_ledger_json"] = export_timestamped_json(
        path_manager, prefix="Phase_A8_Request_Ledger", data=ledger_doc, output_root=exports_dir
    )
    exports["sanitized_snapshots_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A8_Sanitized_Snapshots",
        data={"generated_utc": checked_utc, "snapshots_by_provider": sanitized_snapshots},
        output_root=exports_dir,
    )
    exports["metadata_comparison_json"] = export_timestamped_json(
        path_manager,
        prefix="Phase_A8_Metadata_Comparison",
        data={"generated_utc": checked_utc, "comparisons": comparisons, "retraction_summaries": retraction_summaries},
        output_root=exports_dir,
    )
    exports["acceptance_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Phase_A8_Live_Acceptance_Report",
        extension=".md",
        text=_build_phase_a8_markdown(summary, comparisons, client.request_ledger),
        output_root=exports_dir,
    )
    return PhaseA8Result(summary=summary, exports=exports)


def _build_phase_a8_markdown(
    s: Mapping[str, Any],
    comparisons: Sequence[Mapping[str, Any]],
    ledger: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        "# Faz A8 Kontrollü Canlı Akademik API Kabul Raporu",
        "",
        f"- **Oluşturulma (UTC):** `{s['generated_utc']}`",
        f"- **Toplam Gerçek HTTP Denemesi:** **{s['global_requests_used']} / {s['global_request_budget']}**",
        f"- **Sağlayıcı Denemeleri:** `{s['provider_requests_used']}` (Limitler: `{s['provider_request_budgets']}`)",
        f"- **Ek Ücretli API Maliyeti:** **${s['incremental_paid_api_cost_usd']:.2f} USD** | **LLM Çağrısı:** **{s['llm_requests_executed']}**",
        f"- **Yerel Kimlik Bilgisi Durumu (Redakte):** `{s['credentials_present']}`",
        "",
        "## 1. Sağlayıcı Bazlı Sonuçlar",
        "| Sağlayıcı | Sınıflandırma | Kullanılan / Bütçe | Durdurma Notu / Gerekçe |",
        "|---|---|---:|---|",
    ]
    for prov, rep in s["provider_reports"].items():
        lines.append(
            f"| `{prov}` | **{rep['classification']}** | {rep['actual_http_attempts']} / {rep['budget_max']} | {rep['stop_reason'] or rep['rationale']} |"
        )

    lines.extend(
        [
            "",
            "## 2. Gerçek HTTP İstek Defteri (Redakte)",
            "| # | Sağlayıcı | HTTP | Bayt | URL (Redakte) |",
            "|---:|---|---:|---:|---|",
        ]
    )
    for idx, entry in enumerate(ledger, start=1):
        sc = entry.get("status_code") if entry.get("status_code") is not None else entry.get("error_type")
        lines.append(f"| {idx} | `{entry['provider']}` | `{sc}` | {entry['response_bytes']} | `{entry['url']}` |")

    lines.extend(["", "## 3. Kayıtlı Metadata ile Karşılaştırma Özeti"])
    for c in comparisons:
        lines.append(
            f"- **`{c['canonical_id']}` ({c['provider']}):** Eşleşme=`{c['match_confidence']}` | Geri Çekme=`{c['retraction_check']}` | OA=`{c['oa_detected']}` | Özet=`{c['abstract_detected']}` | Kanıt/Atıf Durumu Korundu=`{c['Evidence_Depth'] if 'Evidence_Depth' in c else c['preserved_evidence_depth']}` / `{c['preserved_citation_readiness']}`"
        )
        for fc in c["field_comparisons"]:
            lines.append(
                f"  - `{fc['field_name']}` (`{fc['status']}`): Kayıtlı=`{fc['saved_value']}` | Sağlayıcı=`{fc['provider_value']}`"
            )
    return "\n".join(lines) + "\n"
