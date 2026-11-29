"""Offline regression tests for Phase A9.3 conflict normalization, enrichment audit, and outputs."""

from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.evidence import EvidenceDepth
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_3_outputs import run_phase_a9_3_quality_control
from academic_pipeline.phase_a9_3_quality import (
    audit_preview_enrichments,
    build_phase_a10_privacy_inventory,
    normalize_and_group_conflicts,
    reconcile_full_verification_counts,
)
from academic_pipeline.schema_v2 import CitationReadiness
from tests.test_zotero_inventory_reconciliation import _canon as _base_canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A9.3 tests")


def _canon(cid: str, title: str, authors: str, year: str, **kwargs):
    rec = _base_canon(cid, title, authors, year, **kwargs)
    rec["Reading_Priority"] = "P1_Critical"
    rec["Reading_Status"] = "not_documented"
    rec["Access_Status"] = "Metadata Only"
    return rec


class PhaseA93QualityControlTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_count_reconciliation_distinguishes_processed_queried_matched_and_verified(self) -> None:
        con = [_canon(f"CON_{i:03d}", f"Title {i}", "Author", "2024", doi=f"10.9999/d.{i}" if i <= 4 else "unavailable") for i in range(1, 7)]
        con[4]["Handle"] = "10062/9001"  # Handle queried & unmatched
        con[5]["DOI"] = "unavailable"     # Deferred no-PID
        prev = [
            dict(con[0], Verified_Publication_Identity="confirmed_persistent_id"),
            dict(con[1], Verified_Publication_Identity="confirmed_persistent_id"),
            dict(con[2], Verified_Publication_Identity="confirmed_persistent_id"),
            dict(con[3], Verified_Publication_Identity="pending_provider_verification"),  # 404 DOI
            dict(con[4], Verified_Publication_Identity="historical_only_unverified"),     # unmatched Handle
            dict(con[5], Verified_Publication_Identity="historical_only_unverified"),     # deferred no-PID
        ]
        res = reconcile_full_verification_counts(
            consolidated_records=con,
            preview_records=prev,
            prior_reconciliation={"phase_a8_distinct_verified_count": 1, "phase_a8_distinct_core40_count": 1, "phase_a9_1_distinct_core40_count": 1, "union_distinct_all_verified_count": 2, "union_distinct_core40_count": 2},
            batch_completion={"records_with_new_api_calls_in_a9_2": 3, "deferred_no_pid_count": 1},
            core40_order=["CON_001", "CON_002", "CON_006"],
        )
        self.assertEqual(res["total_processed_through_pipeline"], 6)
        self.assertEqual(res["total_queried_against_apis_a8_to_a9_2"], 5)
        self.assertEqual(res["total_matched_confirmed_persistent_id"], 3)
        self.assertEqual(res["queried_handles_unmatched_or_400"], 1)
        self.assertEqual(res["queried_dois_not_found_404"], 1)
        self.assertEqual(res["phase_a9_2_deferred_without_persistent_id"], 1)
        self.assertEqual(res["core40_unverified_ids"], ["CON_006"])
        self.assertEqual(res["fully_verified_citation_ready_count"], 0)

    def test_conflict_normalization_equivalence_and_substantive_negative_guards(self) -> None:
        c1 = _canon("CON_001", "Article One", "Author", "2023")
        c2 = _canon("CON_002", "Review vs Book", "Author", "2020")
        c3 = _canon("CON_003", "Monograph Volume", "Author", "2018")
        c3["Publication_Type"] = "Book"
        raw_rows = [
            # Multi-provider equivalent Publication_Type rows collapse cleanly into Category A
            {"Canonical_ID": "CON_001", "Title": "Article One", "Provider": "crossref", "Field_Name": "Publication_Type", "Historical_Value": "Journal Article", "Proposed_Value": "journal-article", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "provider_field_variance", "Evidence_Ref": "ref1", "Verification_Date": "2026-11-29"},
            {"Canonical_ID": "CON_001", "Title": "Article One", "Provider": "openalex", "Field_Name": "Publication_Type", "Historical_Value": "Journal Article", "Proposed_Value": "article", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "provider_field_variance", "Evidence_Ref": "ref2", "Verification_Date": "2026-11-29"},
            # HTML entity + imprint equivalence -> Category A
            {"Canonical_ID": "CON_001", "Title": "Article One", "Provider": "crossref", "Field_Name": "Journal_Title", "Historical_Value": "Europe Asia Studies & Politics", "Proposed_Value": "Europe-Asia Studies &amp; Politics", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "provider_field_variance", "Evidence_Ref": "ref1", "Verification_Date": "2026-11-29"},
            # Non-interchangeable Publication_Type mismatch (book-review, book-chapter, edited-book) MUST remain Category C!
            {"Canonical_ID": "CON_002", "Title": "Review vs Book", "Provider": "crossref", "Field_Name": "Publication_Type", "Historical_Value": "Journal Article", "Proposed_Value": "book-review", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "provider_field_variance", "Evidence_Ref": "ref3", "Verification_Date": "2026-11-29"},
            {"Canonical_ID": "CON_003", "Title": "Monograph Volume", "Provider": "crossref", "Field_Name": "Publication_Type", "Historical_Value": "Book", "Proposed_Value": "edited-book", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "book_vs_edited_book", "Evidence_Ref": "ref4", "Verification_Date": "2026-11-29"},
            # Year conflicts from 2 providers collapse into 1 grouped Category C row (never Category A!)
            {"Canonical_ID": "CON_001", "Title": "Article One", "Provider": "crossref", "Field_Name": "Canonical_Year", "Historical_Value": "2023", "Proposed_Value": "2024", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "online_first_vs_print_issue_year", "Evidence_Ref": "ref1", "Verification_Date": "2026-11-29"},
            {"Canonical_ID": "CON_001", "Title": "Article One", "Provider": "openalex", "Field_Name": "Canonical_Year", "Historical_Value": "2023", "Proposed_Value": "2024", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "online_first_vs_print_issue_year", "Evidence_Ref": "ref2", "Verification_Date": "2026-11-29"},
        ]
        norm = normalize_and_group_conflicts(
            raw_conflict_rows=raw_rows,
            consolidated_by_id={"CON_001": c1, "CON_002": c2, "CON_003": c3},
            core40_set={"CON_001"},
            core40_order_map={"CON_001": 1},
        )
        self.assertEqual(norm["grouped_total_count"], 5)  # 7 raw rows collapsed to 5 grouped rows
        self.assertEqual(norm["category_a_count"], 2)     # CON_001 Publication_Type + CON_001 Journal_Title
        self.assertEqual(norm["category_c_count"], 3)     # CON_001 Year + CON_002 book-review + CON_003 edited-book
        cat_a_fields = {r["Field_Name"] for r in norm["category_a_rows"]}
        self.assertEqual(cat_a_fields, {"Publication_Type", "Journal_Title"})

    def test_audit_preview_enrichments_flags_uncertain_book_pages_and_journal_publisher(self) -> None:
        book = _canon("CON_010", "Book Ten", "Author", "2020", pub_type="Book")
        book["Pages"] = "unavailable"
        art = _canon("CON_011", "Article Eleven", "Author", "2022", pub_type="Journal Article")
        art["Publisher"] = "unknown"
        art["Volume"] = "unavailable"
        entries = [
            {"canonical_id": "CON_010", "field_name": "Pages", "historical_value": "unavailable", "proposed_value": "258", "supporting_provider": "openalex", "evidence_ref": "mock://oa", "match_confidence": "exact_doi", "verification_date": "2026-11-29", "applied_in_preview": True, "rollback_value": "unavailable"},
            {"canonical_id": "CON_011", "field_name": "Publisher", "historical_value": "unknown", "proposed_value": "Example Journal of Politics", "supporting_provider": "crossref", "evidence_ref": "mock://cr", "match_confidence": "exact_doi", "verification_date": "2026-11-29", "applied_in_preview": True, "rollback_value": "unknown"},
            {"canonical_id": "CON_011", "field_name": "Volume", "historical_value": "unavailable", "proposed_value": "14", "supporting_provider": "crossref, openalex", "evidence_ref": "mock://cr", "match_confidence": "exact_doi", "verification_date": "2026-11-29", "applied_in_preview": True, "rollback_value": "unavailable"},
        ]
        audit = audit_preview_enrichments(
            manifest_entries=entries,
            consolidated_by_id={"CON_010": book, "CON_011": art},
            core40_set={"CON_010"},
            core40_order_map={"CON_010": 1},
        )
        self.assertEqual(audit["total_applied_in_preview"], 3)
        self.assertEqual(audit["adequately_supported_count"], 1)
        self.assertEqual(audit["uncertain_count"], 2)
        by_field = {(r["Canonical_ID"], r["Field_Name"]): r for r in audit["audited_rows"]}
        self.assertEqual(by_field[("CON_010", "Pages")]["Audit_Status"], "uncertain_requires_manual_check")
        self.assertEqual(by_field[("CON_011", "Publisher")]["Audit_Status"], "uncertain_requires_manual_check")
        self.assertEqual(by_field[("CON_011", "Volume")]["Audit_Status"], "adequately_supported")

    def test_end_to_end_phase_a9_3_outputs_workbooks_zotero_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            r1 = _canon("CON_001", "=FORMULA_TEST", "Alpha, A.", "2024", doi="10.9999/a.1", depth=EvidenceDepth.METADATA_ONLY.value)
            r1["Volume"] = "unavailable"
            r2 = _canon("CON_002", "No DOI Policy Paper", "Beta, B.", "2025", doi="unavailable", pub_type="Policy Paper", depth="partial_text_inspected")
            r2["Citation_Readiness"] = CitationReadiness.PARTIAL_TEXT_SUPPORTED.value
            r2["Original_URL"] = "https://example.org/policy/2"

            con_p = inputs / "con.json"
            con_p.write_text(json.dumps({"records": [r1, r2]}), encoding="utf-8")
            prev_r1 = dict(r1, Volume="12", Verified_Publication_Identity="confirmed_persistent_id", Verified_Providers="crossref", Full_Text_Availability_Signal=True, OA_URL_Signal="https://example.org/a1.pdf")
            prev_r2 = dict(r2, Verified_Publication_Identity="historical_only_unverified", Verified_Providers="none", Full_Text_Availability_Signal=False, OA_URL_Signal="")
            prev_p = inputs / "prev.json"
            prev_p.write_text(json.dumps({"records": [prev_r1, prev_r2]}), encoding="utf-8")

            man_p = inputs / "man.json"
            man_p.write_text(json.dumps({"entries": [{"canonical_id": "CON_001", "field_name": "Volume", "historical_value": "unavailable", "proposed_value": "12", "supporting_provider": "crossref", "evidence_ref": "mock://cr", "match_confidence": "exact_doi", "verification_date": "2026-11-29", "applied_in_preview": True, "rollback_value": "unavailable"}]}), encoding="utf-8")
            uc_p = inputs / "uc.json"
            uc_p.write_text(json.dumps({"unresolved_field_conflicts": [{"Canonical_ID": "CON_001", "Title": "=FORMULA_TEST", "Provider": "crossref", "Field_Name": "Publication_Type", "Historical_Value": "Journal Article", "Proposed_Value": "journal-article", "Match_Confidence": "exact_doi", "Conflict_Subclassification": "provider_field_variance", "Evidence_Ref": "mock://cr", "Verification_Date": "2026-11-29"}]}), encoding="utf-8")
            bc_p = inputs / "bc.json"
            bc_p.write_text(json.dumps({"records_with_new_api_calls_in_a9_2": 1, "deferred_no_pid_count": 1}), encoding="utf-8")
            zot_p = inputs / "zot.json"
            zot_p.write_text(json.dumps({"total_live_zotero_records": 85, "records_requiring_selective_update_or_review": 10}), encoding="utf-8")
            dup_p = inputs / "dup.json"
            dup_p.write_text(json.dumps({"groups": [{"group_id": "GRP_PROB_001", "decision": "probable_duplicate", "member_ids": ["ZOT_036", "ZOT_069"], "rationale": "Exact title"}]}), encoding="utf-8")

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = run_phase_a9_3_quality_control(
                repo_root=REPO_ROOT,
                consolidated_json_path=con_p,
                path_manager=pm,
                exports_dir=exports,
                preview_json_path=prev_p,
                manifest_json_path=man_p,
                unresolved_conflicts_json_path=uc_p,
                batch_completion_json_path=bc_p,
                core40_order_override=["CON_001", "CON_002"],
                duplicate_queue_json_path=dup_p,
                phase_a9_2_zotero_recs_path=zot_p,
            )
            self.assertEqual(len(res.exports), 7)
            self.assertEqual(res.summary["live_api_requests_executed"], 0)
            self.assertEqual(res.summary["citation_ready_approved_count"], 0)
            self.assertEqual(res.summary["core40_unverified_ids"], ["CON_002"])

            app_wb = openpyxl.load_workbook(res.exports["final_metadata_approval_xlsx"].path, read_only=True)
            self.assertEqual(app_wb.sheetnames, ["B_Supported_Enrichments", "A_Normalization_Candidates", "C_Genuine_Conflicts"])
            b_rows = list(app_wb["B_Supported_Enrichments"].iter_rows(values_only=True))
            self.assertEqual(b_rows[1][3], "'=FORMULA_TEST")
            app_wb.close()

            zot_md = res.exports["zotero_synchronization_readiness_report_md"].path.read_text(encoding="utf-8")
            self.assertIn("85", zot_md)
            self.assertIn("198", zot_md)
            self.assertIn("bulk re-import", zot_md.lower())

        a10 = build_phase_a10_privacy_inventory(REPO_ROOT)
        self.assertEqual(a10["secret_tokens_in_working_tree"], 0)
        rem_paths = {x["path"] for x in a10["remediation_items"]}
        self.assertNotIn("academic_pipeline/phase_a9_3_quality.py", rem_paths)
        self.assertNotIn("academic_pipeline/phase_a9_3_outputs.py", rem_paths)

        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/exports/Final_Metadata_Approval_x.xlsx"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
