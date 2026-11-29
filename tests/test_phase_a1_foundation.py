"""Offline foundation tests for Phase A1 workspace, evidence rules, backup integrity, and Git hygiene."""

from __future__ import annotations

import json
import re
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from academic_pipeline.backup_integrity import compute_sha256, verify_manifest_against_tree
from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    ClaimProvenance,
    EvidenceDepth,
    assess_evidence,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline tests")


class PhaseA1FoundationTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_missing_abstract_record_defaults_to_metadata_only_and_ai_unverified(self) -> None:
        recs = json.loads((FIXTURES_DIR / "sanitized_records.json").read_text(encoding="utf-8"))
        r = recs[0]
        res = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus(r["bibliographic_status"]),
            access_status=AccessStatus(r["access_status"]),
            has_abstract_evidence=r["has_abstract_evidence"],
            has_partial_text_evidence=r["has_partial_text_evidence"],
            has_documented_full_text_reading=r["has_documented_full_text_reading"],
            summary_present=r["summary_present"],
            evidence_record_missing=r["evidence_record_missing"],
        )
        self.assertEqual(res.evidence_depth, EvidenceDepth.METADATA_ONLY)
        self.assertEqual(res.claim_provenance, ClaimProvenance.AI_UNVERIFIED)
        self.assertTrue(res.requires_review)

    def test_open_access_link_without_full_text_reading_never_upgrades(self) -> None:
        recs = json.loads((FIXTURES_DIR / "sanitized_records.json").read_text(encoding="utf-8"))
        r = recs[1]
        res = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus(r["bibliographic_status"]),
            access_status=AccessStatus(r["access_status"]),
            has_abstract_evidence=r["has_abstract_evidence"],
            has_partial_text_evidence=r["has_partial_text_evidence"],
            has_documented_full_text_reading=r["has_documented_full_text_reading"],
            summary_present=r["summary_present"],
            evidence_record_missing=r["evidence_record_missing"],
        )
        self.assertEqual(res.access_status, AccessStatus.OPEN_ACCESS_FULL_TEXT)
        self.assertEqual(res.evidence_depth, EvidenceDepth.ABSTRACT_INSPECTED)
        self.assertNotEqual(res.evidence_depth, EvidenceDepth.FULL_TEXT_INSPECTED)
        self.assertEqual(res.claim_provenance, ClaimProvenance.PARTIALLY_SUPPORTED)
        self.assertTrue(res.requires_review)

    def test_partial_text_inspection_stays_partial_and_never_claims_full_text(self) -> None:
        recs = json.loads((FIXTURES_DIR / "sanitized_records.json").read_text(encoding="utf-8"))
        r = recs[2]
        res = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus(r["bibliographic_status"]),
            access_status=AccessStatus(r["access_status"]),
            has_abstract_evidence=r["has_abstract_evidence"],
            has_partial_text_evidence=r["has_partial_text_evidence"],
            has_documented_full_text_reading=r["has_documented_full_text_reading"],
            summary_present=r["summary_present"],
            evidence_record_missing=r["evidence_record_missing"],
        )
        self.assertEqual(res.evidence_depth, EvidenceDepth.PARTIAL_TEXT_INSPECTED)
        self.assertEqual(res.claim_provenance, ClaimProvenance.PARTIALLY_SUPPORTED)

    def test_missing_or_uncertain_evidence_returns_unknown_and_requires_review(self) -> None:
        recs = json.loads((FIXTURES_DIR / "sanitized_records.json").read_text(encoding="utf-8"))
        r = recs[3]
        res = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus(r["bibliographic_status"]),
            access_status=AccessStatus(r["access_status"]),
            has_abstract_evidence=r["has_abstract_evidence"],
            summary_present=r["summary_present"],
            evidence_record_missing=r["evidence_record_missing"],
        )
        self.assertEqual(res.evidence_depth, EvidenceDepth.EVIDENCE_UNKNOWN)
        self.assertEqual(res.claim_provenance, ClaimProvenance.PROVENANCE_UNKNOWN)
        self.assertTrue(res.requires_review)

    def test_backup_manifest_integrity_and_original_file_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "sample.txt"
            target.write_text("immutable-baseline", encoding="utf-8")
            manifest = {
                "files": [
                    {
                        "relative_path": "sample.txt",
                        "size_bytes": target.stat().st_size,
                        "sha256": compute_sha256(target),
                    }
                ]
            }
            ok = verify_manifest_against_tree(manifest, root)
            self.assertTrue(ok.passed)
            self.assertEqual(ok.mismatched_files, ())

            # Detect silent modification (original file protection)
            target.write_text("tampered!!baseline", encoding="utf-8")
            bad = verify_manifest_against_tree(manifest, root)
            self.assertFalse(bad.passed)
            self.assertEqual(bad.mismatched_files, ("sample.txt",))

            # Restore byte content and verify extra unexpected file detection
            target.write_text("immutable-baseline", encoding="utf-8")
            (root / "extra.csv").write_text("x", encoding="utf-8")
            extra = verify_manifest_against_tree(manifest, root)
            self.assertFalse(extra.passed)
            self.assertEqual(extra.extra_files, ("extra.csv",))

    def test_git_allowlist_and_privacy_hygiene(self) -> None:
        gitignore_txt = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*", gitignore_txt.splitlines())
        self.assertIn("runtime_data/", gitignore_txt)
        self.assertIn("**/*.csv", gitignore_txt)
        self.assertIn("**/.env", gitignore_txt)

        # Ensure git check-ignore rejects private files & backups
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", ".env", "runtime_data/test.json", "academic_literature.csv", "paper.pdf", "archive.zip"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Expected all sensitive paths ignored, got: {proc.stdout} {proc.stderr}")
        ignored_lines = set(proc.stdout.splitlines())
        self.assertTrue({".env", "runtime_data/test.json", "academic_literature.csv", "paper.pdf", "archive.zip"}.issubset(ignored_lines))

        # Ensure zero personal user paths or real keys in tracked files
        tracked = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertGreater(len(tracked), 5)
        personal_path_re = re.compile(
            "".join(["C", r":\\Users\\[^\\]+|", "C", ":/Users/[^/]+|", "AIza", r"[0-9A-Za-z_-]{20,}"]),
            re.I,
        )
        for rel in tracked:
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
            self.assertFalse(personal_path_re.search(txt), f"Personal path or API secret pattern leaked in tracked file: {rel}")


if __name__ == "__main__":
    unittest.main()
