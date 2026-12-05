"""Offline regression tests for Phase A3 v2 schema, migration, enrichment, citation readiness, and privacy."""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from academic_pipeline.atomic_io import AtomicWriteError, atomic_write_bytes
from academic_pipeline.citation_readiness import evaluate_citation_readiness
from academic_pipeline.config import load_config
from academic_pipeline.enrichment import (
    detect_special_cases,
    extract_canonical_year,
    extract_retraction_metadata,
    map_iso_language,
    parse_authors_list,
    parse_historical_identifiers,
)
from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    ClaimProvenance,
    EvidenceDepth,
    assess_evidence,
)
from academic_pipeline.migration_v1_to_v2 import migrate_v1_to_v2
from academic_pipeline.paths import PathSecurityError, ReadOnlyViolationError, SafePathManager
from academic_pipeline.schema_v2 import (
    HISTORICAL_V1_COLUMNS,
    SCHEMA_VERSION_V2,
    V2_SCHEMA_COLUMNS,
    CitationReadiness,
    FieldSentinel,
    MetadataConflictStatus,
    RetractionStatus,
    VersionType,
    compute_stable_fingerprint,
    sanitize_csv_cell,
    validate_v2_record,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A3 tests")


class PhaseA3SchemaAndMigrationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_v2_schema_columns_sentinels_and_conservative_validation(self) -> None:
        self.assertEqual(len(HISTORICAL_V1_COLUMNS), 19)
        self.assertEqual(len(V2_SCHEMA_COLUMNS), len(set(V2_SCHEMA_COLUMNS)))
        for col in HISTORICAL_V1_COLUMNS:
            self.assertIn(col, V2_SCHEMA_COLUMNS)
        for zotero_col in (
            "Zotero_Source_Key",
            "Local_Attachment_Ref",
            "Keywords_Tags_JSON",
            "Authors_List_JSON",
            "Book_or_Container_Title",
            "Canonical_Year",
        ):
            self.assertIn(zotero_col, V2_SCHEMA_COLUMNS)

        base_rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
        base_rec.update(
            {
                "Record_ID": "ACAD_900",
                "Schema_Version": SCHEMA_VERSION_V2,
                "Stable_Fingerprint": compute_stable_fingerprint("Title", "Author", "10.1/x", "https://ex.org"),
                "Title": "Synthetic Baltic Study",
                "Bibliographic_Verification_Status": BibliographicVerificationStatus.VERIFIED.value,
                "Access_Status": AccessStatus.OPEN_ACCESS_FULL_TEXT.value,
                "Evidence_Depth": EvidenceDepth.METADATA_ONLY.value,
                "Claim_Provenance": ClaimProvenance.PROVENANCE_UNKNOWN.value,
                "Retraction_Status": RetractionStatus.NOT_CHECKED.value,
                "Metadata_Conflict_Status": MetadataConflictStatus.NONE_DETECTED.value,
                "Version_Type": VersionType.PUBLISHED_VERSION.value,
                "Citation_Readiness": CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value,
                "Reading_Priority": "P1_Critical",
                "Reading_Status": "not_documented",
                "Review_Required": True,
                "Local_Attachment_Ref": "unavailable",
            }
        )
        # Disallow over-claiming readiness for metadata_only + provenance_unknown
        errs = validate_v2_record(base_rec)
        self.assertTrue(any("Evidence_Depth" in e or "full_text_inspected" in e for e in errs))

        base_rec["Citation_Readiness"] = CitationReadiness.BIBLIOGRAPHICALLY_VERIFIED_CONTENT_PENDING.value
        self.assertEqual(validate_v2_record(base_rec), ())

        # Reject personal user path leakage in Local_Attachment_Ref
        bad_attach = dict(base_rec)
        bad_attach["Local_Attachment_Ref"] = "C:" + "\\Users\\someone\\Zotero\\file.pdf"
        self.assertTrue(validate_v2_record(bad_attach))

    def test_lossless_v1_to_v2_migration_reconciliation_and_formula_safety(self) -> None:
        fx = json.loads((FIXTURES_DIR / "sanitized_phase_a3.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline"
            logs = baseline / "08_Search_Logs" / "raw_api_results_resume"
            logs.mkdir(parents=True)
            exports = root / "exports"
            exports.mkdir()
            reg_dir = root / "evidence_review"
            reg_dir.mkdir()

            csv_path = baseline / "academic_literature.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(HISTORICAL_V1_COLUMNS))
                writer.writeheader()
                for row in fx["historical_v1_rows"]:
                    writer.writerow(row)
            csv_before = csv_path.read_bytes()

            (logs / "crossref_01_sample.json").write_text(
                json.dumps(fx["crossref_samples"], ensure_ascii=False), encoding="utf-8"
            )
            reg_path = reg_dir / "evidence_review_register_2026-11-28.json"
            reg_path.write_text(
                json.dumps(
                    {
                        "register": fx["register_entries"],
                        "matrix_flagged": [],
                        "gaps_flagged": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[baseline, reg_dir])
            res = migrate_v1_to_v2(
                baseline_dir=baseline,
                evidence_register_path=reg_path,
                path_manager=pm,
                exports_dir=exports,
            )

            # Original v1 CSV preserved byte-for-byte
            self.assertEqual(csv_path.read_bytes(), csv_before)
            self.assertEqual(len(res.v2_records), 3)

            r1, r2, r3 = res.v2_records
            # Lossless historical field & multilingual preservation
            self.assertEqual(r1["Title"], fx["historical_v1_rows"][0]["Title"])
            self.assertEqual(r1["ISO_Language"], "lv;en")
            self.assertEqual(r1["Volume"], "12")
            self.assertEqual(r1["Issue"], "3")
            self.assertEqual(r1["Pages"], "45–68")
            self.assertEqual(r1["DOI"], "10.9999/test.2019-999")
            self.assertEqual(r1["ISBN"], "9780306406157")
            self.assertEqual(r1["Canonical_Year"], "2024")
            self.assertEqual(r1["Retraction_Status"], RetractionStatus.CORRECTION_RECORDED.value)
            self.assertIn("10.9999/test.2025-corr", r1["Update_To_JSON"])

            # Book review special case & unknown provenance (never claims AI authored or source unread)
            self.assertEqual(r2["Version_Type"], VersionType.BOOK_REVIEW.value)
            self.assertEqual(r2["Metadata_Conflict_Status"], MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value)
            self.assertEqual(r2["Claim_Provenance"], ClaimProvenance.PROVENANCE_UNKNOWN.value)
            self.assertEqual(r2["Citation_Readiness"], CitationReadiness.METADATA_REVIEW_REQUIRED.value)
            self.assertEqual(r2["Retraction_Status"], RetractionStatus.NO_RETRACTION_IN_SAVED_METADATA.value)
            self.assertIn("duplicated_author_names", json.loads(r2["Special_Case_Flags_JSON"]))

            # Evidence register title mismatch detection prevents blind row-index trust
            self.assertIn("evidence_register_join_mismatch", r3["Review_Reason"])
            self.assertEqual(len(res.reconciliation_report["evidence_register_mismatches"]), 1)
            self.assertEqual(r3["Citation_Readiness"], CitationReadiness.METADATA_REVIEW_REQUIRED.value)

            # CSV export neutralizes formula injection while JSON preserves original text losslessly
            exported_csv = res.v2_csv_export.path.read_text(encoding="utf-8")
            parsed_csv = list(csv.DictReader(io.StringIO(exported_csv)))
            self.assertTrue(parsed_csv[1]["Abstract_or_Description"].startswith("'=CMD"))
            self.assertTrue(parsed_csv[2]["Abstract_or_Description"].startswith("'+2+3"))
            self.assertEqual(sanitize_csv_cell("-2+3"), "'-2+3")
            self.assertEqual(sanitize_csv_cell("@SUM(A1)"), "'@SUM(A1)")
            self.assertEqual(sanitize_csv_cell("\t=1"), "'\t=1")

            exported_json = json.loads(res.v2_json_export.path.read_text(encoding="utf-8"))
            self.assertTrue(exported_json["records"][1]["Abstract_or_Description"].startswith("=CMD"))

    def test_enrichment_never_infers_year_from_doi_and_separates_citation_readiness(self) -> None:
        # Must NEVER extract 2019 from DOI digits when year is undated
        canon_year, note, conflict = extract_canonical_year("n.d. (Archive)", [])
        self.assertEqual(canon_year, FieldSentinel.UNKNOWN.value)
        self.assertTrue(conflict)
        self.assertIn("Undated", note)

        y_conf, note_conf, conflict2 = extract_canonical_year("2012 (DOI: 2015)", [2015])
        self.assertEqual(y_conf, "2012")
        self.assertTrue(conflict2)
        self.assertIn("2015", note_conf)

        # Crossref empty update_to != guaranteed non-retraction
        r_status, r_raw = extract_retraction_metadata([{"update_to": []}])
        self.assertEqual(r_status, RetractionStatus.NO_RETRACTION_IN_SAVED_METADATA.value)
        self.assertEqual(r_raw, "[]")
        r_none, _ = extract_retraction_metadata([])
        self.assertEqual(r_none, RetractionStatus.NOT_CHECKED.value)

        # Multi-identifier & duplicated authors
        ids = parse_historical_identifiers("hdl:10062/119392; ISBN 978-9908-57-149-2")
        self.assertEqual(ids["Handle"], "10062/119392")
        self.assertEqual(ids["ISBN"], "9789908571492")
        self.assertTrue(ids["has_multiple_identifiers"])
        self.assertTrue(ids["missing_doi"])

        authors, dup = parse_authors_list("Baranauskaite Grigas, Agnia; Grigas, Baranauskaite")
        self.assertEqual(len(authors), 2)
        self.assertTrue(dup)

        self.assertEqual(map_iso_language("Polish / English (PL Abstract, EN Full Text)"), "pl;en")
        self.assertEqual(map_iso_language("English (analyzing Russian discourse)"), "en")

        # Syntactically valid DOI + OA full text URL + Verified bibliographic status is NEVER citation-ready without reading
        readiness, _ = evaluate_citation_readiness(
            bibliographic_status=BibliographicVerificationStatus.VERIFIED,
            evidence_depth=EvidenceDepth.METADATA_ONLY,
            conflict_status=MetadataConflictStatus.NONE_DETECTED,
        )
        self.assertEqual(readiness, CitationReadiness.BIBLIOGRAPHICALLY_VERIFIED_CONTENT_PENDING)
        self.assertNotEqual(readiness, CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM)

        # ACAD_178 / ACAD_179 identity mismatch stays metadata_review_required
        readiness_acad178, _ = evaluate_citation_readiness(
            bibliographic_status=BibliographicVerificationStatus.PARTIALLY_VERIFIED,
            evidence_depth=EvidenceDepth.METADATA_ONLY,
            conflict_status=MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW,
        )
        self.assertEqual(readiness_acad178, CitationReadiness.METADATA_REVIEW_REQUIRED)

        # Unknown provenance when AI origin is not confirmed
        assess = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus.PARTIALLY_VERIFIED,
            access_status=AccessStatus.METADATA_ONLY,
            has_abstract_evidence=False,
            summary_present=True,
            claim_origin_confirmed_ai=False,
        )
        self.assertEqual(assess.claim_provenance, ClaimProvenance.PROVENANCE_UNKNOWN)

        # Secondary encyclopedia special-case detection
        ver_t, conf_s, flags = detect_special_cases(
            record_id="ACAD_179",
            row={"Title": "Author, Work", "Publication_Year": "n.d. (Schlüsselwerke)", "Publication_Type": "Book Chapter"},
            parsed_ids=ids,
            year_conflict=True,
            duplicated_authors=False,
            matched=type(
                "B", (), {"api_years": (), "publishers": (), "containers": (), "records": (), "crossref_records": ()}
            )(),
        )
        self.assertEqual(ver_t, VersionType.SECONDARY_REFERENCE_ENTRY.value)
        self.assertEqual(conf_s, MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value)
        self.assertIn("secondary_encyclopedia_entry_not_original_work", flags)

    def test_atomic_io_fails_closed_when_hard_link_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exports = Path(tmp) / "exports"
            exports.mkdir()
            pm = SafePathManager(allowed_write_roots=[exports])
            existing = exports / "keep.txt"
            existing.write_text("do-not-overwrite", encoding="utf-8")

            def _unsupported_link(_src: Path, _dst: Path) -> None:
                raise OSError(errno.ENOTSUP, "Operation not supported")

            target = exports / "new_file.txt"
            with self.assertRaises(AtomicWriteError):
                atomic_write_bytes(pm, target, b"payload", output_root=exports, _link_fn=_unsupported_link)

            self.assertFalse(target.exists())
            self.assertEqual(existing.read_text(encoding="utf-8"), "do-not-overwrite")
            self.assertEqual([p for p in exports.iterdir() if p.name.endswith(".staging")], [])

    def test_atomic_io_holds_parent_until_verification_and_cleans_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports = root / "exports"
            baseline = root / "baseline"
            baseline.mkdir()
            protected = baseline / "keep.txt"
            protected.write_bytes(b"unchanged")
            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[baseline])
            target = exports / "nested" / "report.txt"

            def interrupt(staging: Path) -> None:
                if os.name == "nt":
                    with self.assertRaises(PermissionError):
                        staging.parent.rename(exports / "moved")
                self.assertEqual(staging.read_bytes(), b"pending")
                raise AtomicWriteError("simulated interruption")

            with self.assertRaisesRegex(AtomicWriteError, "simulated interruption"):
                atomic_write_bytes(pm, target, b"pending", _before_publish=interrupt)
            self.assertEqual(list(target.parent.iterdir()), [])
            target.write_bytes(b"existing")
            with self.assertRaises(FileExistsError):
                atomic_write_bytes(pm, target, b"new")
            with self.assertRaises(ReadOnlyViolationError):
                atomic_write_bytes(pm, protected, b"new")
            self.assertEqual(target.read_bytes(), b"existing")
            self.assertEqual(protected.read_bytes(), b"unchanged")

    @unittest.skipUnless(os.name == "posix", "POSIX directory descriptors required")
    def test_atomic_io_rejects_parent_identity_mismatch_and_cleans_by_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pm = SafePathManager(allowed_write_roots=[root])
            target = root / "ancestor" / "nested" / "report.txt"
            real_samestat = os.path.samestat

            def compare_identity(left: os.stat_result, right: os.stat_result) -> bool:
                if stat.S_ISDIR(left.st_mode) and stat.S_ISDIR(right.st_mode):
                    return False
                return real_samestat(left, right)

            with (
                patch("academic_pipeline.atomic_io.os.path.samestat", side_effect=compare_identity),
                patch("academic_pipeline.atomic_io.os.link") as publish,
                patch("academic_pipeline.atomic_io.os.unlink", wraps=os.unlink) as cleanup,
            ):
                with self.assertRaisesRegex(PathSecurityError, "Output parent changed"):
                    atomic_write_bytes(pm, target, b"pending")
                publish.assert_not_called()
                cleanup.assert_called_once()
                entry, = cleanup.call_args.args
                self.assertEqual(entry, Path(entry).name)
                self.assertTrue(entry.endswith(".staging"))
                self.assertIsInstance(cleanup.call_args.kwargs["dir_fd"], int)
                self.assertEqual(list(target.parent.iterdir()), [])

    def test_atomic_io_rejects_unverified_staging_entry_and_leaves_it_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pm = SafePathManager(allowed_write_roots=[root])
            target = root / "report.txt"
            control = root / "control.txt"
            control.write_bytes(b"control")
            unknown_identity = control.stat()
            real_stat = os.stat

            def read_entry_metadata(entry, *args, **kwargs):
                if os.fspath(entry).endswith(".staging") and kwargs.get("follow_symlinks") is False:
                    return unknown_identity
                return real_stat(entry, *args, **kwargs)

            with (
                patch("academic_pipeline.atomic_io.os.stat", side_effect=read_entry_metadata),
                patch("academic_pipeline.atomic_io.os.link") as publish,
                patch("academic_pipeline.atomic_io.os.unlink", wraps=os.unlink) as cleanup,
            ):
                with self.assertRaisesRegex(AtomicWriteError, "Staging entry changed"):
                    atomic_write_bytes(pm, target, b"pending")
                publish.assert_not_called()
                cleanup.assert_not_called()

            self.assertFalse(target.exists())
            self.assertEqual(control.read_bytes(), b"control")
            staging, = root.glob("*.staging")
            self.assertEqual(staging.read_bytes(), b"pending")

    def test_configuration_consistency_and_zotero_privacy_protection(self) -> None:
        cfg = load_config(
            REPO_ROOT / "config" / "pipeline.example.json",
            env_path=REPO_ROOT / ".env.example",
            environ={},
            workspace_root=REPO_ROOT,
        )
        self.assertFalse(cfg.request_policy.allow_live_network)
        self.assertEqual(set(cfg.research.languages), {"en", "et", "lv", "lt", "ru", "pl", "de"})
        self.assertIn("doaj", cfg.endpoints)
        self.assertIn("crossref", cfg.endpoints)
        self.assertIn("openalex", cfg.endpoints)
        self.assertIn("openaire", cfg.endpoints)
        self.assertIn("base", cfg.endpoints)
        self.assertEqual(cfg.endpoints["base"].adapter_status, "planned_unimplemented")
        for ep in cfg.endpoints.values():
            self.assertFalse(ep.enabled)

        # Ensure runtime_data exports and private RIS files are ignored by Git
        ignored_check = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "check-ignore",
                "runtime_data/previous_snapshot.ris",
                "runtime_data/exports/sample.json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ignored_check.returncode, 0)
        self.assertIn("runtime_data/previous_snapshot.ris", ignored_check.stdout)
        self.assertIn("runtime_data/exports/sample.json", ignored_check.stdout)


if __name__ == "__main__":
    unittest.main()
