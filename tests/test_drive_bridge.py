"""Offline acceptance tests for the read-only Google Drive ingestion bridge."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from academic_pipeline.drive_bridge import DEFAULT_MAX_BRIDGE_FILE_BYTES, run_drive_bridge
from academic_pipeline.phase_a9_3_quality import build_phase_a10_privacy_inventory
from academic_pipeline.weekly_runner import main as weekly_main
from tests.test_weekly_runner import _build_synthetic_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Drive bridge tests")


class DriveBridgeOfflineTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_ingestion_duplicates_exclusions_rejections_and_source_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive_dir = root / "01_Academic_Discovery"
            drive_dir.mkdir()
            inbox_dir = root / "inbox"
            state_dir = root / "state"
            logs_dir = root / "logs"

            valid_json = {
                "candidates": [
                    {
                        "Title": "Legitimate Comparative Policy Research Article",
                        "Authors": "M. Scholar",
                        "Publication_Date": "2026",
                        "Publication_Type": "Journal Article",
                        "DOI": "10.1234/policy-valid-001",
                        "Discovery_Source": "External_Sync_Weekly",
                        "Discovery_Date": "2026-12-03",
                    }
                ]
            }
            valid_jsonl = (
                json.dumps(
                    {
                        "Title": "Legitimate JSONL Candidate Paper",
                        "Authors": "K. Researcher",
                        "Publication_Date": "2025",
                        "DOI": "10.1234/policy-valid-002",
                        "Discovery_Source": "External_Sync_Weekly",
                    }
                )
                + "\n"
            )
            valid_csv = (
                "Title,Authors,Publication_Date,DOI,Discovery_Source\n"
                '"Legitimate CSV Candidate","E. Analyst","2026","10.1234/policy-valid-003","External_Sync_Weekly"\n'
            )

            f_json = drive_dir / "weekly_2026_12_03.json"
            f_jsonl = drive_dir / "weekly_extra.jsonl"
            f_csv = drive_dir / "weekly_table.csv"
            f_conn = drive_dir / "_connection_test.json"
            f_nonprod = drive_dir / "probe_nonprod.json"
            f_md = drive_dir / "Weekly_Notes.md"
            f_part = drive_dir / "syncing.json.part"
            f_zero = drive_dir / "empty_zero.json"
            f_trunc = drive_dir / "truncated_sync.json"
            f_bad_schema = drive_dir / "missing_title.json"
            f_synth = drive_dir / "synthetic_payload.json"

            f_json.write_text(json.dumps(valid_json, indent=2), encoding="utf-8")
            f_jsonl.write_text(valid_jsonl, encoding="utf-8")
            f_csv.write_text(valid_csv, encoding="utf-8")
            f_conn.write_text('{"test":"AUTOMATION_CONNECTION","production_data":false}', encoding="utf-8")
            f_nonprod.write_text('{"Title":"Probe","Discovery_Source":"Test","production_data":false}', encoding="utf-8")
            f_md.write_text("# Weekly Markdown Report\n", encoding="utf-8")
            f_part.write_text('{"partial":', encoding="utf-8")
            f_zero.write_bytes(b"")
            f_trunc.write_text('[{"Title": "Half downloaded"', encoding="utf-8")
            f_bad_schema.write_text('[{"Authors": "Missing Title", "Discovery_Source": "Mistral"}]', encoding="utf-8")
            f_synth.write_text(
                '[{"Title": "Synthetic Candidate", "DOI": "10.5555/bad-synth", "Discovery_Source": "Mistral"}]',
                encoding="utf-8",
            )

            before_hashes = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in drive_dir.iterdir()
                if p.is_file()
            }

            res1 = run_drive_bridge(
                source_dir=drive_dir,
                inbox_dir=inbox_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
            )
            self.assertEqual(res1.status, "ingested")
            self.assertEqual(len(res1.ingested_files), 3)
            self.assertTrue(res1.log_result.path.exists())
            self.assertIn("_connection_test.json", res1.excluded_files)
            self.assertIn("probe_nonprod.json", res1.excluded_files)
            self.assertIn("Weekly_Notes.md", res1.excluded_files)
            self.assertIn("syncing.json.part", res1.excluded_files)
            rejected_names = {name for name, _reason in res1.rejected_files}
            self.assertEqual(rejected_names, {"empty_zero.json", "truncated_sync.json", "missing_title.json", "synthetic_payload.json"})

            # Original Google Drive files must be completely unmodified and preserved
            after_hashes = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in drive_dir.iterdir()
                if p.is_file()
            }
            self.assertEqual(before_hashes, after_hashes)

            # Second run + renamed copy of identical JSON payload must prevent duplicate ingestion
            (drive_dir / "weekly_2026_12_03_copy.json").write_bytes(f_json.read_bytes())
            res2 = run_drive_bridge(
                source_dir=drive_dir,
                inbox_dir=inbox_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
            )
            self.assertEqual(res2.status, "no_new_files")
            self.assertEqual(len(res2.ingested_files), 0)
            self.assertGreaterEqual(len(res2.skipped_duplicates), 4)
            self.assertEqual(len(list(inbox_dir.iterdir())), 3)

    def test_oversized_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive_dir = root / "01_Academic_Discovery"
            drive_dir.mkdir()
            (drive_dir / "too_big.json").write_text('[{"Title":"A","Discovery_Source":"B"}]' + (" " * 200), encoding="utf-8")

            res = run_drive_bridge(
                source_dir=drive_dir,
                inbox_dir=root / "inbox",
                state_dir=root / "state",
                logs_dir=root / "logs",
                max_file_bytes=64,
            )
            self.assertEqual(res.status, "no_new_files")
            self.assertEqual(len(res.ingested_files), 0)
            self.assertEqual(res.rejected_files[0][0], "too_big.json")
            self.assertIn("exceeds_max_file_bytes", res.rejected_files[0][1])

    def test_reads_are_bounded_and_changing_or_invalid_files_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive = root / "drive"
            drive.mkdir()
            payload = b'[{"Title":"Example Academic Paper","Discovery_Source":"External_Sync_Weekly"}]'
            max_bytes = len(payload) + 8
            growing = drive / "a_growing.json"
            changing = drive / "b_changing.json"
            for path in (growing, changing):
                path.write_bytes(payload)
            (drive / "c_malformed.json").write_bytes(b"\xff")
            (drive / "d_incomplete.json").write_bytes(b'[{"Title":')
            (drive / "e_incomplete.csv").write_bytes(b'Title,Discovery_Source\n"Example title,External')
            real_fdopen = os.fdopen

            def open_test_source(fd, mode):
                source = real_fdopen(fd, mode)
                identity = os.fstat(fd)
                original_read = source.read

                def read(size):
                    self.assertEqual(size, max_bytes + 1)
                    if os.path.samestat(identity, growing.stat()):
                        with growing.open("ab") as writer:
                            writer.write(b" " * 64)
                    elif os.path.samestat(identity, changing.stat()):
                        os.utime(changing, ns=(identity.st_atime_ns, identity.st_mtime_ns - 2_000_000_000))
                    return original_read(size)

                source.read = read
                return source

            with (
                patch("academic_pipeline.drive_bridge.os.fdopen", side_effect=open_test_source),
                patch("academic_pipeline.drive_bridge.atomic_write_text"),
                patch("academic_pipeline.drive_bridge.atomic_write_bytes") as publish,
            ):
                result = run_drive_bridge(
                    source_dir=drive, inbox_dir=root / "inbox", state_dir=root / "state",
                    logs_dir=root / "logs", max_file_bytes=max_bytes,
                )
            publish.assert_not_called()
            errors = dict(result.rejected_files)
            self.assertTrue(errors[growing.name].startswith("exceeds_max_file_bytes"))
            self.assertEqual(errors[changing.name], "incomplete_sync_size_mismatch")
            self.assertTrue(errors["c_malformed.json"].startswith("invalid_utf8"))
            self.assertTrue(errors["d_incomplete.json"].startswith("invalid_or_incomplete_json"))
            self.assertTrue(errors["e_incomplete.csv"].startswith("invalid_or_incomplete_csv"))

    def test_default_limit_rejects_oversized_source_before_opening_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive = root / "drive"
            drive.mkdir()
            with (drive / "oversized.json").open("wb") as source:
                source.truncate(DEFAULT_MAX_BRIDGE_FILE_BYTES + 1)
            with (
                patch("academic_pipeline.drive_bridge.os.fdopen") as open_source,
                patch("academic_pipeline.drive_bridge.atomic_write_text"),
            ):
                result = run_drive_bridge(
                    source_dir=drive, inbox_dir=root / "inbox", state_dir=root / "state",
                    logs_dir=root / "logs",
                )
            open_source.assert_not_called()
            self.assertEqual(
                result.rejected_files, (("oversized.json", f"exceeds_max_file_bytes:{DEFAULT_MAX_BRIDGE_FILE_BYTES + 1}"),)
            )

    def test_interrupted_write_allows_clean_recovery_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive_dir = root / "01_Academic_Discovery"
            drive_dir.mkdir()
            (drive_dir / "resume_ok.json").write_text(
                json.dumps([{"Title": "Resumable Drive Paper", "Discovery_Source": "External_Sync_Weekly"}]),
                encoding="utf-8",
            )
            inbox_dir = root / "inbox"
            state_dir = root / "state"
            logs_dir = root / "logs"

            with patch("academic_pipeline.drive_bridge.atomic_write_bytes", side_effect=OSError("simulated crash")):
                with self.assertRaises(OSError):
                    run_drive_bridge(source_dir=drive_dir, inbox_dir=inbox_dir, state_dir=state_dir, logs_dir=logs_dir)
            self.assertFalse((state_dir / "drive_bridge_state.json").exists())

            res_ok = run_drive_bridge(source_dir=drive_dir, inbox_dir=inbox_dir, state_dir=state_dir, logs_dir=logs_dir)
            self.assertEqual(res_ok.status, "ingested")
            self.assertEqual(len(res_ok.ingested_files), 1)

    def test_unavailable_drive_preserves_existing_inbox_and_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            existing_file = inbox_dir / "already_staged.json"
            existing_file.write_text(
                json.dumps([{"Title": "Preexisting Valid Item", "DOI": "10.1234/keep-me", "Discovery_Source": "Manual"}]),
                encoding="utf-8",
            )
            missing_drive = root / "Missing_Google_Drive" / "01_Academic_Discovery"
            exports_dir = root / "exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            exit_code = weekly_main(
                [
                    "--drive-source-dir",
                    str(missing_drive),
                    "--inbox-dir",
                    str(inbox_dir),
                    "--registry-path",
                    str(registry_path),
                    "--exports-dir",
                    str(exports_dir),
                    "--state-dir",
                    str(state_dir),
                    "--logs-dir",
                    str(logs_dir),
                ]
            )
            self.assertEqual(exit_code, 2)
            self.assertTrue(existing_file.exists())
            bridge_logs = list(logs_dir.glob("Drive_Bridge_Ingestion_Log_*.log"))
            self.assertEqual(len(bridge_logs), 1)
            self.assertIn("DRIVE_UNAVAILABLE", bridge_logs[0].read_text(encoding="utf-8"))
            self.assertTrue((state_dir / "processed_candidates.json").exists())

    def test_drive_bridge_files_add_zero_privacy_findings(self) -> None:
        inv = build_phase_a10_privacy_inventory(REPO_ROOT)
        self.assertEqual(inv["secret_tokens_in_working_tree"], 0)
        rem_paths = {item["path"] for item in inv["remediation_items"]}
        for rel in ("academic_pipeline/drive_bridge.py", "tests/test_drive_bridge.py"):
            self.assertNotIn(rel, rem_paths)


if __name__ == "__main__":
    unittest.main()
