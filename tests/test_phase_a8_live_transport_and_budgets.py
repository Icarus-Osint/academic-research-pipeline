"""Offline regression tests for Phase A8 live transport safety, strict per-provider budgets, and stop conditions."""

from __future__ import annotations

import io
import json
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from academic_pipeline.config import load_config
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ReliableHttpClient,
    disabled_live_transport,
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import CrossrefAdapter, DOAJAdapter, OpenAIREAdapter, OpenAlexAdapter
from live_acceptance.phase_a8_runner import PROVIDER_REQUEST_BUDGETS, run_phase_a8_live_acceptance
from live_acceptance.stdlib_https_transport import APPROVED_LIVE_HOSTS, StdlibHttpsTransport
from tests.test_zotero_inventory_reconciliation import _canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A8 tests")


class PhaseA8LiveTransportAndBudgetsTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_stdlib_transport_is_disabled_by_default_and_enforces_tls_host_and_https(self) -> None:
        disabled = StdlibHttpsTransport()
        with self.assertRaises(LiveNetworkDisabledError):
            disabled(HttpRequest(provider="crossref", method="GET", url="https://api.crossref.org/works"))

        enabled = StdlibHttpsTransport(allow_live_network=True, max_response_bytes=128)
        self.assertEqual(enabled.ssl_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(enabled.ssl_context.check_hostname)
        with self.assertRaises(OSError):
            enabled(HttpRequest(provider="crossref", method="GET", url="http://api.crossref.org/works"))
        with self.assertRaises(OSError):
            enabled(HttpRequest(provider="crossref", method="GET", url="https://untrusted.example.com/works"))

        # Mock HTTPSConnection to verify read timeout, headers, bounded read, and zero internal redirect following
        class _FakeResp(io.BytesIO):
            def __init__(self, status: int, headers: list[tuple[str, str]], data: bytes) -> None:
                super().__init__(data)
                self.status = status
                self._headers = headers

            def getheaders(self):
                return self._headers

            def getheader(self, name: str, default=None):
                for k, v in self._headers:
                    if k.lower() == name.lower():
                        return v
                return default

        seen_conn: dict = {}

        class _FakeConn:
            def __init__(self, host, port=443, timeout=10.0, context=None):
                seen_conn.update({"host": host, "port": port, "timeout": timeout, "context": context})

            def request(self, method, target, headers=None):
                seen_conn.update({"method": method, "target": target, "headers": headers})

            def getresponse(self):
                return _FakeResp(302, [("Location", "https://evil.example.org/x")], b'{"redirect":true}')

            def close(self):
                seen_conn["closed"] = True

        with patch("live_acceptance.stdlib_https_transport.http.client.HTTPSConnection", _FakeConn):
            raw = enabled(HttpRequest(provider="doaj", method="GET", url="https://doaj.org/api/v4/search/articles/test?page=1", timeout_seconds=8.0))
        self.assertEqual(raw.status_code, 302)  # does NOT follow redirects internally
        self.assertEqual(seen_conn["host"], "doaj.org")
        self.assertEqual(seen_conn["timeout"], 8.0)
        self.assertTrue(seen_conn["closed"])

    def test_transport_overflow_is_distinct_from_empty_response(self) -> None:
        transport = StdlibHttpsTransport(allow_live_network=True, max_response_bytes=8)
        client = ReliableHttpClient(
            policy=HttpPolicy(allowed_hosts=APPROVED_LIVE_HOSTS, allow_live_network=True, max_response_bytes=32),
            transport=transport,
        )
        request = HttpRequest(provider="crossref", method="GET", url="https://api.crossref.org/works")
        cases = (
            (200, [("Content-Length", "9")], b"", HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE, 0),
            (200, [("Content-Length", "9"), ("Content-Length", "0")], b"", HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE, 0),
            (200, [], b"1234567890", HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE, 9),
            (302, [("Location", "/next"), ("Content-Length", "9")], b"", HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE, 0),
            (200, [], b"12345678", HttpOutcomeStatus.SUCCESS, 8),
            (204, [("Content-Length", "0")], b"", HttpOutcomeStatus.SUCCESS_EMPTY, 0),
        )
        for status, headers, payload, expected, bytes_read in cases:
            with self.subTest(status=status, headers=headers, expected=expected):
                stream = io.BytesIO(payload)
                response = Mock(status=status)
                response.getheaders.return_value = headers
                response.read.side_effect = stream.read
                with patch(
                    "live_acceptance.stdlib_https_transport.http.client.HTTPSConnection"
                ) as connection:
                    connection.return_value.getresponse.return_value = response
                    result = client.request(request)
                self.assertEqual(result.outcome, expected)
                self.assertEqual(result.attempts, 1)
                self.assertEqual(result.status_code, status)
                self.assertEqual(stream.tell(), bytes_read)
                if ("Content-Length", "9") in headers:
                    response.read.assert_not_called()
                if expected == HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE:
                    self.assertEqual(result.error.code, "RESPONSE_TOO_LARGE")
                    self.assertEqual(result.body, b"")
                connection.assert_called_once()
                connection.return_value.close.assert_called_once()

    def test_unexpected_https_ports_are_rejected_before_connection(self) -> None:
        transport = StdlibHttpsTransport(allow_live_network=True)
        with patch("live_acceptance.stdlib_https_transport.http.client.HTTPSConnection") as connection:
            for port in ("0", "444", "65536", "invalid"):
                with self.subTest(port=port), self.assertRaises(OSError):
                    transport(HttpRequest("crossref", "GET", f"https://api.crossref.org:{port}/works"))
            connection.assert_not_called()
            response = Mock(status=302)
            response.getheaders.return_value = [("Location", "https://api.crossref.org:444/works")]
            response.read.return_value = b""
            connection.return_value.getresponse.return_value = response
            client = ReliableHttpClient(
                policy=HttpPolicy(allowed_hosts=APPROVED_LIVE_HOSTS, allow_live_network=True),
                transport=transport,
            )
            result = client.request(HttpRequest("crossref", "GET", "https://api.crossref.org:443/works"))
            self.assertEqual(result.outcome, HttpOutcomeStatus.FAILED_TRANSPORT)
            connection.assert_called_once()

    def test_non_transferable_provider_budgets_count_retries_and_redirects(self) -> None:
        calls: list[str] = []

        def transport(req: HttpRequest) -> HttpRawResponse:
            calls.append(req.provider)
            if req.provider == "openaire" and len([c for c in calls if c == "openaire"]) == 1:
                return HttpRawResponse(status_code=503, headers={}, body=b"retry once")
            return HttpRawResponse(status_code=200, headers={}, body=b"{}")

        client = ReliableHttpClient(
            policy=HttpPolicy(
                max_retries=1,
                base_backoff_seconds=0.0,
                allowed_hosts=APPROVED_LIVE_HOSTS,
                max_requests_per_session=18,
                provider_max_requests={"openaire": 2, "doaj": 2},
                allow_live_network=True,
            ),
            transport=transport,
            secrets_to_redact=("secret_tok",),
        )
        # First openaire call uses 2 HTTP attempts (initial 503 + 1 retry 200) -> exhausts openaire budget of 2
        res1 = client.request(HttpRequest(provider="openaire", method="GET", url="https://api.openaire.eu/graph/v3/research-products?api_key=secret_tok"))
        self.assertEqual(res1.outcome, HttpOutcomeStatus.SUCCESS)
        self.assertEqual(client.provider_requests_used["openaire"], 2)

        # Second openaire request is blocked even though session budget (18) and doaj budget (2) remain unused!
        res2 = client.request(HttpRequest(provider="openaire", method="GET", url="https://api.openaire.eu/graph/v3/research-products"))
        self.assertEqual(res2.outcome, HttpOutcomeStatus.FAILED_REQUEST_BUDGET_EXCEEDED)
        self.assertEqual(res2.error.code, "PROVIDER_REQUEST_BUDGET_EXCEEDED")

        # Redirect hop also increments provider count!
        redir_calls = 0

        def redir_transport(req: HttpRequest) -> HttpRawResponse:
            nonlocal redir_calls
            redir_calls += 1
            if redir_calls == 1:
                return HttpRawResponse(status_code=302, headers={"Location": "https://doaj.org/api/v4/next"})
            return HttpRawResponse(status_code=200, headers={}, body=b"{}")

        c2 = ReliableHttpClient(
            policy=HttpPolicy(allowed_hosts=APPROVED_LIVE_HOSTS, provider_max_requests={"doaj": 2}, allow_live_network=True),
            transport=redir_transport,
        )
        self.assertEqual(c2.request(HttpRequest(provider="doaj", method="GET", url="https://doaj.org/api/v4/a")).outcome, HttpOutcomeStatus.SUCCESS)
        self.assertEqual(c2.provider_requests_used["doaj"], 2)
        self.assertEqual(c2.request(HttpRequest(provider="doaj", method="GET", url="https://doaj.org/api/v4/b")).outcome, HttpOutcomeStatus.FAILED_REQUEST_BUDGET_EXCEEDED)
        self.assertTrue(all("secret_tok" not in e["url"] for e in client.request_ledger))

    def test_fixed_official_endpoint_urls_for_all_adapters(self) -> None:
        eps = load_config(REPO_ROOT / "config" / "pipeline.example.json", env_path=REPO_ROOT / ".env.example", environ={}, workspace_root=REPO_ROOT).endpoints
        cl = ReliableHttpClient(policy=HttpPolicy(), transport=disabled_live_transport)
        cr = CrossrefAdapter(endpoint=eps["crossref"], http_client=cl)
        oa = OpenAlexAdapter(endpoint=eps["openalex"], http_client=cl)
        oaire = OpenAIREAdapter(endpoint=eps["openaire"], http_client=cl)
        doaj = DOAJAdapter(endpoint=eps["doaj"], http_client=cl)

        self.assertEqual(doaj.build_search_url("Estonia Latvia", per_page=3), "https://doaj.org/api/v4/search/articles/Estonia%20Latvia?page=1&pageSize=3")
        self.assertEqual(oaire.build_lookup_url("10.5555/syn.paren.2025(2).7"), "https://api.openaire.eu/graph/v3/research-products?pid=10.5555%2Fsyn.paren.2025%282%29.7&pageSize=5")
        self.assertIn("page=1", oa.build_search_url("Estonia Latvia", per_page=3))
        self.assertNotIn("cursor=", oa.build_search_url("Estonia Latvia", per_page=3))
        self.assertTrue(cr.build_lookup_url("10.5555/syn.edu.2025").endswith("/works/10.5555/syn.edu.2025"))

    def test_runner_refuses_offline_default_and_handles_401_stop_condition_and_evidence_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            inputs.mkdir()
            exports.mkdir()
            con = inputs / "con.json"
            recs = [
                _canon("CON_118", "Securitizing Russian-speakers in Estonia and Latvia", "AuthorAlpha; AuthorBeta", "2025", doi="10.5555/syn.core.2025", depth="partial_text_inspected"),
                _canon("CON_114", "Security: A New Framework", "TheoristSec, A.; TheoristSec, B.; TheoristSec, C.", "1998", doi="10.5555/syn.sec.1998", depth="metadata_only"),
                _canon("CON_103", "On semiotics of monument removal", "AuthorC; AuthorD", "2025", doi="10.5555/syn.comp.2025"),
                _canon("CON_109", "Hands off Russian Schools", "Author, OpenAccess", "2025", doi="10.5555/syn.media.2025"),
            ]
            con.write_text(json.dumps({"records": recs}), encoding="utf-8")
            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[inputs])

            with self.assertRaises(LiveNetworkDisabledError):
                run_phase_a8_live_acceptance(
                    repo_root=REPO_ROOT,
                    consolidated_json_path=con,
                    path_manager=pm,
                    exports_dir=exports,
                    allow_live_network=False,
                )

            def mock_transport(req: HttpRequest) -> HttpRawResponse:
                if req.provider == "openalex":
                    return HttpRawResponse(status_code=401, headers={}, body=b'{"error":"API key required"}')
                if req.provider == "crossref":
                    return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"message": {"DOI": "10.5555/syn.core.2025", "title": ["Securitizing Russian-speakers in Estonia and Latvia"], "published-print": {"date-parts": [[2025]]}, "abstract": "<p>OA</p>"}}).encode("utf-8"))
                if req.provider == "openaire":
                    return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"results": [{"mainTitle": "On semiotics of monument removal", "doi": "10.5555/syn.comp.2025", "publicationDate": "2025-01-01"}]}).encode("utf-8"))
                return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"results": [{"bibjson": {"title": "Hands off Russian Schools", "year": "2025", "identifier": [{"type": "doi", "id": "10.5555/syn.media.2025"}], "link": [{"type": "fulltext", "url": "https://doaj.org/x.pdf"}]}}]}).encode("utf-8"))

            res = run_phase_a8_live_acceptance(
                repo_root=REPO_ROOT,
                consolidated_json_path=con,
                path_manager=pm,
                exports_dir=exports,
                allow_live_network=True,
                transport_override=mock_transport,
            )
            self.assertEqual(res.summary["provider_classifications"]["openalex"], "NOT TESTED — CREDENTIAL REQUIRED")
            self.assertEqual(res.summary["provider_requests_used"]["openalex"], 1)
            self.assertLessEqual(res.summary["global_requests_used"], 18)
            for p, cap in PROVIDER_REQUEST_BUDGETS.items():
                self.assertLessEqual(res.summary["provider_requests_used"][p], cap)
            comp = json.loads(res.exports["metadata_comparison_json"].path.read_text(encoding="utf-8"))["comparisons"]
            self.assertTrue(all(c["preserved_evidence_depth"] in {"metadata_only", "abstract_inspected", "partial_text_inspected"} for c in comp))
            self.assertTrue(all(c["preserved_citation_readiness"] != "ready_for_specific_supported_claim" for c in comp))


if __name__ == "__main__":
    unittest.main()
