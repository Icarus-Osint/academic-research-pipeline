"""Offline regression tests for Phase A6.1 reading calibration, thematic classification, reading protection, and Zotero safety."""

from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.paths import SafePathManager
from academic_pipeline.phase_a6_1_calibration import run_phase_a6_1_calibration
from academic_pipeline.reading_calibration import (
    build_foundational_works_audit_and_queue,
    build_zotero_import_safety_report,
    classify_source_genre,
    classify_thematic_categories,
    is_secondary_methodological_commentary,
    score_publication_relevance,
    select_calibrated_core_reading_list,
)
from academic_pipeline.reading_management import (
    build_protected_reading_progress_tables,
    load_reading_progress_files,
    recommend_primary_notebook,
)
from academic_pipeline.schema_v2 import SCHEMA_VERSION_V2, V2_SCHEMA_COLUMNS, FieldSentinel, compute_stable_fingerprint

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A6.1 tests")


def _rec(
    cid: str,
    title: str,
    authors: str,
    year: str,
    *,
    doi: str = "unavailable",
    pub_type: str = "Journal Article",
    geo: str = "Estonia; Latvia",
    depth: str = "abstract_inspected",
    abstract: str = "Substantive empirical analysis of external crisis and domestic policy reform.",
    rating: str = "A",
    origins: list[str] | None = None,
    tags: list[str] | None = None,
    record_id: str | None = None,
) -> dict:
    rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
    rec.update(
        {
            "Canonical_ID": cid,
            "Record_ID": record_id or cid,
            "Schema_Version": SCHEMA_VERSION_V2,
            "Source_Origin": (origins or ["historical_v1_csv_migration"])[0],
            "Original_Record_Reference": f"hist#{cid}",
            "Stable_Fingerprint": compute_stable_fingerprint(title, authors, doi, ""),
            "Original_Identifier": doi,
            "Normalized_Identifier": doi,
            "Identifier_Type": "doi" if doi != "unavailable" else "unavailable",
            "Contributing_Record_IDs_JSON": json.dumps([record_id or cid]),
            "Source_Origins_JSON": json.dumps(origins or ["historical_v1_csv_migration"]),
            "Merge_Decision_Status": "singleton_record",
            "Merge_Decision_Rationale": "Synthetic Phase A6.1 record",
            "Field_Provenance_Summary_JSON": "{}",
            "Conflicting_Values_JSON": "{}",
            "Title": title,
            "Authors": authors,
            "Authors_List_JSON": json.dumps([p.strip() for p in authors.split(";") if p.strip()]),
            "Publication_Year": year,
            "Canonical_Year": year,
            "Year_Note": "not_applicable",
            "Publication_Type": pub_type,
            "Version_Type": "published_version",
            "ISO_Language": "en",
            "Publication_Language": "English",
            "Geographic_Focus": geo,
            "Abstract_or_Description": abstract,
            "Research_Theme": title,
            "Relevance_Rating": rating,
            "DOI": doi,
            "Original_URL": f"https://example.org/{cid.lower()}",
            "Access_Status": "Open Access - Full Text",
            "Bibliographic_Verification_Status": "Verified",
            "Evidence_Depth": depth,
            "Claim_Provenance": "partially_supported" if depth != "metadata_only" else "provenance_unknown",
            "Metadata_Conflict_Status": "none_detected",
            "Special_Case_Flags_JSON": "[]",
            "Keywords_Tags_JSON": "[]",
            "Additional_Identifiers_JSON": "[]",
            "Local_Attachment_Ref": "unavailable",
            "Review_Required": depth == "metadata_only",
            "Review_Reason": "pending",
            "Citation_Readiness": "partial_text_supported" if depth == "partial_text_inspected" else "abstract_based_limited_use",
            "Thesis_Scope_Tags_JSON": json.dumps(tags or []),
        }
    )
    return rec


class PhaseA61CalibrationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_thematic_classification_and_genre_fixes(self) -> None:
        capoccia = _rec(
            "CON_136",
            "The Study of Critical Junctures: Theory, Narrative, and Counterfactuals in Historical Institutionalism",
            "Theorist, CJ; Theorist, RD",
            "2007",
            doi="10.5555/syn.cj.2007",
            geo="Theoretical / Comparative",
            tags=["historical_institutionalism"],
        )
        # No false 'act' substring match onto 'Counterfactuals'
        nb, _ = recommend_primary_notebook(capoccia)
        self.assertNotEqual(nb, "12 — Official Documents and Legislation")
        p_cat, sec_cats, p_nb, _snb, _st, _ = classify_thematic_categories(capoccia)
        self.assertEqual(p_cat, "Foundational Theory")
        self.assertIn("Research Methodology", sec_cats)
        self.assertEqual(p_nb, "02 — Theoretical Framework")

        # TheoristN & TheoristI MUST NOT be Research Methodology
        theoristn = _rec("CON_124", "Nationalism Reframed: Nationhood and the National Question in the New Europe", "Theorist, Nationalism", "1996", doi="10.5555/syn.nat.1996", pub_type="Book", geo="Post-Soviet")
        theoristi = _rec("CON_135", "Increasing Returns, Path Dependence, and the Study of Politics", "Theorist, Institutional", "2000", doi="10.5555/syn.inst.2000", geo="Theoretical / Comparative")
        self.assertEqual(classify_thematic_categories(theoristn)[0], "Foundational Theory")
        self.assertEqual(classify_thematic_categories(theoristi)[0], "Foundational Theory")

        # Scholarly monitoring report separated cleanly from primary legislation
        sazonov = _rec("CON_064", "Russia's Information Influence Operations in the Nordic - Baltic Region", "Monitor, Report", "2024", pub_type="Official Report", geo="Baltic; Russia")
        self.assertEqual(classify_source_genre(sazonov), "Scholarly Policy & Monitoring Report")
        self.assertNotEqual(classify_thematic_categories(sazonov)[0], "Primary Official Documents & Legislation")

        # Primary legal act recognized cleanly as Primary Official Document
        edu_act = _rec("CON_999", "Estonian Basic Schools and Upper Secondary Schools Act (2022 Amendments)", "Riigikogu", "2022", pub_type="Primary Legislation", geo="Estonia")
        self.assertEqual(classify_source_genre(edu_act), "Primary Official Document & Legislation")
        self.assertEqual(classify_thematic_categories(edu_act)[2], "12 — Official Documents and Legislation")

        # ACAD_178 / ACAD_179 secondary commentary guard
        seawright = _rec("CON_178", "Case Studies and Theory Development in the Social Sciences. By Alexander L. George", "Reviewer, Sample", "2008", doi="10.5555/syn.rev.2008", geo="Theoretical", record_id="ACAD_178")
        self.assertTrue(is_secondary_methodological_commentary(seawright))

    def test_type_sensitive_normalization_and_unknown_evidence_distinction(self) -> None:
        theorist = _rec("CON_125", "The second image reversed: the international sources of domestic politics", "Scholar, Theorist", "1978", doi="10.5555/syn.theory.1978", geo="Theoretical / Global")
        g_score = score_publication_relevance(theorist, primary_category="Foundational Theory", source_genre="Academic Literature")
        self.assertEqual(g_score["Applicable_Max_Points"], 60)  # RQ(30) + Theo(20) + Meth(10); Emp/Geo/Temp omitted
        self.assertGreaterEqual(g_score["Normalized_Relevance_Score"], 75.0)

        meta_only_no_abs = _rec(
            "CON_258",
            "Finnish tourists in Soviet Estonia: security considerations",
            "Historian, Sample",
            "2019",
            geo="unknown",
            depth="metadata_only",
            abstract="unavailable",
            rating="C",
        )
        m_score = score_publication_relevance(meta_only_no_abs, primary_category="Broader Baltic / Historical Context", source_genre="Academic Literature")
        self.assertTrue(m_score["Unknown_Evidence_Flag"])
        self.assertIn("Low_or_Peripheral", m_score["Relevance_Assessment_Status"])

        meta_only_topical = _rec(
            "CON_290",
            "Latvia education language transition after 2022",
            "Author, X",
            "2025",
            geo="Latvia",
            depth="metadata_only",
            abstract="unavailable",
            rating="B",
        )
        t_score = score_publication_relevance(meta_only_topical, primary_category="Latvia Case Studies", source_genre="Academic Literature")
        self.assertTrue(t_score["Unknown_Evidence_Flag"])
        self.assertIn("Provisional_Unknown_Evidence", t_score["Relevance_Assessment_Status"])

    def test_zero_irrelevant_padding_and_acquisition_queue(self) -> None:
        pool = [
            _rec("CON_118", "Securitizing Russian-speakers in Estonia and Latvia: The Frame-Policy Nexus", "AuthorAlpha, J.; AuthorBeta, K.", "2025", doi="10.5555/syn.core.2025", depth="partial_text_inspected"),
            _rec("CON_125", "The second image reversed", "Scholar, Theorist", "1978", doi="10.5555/syn.theory.1978", geo="Theoretical / Global"),
            _rec("CON_107", "Small Powers, Geopolitical Crisis and Hypersecuritisation: Latvia", "Researcher, Case B", "2023", doi="10.5555/syn.case.2023", geo="Latvia", depth="partial_text_inspected"),
            _rec("CON_120", "Silence or Voice? Explaining the Expressed Neutrality of Baltic Russophones", "Researcher, Minority", "2026", doi="10.5555/syn.minority.2026", geo="Estonia; Latvia", depth="partial_text_inspected"),
            _rec("CON_177", "Process-Tracing Methods", "Methodologist, A.; Methodologist, B.", "2019", doi="10.5555/syn.meth.2019", pub_type="Book", geo="Theoretical / Qualitative", depth="metadata_only"),
            _rec("CON_178", "Case Studies and Theory Development. By Sample Methodologist", "Reviewer, Sample", "2008", doi="10.5555/syn.rev.2008", geo="Theoretical", record_id="ACAD_178"),
            _rec("CON_264", "Export and cultural affinity in Russia", "Sahi̇n, Levent", "2020", geo="Russia", rating="D", abstract="Econometric trade gravity model.", depth="abstract_inspected"),
        ]
        revised, _all, summary = select_calibrated_core_reading_list(
            pool,
            target_count=40,
            active_reading_doi="10.5555/syn.core.2025",
        )
        selected_ids = [r["Canonical_ID"] for r in revised]
        self.assertEqual(selected_ids[0], "CON_118")
        self.assertIn("CON_125", selected_ids)
        self.assertIn("CON_177", selected_ids)
        self.assertNotIn("CON_178", selected_ids)
        self.assertNotIn("CON_264", selected_ids)
        self.assertEqual(summary["shortfall"], 35)  # never pads up to 40 with irrelevant records

        f_rows, acq = build_foundational_works_audit_and_queue(
            pool,
            revised,
            foundational_specs=[
                ("Sample Methodologists (2005) — Missing Classic", lambda r: "missing_classic_marker" in str(r.get("Title", "")).lower(), "Queued missing primary text."),
            ],
            missing_methodology_placeholders=[
                {
                    "Queue_ID": "ACQ_001",
                    "Priority": "P1 — Missing Methodology Classic",
                    "Target_Category": "Research Methodology (03 — Research Methodology)",
                    "Item_Title_or_Description": "Missing Primary Methodology Text",
                    "Library_Presence": "Missing",
                    "Identifier_Status": "not_yet_verified — verify ISBN/publisher manually before adding to Zotero",
                    "Action_Required": "Acquire directly.",
                }
            ],
        )
        gb = f_rows[0]
        self.assertEqual(gb["Library_Status"], "MISSING_FROM_CONSOLIDATED_LIBRARY")
        self.assertTrue(any(q["Queue_ID"] == "ACQ_001" and "not_yet_verified" in q["Identifier_Status"] for q in acq))

    def test_protected_reading_progress_archive_id_shift_conflicts_and_zero_auto_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb1_path = root / "Reading_Progress_v1.xlsx"
            wb2_path = root / "Reading_Progress_v2.xlsx"

            def _make_tracker(path: Path, rows: list[list[str]]) -> None:
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.title = "Reading Progress"
                ws.append(["Canonical_ID", "DOI_or_URL", "Author_and_Year", "Original_Title", "Reading_Status", "Pages_Inspected", "My_Critical_Evaluation", "User_Approval_Status"])
                for r in rows:
                    ws.append(r)
                wb.save(path)
                wb.close()

            # Workbook 1: CON_900 was removed from Core 40; CON_118 has a conflict vs wb2; CON_OLD shifted Canonical_ID -> CON_125 matching via DOI
            _make_tracker(
                wb1_path,
                [
                    ["CON_118", "https://doi.org/10.5555/syn.core.2025", "AuthorAlpha; AuthorBeta (2025)", "Securitizing Russian-speakers", "Relevant sections reviewed", "pp. 1-10", "Version 1 note", "Approved for specific claim"],
                    ["CON_900", "https://doi.org/10.9999/removed", "Old Author (2020)", "Removed Publication With Notes", "Notes completed", "pp. 12-20", "Valuable note must NEVER vanish", "Pending manual confirmation"],
                    ["CON_OLD_999", "https://doi.org/10.5555/syn.theory.1978", "Theorist (1978)", "The second image reversed", "Abstract reviewed", "pp. 881-890", "Survived ID change!", "Pending manual confirmation"],
                ],
            )
            # Workbook 2 has conflicting My_Critical_Evaluation on CON_118
            _make_tracker(
                wb2_path,
                [
                    ["CON_118", "https://doi.org/10.5555/syn.core.2025", "AuthorAlpha; AuthorBeta (2025)", "Securitizing Russian-speakers", "Relevant sections reviewed", "pp. 1-10", "Version 2 conflicting note", "Approved for specific claim"],
                ],
            )

            loaded = load_reading_progress_files([wb1_path, wb2_path])
            self.assertEqual(len(loaded.tracker_conflicts), 1)
            self.assertEqual(loaded.tracker_conflicts[0]["Canonical_ID"], "CON_118")

            records = [
                _rec("CON_118", "Securitizing Russian-speakers", "AuthorAlpha; AuthorBeta", "2025", doi="10.5555/syn.core.2025", depth="partial_text_inspected"),
                _rec("CON_125", "The second image reversed", "Scholar, Theorist", "1978", doi="10.5555/syn.theory.1978", geo="Theoretical / Global"),
                _rec("CON_900", "Removed Publication With Notes", "Old Author", "2020", doi="10.9999/removed", depth="metadata_only"),
            ]
            revised_core, _all, _sum = select_calibrated_core_reading_list(records[:2], target_count=40, active_reading_doi="10.5555/syn.core.2025")
            active, archived, conflicts = build_protected_reading_progress_tables(
                revised_core_rows=revised_core,
                consolidated_records=records,
                loaded_progress=loaded,
            )

            row_125 = next(r for r in active if r["Canonical_ID"] == "CON_125")
            self.assertEqual(row_125["My_Critical_Evaluation"], "Survived ID change!")
            self.assertIn("doi_fallback_canonical_id_changed", row_125["Identity_Match_Method"])

            # User notes/status on CON_118 NEVER auto-upgrade System_Citation_Readiness!
            row_118 = next(r for r in active if r["Canonical_ID"] == "CON_118")
            self.assertEqual(row_118["System_Citation_Readiness"], "partial_text_supported")
            self.assertEqual(row_118["Tracker_Conflict_Flag"], "CONFLICT_REVIEW_REQUIRED")

            # Removed publication CON_900 saved permanently in Archived Reading History!
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0]["Previous_Canonical_ID"], "CON_900")
            self.assertEqual(archived[0]["My_Critical_Evaluation"], "Valuable note must NEVER vanish")
            self.assertEqual(archived[0]["Core_Membership_Status"], "Removed_from_Core_40_History_Preserved")
            self.assertEqual(len(conflicts), 1)

    def test_zotero_import_safety_and_end_to_end_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            records = [
                _rec("CON_118", "Securitizing Russian-speakers in Estonia and Latvia: The Frame-Policy Nexus", "AuthorAlpha; AuthorBeta", "2025", doi="10.5555/syn.core.2025", depth="partial_text_inspected", origins=["historical_v1_csv_migration", "zotero_ris_export"]),
                _rec("CON_125", "The second image reversed", "Scholar, Theorist", "1978", doi="10.5555/syn.theory.1978", geo="Theoretical / Global"),
                _rec("CON_107", "Small Powers, Geopolitical Crisis and Hypersecuritisation: Latvia", "Researcher, Case B", "2023", doi="10.5555/syn.case.2023", geo="Latvia", depth="partial_text_inspected"),
                _rec("CON_120", "Silence or Voice? Explaining Baltic Russophones", "Researcher, Minority", "2026", doi="10.5555/syn.minority.2026", depth="partial_text_inspected"),
                _rec("CON_103", "On semiotics of monument removal", "AuthorC; AuthorD", "2025", doi="10.5555/syn.comp.2025"),
            ]
            con_json = inputs / "consolidated.json"
            new_ris = inputs / "New_Zotero_Sources.ris"
            orig_ris = inputs / "previous_snapshot.ris"
            con_json.write_text(json.dumps({"records": records}, ensure_ascii=False), encoding="utf-8")
            new_ris.write_text("TY  - JOUR\nDO  - 10.5555/SYN.THEORY.1978\nER  - \n\nTY  - JOUR\nDO  - 10.5555/SYN.CASE.2023\nER  - \n", encoding="utf-8")
            orig_ris.write_text("TY  - JOUR\nDO  - 10.5555/syn.core.2025\nER  - \n", encoding="utf-8")

            report_md, meta = build_zotero_import_safety_report(
                consolidated_records=records,
                existing_new_zotero_ris_path=new_ris,
                original_ris_path=orig_ris,
                manual_zotero_dois=(("10.5555/SYN.CASE.2023", "ResearcherB (2023) — Sample Case"),),
            )
            self.assertEqual(meta["import_status"], "PENDING_UPDATED_INVENTORY_RECONCILIATION")
            self.assertFalse(meta["guaranteed_duplicate_free_against_live_zotero"])
            self.assertFalse(meta["live_zotero_db_accessed"])
            self.assertIn("10.5555/SYN.CASE.2023", report_md)

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = run_phase_a6_1_calibration(
                consolidated_json_path=con_json,
                path_manager=pm,
                exports_dir=exports,
                existing_new_zotero_ris_path=new_ris,
                original_zotero_ris_path=orig_ris,
            )
            self.assertEqual(res.summary["exported_file_count"], 9)
            wb = openpyxl.load_workbook(res.exports["revised_core_40_xlsx"].path)
            self.assertEqual(wb.sheetnames, ["Revised Core 40", "Category Allocation Summary", "Foundational Works Review"])
            wb.close()

            wb_rp = openpyxl.load_workbook(res.exports["revised_reading_progress_xlsx"].path)
            self.assertEqual(wb_rp.sheetnames, ["Reading Progress", "Archived Reading History", "Tracker Conflict Review"])
            wb_rp.close()

        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/exports/Revised_Core_40_Reading_List.xlsx"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
