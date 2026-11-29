"""Offline regression tests for final Zotero inventory reconciliation following Phase A9.4."""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a9_3_quality import build_phase_a10_privacy_inventory
from academic_pipeline.zotero_final_reconciliation import (
    export_final_zotero_reconciliation,
    reconcile_fresh_zotero_inventory,
)
from tests.test_zotero_inventory_reconciliation import _canon as _base_canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Zotero final reconciliation tests")


def _canon(cid: str, title: str, authors: str, year: str, **kwargs):
    rec = _base_canon(cid, title, authors, year, **kwargs)
    rec["Volume"] = kwargs.get("volume", "unavailable")
    rec["Issue"] = kwargs.get("issue", "unavailable")
    rec["Pages"] = kwargs.get("pages", "unavailable")
    return rec


def _ris_entry(ty: str, title: str, *, au: str = "", py: str = "", doi: str = "", vl: str = "", is_: str = "", sp: str = "", ep: str = "") -> str:
    lines = [f"TY  - {ty}", f"TI  - {title}"]
    if au:
        lines.append(f"AU  - {au}")
    if py:
        lines.append(f"PY  - {py}")
    if doi:
        lines.append(f"DO  - {doi}")
    if vl:
        lines.append(f"VL  - {vl}")
    if is_:
        lines.append(f"IS  - {is_}")
    if sp:
        lines.append(f"SP  - {sp}")
    if ep:
        lines.append(f"EP  - {ep}")
    lines.append("ER  - ")
    return "\n".join(lines) + "\n"


class ZoteroFinalReconciliationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_confirmed_doi_dup_title_only_dups_and_all_sync_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            # Build 4 canonical records covering sync buckets + 1 confirmed DOI dup + 2 title-only pairs
            con_records = [
                _canon("CON_001", "Alpha Article", "Author One", "2024", doi="10.9999/sync.1"),
                _canon("CON_002", "Beta Article", "Author Two", "2024", doi="10.9999/sync.2"),
                _canon("CON_003", "Gamma Article", "Author Three", "2024", doi="10.9999/sync.3"),
                _canon("CON_004", "Delta Shadow Study", "Author, SampleDup", "2024", doi="10.9999/dup.4"),
            ]
            cand_records = [dict(r) for r in con_records]
            cand_records[0]["Volume"] = "12"
            cand_records[1]["Issue"] = "3"
            cand_records[2]["Pages"] = "10-20"
            cand_records[3]["Pages"] = "30-45"

            auth_p = inputs / "auth.json"
            cand_p = inputs / "cand.json"
            man_p = inputs / "man.json"
            auth_p.write_text(json.dumps({"records": con_records}), encoding="utf-8")
            cand_p.write_text(json.dumps({"records": cand_records}), encoding="utf-8")
            man_p.write_text(
                json.dumps(
                    {
                        "applied_changes": [
                            {"canonical_id": "CON_001", "in_core_40": True, "title": "Alpha Article", "field_name": "Volume", "original_value": "unavailable", "applied_value": "12", "supporting_providers": "crossref, openalex", "evidence_ref": "mock://1"},
                            {"canonical_id": "CON_002", "in_core_40": False, "title": "Beta Article", "field_name": "Issue", "original_value": "unavailable", "applied_value": "3", "supporting_providers": "crossref, openalex", "evidence_ref": "mock://2"},
                            {"canonical_id": "CON_003", "in_core_40": False, "title": "Gamma Article", "field_name": "Pages", "original_value": "unavailable", "applied_value": "10-20", "supporting_providers": "crossref, openalex", "evidence_ref": "mock://3"},
                            {"canonical_id": "CON_004", "in_core_40": False, "title": "Delta Shadow Study", "field_name": "Pages", "original_value": "unavailable", "applied_value": "30-45", "supporting_providers": "crossref, openalex", "evidence_ref": "mock://4"},
                        ],
                        "deferred_category_b": [
                            {"In_Core_40": True, "Canonical_ID": "CON_001", "Title": "Alpha Article", "Field_Name": "Publisher", "Proposed_Value": "Example Press", "Audit_Status": "adequately_supported", "Deferral_Reasons": "field_not_in_allowed_set:Publisher"}
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # Previous RIS: first 5 records (confirmed DOI dup on 10.9999/dup.4 + 2 title-only pairs? Put 1 title-only pair + 1 confirmed DOI dup)
            prev_text = (
                _ris_entry("ELEC", "Delta Shadow Study", doi="10.9999/dup.4")
                + _ris_entry("JOUR", "Delta Shadow Study", au="Author, SampleDup", py="2024", doi="10.9999/dup.4")
                + _ris_entry("JOUR", "Baltic Title Duplicate")
                + _ris_entry("RPRT", "Baltic Title Duplicate", au="Author, TitleDup", py="2018")
            )
            # Exported 198 equivalent: 3 synced/conflict/missing records
            exp_text = (
                _ris_entry("JOUR", "Alpha Article", au="Author One", py="2024", doi="10.9999/sync.1")          # missing VL -> supported_missing_field_update
                + _ris_entry("JOUR", "Beta Article", au="Author Two", py="2024", doi="10.9999/sync.2", is_="3") # matches -> already_synchronized
                + _ris_entry("JOUR", "Gamma Article", au="Author Three", py="2024", doi="10.9999/sync.3", sp="11", ep="22") # differs -> conflicting_existing_value
            )
            fresh_text = prev_text + exp_text

            prev_p = inputs / "prev.ris"
            exp_p = inputs / "exp198.ris"
            fresh_p = inputs / "fresh.ris"
            prev_p.write_text(prev_text, encoding="utf-8")
            exp_p.write_text(exp_text, encoding="utf-8")
            fresh_p.write_text(fresh_text, encoding="utf-8")

            rec = reconcile_fresh_zotero_inventory(
                fresh_ris_path=fresh_p,
                previous_85_ris_path=prev_p,
                exported_198_ris_path=exp_p,
                authoritative_library_json=auth_p,
                phase_a9_4_library_json=cand_p,
                phase_a9_4_manifest_json=man_p,
                core40_ids=["CON_001"],
            )
            s = rec["summary"]
            self.assertTrue(s["first_85_exact_prefix_match"])
            self.assertTrue(s["remaining_198_exact_membership_match"])
            self.assertEqual(s["confirmed_doi_duplicate_pairs"], 1)
            self.assertEqual(s["unresolved_title_duplicate_pairs"], 1)
            self.assertEqual(s["supported_missing_field_updates_count"], 1)  # CON_001 Volume
            self.assertEqual(s["already_synchronized_count"], 1)             # CON_002 Issue
            self.assertEqual(s["conflicting_existing_values_count"], 1)      # CON_003 Pages
            self.assertEqual(s["ambiguous_record_matches_count"], 1)         # CON_004 matches 2 Zotero dup items
            self.assertEqual(s["manual_approval_deferred_count"], 1)
            self.assertFalse(s["phase_a9_4_auto_promoted"])

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            exported = export_final_zotero_reconciliation(
                path_manager=pm,
                exports_dir=exports,
                fresh_ris_path=fresh_p,
                previous_85_ris_path=prev_p,
                exported_198_ris_path=exp_p,
                authoritative_library_json=auth_p,
                phase_a9_4_library_json=cand_p,
                phase_a9_4_manifest_json=man_p,
                core40_ids=["CON_001"],
            )
            self.assertEqual(len(exported.exports), 5)

            guide_md = exported.exports["zotero_manual_synchronization_guide_md"].path.read_text(encoding="utf-8")
            self.assertIn("Merge Items", guide_md)
            self.assertIn("DO_NOT_AUTO_MERGE", guide_md)
            self.assertIn("NOT** bulk re-import", guide_md)

            report_md = exported.exports["final_zotero_reconciliation_report_md"].path.read_text(encoding="utf-8")
            self.assertIn("Ready for explicit user approval", report_md)
            self.assertIn("Auto-Promoted Status:** `False`", report_md)

            dup_wb = openpyxl.load_workbook(exported.exports["zotero_duplicate_review_xlsx"].path, read_only=True)
            self.assertEqual(dup_wb.sheetnames, ["Confirmed_DOI_Duplicates", "Unresolved_Title_Duplicates", "RIS_RoundTrip_Type_Notes"])
            dup_wb.close()

        a10 = build_phase_a10_privacy_inventory(REPO_ROOT)
        self.assertEqual(a10["secret_tokens_in_working_tree"], 0)
        rem_paths = {x["path"] for x in a10["remediation_items"]}
        self.assertNotIn("academic_pipeline/zotero_final_reconciliation.py", rem_paths)
        self.assertNotIn("tests/test_zotero_final_reconciliation.py", rem_paths)


if __name__ == "__main__":
    unittest.main()
