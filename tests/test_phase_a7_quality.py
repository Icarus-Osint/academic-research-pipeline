"""Phase A7 quality, security and determinism regression tests (offline, synthetic data only)."""

from __future__ import annotations

import ast
import json
import re
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import openpyxl

from academic_pipeline.bib_exports import render_bibtex, render_ris
from academic_pipeline.citation_readiness import evaluate_citation_readiness
from academic_pipeline.config import load_config
from academic_pipeline.deduplication import run_deduplication
from academic_pipeline.enrichment import extract_retraction_metadata
from academic_pipeline.evidence import BibliographicVerificationStatus, EvidenceDepth
from academic_pipeline.excel_workbooks import build_core_40_workbook
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ReliableHttpClient,
    disabled_live_transport,
)
from academic_pipeline.identifiers import normalized_doi_lower
from academic_pipeline.providers import CrossrefAdapter, DOAJAdapter, OpenAIREAdapter, OpenAlexAdapter
from academic_pipeline.reading_calibration import select_calibrated_core_reading_list
from academic_pipeline.schema_v2 import (
    CitationReadiness,
    MetadataConflictStatus,
    VersionType,
    sanitize_csv_cell,
    serialize_csv_rows,
)
from academic_pipeline.zotero_ris import parse_ris_text
from tests.test_zotero_inventory_reconciliation import _canon

REPO_ROOT = Path(__file__).resolve().parent.parent
_FORBIDDEN_TRACKED_EXT = (".ris", ".xlsx", ".xls", ".csv", ".pdf", ".docx", ".bib", ".env", ".zip", ".log", ".sqlite")
_SYNTHETIC_EMAIL_DOMAINS = ("uni-test.edu", "university-test.edu", "university.example", "uni.edu", "users.noreply.github.com", "example.org", "example.com")
# Patterns are assembled from fragments so this file never matches its own scan.
_PRIVATE_PATH_RE = re.compile(r"[A-Za-z]:\\{1,4}" + "Users" + r"\\{1,4}[^\\\s\"'`]+|[A-Za-z]:/" + "Users" + r"/[^/\s\"'`]+", re.I)
_PRIVATE_MARKER_RE = re.compile("One" + r"Drive|[/\\]" + "Bel" + r"geler[/\\]", re.I)
_SECRET_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A7 tests")


class _OfflineBase(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket


class PrivacyAndHistoryTests(_OfflineBase):
    def test_tracked_files_contain_no_private_paths_even_when_backslashes_are_escaped(self) -> None:
        tracked = _git("ls-files").splitlines()
        self.assertGreater(len(tracked), 20)
        for rel in tracked:
            self.assertFalse(rel.lower().endswith(_FORBIDDEN_TRACKED_EXT), f"Forbidden private file type tracked: {rel}")
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(_PRIVATE_PATH_RE.search(txt), f"Private filesystem path pattern in tracked file: {rel}")
            self.assertIsNone(_PRIVATE_MARKER_RE.search(txt), f"Private cloud-folder marker in tracked file: {rel}")
            self.assertIsNone(_SECRET_RE.search(txt), f"Credential-like token in tracked file: {rel}")
            for m in _EMAIL_RE.finditer(txt):
                self.assertTrue(m.group(1).lower().endswith(_SYNTHETIC_EMAIL_DOMAINS), f"Non-synthetic e-mail domain in tracked file: {rel}")

    def test_git_history_never_contained_private_file_types_or_directories(self) -> None:
        paths = set(_git("log", "--all", "--name-only", "--pretty=format:").split())
        self.assertGreater(len(paths), 20)
        for p in paths:
            self.assertFalse(p.lower().endswith(_FORBIDDEN_TRACKED_EXT), f"Private file type found in history: {p}")
            self.assertFalse(p.startswith(("runtime_data", "data/", "backups/")), f"Private directory found in history: {p}")

    def test_private_research_inputs_and_outputs_are_git_ignored(self) -> None:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/Zotero_Current_Inventory.ris", "runtime_data/exports/Revised_Reading_Progress_x.xlsx", "runtime_data/exports/a.bib", ".env"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 4)

    def test_ci_workflow_uses_minimal_permissions_and_bounded_runtime(self) -> None:
        wf = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", wf)
        self.assertIn("persist-credentials: false", wf)
        self.assertIn("timeout-minutes:", wf)
        self.assertNotIn("pull_request_target", wf)
        self.assertNotIn("secrets.", wf)
        self.assertNotIn("write-all", wf)


class NetworkAndBudgetTests(_OfflineBase):
    URL = "https://api.crossref.org/works"

    def _req(self) -> HttpRequest:
        return HttpRequest(provider="crossref", method="GET", url=self.URL)

    def test_package_contains_no_network_capable_imports(self) -> None:
        banned = {"socket", "http.client", "urllib.request", "requests", "httpx", "aiohttp", "ftplib", "smtplib", "ssl", "urllib3"}
        for f in (REPO_ROOT / "academic_pipeline").rglob("*.py"):
            for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for n in names:
                    self.assertNotIn(n, banned, f"Network-capable import {n} in {f.name}")

    def test_default_configuration_is_network_disabled(self) -> None:
        self.assertFalse(HttpPolicy().allow_live_network)
        cfg = json.loads((REPO_ROOT / "config" / "pipeline.example.json").read_text(encoding="utf-8"))
        self.assertFalse(cfg["request_policy"]["allow_live_network"])
        self.assertTrue(all(ep["enabled"] is False for ep in cfg["endpoints"].values()))
        self.assertIsNone(cfg["private_runtime"]["llm_provider"])
        with self.assertRaises(LiveNetworkDisabledError):
            ReliableHttpClient(policy=HttpPolicy()).request(self._req())

    def test_request_budget_boundary_is_exact(self) -> None:
        calls: list[int] = []

        def ok(_req: HttpRequest) -> HttpRawResponse:
            calls.append(1)
            return HttpRawResponse(status_code=200, headers={}, body=b"{}")

        client = ReliableHttpClient(policy=HttpPolicy(max_requests_per_session=3), transport=ok)
        outcomes = [client.request(self._req()).outcome for _ in range(5)]
        self.assertEqual(outcomes[:3], [HttpOutcomeStatus.SUCCESS] * 3)
        self.assertEqual(outcomes[3:], [HttpOutcomeStatus.FAILED_REQUEST_BUDGET_EXCEEDED] * 2)
        self.assertEqual(len(calls), 3)

    def test_retry_boundaries_never_exceed_policy(self) -> None:
        for max_retries in (0, 1, 3):
            calls: list[int] = []

            def always_503(_req: HttpRequest) -> HttpRawResponse:
                calls.append(1)
                return HttpRawResponse(status_code=503, headers={}, body=b"x")

            client = ReliableHttpClient(policy=HttpPolicy(max_retries=max_retries, base_backoff_seconds=0.0), transport=always_503)
            res = client.request(self._req())
            self.assertEqual(res.outcome, HttpOutcomeStatus.FAILED_HTTP_ERROR)
            self.assertEqual(len(calls), max_retries + 1)
            self.assertEqual(res.attempts, max_retries + 1)

    def test_retry_after_above_limit_defers_without_further_requests_and_oversize_is_rejected(self) -> None:
        calls: list[int] = []

        def slow(_req: HttpRequest) -> HttpRawResponse:
            calls.append(1)
            return HttpRawResponse(status_code=429, headers={"Retry-After": "31"}, body=b"")

        client = ReliableHttpClient(policy=HttpPolicy(max_retry_after_seconds=30.0, max_retries=3), transport=slow)
        self.assertEqual(client.request(self._req()).outcome, HttpOutcomeStatus.DEFERRED_COOLDOWN)
        self.assertEqual(len(calls), 1)

        big = ReliableHttpClient(
            policy=HttpPolicy(max_response_bytes=10),
            transport=lambda _r: HttpRawResponse(status_code=200, headers={}, body=b"x" * 50),
        )
        self.assertEqual(big.request(self._req()).outcome, HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE)

    def test_all_adapters_survive_malformed_payload_shapes_without_fabricating_records(self) -> None:
        eps = load_config(REPO_ROOT / "config" / "pipeline.example.json", env_path=REPO_ROOT / ".env.example", environ={}, workspace_root=REPO_ROOT).endpoints
        client = ReliableHttpClient(policy=HttpPolicy(), transport=disabled_live_transport)
        adapters = [
            CrossrefAdapter(endpoint=eps["crossref"], http_client=client, contact_email="a@uni-test.edu"),
            OpenAlexAdapter(endpoint=eps["openalex"], http_client=client),
            OpenAIREAdapter(endpoint=eps["openaire"], http_client=client),
            DOAJAdapter(endpoint=eps["doaj"], http_client=client),
        ]
        payloads = [{}, {"message": None}, {"message": {"items": "x"}}, {"results": "x"}, {"results": [None, 5, "x", []]}, {"message": {"items": [None, 5, "x", []]}}, None, "text", 12]
        for adapter in adapters:
            for payload in payloads:
                page = adapter.parse_response_json(payload, source_ref="mock://x", checked_utc="2026-11-28T00:00:00Z")
                self.assertEqual(len(page.records), 0, f"{type(adapter).__name__} fabricated a record from {payload!r}")
                self.assertGreaterEqual(page.malformed_count, 1)


class EvidenceIntegrityTests(_OfflineBase):
    def test_retraction_and_correction_notices_are_preserved_and_block_readiness(self) -> None:
        self.assertEqual(extract_retraction_metadata([])[0], "not_checked")
        self.assertEqual(extract_retraction_metadata([{"update_to": []}])[0], "no_retraction_in_saved_metadata")
        self.assertEqual(extract_retraction_metadata([{"update_to": [{"type": "retraction"}]}])[0], "retraction_recorded")
        self.assertEqual(extract_retraction_metadata([{"update_to": [{"type": "correction"}]}])[0], "correction_recorded")

        common = dict(
            bibliographic_status=BibliographicVerificationStatus.VERIFIED,
            evidence_depth=EvidenceDepth.PARTIAL_TEXT_INSPECTED,
            conflict_status=MetadataConflictStatus.NONE_DETECTED,
        )
        self.assertEqual(evaluate_citation_readiness(**common)[0], CitationReadiness.PARTIAL_TEXT_SUPPORTED)
        flagged, reason = evaluate_citation_readiness(**common, retraction_or_correction_recorded=True)
        self.assertEqual(flagged, CitationReadiness.METADATA_REVIEW_REQUIRED)
        self.assertIn("retraction or correction", reason)

    def test_citation_readiness_never_reaches_ready_without_explicit_claim_level_verification(self) -> None:
        for depth in EvidenceDepth:
            res, _ = evaluate_citation_readiness(
                bibliographic_status=BibliographicVerificationStatus.VERIFIED,
                evidence_depth=depth,
                conflict_status=MetadataConflictStatus.NONE_DETECTED,
            )
            self.assertNotIn(res, {CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM, CitationReadiness.MANUALLY_APPROVED}, depth)
        abstract_only, _ = evaluate_citation_readiness(
            bibliographic_status=BibliographicVerificationStatus.VERIFIED,
            evidence_depth=EvidenceDepth.ABSTRACT_INSPECTED,
            conflict_status=MetadataConflictStatus.NONE_DETECTED,
            has_claim_level_full_text_verification=True,
        )
        self.assertEqual(abstract_only, CitationReadiness.ABSTRACT_BASED_LIMITED_USE)

    def test_book_review_sharing_a_doi_with_a_book_is_never_auto_merged(self) -> None:
        book = _canon("CON_900", "Nationalism Reframed", "Theorist, Nationalism", "1996", doi="10.5555/syn.nat.1996", pub_type="Book")
        review = _canon("CON_901", "Nationalism Reframed", "Theorist, Nationalism", "1996", doi="10.5555/syn.nat.1996", pub_type="Journal Article")
        review["Version_Type"] = VersionType.BOOK_REVIEW.value
        res = run_deduplication([book, review])
        merged = [g for g in res.confirmed_groups if {"CON_900", "CON_901"} <= set(g.member_ids)]
        self.assertEqual(merged, [])
        self.assertTrue(any({"CON_900", "CON_901"} <= set(g.member_ids) for g in res.conflicting_groups))

    def test_normalized_doi_helper_is_shared_and_case_insensitive(self) -> None:
        self.assertEqual(normalized_doi_lower("https://doi.org/10.5555/SYN.THEORY.1978"), "10.5555/syn.theory.1978")
        self.assertEqual(normalized_doi_lower(None), "")
        self.assertEqual(normalized_doi_lower("not a doi"), "")


class SyntheticExportValidationTests(_OfflineBase):
    def _records(self) -> list[dict]:
        return [
            _canon("CON_001", "Securitizing Russian-speakers: Frame & Policy 100% _test_ #1", "AuthorAlpha, J.; AuthorBeta, K.", "2025", doi="10.5555/syn.core.2025", depth="partial_text_inspected"),
            _canon("CON_002", "=HYPERLINK(\"http://example.org\",\"x\") Õppekeel ja valodas politika", "Author, Anna", "2024", doi="10.9999/synthetic.2", depth="metadata_only"),
            _canon("CON_003", "+cmd|' /C calc'!A0 Русский язык и политика", "-Author, Boris", "2023", doi="10.9999/synthetic.3"),
        ]

    def test_csv_formula_triggers_are_neutralized_and_benign_text_is_untouched(self) -> None:
        for raw in ("=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1", " =1", "  @x"):
            self.assertTrue(sanitize_csv_cell(raw).startswith("'"), repr(raw))
        for benign in ("Normal title", "Estonia - Latvia", "", "100%"):
            self.assertEqual(sanitize_csv_cell(benign), benign)
        csv_text = serialize_csv_rows([{"a": "=BAD()", "b": "ok"}], ("a", "b"))
        self.assertEqual(csv_text.splitlines(), ["a,b", "'=BAD(),ok"])

    def test_excel_cells_never_become_formulas(self) -> None:
        rows = [
            {"Reading_Order": 1, "Canonical_ID": "CON_X", "Original_Title": t, "DOI_or_URL": "https://doi.org/10.9999/x"}
            for t in ("=HYPERLINK(\"http://example.org\",\"x\")", "+SUM(1,1)", "-2+3", "@cmd", "Plain title")
        ]
        wb = build_core_40_workbook(rows)
        ws = wb.active
        title_col = [c.value for c in ws[1]].index("Original_Title") + 1
        for r in range(2, 7):
            cell = ws.cell(row=r, column=title_col)
            self.assertNotEqual(cell.data_type, "f", f"Formula cell created from {cell.value!r}")
        self.assertEqual(ws.cell(row=6, column=title_col).value, "Plain title")

    def test_ris_and_bibtex_exports_round_trip_and_are_deterministic(self) -> None:
        recs = self._records()
        ris_a, ris_b = render_ris(recs), render_ris(recs)
        self.assertEqual(ris_a, ris_b)
        parsed = parse_ris_text(ris_a)
        self.assertEqual(len(parsed.records), 3)
        self.assertEqual(parsed.rejected_blocks, ())
        self.assertNotIn("L1  -", ris_a)
        bib = render_bibtex(recs)
        self.assertEqual(bib, render_bibtex(recs))
        self.assertEqual(bib.count("@article{"), 3)
        self.assertEqual(bib.count("{") - bib.count("\\{"), bib.count("}") - bib.count("\\}"))
        self.assertIn(r"\&", bib)
        self.assertIn(r"\%", bib)
        keys = re.findall(r"@article\{([^,]+),", bib)
        self.assertEqual(len(keys), len(set(keys)))

    def test_ris_parser_handles_bom_crlf_unterminated_and_garbage_input(self) -> None:
        ok = parse_ris_text("\ufeffTY  - JOUR\r\nTI  - A\r\nER  - \r\n")
        self.assertEqual(len(ok.records), 1)
        self.assertEqual(ok.records[0].title, "A")
        trunc = parse_ris_text("TY  - JOUR\nTI  - Unterminated\n")
        self.assertEqual(len(trunc.records), 0)
        self.assertEqual(len(trunc.rejected_blocks), 1)
        junk = parse_ris_text("garbage only\nno tags")
        self.assertEqual(len(junk.records), 0)
        self.assertEqual(len(junk.rejected_blocks), 2)
        self.assertEqual(len(parse_ris_text("").records), 0)

    def test_core_selection_is_deterministic_and_input_order_independent(self) -> None:
        pool = [_canon(f"CON_{i:03d}", f"Latvia Estonia language education reform {i}", f"Author{i}, X", "2024", doi=f"10.9999/det.{i}", depth="abstract_inspected") for i in range(1, 25)]
        for r in pool:
            r["Geographic_Focus"] = "Estonia; Latvia"
            r["Relevance_Rating"] = "A"
        first, _, s1 = select_calibrated_core_reading_list(pool, target_count=10)
        second, _, s2 = select_calibrated_core_reading_list(pool, target_count=10)
        shuffled, _, _ = select_calibrated_core_reading_list(list(reversed(pool)), target_count=10)
        self.assertEqual(first, second)
        self.assertEqual(s1, s2)
        self.assertEqual([r["Canonical_ID"] for r in first], [r["Canonical_ID"] for r in shuffled])
        self.assertLessEqual(len(first), 10)

    def test_excel_workbook_round_trip_to_disk_is_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.xlsx"
            build_core_40_workbook([{"Reading_Order": 1, "Canonical_ID": "CON_1", "Original_Title": "Başlık Õppekeel Valodas", "DOI_or_URL": "unavailable"}]).save(path)
            wb = openpyxl.load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Core 40 Reading List"])
            self.assertEqual(wb.active.max_row, 2)
            wb.close()


if __name__ == "__main__":
    unittest.main()
