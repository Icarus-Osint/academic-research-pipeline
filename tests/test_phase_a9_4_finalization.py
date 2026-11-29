"""Offline regression tests for Phase A9.4 conservative metadata finalization and versioned exports."""

from __future__ import annotations

import csv
import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_2_workbooks import read_existing_reading_notes_readonly
from academic_pipeline.phase_a9_3_quality import build_phase_a10_privacy_inventory
from academic_pipeline.phase_a9_4_finalization import (
    apply_conservative_enrichments,
    contains_html_markup_or_entity,
    contains_pipe_separator,
    evaluate_conservative_enrichments,
    is_forbidden_type_downgrade,
    is_valid_field_value,
    reconcile_remaining_queues,
    rollback_versioned_library,
)
from academic_pipeline.phase_a9_4_outputs import export_phase_a9_4_outputs
from tests.test_zotero_inventory_reconciliation import _canon as _base_canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A9.4 tests")


def _canon(cid: str, title: str, authors: str, year: str, pub_type: str = "Journal Article", **kwargs):
    rec = _base_canon(cid, title, authors, year, **kwargs)
    rec["Publication_Type"] = pub_type
    rec["Volume"] = kwargs.get("volume", "unavailable")
    rec["Issue"] = kwargs.get("issue", "unavailable")
    rec["Pages"] = kwargs.get("pages", "unavailable")
    rec["Bibliographic_Verification_Status"] = "verified_exact_doi"
    rec["Evidence_Depth"] = "metadata_only"
    rec["Citation_Readiness"] = "not_ready_metadata_only"
    rec["Metadata_Conflict_Status"] = "no_conflict"
    rec["Reading_Priority"] = "P1_Critical"
    rec["Academic_Reading_Priority"] = "Tier_1"
    rec["Academic_Reading_Score"] = "90"
    rec["Reading_Status"] = "not_documented"
    rec["Review_Required"] = False
    return rec


def _build_mock_approval_wb(path: Path, b_rows: list[dict], a_rows: list[dict], c_rows: list[dict]) -> None:
    wb = openpyxl.Workbook()
    headers = (
        "Priority_Tier",
        "In_Core_40",
        "Canonical_ID",
        "Title",
        "Field_Name",
        "Original_Value",
        "Proposed_Value",
        "Supporting_Providers",
        "Supporting_Evidence_Ref",
        "Match_Confidence",
        "Verification_Date",
        "Audit_Status",
        "Review_Reason",
        "Rollback_Value",
        "Approval_Decision",
    )
    specs = (
        ("B_Supported_Enrichments", b_rows),
        ("A_Normalization_Candidates", a_rows),
        ("C_Genuine_Conflicts", c_rows),
    )
    for idx, (name, rows) in enumerate(specs):
        ws = wb.active if idx == 0 else wb.create_sheet(name)
        ws.title = name
        ws.append(list(headers))
        for r in rows:
            ws.append([r.get(h, "") for h in headers])
    wb.save(path)
    wb.close()


class PhaseA94FinalizationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_conservative_filtering_multi_provider_and_conflict_exclusion(self) -> None:
        records = [
            _canon("CON_001", "Journal Paper One", "Author A", "2024", pub_type="Journal Article", doi="10.9999/a.1"),
            _canon("CON_002", "Conflicted Paper Two", "Author B", "2024", pub_type="Journal Article", doi="10.9999/a.2"),
            _canon("CON_003", "Publisher Diff Paper", "Author C", "2024", pub_type="Journal Article", doi="10.9999/a.3"),
            _canon("CON_004", "Edited Chapter", "Author D", "2024", pub_type="Book Chapter", doi="10.9999/a.4"),
        ]
        b_rows = [
            # Eligible: exact_doi, 2 providers, no blocking conflict
            {
                "Canonical_ID": "CON_001",
                "In_Core_40": "True",
                "Title": "Journal Paper One",
                "Field_Name": "Volume",
                "Original_Value": "unavailable",
                "Proposed_Value": "14",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
            # Rejected: single provider only
            {
                "Canonical_ID": "CON_001",
                "In_Core_40": "True",
                "Title": "Journal Paper One",
                "Field_Name": "Issue",
                "Original_Value": "unavailable",
                "Proposed_Value": "2",
                "Supporting_Providers": "crossref",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
            # Rejected: CON_002 has blocking Canonical_Year conflict
            {
                "Canonical_ID": "CON_002",
                "In_Core_40": "False",
                "Title": "Conflicted Paper Two",
                "Field_Name": "Pages",
                "Original_Value": "unavailable",
                "Proposed_Value": "10-25",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
            # Eligible: Publisher-only C-conflict is non-blocking for Pages
            {
                "Canonical_ID": "CON_003",
                "In_Core_40": "False",
                "Title": "Publisher Diff Paper",
                "Field_Name": "Pages",
                "Original_Value": "unavailable",
                "Proposed_Value": "45-62",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
            # Rejected: Book Chapter cannot receive Volume
            {
                "Canonical_ID": "CON_004",
                "In_Core_40": "False",
                "Title": "Edited Chapter",
                "Field_Name": "Volume",
                "Original_Value": "unavailable",
                "Proposed_Value": "3",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
            # Eligible: Book Chapter CAN receive Pages range
            {
                "Canonical_ID": "CON_004",
                "In_Core_40": "False",
                "Title": "Edited Chapter",
                "Field_Name": "Pages",
                "Original_Value": "unavailable",
                "Proposed_Value": "87-105",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "adequately_supported",
                "Rollback_Value": "unavailable",
            },
        ]
        c_rows = [
            {"Canonical_ID": "CON_002", "Field_Name": "Canonical_Year", "In_Core_40": "False"},
            {"Canonical_ID": "CON_003", "Field_Name": "Publisher", "In_Core_40": "False"},
        ]
        saved_props = [
            {"canonical_id": "CON_001", "field_name": "Volume", "provider": "crossref", "proposed_value": "14", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_001", "field_name": "Volume", "provider": "openalex", "proposed_value": "14", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_001", "field_name": "Issue", "provider": "crossref", "proposed_value": "2", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_002", "field_name": "Pages", "provider": "crossref", "proposed_value": "10-25", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_002", "field_name": "Pages", "provider": "openalex", "proposed_value": "10-25", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_003", "field_name": "Pages", "provider": "crossref", "proposed_value": "45-62", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_003", "field_name": "Pages", "provider": "openalex", "proposed_value": "45-62", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_004", "field_name": "Volume", "provider": "crossref", "proposed_value": "3", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_004", "field_name": "Volume", "provider": "openalex", "proposed_value": "3", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_004", "field_name": "Pages", "provider": "crossref", "proposed_value": "87-105", "match_confidence": "exact_doi"},
            {"canonical_id": "CON_004", "field_name": "Pages", "provider": "openalex", "proposed_value": "87-105", "match_confidence": "exact_doi"},
        ]

        res = evaluate_conservative_enrichments(
            consolidated_records=records,
            category_b_entries=b_rows,
            category_c_entries=c_rows,
            saved_provider_proposals=saved_props,
        )
        self.assertEqual(res["approved_count"], 3)
        self.assertEqual(res["deferred_count"], 3)
        self.assertEqual({(e["Canonical_ID"], e["Field_Name"]) for e in res["approved_entries"]}, {("CON_001", "Volume"), ("CON_003", "Pages"), ("CON_004", "Pages")})

        # Multi-provider disagreement in saved evidence must also reject
        saved_props.append({"canonical_id": "CON_001", "field_name": "Volume", "provider": "openaire", "proposed_value": "15", "match_confidence": "exact_doi"})
        res_disagree = evaluate_conservative_enrichments(
            consolidated_records=records,
            category_b_entries=b_rows[:1],
            category_c_entries=[],
            saved_provider_proposals=saved_props,
        )
        self.assertEqual(res_disagree["approved_count"], 0)
        self.assertIn("saved_provider_evidence_conflicting_non_null_values", res_disagree["deferred_entries"][0]["Deferral_Reasons"])

    def test_guards_for_types_html_entities_and_pipe_separators(self) -> None:
        self.assertTrue(is_forbidden_type_downgrade("PhD Thesis", "publication"))
        self.assertTrue(is_forbidden_type_downgrade("Master's Thesis", "thesis"))
        self.assertTrue(is_forbidden_type_downgrade("Journal Article", "journal-article | article | publication"))
        self.assertFalse(is_forbidden_type_downgrade("PhD Thesis", "PhD Thesis"))

        self.assertTrue(contains_pipe_separator("Cambridge | CUP"))
        self.assertTrue(contains_html_markup_or_entity("Journal &amp; Policy"))
        self.assertTrue(contains_html_markup_or_entity("<i>Baltic</i>"))
        self.assertFalse(contains_html_markup_or_entity("12-34"))

        self.assertFalse(is_valid_field_value("Volume", "1 | 2", "Journal Article")[0])
        self.assertFalse(is_valid_field_value("Issue", "2&amp;3", "Journal Article")[0])
        self.assertFalse(is_valid_field_value("Pages", "258", "Book")[0])
        self.assertTrue(is_valid_field_value("Issue", "XXXVII", "Journal Article")[0])

    def test_reversibility_versioned_exports_and_reading_note_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            r1 = _canon("CON_001", "Baltic Theory", "Author One", "2024", doi="10.9999/bt.1")
            r2 = _canon("CON_002", "Estonia Thesis", "Author Two", "2025", pub_type="Master's Thesis", doi="unavailable")
            con_p = inputs / "con.json"
            con_p.write_text(json.dumps({"columns": list(r1.keys()), "records": [r1, r2]}), encoding="utf-8")

            b_rows = [{
                "Priority_Tier": "P1_Core40_Enrichment",
                "In_Core_40": "True",
                "Canonical_ID": "CON_001",
                "Title": "Baltic Theory",
                "Field_Name": "Issue",
                "Original_Value": "unavailable",
                "Proposed_Value": "4",
                "Supporting_Providers": "crossref, openalex",
                "Supporting_Evidence_Ref": "https://api.crossref.org/works/example",
                "Match_Confidence": "exact_doi",
                "Verification_Date": "2026-11-29T08:00:00+00:00",
                "Audit_Status": "adequately_supported",
                "Review_Reason": "ok",
                "Rollback_Value": "unavailable",
                "Approval_Decision": "Pending",
            }]
            a_rows = [{
                "Priority_Tier": "P2_Core40_Normalization",
                "In_Core_40": "True",
                "Canonical_ID": "CON_001",
                "Title": "Baltic Theory",
                "Field_Name": "Publication_Type",
                "Original_Value": "Journal Article",
                "Proposed_Value": "journal-article | article | publication",
                "Supporting_Providers": "crossref, openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "equivalent_non_substantive",
                "Rollback_Value": "Journal Article",
                "Approval_Decision": "Pending",
            }]
            c_rows = [{
                "Priority_Tier": "P1_Core40_Conflict",
                "In_Core_40": "True",
                "Canonical_ID": "CON_002",
                "Title": "Estonia Thesis",
                "Field_Name": "Publisher",
                "Original_Value": "Tallinn University",
                "Proposed_Value": "Tallinn Univ Press",
                "Supporting_Providers": "openalex",
                "Match_Confidence": "exact_doi",
                "Audit_Status": "requires_manual_review",
                "Rollback_Value": "Tallinn University",
                "Approval_Decision": "Pending",
            }]
            app_p = inputs / "approval.xlsx"
            _build_mock_approval_wb(app_p, b_rows, a_rows, c_rows)

            a93_p = inputs / "a93_manifest.json"
            a93_p.write_text(json.dumps({"enrichment_audit_summary": {"uncertain_items": []}}), encoding="utf-8")
            a92_p = inputs / "a92_manifest.json"
            a92_p.write_text(json.dumps({"entries": [{"canonical_id": "CON_002", "field_name": "Journal_Title", "historical_value": "not_applicable", "proposed_value": "Repo", "supporting_provider": "openalex", "evidence_ref": "https://example.org", "match_confidence": "exact_doi", "conflict_classification": "non_journal_container_not_applicable", "applied_in_preview": False, "rollback_value": "not_applicable", "reason": "Skipped"}]}), encoding="utf-8")
            a91_p = inputs / "a91_props.json"
            a91_p.write_text(json.dumps({"proposals": [
                {"canonical_id": "CON_001", "field_name": "Issue", "provider": "crossref", "proposed_value": "4", "match_confidence": "exact_doi"},
                {"canonical_id": "CON_001", "field_name": "Issue", "provider": "openalex", "proposed_value": "4", "match_confidence": "exact_doi"},
            ]}), encoding="utf-8")
            ckpt_p = inputs / "ckpt.json"
            ckpt_p.write_text(json.dumps({"proposals": []}), encoding="utf-8")

            c40_wb = openpyxl.Workbook()
            ws_c40 = c40_wb.active
            ws_c40.title = "Revised Core 40"
            ws_c40.append(["Reading_Order", "Canonical_ID", "Author_and_Year", "Original_Title", "DOI_or_URL", "Primary_Category", "Normalized_Relevance_Score", "Recommended_NotebookLM_Notebook"])
            ws_c40.append([1, "CON_001", "Author One (2024)", "Baltic Theory", "https://example.org/1", "Theory", 90, "02"])
            ws_c40.append([2, "CON_002", "Author Two (2025)", "Estonia Thesis", "https://example.org/2", "Estonia", 85, "04"])
            c40_p = inputs / "core40.xlsx"
            c40_wb.save(c40_p)
            c40_wb.close()

            prog_wb = openpyxl.Workbook()
            ws_p = prog_wb.active
            ws_p.title = "Reading Progress"
            ws_p.append(["Canonical_ID", "Primary_Category", "Reading_Status", "Reading_Date", "Pages_Inspected", "My_Critical_Evaluation", "User_Approval_Status", "Recommended_NotebookLM_Notebook"])
            ws_p.append(["CON_001", "Theory", "Reading in progress", "2026-11-29", "1-12", "Strong path dependence argument", "Pending", "02"])
            prog_p = inputs / "reading_progress.xlsx"
            prog_wb.save(prog_p)
            prog_wb.close()
            prog_hash_before = hashlib.sha256(prog_p.read_bytes()).hexdigest()
            con_hash_before = hashlib.sha256(con_p.read_bytes()).hexdigest()

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = export_phase_a9_4_outputs(
                path_manager=pm,
                exports_dir=exports,
                consolidated_library_json=con_p,
                approval_workbook_xlsx=app_p,
                phase_a9_3_manifest_json=a93_p,
                phase_a9_2_manifest_json=a92_p,
                phase_a9_1_proposals_json=a91_p,
                phase_a9_2_checkpoint_json=ckpt_p,
                core40_revised_xlsx=c40_p,
                reading_progress_xlsx=prog_p,
            )

            self.assertEqual(len(res.exports), 7)
            self.assertEqual(res.summary["approved_count"], 1)
            self.assertEqual(res.summary["citation_readiness_upgrades"], 0)
            self.assertEqual(res.summary["phase_a9_2_pending_count"], 1)
            self.assertTrue(res.summary["rollback_verified"])
            self.assertEqual(hashlib.sha256(prog_p.read_bytes()).hexdigest(), prog_hash_before)
            self.assertEqual(hashlib.sha256(con_p.read_bytes()).hexdigest(), con_hash_before)

            # Verify JSON candidate status, preserved Publication_Type, and round-trip rollback
            ver_doc = json.loads(res.exports["final_academic_library_json"].path.read_text(encoding="utf-8"))
            self.assertEqual(ver_doc["authoritative_status"], "candidate_pending_final_review")
            self.assertEqual(ver_doc["records"][0]["Issue"], "4")
            self.assertEqual(ver_doc["records"][0]["Publication_Type"], "Journal Article")
            self.assertEqual(ver_doc["records"][1]["Publication_Type"], "Master's Thesis")
            self.assertEqual(ver_doc["records"][0]["Citation_Readiness"], "not_ready_metadata_only")

            man_doc = json.loads(res.exports["applied_metadata_change_manifest_json"].path.read_text(encoding="utf-8"))
            rolled = rollback_versioned_library(ver_doc["records"], man_doc["applied_changes"])
            orig_doc = json.loads(con_p.read_text(encoding="utf-8"))
            self.assertEqual(rolled, orig_doc["records"])

            # Verify CSV export
            with res.exports["final_academic_library_csv"].path.open("r", encoding="utf-8") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual(len(csv_rows), 2)
            self.assertEqual(csv_rows[0]["Issue"], "4")

            # Verify Core 40 workbook preserves existing user reading notes read-only
            c40_out = openpyxl.load_workbook(res.exports["core40_final_reading_list_xlsx"].path, read_only=True, data_only=True)
            c40_rows = list(c40_out["Core_40_Final_Reading_List"].iter_rows(values_only=True))
            hdr = list(c40_rows[0])
            self.assertEqual(c40_rows[1][hdr.index("Preserved_My_Critical_Evaluation")], "Strong path dependence argument")
            self.assertEqual(c40_rows[1][hdr.index("Issue")], "4")
            c40_out.close()

            # Verify existing helper remains consistent
            self.assertIn("CON_001", read_existing_reading_notes_readonly(prog_p))

        # Privacy check: new Phase A9.4 files add zero privacy findings
        a10 = build_phase_a10_privacy_inventory(REPO_ROOT)
        self.assertEqual(a10["secret_tokens_in_working_tree"], 0)
        rem_paths = {x["path"] for x in a10["remediation_items"]}
        self.assertNotIn("academic_pipeline/phase_a9_4_finalization.py", rem_paths)
        self.assertNotIn("academic_pipeline/phase_a9_4_outputs.py", rem_paths)
        self.assertNotIn("tests/test_phase_a9_4_finalization.py", rem_paths)


if __name__ == "__main__":
    unittest.main()
