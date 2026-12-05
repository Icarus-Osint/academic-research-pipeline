"""Offline regression tests for the controlled weekly academic discovery runner."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.http_client import HttpRawResponse, HttpRequest
from academic_pipeline.phase_a9_3_quality import build_phase_a10_privacy_inventory
from academic_pipeline.weekly_runner import (
    WeeklyBudgetPolicy,
    load_weekly_budget_policy,
    run_weekly_pipeline,
)
from tests.test_zotero_inventory_reconciliation import _canon as _base_canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline weekly runner tests")


def _build_synthetic_registry(base_dir: Path) -> tuple[Path, Path, str]:
    exports_dir = base_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    lib_file = exports_dir / "Synthetic_Active_Library.json"
    lib_records = [
        _base_canon(
            "CON_SYN_001",
            "Comparative Institutional Policy After Regional Shocks",
            "A. Researcher; B. Scholar",
            "2024",
            doi="10.5555/synth-active-001",
            pub_type="Journal Article",
        ),
        _base_canon(
            "CON_SYN_002",
            "Language and Citizenship Policy Reforms in Case States",
            "C. Author",
            "2023",
            doi="10.5555/synth-active-002",
            pub_type="Journal Article",
        ),
    ]
    lib_bytes = json.dumps({"records": lib_records}, indent=2).encode("utf-8")
    lib_file.write_bytes(lib_bytes)
    lib_sha = hashlib.sha256(lib_bytes).hexdigest()

    registry_path = base_dir / "active_library_registry.json"
    registry_payload = {
        "active_academic_reference_version": {
            "version_id": "v_synth_test",
            "file": "exports/Synthetic_Active_Library.json",
            "sha256": lib_sha,
            "record_count": len(lib_records),
        }
    }
    registry_path.write_text(json.dumps(registry_payload, indent=2), encoding="utf-8")
    return registry_path, lib_file, lib_sha


class WeeklyRunnerOfflineTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_load_schedule_example_config_defaults(self) -> None:
        cfg_path = REPO_ROOT / "config" / "weekly_schedule.example.json"
        policy = load_weekly_budget_policy(cfg_path)
        self.assertFalse(policy.allow_live_network)
        self.assertEqual(policy.global_max_requests, 80)
        self.assertEqual(policy.max_estimated_cost_usd, 0.0)
        self.assertEqual(policy.provider_budgets["crossref"], 25)
        self.assertEqual(policy.provider_budgets["openalex"], 25)
        self.assertEqual(policy.provider_budgets["openaire"], 15)
        self.assertEqual(policy.provider_budgets["doaj"], 15)

    def test_empty_inbox_returns_no_change_and_six_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, lib_file, lib_sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            exports_dir = root / "weekly_exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            res = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
            )
            self.assertEqual(res.status, "no_change")
            self.assertFalse(res.allow_live_network)
            self.assertTrue(res.active_library_unchanged)
            self.assertEqual(res.active_library_sha256_after, lib_sha)
            self.assertEqual(res.provider_usage_report["global_requests_attempted"], 0)
            self.assertEqual(len(res.outputs), 6)
            for art in res.outputs.values():
                self.assertTrue(art.path.exists())
                self.assertGreater(art.size_bytes, 0)
            self.assertFalse((state_dir / "weekly.lock").exists())

    def test_all_candidate_dispositions_and_repeated_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, lib_sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            exports_dir = root / "weekly_exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            # JSON batch containing: new candidate, known duplicate, conflicting identity, incomplete record, malformed row
            batch = {
                "candidates": [
                    {
                        "Title": "=HYPERLINK(\"https://example.org\") New Comparative Framing Policy Study",
                        "Authors": "D. Scholar",
                        "Publication_Date": "2025",
                        "Publication_Type": "Journal Article",
                        "Journal_or_Publisher": "Synthetic Comparative Review",
                        "DOI": "10.5555/synth-new-999",
                        "ISBN_or_Handle": "",
                        "Direct_Source_URL": "https://example.org/new-study",
                        "Abstract_or_Summary": "Comparative institutional language policy reforms after external shocks.",
                        "Discovery_Source": "External_Discovery_Weekly",
                        "Discovery_Date": "2026-11-29",
                        "Preliminary_Thesis_Relevance": "High",
                        "Verification_Status": "verified",  # Must be downgraded to unverified_candidate
                    },
                    {
                        "Title": "Comparative Institutional Policy After Regional Shocks",
                        "Authors": "A. Researcher; B. Scholar",
                        "Publication_Date": "2024",
                        "Publication_Type": "Journal Article",
                        "Journal_or_Publisher": "Synthetic Journal",
                        "DOI": "10.5555/synth-active-001",
                        "Discovery_Source": "External_Discovery_Weekly",
                    },
                    {
                        "Title": "Completely Unrelated Astrophysics Monograph",
                        "Authors": "Z. Physicist",
                        "Publication_Date": "2024",
                        "Publication_Type": "Book",
                        "DOI": "10.5555/synth-active-002",
                        "Discovery_Source": "External_Discovery_Weekly",
                    },
                    {
                        "Title": "Incomplete Regional Minority Policy Report",
                        "Discovery_Source": "External_Discovery_Weekly",
                    },
                    {
                        "Authors": "No Title Present",
                        "Discovery_Source": "External_Discovery_Weekly",
                    },
                ]
            }
            (inbox_dir / "batch_01.json").write_text(json.dumps(batch, indent=2), encoding="utf-8")
            # Invalid JSON file in same inbox
            (inbox_dir / "broken_syntax.json").write_text("{not valid json", encoding="utf-8")

            res1 = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                dry_run_label="test_batch",
            )
            self.assertEqual(res1.status, "completed")
            self.assertTrue(res1.active_library_unchanged)
            self.assertEqual(res1.active_library_sha256_after, lib_sha)
            self.assertEqual(res1.new_candidates_count, 1)
            self.assertEqual(res1.known_duplicates_count, 1)
            self.assertEqual(res1.conflicting_identities_count, 1)
            self.assertEqual(res1.incomplete_candidates_count, 1)
            self.assertEqual(res1.malformed_inputs_count, 2)
            self.assertEqual(res1.provider_usage_report["global_requests_attempted"], 0)

            # Verify formula escaping & unverified status enforcement inside generated workbook
            cand_wb = openpyxl.load_workbook(res1.outputs["new_candidates_xlsx"].path, data_only=True)
            new_rows = list(cand_wb["New_Candidates"].iter_rows(values_only=True))
            hdr = list(new_rows[0])
            title_cell = str(new_rows[1][hdr.index("Title")])
            self.assertTrue(title_cell.startswith("'="))
            self.assertEqual(new_rows[1][hdr.index("Verification_Status")], "unverified_candidate")
            cand_wb.close()

            q_wb = openpyxl.load_workbook(res1.outputs["metadata_review_queue_xlsx"].path, data_only=True)
            q_rows = list(q_wb["Review_Queue"].iter_rows(values_only=True))
            m_rows = list(q_wb["Malformed_Inputs"].iter_rows(values_only=True))
            self.assertEqual(len(q_rows) - 1, 3)  # new + conflict + incomplete
            self.assertEqual(len(m_rows) - 1, 2)  # missing Title + broken_syntax.json
            q_wb.close()

            # Repeated execution over exact same batch must be strictly idempotent -> no_change
            res2 = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                dry_run_label="test_batch",
            )
            self.assertEqual(res2.status, "no_change")
            self.assertEqual(res2.already_processed_skipped_count, 4)
            self.assertEqual(res2.already_quarantined_malformed_skipped_count, 2)
            self.assertEqual(res2.new_candidates_count, 0)
            self.assertEqual(res2.malformed_inputs_count, 0)

    def test_csv_inbox_and_lockfile_overlap_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            exports_dir = root / "weekly_exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            (inbox_dir / "candidates.csv").write_text(
                "Title,Authors,Publication_Date,DOI,Discovery_Source,Verification_Status\n"
                '"CSV Comparative Policy Case Study","E. Author","2025","10.1234/csv-001","External_Discovery_Weekly","verified"\n',
                encoding="utf-8",
            )

            # Simulate an active non-stale lock
            state_dir.mkdir(parents=True, exist_ok=True)
            lock_path = state_dir / "weekly.lock"
            lock_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")

            locked_res = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
            )
            self.assertEqual(locked_res.status, "skipped_locked")
            self.assertTrue(lock_path.exists())
            lock_path.unlink()

            ok_res = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
            )
            self.assertEqual(ok_res.status, "completed")
            self.assertEqual(ok_res.new_candidates_count, 1)

    def test_live_mode_stops_immediately_on_429_with_mocked_transport(self) -> None:
        calls: list[str] = []

        def _mock_429_transport(req: HttpRequest) -> HttpRawResponse:
            calls.append(req.provider)
            return HttpRawResponse(status_code=429, headers={"Retry-After": "60"}, body=b"Rate limited")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            (inbox_dir / "live_mock.json").write_text(
                json.dumps(
                    [
                        {
                            "Title": "Mock Live Budget Test Article",
                            "Authors": "M. Author",
                            "Publication_Date": "2025",
                            "Publication_Type": "Journal Article",
                            "DOI": "10.1234/mock-live-429",
                            "Discovery_Source": "External_Discovery_Weekly",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            policy = WeeklyBudgetPolicy(allow_live_network=True, global_max_requests=10)
            res = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=root / "weekly_exports",
                state_dir=root / "state",
                logs_dir=root / "logs",
                policy=policy,
                transport=_mock_429_transport,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(res.provider_usage_report["global_requests_attempted"], 1)
            self.assertIn("stop_on_crossref", str(res.provider_usage_report["stopped_reason"]))

            # Candidate stayed unverified due to 429; weekly budget ledger persisted the 1 attempt
            ledger_data = json.loads((root / "state" / "processed_candidates.json").read_text(encoding="utf-8"))
            first_entry = next(iter(ledger_data["candidates"].values()))
            self.assertFalse(first_entry["verified_live"])
            budget_data = json.loads((root / "state" / "weekly_budget_ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(budget_data["global_requests_used"], 1)

            # Second run with global cap=1 cannot reset weekly budget across restarts
            res_exhausted = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=root / "weekly_exports",
                state_dir=root / "state",
                logs_dir=root / "logs",
                policy=WeeklyBudgetPolicy(allow_live_network=True, global_max_requests=1),
                transport=_mock_429_transport,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(res_exhausted.provider_usage_report["global_requests_attempted"], 0)
            self.assertEqual(
                res_exhausted.provider_usage_report["stopped_reason"],
                "weekly_global_budget_already_exhausted",
            )

    def test_offline_run_does_not_block_later_live_verification(self) -> None:
        calls: list[str] = []

        def _mock_ok_transport(req: HttpRequest) -> HttpRawResponse:
            calls.append(req.provider)
            return HttpRawResponse(status_code=404, headers={}, body=b"{}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            (inbox_dir / "real_style.json").write_text(
                json.dumps(
                    [
                        {
                            "Title": "Legitimate Candidate Awaiting Verification",
                            "Authors": "R. Author",
                            "Publication_Date": "2025",
                            "Publication_Type": "Journal Article",
                            "DOI": "10.1234/legit-candidate-001",
                            "Discovery_Source": "External_Discovery_Weekly",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            exports_dir = root / "weekly_exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            # 1. Offline run processes candidate with verified_live=False
            res_off = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                policy=WeeklyBudgetPolicy(allow_live_network=False),
            )
            self.assertEqual(res_off.new_candidates_count, 1)
            self.assertEqual(len(calls), 0)

            # 2. Subsequent live run is NOT blocked by prior offline run
            res_live = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                policy=WeeklyBudgetPolicy(allow_live_network=True, global_max_requests=10),
                transport=_mock_ok_transport,
            )
            self.assertGreater(res_live.provider_usage_report["global_requests_attempted"], 0)
            self.assertEqual(len(calls), res_live.provider_usage_report["global_requests_attempted"])

            # 3. Third live run skips verified candidate idempotently
            calls_before = len(calls)
            res_repeat = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                policy=WeeklyBudgetPolicy(allow_live_network=True, global_max_requests=10),
                transport=_mock_ok_transport,
            )
            self.assertEqual(res_repeat.status, "no_change")
            self.assertEqual(len(calls), calls_before)

    def test_production_mode_blocks_synthetic_records_and_stale_lock_recovery(self) -> None:
        calls: list[str] = []

        def _mock_transport(req: HttpRequest) -> HttpRawResponse:
            calls.append(req.provider)
            return HttpRawResponse(status_code=200, headers={}, body=b"{}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            exports_dir = root / "weekly_exports"
            state_dir = root / "state"
            logs_dir = root / "logs"

            # Stale lock older than 10 seconds must be recovered automatically
            state_dir.mkdir(parents=True, exist_ok=True)
            stale_lock = state_dir / "weekly.lock"
            stale_lock.write_text('{"run_id": "OLD"}', encoding="utf-8")
            old_ts = os.path.getmtime(stale_lock) - 3600
            os.utime(stale_lock, (old_ts, old_ts))

            (inbox_dir / "synth_attempt.json").write_text(
                json.dumps(
                    [
                        {
                            "Title": "Synthetic Candidate Blocked By Guard",
                            "DOI": "10.5555/should-not-hit-network",
                            "Discovery_Source": "External_Discovery_Weekly",
                        },
                        {
                            "Title": "Regular Title With Synthetic URL",
                            "Direct_Source_URL": "https://example.org/paper",
                            "Discovery_Source": "External_Discovery_Weekly",
                        },
                    ]
                ),
                encoding="utf-8",
            )

            res = run_weekly_pipeline(
                inbox_dir=inbox_dir,
                registry_path=registry_path,
                exports_dir=exports_dir,
                state_dir=state_dir,
                logs_dir=logs_dir,
                policy=WeeklyBudgetPolicy(allow_live_network=True, lock_stale_seconds=60),
                dry_run_label=None,
                transport=_mock_transport,
            )
            self.assertEqual(res.status, "completed")
            self.assertEqual(res.malformed_inputs_count, 2)
            self.assertEqual(res.new_candidates_count, 0)
            self.assertEqual(len(calls), 0)
            self.assertFalse(stale_lock.exists())

    def test_ledger_not_committed_if_export_fails(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_path, _lib_file, _sha = _build_synthetic_registry(root / "reg")
            inbox_dir = root / "inbox"
            inbox_dir.mkdir()
            (inbox_dir / "fail_export.json").write_text(
                json.dumps(
                    [
                        {
                            "Title": "Durable Output Ordering Test Article",
                            "Authors": "L. Author",
                            "Publication_Date": "2025",
                            "DOI": "10.1234/export-fail-001",
                            "Discovery_Source": "External_Discovery_Weekly",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            state_dir = root / "state"
            with patch("academic_pipeline.weekly_runner._export_weekly_outputs", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    run_weekly_pipeline(
                        inbox_dir=inbox_dir,
                        registry_path=registry_path,
                        exports_dir=root / "weekly_exports",
                        state_dir=state_dir,
                        logs_dir=root / "logs",
                    )
            self.assertFalse((state_dir / "processed_candidates.json").exists())
            self.assertFalse((state_dir / "weekly.lock").exists())

    def test_new_weekly_files_introduce_zero_privacy_findings(self) -> None:
        inv = build_phase_a10_privacy_inventory(REPO_ROOT)
        self.assertEqual(inv["secret_tokens_in_working_tree"], 0)
        rem_paths = {item["path"] for item in inv["remediation_items"]}
        for rel in (
            "academic_pipeline/weekly_runner.py",
            "config/mistral_inbox_schema.example.json",
            "config/weekly_schedule.example.json",
            "docs/WEEKLY_OPERATIONAL_GUIDE.md",
            "tests/test_weekly_runner.py",
        ):
            self.assertNotIn(rel, rem_paths)


if __name__ == "__main__":
    unittest.main()
