"""Offline safety tests for Zotero updated inventory reconciliation."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import SCHEMA_VERSION_V2, V2_SCHEMA_COLUMNS, FieldSentinel, compute_stable_fingerprint
from academic_pipeline.zotero_reconciliation import reconcile_updated_zotero_inventory
from academic_pipeline.zotero_ris import parse_ris_text

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Zotero reconciliation tests")


def _canon(
    cid: str,
    title: str,
    authors: str,
    year: str,
    *,
    doi: str = "unavailable",
    handle: str = "unavailable",
    pub_type: str = "Journal Article",
    origins: list[str] | None = None,
    depth: str = "abstract_inspected",
) -> dict:
    rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
    rec.update(
        {
            "Canonical_ID": cid,
            "Record_ID": cid,
            "Schema_Version": SCHEMA_VERSION_V2,
            "Source_Origin": (origins or ["historical_v1_csv_migration"])[0],
            "Original_Record_Reference": f"hist#{cid}",
            "Stable_Fingerprint": compute_stable_fingerprint(title, authors, doi, ""),
            "Original_Identifier": doi if doi != "unavailable" else handle,
            "Normalized_Identifier": doi if doi != "unavailable" else handle,
            "Identifier_Type": "doi" if doi != "unavailable" else ("handle" if handle != "unavailable" else "unavailable"),
            "Contributing_Record_IDs_JSON": json.dumps([cid]),
            "Source_Origins_JSON": json.dumps(origins or ["historical_v1_csv_migration"]),
            "Merge_Decision_Status": "singleton_record",
            "Merge_Decision_Rationale": "Synthetic reconciliation test record",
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
            "DOI": doi,
            "Handle": handle,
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
            "Citation_Readiness": "abstract_based_limited_use" if depth != "metadata_only" else "metadata_review_required",
        }
    )
    return rec


class ZoteroInventoryReconciliationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_exact_doi_and_persistent_id_exclusion_including_four_named_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            records = [
                _canon("CON_125", "The second image reversed", "Scholar, Theorist", "1978", doi="10.5555/syn.theory.1978"),
                _canon("CON_107", "Small Powers, Geopolitical Crisis and Hypersecuritisation", "Researcher, Case B", "2023", doi="10.5555/syn.case.2023"),
                _canon("CON_120", "Silence or Voice? Explaining Baltic Russophones", "Researcher, Minority", "2026", doi="10.5555/syn.minority.2026"),
                _canon("CON_103", "On semiotics of monument removal", "AuthorC, A.; AuthorD, B.", "2025", doi="10.5555/syn.comp.2025"),
                _canon("CON_011", "Governmental approaches to counter Russian influence", "ThesisAuthor, A.", "2021", handle="10062/71293", pub_type="PhD Thesis"),
                _canon("CON_099", "Clean Historical New Work Missing From Zotero", "New Author, Anna", "2025", doi="10.9999/truly.new.2025"),
            ]
            con_json = inputs / "consolidated.json"
            con_bytes = json.dumps({"records": records}, ensure_ascii=False).encode("utf-8")
            con_json.write_bytes(con_bytes)
            before_sha = hashlib.sha256(con_bytes).hexdigest()

            cur_ris = inputs / "Zotero_Current_Inventory.ris"
            cur_ris.write_text(
                "\n\n".join(
                    [
                        "TY  - JOUR\nAU  - Scholar, Theorist\nTI  - The second image reversed\nPY  - 1978\nDO  - 10.5555/SYN.THEORY.1978\nER  - ",
                        "TY  - JOUR\nAU  - Researcher, Case B\nTI  - Small Powers, Geopolitical Crisis and Hypersecuritisation\nPY  - 2023\nDO  - 10.5555/SYN.CASE.2023\nER  - ",
                        "TY  - JOUR\nAU  - Researcher, Minority\nTI  - Silence or Voice? Explaining Baltic Russophones\nPY  - 2026\nDO  - 10.5555/syn.minority.2026\nER  - ",
                        "TY  - JOUR\nAU  - AuthorC, A.\nAU  - AuthorD, B.\nTI  - On semiotics of monument removal\nPY  - 2025\nDO  - 10.5555/SYN.COMP.2025\nER  - ",
                        "TY  - THES\nAU  - ThesisAuthor, A.\nTI  - Governmental approaches to counter Russian influence\nPY  - 2021\nUR  - https://hdl.handle.net/10062/71293\nER  - ",
                    ]
                ),
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = reconcile_updated_zotero_inventory(
                consolidated_json_path=con_json,
                current_zotero_ris_path=cur_ris,
                path_manager=pm,
                exports_dir=exports,
                named_check_works=(
                    ("10.5555/syn.theory.1978", "Scholar, Theorist (1978)"),
                    ("10.5555/syn.case.2023", "ResearcherB (2023)"),
                    ("10.5555/syn.minority.2026", "ResearcherM (2026)"),
                    ("10.5555/syn.comp.2025", "AuthorC & AuthorD (2025)"),
                ),
            )

            self.assertEqual(hashlib.sha256(con_json.read_bytes()).hexdigest(), before_sha)
            cnt = res.summary["reconciliation_counts"]
            self.assertEqual(cnt["excluded_confirmed_exact_doi"], 4)
            self.assertEqual(cnt["excluded_confirmed_persistent_id"], 1)
            self.assertEqual(cnt["exported_new_zotero_sources"], 1)
            self.assertEqual([r["Canonical_ID"] for r in res.exported_records], ["CON_099"])
            self.assertTrue(all(w["excluded_from_new_zotero_ris"] and w["exact_doi_matched"] for w in res.summary["named_work_checks"]))

    def test_uncertain_matches_and_identity_conflicts_are_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            records = [
                # Probable title+author match without DOI -> MUST be quarantined!
                _canon("CON_300", "Latvia Language Referendum Study", "CaseAuthor, B.", "2016"),
                # Conflicting identity: same DOI but Book vs Journal Article -> MUST be quarantined!
                _canon("CON_301", "Nationalism Reframed", "Theorist, Nationalism", "1996", doi="10.5555/syn.nat.1996", pub_type="Book"),
                # Clean novel record -> MUST export
                _canon("CON_302", "Novel Study Absent From Zotero", "Author, Clean", "2026", doi="10.5555/clean.2026"),
            ]
            con_json = inputs / "consolidated.json"
            con_json.write_text(json.dumps({"records": records}, ensure_ascii=False), encoding="utf-8")

            cur_ris = inputs / "Zotero_Current_Inventory.ris"
            cur_ris.write_text(
                "\n\n".join(
                    [
                        "TY  - JOUR\nAU  - CaseAuthor, B.\nTI  - Latvia Language Referendum Study\nPY  - 2016\nER  - ",
                        "TY  - JOUR\nAU  - Theorist, Nationalism\nTI  - Nationalism Reframed\nPY  - 1996\nDO  - 10.5555/syn.nat.1996\nER  - ",
                    ]
                ),
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = reconcile_updated_zotero_inventory(
                consolidated_json_path=con_json,
                current_zotero_ris_path=cur_ris,
                path_manager=pm,
                exports_dir=exports,
                named_check_works=(
                    ("10.5555/syn.theory.1978", "Scholar, Theorist (1978)"),
                    ("10.5555/syn.case.2023", "ResearcherB (2023)"),
                    ("10.5555/syn.minority.2026", "ResearcherM (2026)"),
                    ("10.5555/syn.comp.2025", "AuthorC & AuthorD (2025)"),
                ),
            )
            cnt = res.summary["reconciliation_counts"]
            self.assertEqual(cnt["quarantined_uncertain_historical_or_cross"], 2)
            self.assertEqual(cnt["exported_new_zotero_sources"], 1)
            self.assertEqual([r["Canonical_ID"] for r in res.exported_records], ["CON_302"])

    def test_unmatched_zotero_items_reported_without_mutating_library_and_privacy_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()

            records = [
                _canon("CON_400", "Existing Baltic Article", "Smith, David", "2019", doi="10.5555/syn.old.2019"),
                _canon("CON_401", "Exportable Clean Article", "Author, Beta", "2024", doi="10.5555/beta.2024", depth="metadata_only"),
            ]
            con_json = inputs / "consolidated.json"
            con_json.write_text(json.dumps({"records": records}, ensure_ascii=False), encoding="utf-8")

            cur_ris = inputs / "Zotero_Current_Inventory.ris"
            cur_ris.write_text(
                "\n\n".join(
                    [
                        "TY  - JOUR\nAU  - Smith, David\nTI  - Existing Baltic Article\nPY  - 2019\nDO  - 10.5555/syn.old.2019\nER  - ",
                        "TY  - JOUR\nAU  - Unmatched, Extra\nTI  - Brand New Manual Paper Not In Library\nPY  - 2026\nDO  - 10.5555/manual.extra\nL1  - tmp\\sample_workspace\\paper.pdf\nER  - ",
                    ]
                ),
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])
            res = reconcile_updated_zotero_inventory(
                consolidated_json_path=con_json,
                current_zotero_ris_path=cur_ris,
                path_manager=pm,
                exports_dir=exports,
                named_check_works=(
                    ("10.5555/syn.theory.1978", "Scholar, Theorist (1978)"),
                    ("10.5555/syn.case.2023", "ResearcherB (2023)"),
                    ("10.5555/syn.minority.2026", "ResearcherM (2026)"),
                    ("10.5555/syn.comp.2025", "AuthorC & AuthorD (2025)"),
                ),
            )

            self.assertEqual(len(json.loads(con_json.read_text(encoding="utf-8"))["records"]), 2)
            self.assertEqual(res.summary["reconciliation_counts"]["unmatched_current_zotero_records"], 1)
            self.assertEqual(res.summary["exported_bibliographic_limitations"]["citation_ready_count"], 0)
            ris_txt = res.exports["new_zotero_ris"].path.read_text(encoding="utf-8")
            self.assertNotIn("L1  -", ris_txt)
            self.assertNotIn("sample_workspace", ris_txt)
            parsed = parse_ris_text(ris_txt)
            self.assertEqual(len(parsed.records), 1)

        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/Zotero_Current_Inventory.ris"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
