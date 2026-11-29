"""Offline regression tests for Phase A5 Zotero RIS parsing, conservative deduplication, and consolidation."""

from __future__ import annotations

import csv
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from academic_pipeline.consolidation import run_phase_a5_consolidation
from academic_pipeline.deduplication import (
    DuplicateDecision,
    compare_records,
    run_deduplication,
)
from academic_pipeline.evidence import AccessStatus, ClaimProvenance, EvidenceDepth
from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import (
    SCHEMA_VERSION_V2,
    V2_SCHEMA_COLUMNS,
    CitationReadiness,
    FieldSentinel,
    MetadataConflictStatus,
    ReadingStatus,
    RetractionStatus,
    VersionType,
    compute_stable_fingerprint,
)
from academic_pipeline.zotero_ris import (
    map_ris_to_v2_record,
    parse_ris_text,
    sanitize_attachment_reference,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A5 tests")


class PhaseA5ZoteroAndDedupTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_ris_parsing_multiline_editors_malformed_attachment_privacy_and_v2_mapping(self) -> None:
        fx = json.loads((FIXTURES_DIR / "sanitized_phase_a5.json").read_text(encoding="utf-8"))
        parsed = parse_ris_text(fx["ris_text_multiline_and_malformed"], source_ref="synthetic.ris")
        self.assertEqual(len(parsed.records), 1)
        self.assertGreaterEqual(len(parsed.rejected_blocks), 2)
        self.assertEqual(parsed.multiline_continuations, 2)
        rec = parsed.records[0]
        self.assertIn("Multiline Subtitle Continuation", rec.title)
        self.assertIn("two physical lines", rec.abstract or "")
        self.assertEqual(rec.authors, ("AuthorAlpha, J.", "AuthorBeta, K."))
        self.assertEqual(rec.editors, ("Editor, Sample",))
        self.assertEqual(rec.doi, "10.5555/syn.core.2025")
        self.assertEqual(rec.issns, ("0090-5992",))
        self.assertEqual(rec.isbns, ("9780306406157",))
        self.assertIsNone(rec.zotero_item_key_raw)

        # Private attachment path must be anonymized and never leak local folder paths
        safe_att = sanitize_attachment_reference("D:\\PrivateFolder\\Nested\\my_paper.pdf")
        self.assertTrue(safe_att.startswith("local_attachment_ref:pdf_"))
        self.assertNotIn("PrivateFolder", safe_att)

        # Mapped v2 record retains strict metadata-only / uninspected citation restrictions
        v2 = map_ris_to_v2_record(rec, record_id="ZOT_001")
        self.assertEqual(v2["Zotero_Source_Key"], FieldSentinel.UNAVAILABLE.value)
        self.assertEqual(v2["Evidence_Depth"], EvidenceDepth.METADATA_ONLY.value)
        self.assertEqual(v2["Reading_Status"], ReadingStatus.NOT_DOCUMENTED.value)
        self.assertEqual(v2["Claim_Provenance"], ClaimProvenance.PROVENANCE_UNKNOWN.value)
        self.assertEqual(v2["Citation_Readiness"], CitationReadiness.METADATA_REVIEW_REQUIRED.value)
        self.assertNotEqual(v2["Access_Status"], AccessStatus.OPEN_ACCESS_FULL_TEXT.value)
        self.assertNotIn("PrivateDrive", v2["Local_Attachment_Ref"])

    def test_conservative_deduplication_distinctions_and_anti_transitive_blocking(self) -> None:
        fx = json.loads((FIXTURES_DIR / "sanitized_phase_a5.json").read_text(encoding="utf-8"))
        p = fx["synthetic_v2_pairs"]

        # Exact DOI duplicate with year variance
        c_doi = compare_records(p["doi_exact_a"], p["doi_exact_b"])
        self.assertEqual(c_doi.decision, DuplicateDecision.CONFIRMED_DUPLICATE)
        self.assertTrue(any("year_variance" in n for n in c_doi.conflict_notes))

        # Shared DOI with conflicting title/author -> CONFLICTING_IDENTITY (never merged!)
        c_confl = compare_records(p["doi_exact_a"], p["doi_conflict_title"])
        self.assertEqual(c_confl.decision, DuplicateDecision.CONFLICTING_IDENTITY)

        # ISBN distinct edition -> RELATED_DISTINCT_PUBLICATION
        c_ed = compare_records(p["isbn_ed1"], p["isbn_ed2"])
        self.assertEqual(c_ed.decision, DuplicateDecision.RELATED_DISTINCT_PUBLICATION)

        # Book review vs original book -> RELATED_DISTINCT_PUBLICATION
        c_rev = compare_records(p["book_original"], p["book_review"])
        self.assertEqual(c_rev.decision, DuplicateDecision.RELATED_DISTINCT_PUBLICATION)

        # Preprint vs published version -> RELATED_DISTINCT_PUBLICATION
        c_pre = compare_records(p["preprint"], p["published_from_preprint"])
        self.assertEqual(c_pre.decision, DuplicateDecision.RELATED_DISTINCT_PUBLICATION)

        # High fuzzy similarity -> review candidate only
        c_fuz = compare_records(p["fuzzy_a"], p["fuzzy_b"])
        self.assertEqual(c_fuz.decision, DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW)

        # Unsafe transitive chain: A-B confirmed by DOI, B-C confirmed by Handle, A-C has neither!
        a = {
            "Record_ID": "ACAD_910", "Source_Origin": "historical_v1_csv_migration",
            "Title": "Estonia and Latvia Comparative Study", "Authors": "Author, One",
            "Publication_Type": "Journal Article", "Version_Type": "published_version",
            "DOI": "10.1000/chain-ab", "Handle": "unavailable", "URN": "unavailable", "ISBN": "unavailable",
            "Canonical_Year": "2023",
        }
        b = {
            "Record_ID": "ZOT_910", "Source_Origin": "zotero_ris_export",
            "Title": "Estonia and Latvia Comparative Study", "Authors": "Author, One",
            "Publication_Type": "Journal Article", "Version_Type": "published_version",
            "DOI": "10.1000/chain-ab", "Handle": "10062/9999", "URN": "unavailable", "ISBN": "unavailable",
            "Canonical_Year": "2023",
        }
        c = {
            "Record_ID": "ACAD_911", "Source_Origin": "historical_v1_csv_migration",
            "Title": "Estonia and Latvia Comparative Study", "Authors": "Author, One",
            "Publication_Type": "Journal Article", "Version_Type": "published_version",
            "DOI": "unavailable", "Handle": "10062/9999", "URN": "unavailable", "ISBN": "unavailable",
            "Canonical_Year": "2023",
        }
        dedup_chain = run_deduplication([a, b, c])
        self.assertEqual(len(dedup_chain.confirmed_groups), 0)
        self.assertEqual(len(dedup_chain.blocked_transitive_groups), 1)
        self.assertEqual(dedup_chain.blocked_transitive_groups[0].blocked_reason, "unsafe_transitive_cluster_blocked")

    def test_deterministic_consolidation_accounting_exports_and_git_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            def _make_v2(rid: str, title: str, authors: str, doi: str, year: str) -> dict:
                rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
                rec.update(
                    {
                        "Record_ID": rid,
                        "Schema_Version": SCHEMA_VERSION_V2,
                        "Source_Origin": "historical_v1_csv_migration",
                        "Original_Record_Reference": f"hist#{rid}",
                        "Stable_Fingerprint": compute_stable_fingerprint(title, authors, doi, ""),
                        "Original_Identifier": doi,
                        "Normalized_Identifier": doi,
                        "Identifier_Type": "doi",
                        "Title": title,
                        "Authors": authors,
                        "Publication_Year": year,
                        "Canonical_Year": year,
                        "Year_Note": "not_applicable",
                        "DOI": doi,
                        "ISBN": "unavailable",
                        "Handle": "unavailable",
                        "URN": "unavailable",
                        "Volume": "unavailable",
                        "Issue": "unavailable",
                        "Pages": "unavailable",
                        "Publication_Type": "Journal Article",
                        "Version_Type": VersionType.PUBLISHED_VERSION.value,
                        "Geographic_Focus": "Estonia, Latvia",
                        "Research_Theme": "Language Policy; Securitization",
                        "Relevance_Rating": "A",
                        "Bibliographic_Verification_Status": "Partially verified",
                        "Bibliographic_Evidence_Ref": "hist",
                        "Access_Status": AccessStatus.OPEN_ACCESS_METADATA_DOI.value,
                        "Evidence_Depth": EvidenceDepth.METADATA_ONLY.value,
                        "Claim_Provenance": ClaimProvenance.PROVENANCE_UNKNOWN.value,
                        "Retraction_Status": RetractionStatus.NOT_CHECKED.value,
                        "Metadata_Conflict_Status": MetadataConflictStatus.NONE_DETECTED.value,
                        "Special_Case_Flags_JSON": "[]",
                        "Keywords_Tags_JSON": "[]",
                        "Additional_Identifiers_JSON": "[]",
                        "Local_Attachment_Ref": "unavailable",
                        "Review_Required": True,
                        "Review_Reason": "metadata_only",
                        "Reading_Priority": "P1_Critical",
                        "Reading_Status": "not_documented",
                        "Citation_Readiness": CitationReadiness.METADATA_REVIEW_REQUIRED.value,
                        "Citation_Readiness_Reason": "pending",
                    }
                )
                return rec

            v2_json = inputs / "v2.json"
            v2_records = [
                _make_v2("ACAD_001", "Latvia Language Identity: āčē õäöü", "Author, Sample", "10.5555/syn.1", "2012"),
                _make_v2("ACAD_002", "Estonia Security Reform", "Author, Beta", "10.5555/syn.2", "2024"),
            ]
            v2_json.write_text(json.dumps({"records": v2_records}, ensure_ascii=False), encoding="utf-8")

            ris_file = inputs / "sample.ris"
            ris_file.write_text(
                "TY  - JOUR\n"
                "AU  - Author, Sample\n"
                "TI  - Latvia Language Identity: āčē õäöü\n"
                "T2  - Journal of Baltic Studies\n"
                "PY  - 2013\n"
                "VL  - 44\n"
                "IS  - 3\n"
                "SP  - 287\n"
                "EP  - 312\n"
                "DO  - 10.5555/syn.1\n"
                "L1  - PrivateUserDrive\\pdfs\\sample_article.pdf\n"
                "ER  - \n"
                "TY  - RPRT\n"
                "AU  - Unique Zotero Author\n"
                "TI  - Lithuania Regional Media Study\n"
                "PY  - 2025\n"
                "ER  - \n",
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res1 = run_phase_a5_consolidation(latest_v2_json=v2_json, ris_path=ris_file, path_manager=pm, exports_dir=exports)
            res2 = run_phase_a5_consolidation(latest_v2_json=v2_json, ris_path=ris_file, path_manager=pm, exports_dir=exports)

            # Complete input-output accounting: 2 hist + 2 zot = 4 sources -> 1 confirmed merge -> 3 consolidated
            self.assertEqual(res1.reconciliation_report["exact_consolidated_count"], 3)
            self.assertEqual(res1.reconciliation_report["source_mappings_count"], 4)
            self.assertEqual(
                [r["Canonical_ID"] for r in res1.consolidated_records],
                [r["Canonical_ID"] for r in res2.consolidated_records],
            )
            self.assertNotEqual(res1.exports["consolidated_json"].path, res2.exports["consolidated_json"].path)

            # Preserved historical year 2012 while logging conflicting 2013 and enriching volume/pages
            con1 = next(r for r in res1.consolidated_records if "ACAD_001" in r["Contributing_Record_IDs_JSON"])
            self.assertEqual(con1["Canonical_Year"], "2012")
            self.assertIn("2013", con1["Year_Note"])
            self.assertEqual(con1["Volume"], "44")
            self.assertEqual(con1["Pages"], "287-312")
            self.assertNotIn("PrivateUserDrive", con1["Local_Attachment_Ref"])
            self.assertTrue(con1["Review_Required"])

            # Verify CSV exported cleanly with formula-safe encoding and all consolidated rows
            with res1.exports["consolidated_csv"].path.open(encoding="utf-8", newline="") as csv_f:
                csv_rows = list(csv.DictReader(csv_f))
            self.assertEqual(len(csv_rows), 3)

        # Ensure private Zotero RIS and runtime exports remain excluded from Git
        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/previous_snapshot.ris", "runtime_data/exports/consolidated.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
