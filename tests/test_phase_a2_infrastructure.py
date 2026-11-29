"""Offline regression tests for Phase A2 infrastructure, config, paths, atomic I/O, identifiers, HTTP, and evidence."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from academic_pipeline.atomic_io import (
    atomic_write_json,
    atomic_write_text,
    build_unique_timestamped_name,
    export_timestamped_json,
)
from academic_pipeline.config import ConfigValidationError, is_placeholder_value, load_config, parse_dotenv_file
from academic_pipeline.evidence import (
    AccessStatus,
    BibliographicVerificationStatus,
    ClaimProvenance,
    EvidenceDepth,
    assess_evidence,
    is_metadata_only_review_required,
)
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    ReliableHttpClient,
    parse_retry_after,
    redact_headers,
    redact_sensitive_text,
)
from academic_pipeline.identifiers import (
    IdentifierKind,
    can_auto_merge_works,
    identifiers_match_exact,
    normalize_doi,
    normalize_handle,
    normalize_isbn,
    normalize_multilingual_title,
    normalize_url,
    normalize_urn,
)
from academic_pipeline.paths import (
    PathSecurityError,
    ReadOnlyViolationError,
    SafePathManager,
    is_symlink_or_junction,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A2 tests")


class PhaseA2InfrastructureTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    # 1. Independent Environment & Stdlib Purity
    def test_independent_environment_configuration(self) -> None:
        venv_cfg = REPO_ROOT / ".venv" / "pyvenv.cfg"
        if venv_cfg.exists():
            cfg_text = venv_cfg.read_text(encoding="utf-8")
            self.assertIn("include-system-site-packages = false", cfg_text.lower())

        req_lines = [
            line.strip()
            for line in (REPO_ROOT / "requirements-core.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(set(req_lines), {"openpyxl==3.1.5", "et-xmlfile==2.0.0"})
        self.assertNotIn("google.genai", sys.modules)
        self.assertNotIn("mistralai", sys.modules)
        if ".venv" in Path(sys.prefix).parts:
            self.assertNotEqual(Path(sys.prefix), Path(sys.base_prefix))

    # 2. Centralized Configuration Validation & Email Redaction
    def test_configuration_loading_placeholder_handling_and_validation(self) -> None:
        cfg_path = REPO_ROOT / "config" / "pipeline.example.json"
        env_path = REPO_ROOT / ".env.example"
        cfg = load_config(cfg_path, env_path=env_path, environ={}, workspace_root=REPO_ROOT)

        self.assertEqual(cfg.research.methodology, "qualitative_comparative_argument_driven")
        self.assertIn("Country Alpha", cfg.research.focus_countries)
        self.assertIn("Country Beta", cfg.research.focus_countries)
        self.assertFalse(cfg.request_policy.allow_live_network)
        self.assertEqual(cfg.schema.historical_csv_columns, 19)
        self.assertIsNone(cfg.private_runtime.llm_provider)
        self.assertIsNone(cfg.private_runtime.contact_email)
        self.assertFalse(cfg.private_runtime.has_contact_email)

        # Synthetic non-placeholder contact email is loaded cleanly and redacted in repr/dict
        synthetic_email = "researcher@university-test.edu"
        cfg_with_email = load_config(
            cfg_path,
            env_path=env_path,
            environ={"ACADEMIC_CONTACT_EMAIL": synthetic_email},
            workspace_root=REPO_ROOT,
        )
        self.assertEqual(cfg_with_email.private_runtime.contact_email, synthetic_email)
        self.assertEqual(cfg_with_email.private_runtime.to_safe_dict()["contact_email"], "[REDACTED_EMAIL]")
        self.assertNotIn(synthetic_email, repr(cfg_with_email.private_runtime))
        self.assertTrue(is_placeholder_value("your_name@university.example"))
        self.assertTrue(is_placeholder_value("replace_with_your_institutional_email"))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bad_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            bad_cfg["private_runtime"]["llm_provider"] = "mistral"
            bad_cfg_path = tmp_dir / "bad_llm.json"
            bad_cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
            with self.assertRaises(ConfigValidationError):
                load_config(bad_cfg_path, environ={}, workspace_root=tmp_dir)

            bad_schema = json.loads(cfg_path.read_text(encoding="utf-8"))
            bad_schema["schema"]["historical_csv_columns"] = 25
            bad_schema_path = tmp_dir / "bad_schema.json"
            bad_schema_path.write_text(json.dumps(bad_schema), encoding="utf-8")
            with self.assertRaises(ConfigValidationError):
                load_config(bad_schema_path, environ={}, workspace_root=tmp_dir)

            bad_env = tmp_dir / "bad.env"
            bad_env.write_text("INVALID LINE WITHOUT EQUALS\n", encoding="utf-8")
            with self.assertRaises(ConfigValidationError):
                parse_dotenv_file(bad_env)

            with self.assertRaises(ConfigValidationError):
                load_config(cfg_path, environ={"ACADEMIC_CONTACT_EMAIL": "not-an-email"}, workspace_root=REPO_ROOT)

    # 3. Safe Path Management & Windows Junction Protection
    def test_safe_path_management_and_junction_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            readonly_dir = base / "protected_baseline"
            runtime_dir = base / "isolated_runtime"
            outside_dir = base / "outside"
            readonly_dir.mkdir()
            runtime_dir.mkdir()
            outside_dir.mkdir()
            baseline_file = readonly_dir / "records.csv"
            baseline_file.write_text("Latvija;Estonia;Politika Donusumu\n", encoding="utf-8")

            with self.assertRaises(ReadOnlyViolationError):
                SafePathManager(allowed_write_roots=[readonly_dir], readonly_roots=[readonly_dir])

            pm = SafePathManager(allowed_write_roots=[runtime_dir], readonly_roots=[readonly_dir])

            # Read-only resolution succeeds inside baseline, blocks traversal
            resolved_ro = pm.resolve_readonly_input("records.csv", base_root=readonly_dir)
            self.assertEqual(resolved_ro.name, "records.csv")
            with self.assertRaises(PathSecurityError):
                pm.resolve_readonly_input("../outside/secret.txt", base_root=readonly_dir)

            # Output containment rejects traversal, outside paths, and protected paths
            with self.assertRaises(PathSecurityError):
                pm.resolve_output_path("../outside/evil.json", output_root=runtime_dir)
            with self.assertRaises(PathSecurityError):
                pm.resolve_output_path(outside_dir / "evil.json")
            with self.assertRaises(ReadOnlyViolationError):
                pm.resolve_output_path(readonly_dir / "overwrite.csv")

            # Multilingual UTF-8 path accepted inside runtime_dir
            safe_utf8 = pm.resolve_output_path("çıktı_latvija_õigus.json", output_root=runtime_dir)
            self.assertEqual(safe_utf8.name, "çıktı_latvija_õigus.json")

            # Windows NTFS junction redirection and 8.3 short-path normalization check
            if os.name == "nt":
                import ctypes

                sbuf = ctypes.create_unicode_buffer(32768)
                if ctypes.windll.kernel32.GetShortPathNameW(str(runtime_dir), sbuf, len(sbuf)):
                    short_rt = Path(sbuf.value)
                    resolved_short = pm.resolve_output_path("short_name_ok.json", output_root=short_rt)
                    self.assertEqual(resolved_short.name, "short_name_ok.json")
                if ctypes.windll.kernel32.GetShortPathNameW(str(readonly_dir), sbuf, len(sbuf)):
                    short_ro = Path(sbuf.value)
                    with self.assertRaises(ReadOnlyViolationError):
                        pm.resolve_output_path(short_ro / "overwrite.csv")

                junction = runtime_dir / "escape_junction"
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junction), str(readonly_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Expected mklink /J to work in temp dir: {proc.stderr}")
                try:
                    self.assertTrue(is_symlink_or_junction(junction))
                    with self.assertRaises(PathSecurityError):
                        pm.resolve_output_path("escape_junction/hijack.txt", output_root=runtime_dir)
                finally:
                    if junction.exists():
                        os.rmdir(junction)

    # 4. Atomic Non-Overwriting Exports, Interruptions & Concurrency
    def test_atomic_non_overwriting_interrupted_and_concurrent_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            exports_dir = base / "exports"
            exports_dir.mkdir()
            pm = SafePathManager(allowed_write_roots=[exports_dir])

            res1 = export_timestamped_json(
                pm,
                prefix="rapor_özet",
                data={"başlık": "Vaka B ve Vaka A: āčē õäöü КИРИЛЛ"},
                output_root=exports_dir,
            )
            self.assertTrue(res1.path.exists())
            self.assertEqual(json.loads(res1.path.read_text(encoding="utf-8"))["başlık"], "Vaka B ve Vaka A: āčē õäöü КИРИЛЛ")

            res2 = export_timestamped_json(pm, prefix="rapor_özet", data={"n": 2}, output_root=exports_dir)
            self.assertNotEqual(res1.path, res2.path)

            # Never overwrite existing named output
            fixed = exports_dir / "snapshot.txt"
            atomic_write_text(pm, fixed, "original-content", output_root=exports_dir)
            with self.assertRaises(FileExistsError):
                atomic_write_text(pm, fixed, "new-content", output_root=exports_dir)
            self.assertEqual(fixed.read_text(encoding="utf-8"), "original-content")

            # Interrupted write leaves zero staging files and preserves existing file
            interrupted_target = exports_dir / "interrupted.txt"

            def _crash(_staging: Path) -> None:
                raise RuntimeError("Simulated mid-export crash")

            with self.assertRaises(RuntimeError):
                atomic_write_text(pm, interrupted_target, "partial-data", output_root=exports_dir, _before_publish=_crash)
            self.assertFalse(interrupted_target.exists())
            staging_leftovers = [p for p in exports_dir.iterdir() if p.name.endswith(".staging")]
            self.assertEqual(staging_leftovers, [])

            # Concurrent export race to identical destination: exactly 1 succeeds, others get FileExistsError
            race_target = exports_dir / build_unique_timestamped_name("concurrent_target", ".txt")
            barrier = threading.Barrier(4)
            outcomes: list[str] = []
            lock = threading.Lock()

            def _worker(idx: int) -> None:
                barrier.wait(timeout=5)
                try:
                    atomic_write_text(pm, race_target, f"worker-{idx}", output_root=exports_dir)
                    res = "ok"
                except FileExistsError:
                    res = "blocked"
                with lock:
                    outcomes.append(res)

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(_worker, range(4)))

            self.assertEqual(outcomes.count("ok"), 1)
            self.assertEqual(outcomes.count("blocked"), 3)
            self.assertTrue(race_target.exists())
            self.assertEqual([p for p in exports_dir.iterdir() if p.name.endswith(".staging")], [])

    # 5. Shared Academic Identifier Normalization
    def test_identifier_normalization_and_conservative_boundaries(self) -> None:
        vec = json.loads((FIXTURES_DIR / "sanitized_phase_a2.json").read_text(encoding="utf-8"))

        for case in vec["dois"]:
            doi = normalize_doi(case["raw"])
            self.assertTrue(doi.syntax_valid)
            self.assertEqual(doi.original, case["raw"])
            self.assertEqual(doi.normalized, case["expected_normalized"])
            self.assertEqual(doi.canonical_uri, case["expected_uri"])
            self.assertFalse(doi.bibliographically_verified)

        # Suffix trailing punctuation must not be stripped blindly
        punct_doi = normalize_doi("10.1000/182.")
        self.assertTrue(punct_doi.syntax_valid)
        self.assertEqual(punct_doi.normalized, "10.1000/182.")
        self.assertFalse(normalize_doi("not-a-doi").syntax_valid)

        for case in vec["handles"]:
            hdl = normalize_handle(case["raw"])
            self.assertTrue(hdl.syntax_valid)
            self.assertEqual(hdl.normalized, case["expected_normalized"])
            self.assertFalse(hdl.bibliographically_verified)
        # Reject bare DOI in Handle parser
        self.assertFalse(normalize_handle("10.5555/syn.sample.2009").syntax_valid)

        # ISBN-10 and ISBN-13 checksums & non-interchangeability
        isbn10 = normalize_isbn(vec["isbns"]["valid_isbn10"])
        isbn10_x = normalize_isbn(vec["isbns"]["valid_isbn10_x"])
        isbn13 = normalize_isbn(vec["isbns"]["valid_isbn13"])
        isbn13_979 = normalize_isbn(vec["isbns"]["valid_isbn13_979"])
        self.assertEqual(isbn10.kind, IdentifierKind.ISBN10)
        self.assertTrue(isbn10.syntax_valid)
        self.assertTrue(isbn10_x.syntax_valid)
        self.assertEqual(isbn10_x.normalized, "080442957X")
        self.assertEqual(isbn13.kind, IdentifierKind.ISBN13)
        self.assertTrue(isbn13.syntax_valid)
        self.assertTrue(isbn13_979.syntax_valid)
        self.assertFalse(normalize_isbn(vec["isbns"]["invalid_checksum_13"]).syntax_valid)
        self.assertFalse(normalize_isbn(vec["isbns"]["invalid_checksum_10"]).syntax_valid)
        self.assertFalse(identifiers_match_exact(isbn10, isbn13))
        self.assertFalse(identifiers_match_exact(isbn13, normalize_doi("10.5555/syn.sample.2009")))

        # URN validation
        urn_ok = normalize_urn(vec["urns"]["valid"])
        self.assertTrue(urn_ok.syntax_valid)
        self.assertEqual(urn_ok.normalized, "urn:nbn:fi-fe202010017890")
        self.assertFalse(normalize_urn(vec["urns"]["invalid"]).syntax_valid)

        # URL tracking parameter stripping while keeping meaningful query parameters
        for case in vec["urls"]:
            url_res = normalize_url(case["raw"])
            self.assertTrue(url_res.syntax_valid)
            self.assertEqual(url_res.normalized, case["expected_normalized"])
        self.assertFalse(normalize_url("javascript:alert(1)").syntax_valid)

        # Multilingual titles & anti-auto-merge guardrails
        for title in vec["multilingual_titles"]:
            orig, norm = normalize_multilingual_title(f"  {title}  ")
            self.assertEqual(norm, title)
            self.assertIn(title, orig)
        self.assertFalse(can_auto_merge_works(relation="distinct_edition"))
        self.assertFalse(can_auto_merge_works(relation="translation"))
        self.assertFalse(can_auto_merge_works(relation="preprint_vs_published"))
        self.assertFalse(can_auto_merge_works(relation="book_review_vs_book"))

    # 6. Shared HTTP Reliability Foundation (Mocked Transport Only)
    def test_http_reliability_timeouts_limits_retry_after_isolation_and_redaction(self) -> None:
        base_now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        sleeps: list[float] = []
        seen_timeouts: list[float | None] = []
        secret = "super_secret_token_987"
        contact = "author@uni-test.edu"

        # 6a. Transient Retry-After numeric -> sleep -> SUCCESS
        attempts_counter = {"n": 0}

        def transport_retry(req: HttpRequest) -> HttpRawResponse:
            seen_timeouts.append(req.timeout_seconds)
            attempts_counter["n"] += 1
            if attempts_counter["n"] == 1:
                return HttpRawResponse(status_code=503, headers={"Retry-After": "2"}, body=b"busy")
            return HttpRawResponse(
                status_code=200,
                headers={"X-Api-Key": secret, "User-Agent": f"TestAgent mailto:{contact}"},
                body=b'{"ok":true}',
            )

        client = ReliableHttpClient(
            policy=HttpPolicy(timeout_seconds=7.5, max_retries=2, max_retry_after_seconds=10.0),
            transport=transport_retry,
            sleep_fn=sleeps.append,
            clock_fn=lambda: base_now,
            secrets_to_redact=(secret,),
        )
        ok_res = client.request(
            HttpRequest(
                provider="crossref",
                method="GET",
                url=f"https://api.crossref.org/works?mailto={contact}&api_key={secret}",
            )
        )
        self.assertEqual(ok_res.outcome, HttpOutcomeStatus.SUCCESS)
        self.assertEqual(ok_res.attempts, 2)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(seen_timeouts, [7.5, 7.5])
        self.assertEqual(ok_res.headers["X-Api-Key"], "[REDACTED]")
        self.assertNotIn(contact, ok_res.url)
        self.assertNotIn(secret, ok_res.url)
        self.assertNotIn(contact, ok_res.headers["User-Agent"])

        # 6b. HTTP-date Retry-After > max_retry_after_seconds -> deferred cooldown & provider isolation
        http_date = "Sat, 28 Nov 2026 12:02:00 GMT"  # +120s
        parsed_sec = parse_retry_after(http_date, now=base_now)
        self.assertEqual(parsed_sec, 120.0)

        call_log: list[str] = []

        def transport_isolation(req: HttpRequest) -> HttpRawResponse:
            call_log.append(req.provider)
            if req.provider == "crossref":
                return HttpRawResponse(status_code=429, headers={"Retry-After": http_date}, body=b"slow down")
            if req.provider == "openalex":
                return HttpRawResponse(status_code=204, headers={}, body=b"")
            raise TimeoutError(f"Timed out contacting {contact} with token {secret}")

        iso_client = ReliableHttpClient(
            policy=HttpPolicy(timeout_seconds=5.0, max_retries=1, max_retry_after_seconds=15.0, base_backoff_seconds=0.1),
            transport=transport_isolation,
            sleep_fn=lambda _s: None,
            clock_fn=lambda: base_now,
            secrets_to_redact=(secret,),
        )
        deferred = iso_client.request(HttpRequest(provider="crossref", method="GET", url="https://api.crossref.org/works"))
        self.assertEqual(deferred.outcome, HttpOutcomeStatus.DEFERRED_COOLDOWN)
        self.assertIsNotNone(deferred.error)
        assert deferred.error is not None
        self.assertEqual(deferred.error.retry_after_seconds, 120.0)

        # Second call to crossref uses cached cooldown without hitting transport; openalex unaffected
        deferred_2 = iso_client.request(HttpRequest(provider="crossref", method="GET", url="https://api.crossref.org/works"))
        self.assertEqual(deferred_2.outcome, HttpOutcomeStatus.DEFERRED_COOLDOWN)
        self.assertEqual(deferred_2.attempts, 0)

        empty_ok = iso_client.request(HttpRequest(provider="openalex", method="GET", url="https://api.openalex.org/works"))
        self.assertEqual(empty_ok.outcome, HttpOutcomeStatus.SUCCESS_EMPTY)
        self.assertEqual(call_log, ["crossref", "openalex"])

        # Timeout retries & error redaction
        timeout_res = iso_client.request(HttpRequest(provider="openaire", method="GET", url="https://api.openaire.eu/search"))
        self.assertEqual(timeout_res.outcome, HttpOutcomeStatus.FAILED_TIMEOUT)
        self.assertEqual(timeout_res.attempts, 2)
        assert timeout_res.error is not None
        self.assertNotIn(contact, timeout_res.error.message)
        self.assertNotIn(secret, timeout_res.error.message)

        # 6c. Response size limit & access-control/CAPTCHA stop (zero retries, zero bypass)
        def transport_limits(req: HttpRequest) -> HttpRawResponse:
            if "huge-header" in req.url:
                return HttpRawResponse(status_code=200, headers={"Content-Length": "99999999"}, body=b"{}")
            if "huge-body" in req.url:
                return HttpRawResponse(status_code=200, headers={}, body=b"x" * 200)
            return HttpRawResponse(status_code=403, headers={}, body=b"Please verify you are human (CAPTCHA)")

        lim_client = ReliableHttpClient(
            policy=HttpPolicy(max_response_bytes=100, max_retries=2),
            transport=transport_limits,
            clock_fn=lambda: base_now,
        )
        self.assertEqual(
            lim_client.request(HttpRequest(provider="base", method="GET", url="https://api.base-search.net/huge-header")).outcome,
            HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE,
        )
        self.assertEqual(
            lim_client.request(HttpRequest(provider="base", method="GET", url="https://api.base-search.net/huge-body")).outcome,
            HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE,
        )
        gate_res = lim_client.request(HttpRequest(provider="base", method="GET", url="https://api.base-search.net/gate"))
        self.assertEqual(gate_res.outcome, HttpOutcomeStatus.FAILED_ACCESS_RESTRICTED)
        self.assertEqual(gate_res.attempts, 1)

        # Redaction helper sanity check
        masked = redact_sensitive_text(f"Bearer abc123 from {contact}", extra_secrets=(secret,))
        self.assertNotIn("abc123", masked)
        self.assertNotIn(contact, masked)
        self.assertEqual(redact_headers({"Authorization": f"Bearer {secret}"})["Authorization"], "[REDACTED]")

    # 7. Evidence Integrity Preservation
    def test_evidence_integrity_preservation_rules(self) -> None:
        # Unknown claim origin for metadata-only record does not claim confirmed AI fabrication nor unread proof
        unknown_origin = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus.PARTIALLY_VERIFIED,
            access_status=AccessStatus.METADATA_ONLY,
            has_abstract_evidence=False,
            summary_present=True,
            claim_origin_confirmed_ai=False,
        )
        self.assertEqual(unknown_origin.evidence_depth, EvidenceDepth.METADATA_ONLY)
        self.assertEqual(unknown_origin.claim_provenance, ClaimProvenance.PROVENANCE_UNKNOWN)
        self.assertTrue(is_metadata_only_review_required(unknown_origin))
        self.assertIn("does not prove the source was unread", unknown_origin.rationale)

        # Access URL with abstract never upgrades to full_text_inspected
        oa_abstract = assess_evidence(
            bibliographic_status=BibliographicVerificationStatus.VERIFIED,
            access_status=AccessStatus.OPEN_ACCESS_FULL_TEXT,
            has_abstract_evidence=True,
            has_partial_text_evidence=False,
            has_documented_full_text_reading=False,
            summary_present=True,
        )
        self.assertEqual(oa_abstract.evidence_depth, EvidenceDepth.ABSTRACT_INSPECTED)
        self.assertTrue(is_metadata_only_review_required(oa_abstract))


if __name__ == "__main__":
    unittest.main()
