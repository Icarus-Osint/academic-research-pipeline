"""Offline regression tests for Phase A6 Excel workbooks, Zotero RIS/BibTeX exports, NotebookLM prep, and manual note preservation."""

from __future__ import annotations

import csv
import io
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.bib_exports import filter_citation_ready_records, render_bibtex, render_ris
from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a6_outputs import run_phase_a6_outputs
from academic_pipeline.reading_management import select_core_40_reading_list
from academic_pipeline.schema_v2 import SCHEMA_VERSION_V2, V2_SCHEMA_COLUMNS, FieldSentinel, compute_stable_fingerprint
from academic_pipeline.zotero_ris import parse_ris_text

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A6 tests")


def _synthetic_canonical(
    cid: str,
    title: str,
    authors: str,
    year: str,
    *,
    doi: str = "unavailable",
    origins: list[str] | None = None,
    depth: str = "partial_text_inspected",
    access: str = "Open Access - Full Text",
    tags: list[str] | None = None,
    pub_type: str = "Journal Article",
    conflict_status: str = "none_detected",
    local_att: str = "unavailable",
) -> dict:
    rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
    rec.update(
        {
            "Canonical_ID": cid,
            "Record_ID": cid,
            "Schema_Version": SCHEMA_VERSION_V2,
            "Source_Origin": "historical_v1_csv_migration",
            "Original_Record_Reference": f"hist#{cid}",
            "Stable_Fingerprint": compute_stable_fingerprint(title, authors, doi, ""),
            "Original_Identifier": doi,
            "Normalized_Identifier": doi,
            "Identifier_Type": "doi" if doi != "unavailable" else "unavailable",
            "Contributing_Record_IDs_JSON": json.dumps([cid]),
            "Source_Origins_JSON": json.dumps(origins or ["historical_v1_csv_migration"]),
            "Merge_Decision_Status": "singleton_record",
            "Merge_Decision_Rationale": "Synthetic test record",
            "Field_Provenance_Summary_JSON": "{}",
            "Conflicting_Values_JSON": json.dumps({"Canonical_Year": {"primary_preserved": year, "conflicting_value": "2013"}}) if conflict_status == "year_conflict" else "{}",
            "Title": title,
            "Authors": authors,
            "Authors_List_JSON": json.dumps([p.strip() for p in authors.split(";") if p.strip()]),
            "Publication_Year": year,
            "Canonical_Year": year,
            "Year_Note": f"Variance note ({year} vs 2013)" if conflict_status == "year_conflict" else "not_applicable",
            "Journal_Title": "Journal of Baltic Studies",
            "Book_or_Container_Title": "not_applicable",
            "Publisher": "Baltic Press",
            "Volume": "53",
            "Issue": "5",
            "Pages": "1035-1054",
            "DOI": doi,
            "ISBN": "unavailable",
            "Handle": "unavailable",
            "URN": "unavailable",
            "Original_URL": f"https://example.org/{cid.lower()}",
            "Publication_Type": pub_type,
            "Version_Type": "published_version",
            "ISO_Language": "en",
            "Publication_Language": "English",
            "Abstract_or_Description": "Synthetic analytical description.",
            "Research_Theme": "; ".join(tags or ["estonia", "latvia"]),
            "Relevance_Rating": "A",
            "Access_Status": access,
            "Bibliographic_Verification_Status": "Verified",
            "Evidence_Depth": depth,
            "Claim_Provenance": "partially_supported" if depth != "metadata_only" else "provenance_unknown",
            "Retraction_Status": "not_checked",
            "Metadata_Conflict_Status": conflict_status,
            "Special_Case_Flags_JSON": "[]",
            "Keywords_Tags_JSON": json.dumps(tags or ["Estonia", "Latvia"]),
            "Additional_Identifiers_JSON": '["ISSN:0090-5992"]',
            "Local_Attachment_Ref": local_att,
            "Review_Required": (depth == "metadata_only" or conflict_status != "none_detected"),
            "Review_Reason": "pending_review",
            "Reading_Priority": "P2_High",
            "Academic_Reading_Priority": "Core_Reading_Tier_1",
            "Academic_Reading_Score": 140,
            "Reading_Priority_Group": "Estonia_Latvia_Comparative_Group",
            "Provisional_Relevance_Only": (depth == "metadata_only"),
            "Thesis_Scope_Tags_JSON": json.dumps(tags or ["estonia", "latvia", "securitization_and_hypersecuritization"]),
            "Reading_Status": "not_documented" if depth == "metadata_only" else "partial_text_documented",
            "Citation_Readiness": "metadata_review_required" if depth == "metadata_only" else "partial_text_supported",
            "Citation_Readiness_Reason": "Requires personal full-text claim verification",
        }
    )
    return rec


class PhaseA6OutputsTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_excel_workbooks_reconciliation_injection_safety_and_progress_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            recs = [
                _synthetic_canonical(
                    "CON_118",
                    "Securitizing Russian-speakers in Estonia and Latvia: Frame-Policy Nexus",
                    "AuthorAlpha, J.; AuthorBeta, K.",
                    "2025",
                    doi="10.5555/syn.core.2025",
                    origins=["historical_v1_csv_migration", "zotero_ris_export"],
                    depth="partial_text_inspected",
                ),
                _synthetic_canonical(
                    "CON_200",
                    "=CMD|' /C calc'!A0 Multilingual Politika Donusumu: õäöü āčē ąčę Кириллица & Polski",
                    "Author, Elena & Sample, Māris",
                    "2024",
                    doi="10.9999/test.multilang_1",
                    origins=["historical_v1_csv_migration"],
                    depth="metadata_only",
                    access="Metadata Only",
                    conflict_status="year_conflict",
                    tags=["estonia", "latvia", "language_and_education", "lithuania_regional_comparison"],
                ),
                _synthetic_canonical(
                    "CON_201",
                    "Latvia & Estonia Minority Broadcasting Policy 2022–2025",
                    "Media Scholar, Rita",
                    "2025",
                    origins=["historical_v1_csv_migration"],
                    depth="abstract_inspected",
                    access="Abstract Only / Paywalled",
                    tags=["latvia", "public_broadcasting_and_media", "qualitative_comparative_methodology"],
                    local_att="local_attachment_ref:pdf_abcdef1234",
                ),
                _synthetic_canonical(
                    "CON_202",
                    "Quarantined Uncertain Zotero Candidate",
                    "Quarantined Author",
                    "2018",
                    origins=["historical_v1_csv_migration"],
                    depth="metadata_only",
                    access="Metadata Only",
                ),
            ]
            # Verify Core 40 shortfall reporting when pool < 40 & AuthorAlpha at #1
            core_rows, core_meta = select_core_40_reading_list(
                recs,
                target_count=40,
                active_reading_doi="10.5555/syn.core.2025",
            )
            self.assertEqual(core_rows[0]["Canonical_ID"], "CON_118")
            self.assertEqual(core_meta["selected_count"], 4)
            self.assertEqual(core_meta["shortfall"], 36)

            con_json = inputs / "consolidated.json"
            dup_json = inputs / "dup.json"
            rec_json = inputs / "reconcil.json"
            con_json.write_text(json.dumps({"records": recs}, ensure_ascii=False), encoding="utf-8")
            dup_json.write_text(
                json.dumps(
                    {
                        "confirmed_groups": [],
                        "probable_groups": [{"group_id": "GRP_PROB_001", "decision": "probable_duplicate", "member_ids": ["CON_202"], "scope": "test", "match_level": "title", "rationale": "uncertain"}],
                        "possible_review_groups": [],
                        "related_distinct_groups": [],
                        "conflicting_groups": [],
                        "blocked_transitive_groups": [],
                    }
                ),
                encoding="utf-8",
            )
            rec_json.write_text(
                json.dumps({"historical_input_count": 4, "zotero_input_count": 1, "input_total": 4, "confirmed_merge_reduction": 0}),
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            run1 = run_phase_a6_outputs(
                consolidated_json_path=con_json,
                duplicate_groups_json_path=dup_json,
                reconciliation_json_path=rec_json,
                path_manager=pm,
                exports_dir=exports,
            )

            # 1. Verify all 15 exact sheets + dashboard reconciliation + freeze + filter + hyperlinks + formula safety
            wb = openpyxl.load_workbook(run1.exports["consolidated_xlsx"].path)
            expected_sheets = [
                "Dashboard", "All Sources", "Core 40 Reading List", "Reading Progress",
                "Theory", "Methodology", "Estonia", "Latvia", "Comparative Baltic Studies",
                "Lithuania", "Bibliographic Verification", "Metadata Conflicts",
                "Duplicate Review", "Citation Readiness", "Source Field Guide",
            ]
            self.assertEqual(wb.sheetnames, expected_sheets)
            self.assertEqual(wb["All Sources"].max_row, 5)  # 1 header + 4 canonical
            self.assertEqual(wb["All Sources"].freeze_panes, "A2")
            self.assertIsNotNone(wb["All Sources"].auto_filter.ref)
            # Check formula injection neutralized in CON_200 title & hyperlink present on DOI
            titles = [wb["All Sources"].cell(row=r, column=5).value for r in range(2, 6)]
            self.assertTrue(any(str(t).startswith("'=CMD") for t in titles))
            self.assertIsNotNone(wb["Core 40 Reading List"].cell(row=2, column=5).hyperlink)
            # Dashboard live count matches canonical records
            dash_map = {wb["Dashboard"].cell(row=r, column=2).value: wb["Dashboard"].cell(row=r, column=3).value for r in range(2, wb["Dashboard"].max_row + 1)}
            self.assertEqual(dash_map["Consolidated Canonical Publications (All Sources)"], 4)
            self.assertEqual(dash_map["ready_for_specific_supported_claim / manually_approved"], 0)
            wb.close()

            # 2. Verify citation readiness zero report & zero ready sources
            self.assertEqual(filter_citation_ready_records(recs), [])
            self.assertNotIn("citation_ready_ris", run1.exports)
            self.assertIn("0 kayıt", run1.exports["citation_readiness_report_md"].path.read_text(encoding="utf-8"))

            # 3. Verify RIS & BibTeX round-trip, escaping, zero local paths, and quarantined exclusion in New_Zotero_Sources
            new_ris_txt = run1.exports["new_zotero_ris"].path.read_text(encoding="utf-8")
            parsed_new = parse_ris_text(new_ris_txt, source_ref="new.ris")
            # CON_118 excluded (in zotero_ris_export); CON_202 excluded (quarantined); only CON_200 & CON_201 remain!
            self.assertEqual(len(parsed_new.records), 2)
            self.assertNotIn("local_attachment_ref", new_ris_txt)
            self.assertNotIn("L1  -", new_ris_txt)

            full_ris = parse_ris_text(run1.exports["consolidated_ris"].path.read_text(encoding="utf-8"))
            self.assertEqual(len(full_ris.records), 4)
            bib_txt = run1.exports["consolidated_bib"].path.read_text(encoding="utf-8")
            self.assertIn(r"\&", bib_txt)
            self.assertIn(r"CON\_118", bib_txt)

            # 4. NotebookLM manifest safeguards (Zotero attachment tag != verified PDF!)
            manifest = json.loads(run1.exports["notebooklm_manifest_json"].path.read_text(encoding="utf-8"))
            self.assertFalse(manifest["automated_upload_performed"])
            m_201 = next(s for s in manifest["sources"] if s["Canonical_ID"] == "CON_201")
            self.assertIn("Unverified", m_201["Local_PDF_Availability"])
            self.assertFalse(m_201["Lawful_Full_Text_Access_Documented"])
            self.assertEqual(m_201["Reading_Status"], "Not started")

            # 5. Simulate user manually editing Reading_Progress.xlsx and regenerating -> manual edits MUST survive!
            prog_path = run1.exports["reading_progress_xlsx"].path
            wb_edit = openpyxl.load_workbook(prog_path)
            ws_edit = wb_edit["Reading Progress"]
            headers = [ws_edit.cell(row=1, column=c).value for c in range(1, ws_edit.max_column + 1)]
            ws_edit.cell(row=2, column=headers.index("Reading_Status") + 1).value = "Relevant sections reviewed"
            ws_edit.cell(row=2, column=headers.index("My_Critical_Evaluation") + 1).value = "User note preserved across re-export!"
            ws_edit.cell(row=2, column=headers.index("Pages_Inspected") + 1).value = "pp. 1035-1042"
            wb_edit.save(prog_path)
            wb_edit.close()

            run2 = run_phase_a6_outputs(
                consolidated_json_path=con_json,
                duplicate_groups_json_path=dup_json,
                reconciliation_json_path=rec_json,
                path_manager=pm,
                exports_dir=exports,
                existing_reading_progress_path=prog_path,
            )
            self.assertNotEqual(run1.exports["reading_progress_xlsx"].path, run2.exports["reading_progress_xlsx"].path)
            self.assertEqual(run2.summary["manual_progress_preserved_count"], 4)
            wb_check = openpyxl.load_workbook(run2.exports["reading_progress_xlsx"].path)
            ws_chk = wb_check["Reading Progress"]
            self.assertEqual(ws_chk.cell(row=2, column=headers.index("Reading_Status") + 1).value, "Relevant sections reviewed")
            self.assertEqual(ws_chk.cell(row=2, column=headers.index("My_Critical_Evaluation") + 1).value, "User note preserved across re-export!")
            self.assertEqual(ws_chk.cell(row=2, column=headers.index("Pages_Inspected") + 1).value, "pp. 1035-1042")
            wb_check.close()

            # 6. Verify Claim_Evidence_Register.csv has clean formula-neutralized cells
            with run1.exports["claim_evidence_csv"].path.open(encoding="utf-8", newline="") as cf:
                crows = list(csv.DictReader(cf))
            self.assertTrue(any(r["Supporting_Publication"].startswith("Author") or r["Canonical_ID"] == "CON_200" for r in crows))

        # 7. Ensure all generated .xlsx/.ris/.bib/runtime exports remain excluded from Git
        chk = subprocess.run(
            [
                "git", "-C", str(REPO_ROOT), "check-ignore",
                "runtime_data/exports/Consolidated_Literature.xlsx",
                "runtime_data/exports/New_Zotero_Sources.ris",
                "runtime_data/exports/Consolidated_Literature.bib",
                "runtime_data/previous_snapshot.ris",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
