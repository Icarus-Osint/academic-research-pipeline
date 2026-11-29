"""Offline regression tests for Phase A9.2 bulk verification, reversible enrichment, workbooks, and budgets."""

from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.bulk_enrichment import (
    assign_bulk_verification_batches,
    audit_tracked_source_privacy,
    build_reversible_preview_dataset,
    build_zotero_correction_recommendations,
    reconcile_prior_verification_evidence,
)
from academic_pipeline.evidence import EvidenceDepth
from academic_pipeline.http_client import HttpRawResponse, HttpRequest, LiveNetworkDisabledError
from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import CitationReadiness, FieldSentinel
from live_acceptance.phase_a9_2_bulk import (
    GLOBAL_MAX_REQUESTS_A9_2,
    PROVIDER_REQUEST_BUDGETS_A9_2,
    run_phase_a9_2_bulk_verification,
)
from tests.test_zotero_inventory_reconciliation import _canon as _base_canon

REPO_ROOT = Path(__file__).resolve().parent.parent


def _canon(cid: str, title: str, authors: str, year: str, **kwargs):
    rec = _base_canon(cid, title, authors, year, **kwargs)
    rec.setdefault("Reading_Priority", "P1_Critical")
    rec["Reading_Priority"] = "P1_Critical"
    rec["Reading_Status"] = "not_documented"
    rec["Access_Status"] = "Metadata Only"
    return rec


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A9.2 tests")


class PhaseA92BulkVerificationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_prior_evidence_reconciliation_and_mutually_exclusive_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recs = [
                _canon("CON_001", "Core Conflict", "Author A", "2024", doi="10.9999/core.1"),
                _canon("CON_002", "Core Verified", "Author B", "2023", doi="10.9999/core.2"),
                _canon("CON_003", "Journal Art", "Author C", "2022", doi="10.9999/jour.3"),
                _canon("CON_004", "Monograph", "Author D", "2020", doi="unavailable", pub_type="Book"),
                _canon("CON_005", "Policy Brief", "Author E", "2021", doi="unavailable", pub_type="Policy Paper"),
            ]
            recs[0]["Metadata_Conflict_Status"] = "year_conflict"
            recs[3]["Handle"] = "10062/99999"

            a8_comp = root / "a8_comp.json"
            a8_comp.write_text(
                json.dumps(
                    {
                        "comparisons": [
                            {"canonical_id": "CON_001", "provider": "crossref", "match_confidence": "exact_doi"},
                            {"canonical_id": "CON_003", "provider": "doaj", "match_confidence": "no_match"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            a8_snap = root / "a8_snap.json"
            a8_snap.write_text(
                json.dumps(
                    {
                        "generated_utc": "2026-11-29T00:00:00Z",
                        "snapshots_by_provider": {
                            "crossref": [
                                {"provider": "crossref", "source_ref": "mock://1", "title": "Core Conflict", "doi": "10.9999/core.1"}
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            a91_props = root / "a91_props.json"
            a91_props.write_text(
                json.dumps(
                    {
                        "proposals": [
                            {"canonical_id": "CON_001", "provider": "openalex", "match_confidence": "exact_doi", "classification": "consistent_existing_metadata"},
                            {"canonical_id": "CON_002", "provider": "crossref", "match_confidence": "exact_doi", "classification": "consistent_existing_metadata"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            rec_out = reconcile_prior_verification_evidence(
                consolidated_records=recs,
                core40_ids=["CON_001", "CON_002"],
                phase_a8_comparison_path=a8_comp,
                phase_a8_snapshots_path=a8_snap,
                phase_a9_1_proposals_path=a91_props,
            )
            rs = rec_out["reconciliation_summary"]
            self.assertEqual(rs["phase_a8_distinct_core40_count"], 1)
            self.assertEqual(rs["phase_a9_1_distinct_core40_count"], 2)
            self.assertEqual(rs["union_distinct_core40_count"], 2)
            self.assertEqual(rs["remaining_core40_count"], 0)
            self.assertEqual(len(rs["phase_a8_unverified_or_rejected"]), 1)

            batch_res = assign_bulk_verification_batches(
                recs,
                core40_ids=["CON_001", "CON_002"],
                prior_verified_cids=set(rec_out["prior_verified_providers_by_cid"].keys()),
            )
            self.assertEqual(batch_res["total_assigned"], 5)
            self.assertEqual(batch_res["record_to_batch"]["CON_001"], "batch_1_core_and_critical")
            self.assertEqual(batch_res["record_to_batch"]["CON_003"], "batch_2_doi_journal_articles")
            self.assertEqual(batch_res["record_to_batch"]["CON_004"], "batch_3_books_chapters_pids")
            self.assertEqual(batch_res["record_to_batch"]["CON_005"], "batch_4_no_pid_institutional")

    def test_conservative_reversible_enrichment_and_authoritative_immutability(self) -> None:
        book = _canon("CON_101", "Sample Book", "Author Book", "2020", doi="10.9999/book.1", pub_type="Book", depth="metadata_only")
        book["Journal_Title"] = FieldSentinel.NOT_APPLICABLE.value
        book_snapshot = json.dumps(book, sort_keys=True)

        art = _canon("CON_102", "Sample Article", "Author Art", "2021", doi="10.9999/art.2", pub_type="Journal Article", depth="metadata_only")
        art["Volume"] = FieldSentinel.UNAVAILABLE.value
        art["Issue"] = FieldSentinel.UNAVAILABLE.value
        art["Pages"] = FieldSentinel.UNAVAILABLE.value
        art["Publisher"] = FieldSentinel.UNKNOWN.value
        art_snapshot = json.dumps(art, sort_keys=True)

        proposals = [
            # Attempted Journal_Title over not_applicable Book -> MUST be blocked
            {"canonical_id": "CON_101", "field_name": "Journal_Title", "original_value": "not_applicable", "proposed_value": "Press eBooks", "provider": "openalex", "supporting_response_ref": "mock://oa", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "book"},
            # Attempted placeholder Volume "0" -> MUST be held for manual review
            {"canonical_id": "CON_102", "field_name": "Volume", "original_value": "unavailable", "proposed_value": "0", "provider": "crossref", "supporting_response_ref": "mock://cr", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "zero"},
            # Multi-provider publisher variance -> MUST be held for manual review
            {"canonical_id": "CON_102", "field_name": "Publisher", "original_value": "unknown", "proposed_value": "Informa UK", "provider": "crossref", "supporting_response_ref": "mock://cr", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "pub1"},
            {"canonical_id": "CON_102", "field_name": "Publisher", "original_value": "unknown", "proposed_value": "Routledge", "provider": "openalex", "supporting_response_ref": "mock://oa", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "pub2"},
            # Agreed missing Issue and Pages -> MUST apply ONLY in preview cleanly with rollback
            {"canonical_id": "CON_102", "field_name": "Issue", "original_value": "unavailable", "proposed_value": "4", "provider": "crossref", "supporting_response_ref": "mock://cr", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "iss"},
            {"canonical_id": "CON_102", "field_name": "Issue", "original_value": "unavailable", "proposed_value": "4", "provider": "openalex", "supporting_response_ref": "mock://oa", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "iss"},
            {"canonical_id": "CON_102", "field_name": "Pages", "original_value": "unavailable", "proposed_value": "11-29", "provider": "crossref", "supporting_response_ref": "mock://cr", "verification_date": "2026-11-29", "match_confidence": "exact_doi", "conflict_status": "enrichment_candidate", "classification": "supported_enrichment_candidate", "reason": "pg"},
        ]

        res = build_reversible_preview_dataset(
            [book, art],
            all_proposals=proposals,
            prior_verified_providers_by_cid={"CON_101": ["openalex"], "CON_102": ["crossref", "openalex"]},
            authoritative_library_sha256="abc123",
        )
        # Authoritative dicts unchanged
        self.assertEqual(json.dumps(book, sort_keys=True), book_snapshot)
        self.assertEqual(json.dumps(art, sort_keys=True), art_snapshot)

        prev_by_id = {r["Canonical_ID"]: r for r in res["preview_records"]}
        self.assertEqual(prev_by_id["CON_101"]["Journal_Title"], "not_applicable")
        self.assertEqual(prev_by_id["CON_102"]["Volume"], "unavailable")
        self.assertEqual(prev_by_id["CON_102"]["Publisher"], "unknown")
        self.assertEqual(prev_by_id["CON_102"]["Issue"], "4")
        self.assertEqual(prev_by_id["CON_102"]["Pages"], "11-29")
        self.assertEqual(prev_by_id["CON_102"]["Evidence_Depth"], EvidenceDepth.METADATA_ONLY.value)
        self.assertEqual(prev_by_id["CON_102"]["Citation_Readiness"], CitationReadiness.METADATA_REVIEW_REQUIRED.value)

        manifest = res["reversible_change_manifest"]
        self.assertEqual(manifest["applied_in_preview_count"], 2)
        self.assertEqual(manifest["pending_manual_decision_count"], 4)  # Book journal + Vol 0 + 2 Publisher variants
        self.assertTrue(all(e["rollback_value"] in {"unavailable", "unknown", "not_applicable"} for e in manifest["entries"]))

    def test_cumulative_checkpoint_resume_isolation_workbooks_and_zotero_prep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            cps = root / "checkpoints"
            inputs.mkdir()
            exports.mkdir()
            cps.mkdir()

            r1 = _canon("CON_001", "=FORMULA_RISK_TITLE", "Alpha, A.", "2023", doi="10.9999/a.1", depth="metadata_only")
            r1["Volume"] = "unavailable"
            r2 = _canon("CON_002", "Repository Thesis", "Beta, B.", "2022", doi="10.9999/repo.2", depth="metadata_only")
            r2["Publication_Type"] = "PhD Thesis"
            r3 = _canon("CON_003", "OA Journal Study", "Gamma, G.", "2024", doi="10.9999/oa.3")
            r3["Access_Status"] = "Open Access Metadata / DOI"
            r4 = _canon("CON_004", "Policy Report Without PID", "Delta, D.", "2021", doi="unavailable", pub_type="Policy Paper")

            con_path = inputs / "consolidated.json"
            con_path.write_text(json.dumps({"records": [r1, r2, r3, r4]}), encoding="utf-8")

            # Synthetic read-only reading progress tracker with user notes that MUST remain untouched
            rp_wb = openpyxl.Workbook()
            ws_rp = rp_wb.active
            ws_rp.title = "Reading Progress"
            ws_rp.append(["Canonical_ID", "Primary_Category", "Reading_Status", "My_Critical_Evaluation", "Recommended_NotebookLM_Notebook"])
            ws_rp.append(["CON_001", "Foundational Theory", "Reading in progress", "My manual researcher note", "Notebook_Theory"])
            rp_path = inputs / "Reading_Progress_readonly.xlsx"
            rp_wb.save(rp_path)
            rp_bytes_before = rp_path.read_bytes()

            # Synthetic Zotero RIS matching CON_001 missing Volume
            zot_ris = inputs / "zotero.ris"
            zot_ris.write_text(
                "TY  - JOUR\nTI  - =FORMULA_RISK_TITLE\nAU  - Alpha, A.\nPY  - 2023\nDO  - 10.9999/a.1\nER  - \n",
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports, cps], readonly_roots=[inputs])

            with self.assertRaises(LiveNetworkDisabledError):
                run_phase_a9_2_bulk_verification(
                    repo_root=REPO_ROOT,
                    consolidated_json_path=con_path,
                    path_manager=pm,
                    exports_dir=exports,
                    checkpoints_dir=cps,
                    core40_order_override=["CON_001", "CON_002", "CON_003"],
                    allow_live_network=False,
                )

            seen_urls: list[str] = []

            def transport(req: HttpRequest) -> HttpRawResponse:
                seen_urls.append(req.url)
                if req.provider == "crossref" and "repo.2" in req.url:
                    return HttpRawResponse(status_code=404, headers={}, body=b"Resource not found.")
                if req.provider == "doaj":
                    return HttpRawResponse(status_code=402, headers={}, body=b'{"error":"payment test guard"}')
                if req.provider == "crossref":
                    doi = "10.9999/a.1" if "a.1" in req.url else "10.9999/oa.3"
                    return HttpRawResponse(
                        status_code=200,
                        headers={},
                        body=json.dumps({"message": {"DOI": doi, "title": ["Sample"], "published-print": {"date-parts": [[2023 if "a.1" in doi else 2024]]}, "volume": "12", "issue": "1", "page": "10-20"}}).encode("utf-8"),
                    )
                if req.provider == "openalex":
                    if "a.1" in req.url:
                        doi, yr, oa = "10.9999/a.1", 2023, False
                    elif "repo.2" in req.url:
                        doi, yr, oa = "10.9999/repo.2", 2022, True
                    else:
                        doi, yr, oa = "10.9999/oa.3", 2024, True
                    return HttpRawResponse(
                        status_code=200,
                        headers={"X-RateLimit-Cost-USD": "0", "X-RateLimit-Remaining-USD": "0.1"},
                        body=json.dumps({"id": f"https://openalex.org/{doi}", "doi": f"https://doi.org/{doi}", "title": "Sample", "publication_year": yr, "is_retracted": False, "open_access": {"is_oa": oa}, "biblio": {"volume": "12"}}).encode("utf-8"),
                    )
                # openaire pid=
                return HttpRawResponse(
                    status_code=200,
                    headers={"x-ratelimit-used": "1", "x-ratelimit-limit": "7199"},
                    body=json.dumps({"results": [{"mainTitle": "Repository Thesis", "doi": "10.9999/repo.2", "publicationDate": "2022-01-01"}]}).encode("utf-8"),
                )

            # Stage A: process only first 2 records and stop cleanly
            stage_a = run_phase_a9_2_bulk_verification(
                repo_root=REPO_ROOT,
                consolidated_json_path=con_path,
                path_manager=pm,
                exports_dir=exports,
                checkpoints_dir=cps,
                core40_order_override=["CON_001", "CON_002", "CON_003"],
                reading_progress_xlsx_path=rp_path,
                zotero_ris_path=zot_ris,
                allow_live_network=True,
                resume_from_checkpoint=False,
                max_records_this_run=2,
                finalize_outputs=False,
                transport_override=transport,
            )
            self.assertFalse(stage_a.summary["finalized"])
            self.assertEqual(stage_a.summary["records_processed_this_run"], 2)
            calls_after_stage_a = len(seen_urls)
            a_prov = dict(stage_a.summary["provider_requests_used"])

            # Stage B: resume from Stage A checkpoint -> MUST NOT re-request CON_001 or CON_002, MUST preserve cumulative counts!
            stage_b = run_phase_a9_2_bulk_verification(
                repo_root=REPO_ROOT,
                consolidated_json_path=con_path,
                path_manager=pm,
                exports_dir=exports,
                checkpoints_dir=cps,
                core40_order_override=["CON_001", "CON_002", "CON_003"],
                reading_progress_xlsx_path=rp_path,
                zotero_ris_path=zot_ris,
                allow_live_network=True,
                resume_from_checkpoint=True,
                finalize_outputs=True,
                transport_override=transport,
            )
            resumed_urls = seen_urls[calls_after_stage_a:]
            self.assertFalse(any("a.1" in u or "repo.2" in u for u in resumed_urls))
            self.assertGreaterEqual(stage_b.summary["provider_requests_used"]["crossref"], a_prov["crossref"])
            self.assertLessEqual(stage_b.summary["global_requests_used"], GLOBAL_MAX_REQUESTS_A9_2)
            for p, cap in PROVIDER_REQUEST_BUDGETS_A9_2.items():
                self.assertLessEqual(stage_b.summary["provider_requests_used"][p], cap)

            # Provider 402 isolated DOAJ cleanly; zero billed cost; zero authoritatives modified
            self.assertIn("doaj", stage_b.summary["stopped_providers"])
            self.assertEqual(stage_b.summary["actual_incremental_billed_cost_usd"], 0.0)
            self.assertEqual(stage_b.summary["citation_ready_approved_count"], 0)
            self.assertEqual(rp_path.read_bytes(), rp_bytes_before)

            # All 5 workbooks exist, open cleanly, and sanitize formula cells!
            for wb_key in (
                "verified_literature_preview_xlsx",
                "core_40_verification_status_xlsx",
                "metadata_enrichment_review_xlsx",
                "manual_bibliographic_review_xlsx",
                "bibliographic_verification_dashboard_xlsx",
            ):
                p = stage_b.exports[wb_key].path
                self.assertTrue(p.exists(), f"Missing workbook {wb_key}")
                wb_check = openpyxl.load_workbook(p, read_only=True)
                wb_check.close()

            prev_wb = openpyxl.load_workbook(stage_b.exports["verified_literature_preview_xlsx"].path, read_only=True)
            vals = list(prev_wb.active.iter_rows(values_only=True))
            self.assertEqual(vals[1][2], "'=FORMULA_RISK_TITLE")
            prev_wb.close()

            core_wb = openpyxl.load_workbook(stage_b.exports["core_40_verification_status_xlsx"].path, read_only=True)
            c_rows = list(core_wb.active.iter_rows(values_only=True))
            self.assertIn("My manual researcher note", c_rows[1])
            core_wb.close()

            zot_doc = json.loads(stage_b.exports["zotero_correction_recommendations_json"].path.read_text(encoding="utf-8"))
            self.assertTrue(zot_doc["bulk_ris_reimport_prohibited"])
            self.assertGreaterEqual(zot_doc["records_requiring_selective_update_or_review"], 1)

    def test_privacy_audit_and_private_outputs_gitignored(self) -> None:
        audit = audit_tracked_source_privacy(REPO_ROOT)
        self.assertEqual(audit["secret_tokens_count"], 0)
        prod_doi_files = {x["file"] for x in audit["findings"]["hardcoded_dois_in_production_modules"]}
        self.assertNotIn("academic_pipeline/bulk_enrichment.py", prod_doi_files)
        self.assertNotIn("academic_pipeline/phase_a9_2_workbooks.py", prod_doi_files)
        self.assertNotIn("live_acceptance/phase_a9_2_bulk.py", prod_doi_files)
        chk = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "check-ignore",
                "runtime_data/checkpoints/Phase_A9_2_Checkpoint_x.json",
                "runtime_data/exports/Verified_Literature_Preview_x.xlsx",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
