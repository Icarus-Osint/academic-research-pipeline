"""Offline regression tests for Phase A4 provider architecture, verification, safety, and replay."""

from __future__ import annotations

import io
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from academic_pipeline.config import load_config
from academic_pipeline.evidence import EvidenceDepth
from academic_pipeline.http_client import (
    HttpOutcomeStatus,
    HttpPolicy,
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ReliableHttpClient,
    disabled_live_transport,
    read_bounded_stream,
)
from academic_pipeline.offline_replay import run_offline_replay
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderRecord,
    ProviderRetractionStatus,
    reconstruct_abstract_from_inverted_index,
)
from academic_pipeline.schema_v2 import SCHEMA_VERSION_V2, CitationReadiness, V2_SCHEMA_COLUMNS, FieldSentinel
from academic_pipeline.verification import (
    MatchConfidence,
    assert_no_optimistic_evidence_upgrade,
    build_field_provenance,
    classify_match_confidence,
    reconcile_retraction_statuses,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A4 tests")


class PhaseA4ProviderTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def _load_endpoints(self):
        return load_config(
            REPO_ROOT / "config" / "pipeline.example.json",
            env_path=REPO_ROOT / ".env.example",
            environ={},
            workspace_root=REPO_ROOT,
        ).endpoints

    def test_provider_adapters_parse_official_and_malformed_payloads(self) -> None:
        fx = json.loads((FIXTURES_DIR / "sanitized_phase_a4.json").read_text(encoding="utf-8"))
        eps = self._load_endpoints()
        client = ReliableHttpClient(policy=HttpPolicy(allow_live_network=False), transport=disabled_live_transport)

        cr = CrossrefAdapter(endpoint=eps["crossref"], http_client=client, contact_email="researcher@uni-test.edu")
        cr_page = cr.parse_response_json(fx["crossref_official_page"], source_ref="mock://cr", checked_utc="2026-11-28T00:00:00Z")
        self.assertEqual(len(cr_page.records), 1)
        self.assertEqual(cr_page.malformed_count, 1)
        self.assertEqual(cr_page.next_token, "cursor-page-2")
        r_cr = cr_page.records[0]
        self.assertEqual(r_cr.doi, "10.5555/syn.sample.2009")
        self.assertEqual(r_cr.volume, "40")
        self.assertEqual(r_cr.issue, "1")
        self.assertEqual(r_cr.pages, "139-158")
        self.assertEqual(r_cr.article_number, "ARTN-40-1")
        self.assertEqual(r_cr.retraction_status, ProviderRetractionStatus.CORRECTION_RECORDED.value)

        oa = OpenAlexAdapter(endpoint=eps["openalex"], http_client=client)
        oa_page = oa.parse_response_json(fx["openalex_official_page"], source_ref="mock://oa", checked_utc="2026-11-28T00:00:00Z")
        self.assertEqual(len(oa_page.records), 1)
        self.assertEqual(oa_page.next_token, "oa-cursor-2")
        r_oa = oa_page.records[0]
        self.assertEqual(r_oa.abstract_text, "External crises shape language reforms in Latvia and Estonia.")
        self.assertIn("University of Tartu", r_oa.institutions)
        self.assertEqual(r_oa.retraction_status, ProviderRetractionStatus.RETRACTION_RECORDED.value)
        self.assertTrue(r_oa.is_oa)

        oaire = OpenAIREAdapter(endpoint=eps["openaire"], http_client=client)
        oaire_page = oaire.parse_response_json(fx["openaire_official_page"], source_ref="mock://oaire", checked_utc="2026-11-28T00:00:00Z")
        self.assertEqual(len(oaire_page.records), 1)
        self.assertEqual(oaire_page.records[0].handle, "10062/53242")
        self.assertEqual(oaire_page.records[0].urn, "urn:nbn:lv-repo-2024-99")

        doaj = DOAJAdapter(endpoint=eps["doaj"], http_client=client)
        doaj_page = doaj.parse_response_json(fx["doaj_official_page"], source_ref="mock://doaj", checked_utc="2026-11-28T00:00:00Z")
        self.assertEqual(len(doaj_page.records), 1)
        self.assertEqual(doaj_page.next_token, "2")
        self.assertEqual(doaj_page.records[0].keywords, ("crisis policy reform", "media regulation", "Baltics"))
        self.assertEqual(doaj_page.records[0].pages, "55-79")

    def test_openalex_abstract_reconstruction_and_retraction_reconciliation(self) -> None:
        text, warn = reconstruct_abstract_from_inverted_index({"Estonia": [1], "Latvia": [0], "bad": [-5, "x"]})
        self.assertEqual(text, "Latvia Estonia")
        self.assertTrue(warn)
        empty_t, _ = reconstruct_abstract_from_inverted_index({})
        self.assertIsNone(empty_t)
        bad_t, bad_w = reconstruct_abstract_from_inverted_index(["not", "a", "dict"])
        self.assertIsNone(bad_t)
        self.assertTrue(bad_w)

        # Conflicting retraction across providers -> conflicting_status + review_required=True
        pr_ret = ProviderRecord(
            provider="openalex", source_ref="s1", title="T", authors=(), institutions=(), publication_year=2025,
            year_candidates=(2025,), journal_title=None, publisher=None, volume=None, issue=None, pages=None,
            article_number=None, publication_type=None, version_type=None, doi="10.1/x", isbn=None, handle=None,
            urn=None, url=None, abstract_text=None, keywords=(), is_oa=None, oa_status=None, oa_url=None,
            license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.RETRACTION_RECORDED.value,
            retraction_evidence_json='{"is_retracted": true}', checked_utc="2026-11-28T00:00:00Z",
        )
        pr_none = ProviderRecord(
            provider="crossref", source_ref="s2", title="T", authors=(), institutions=(), publication_year=2025,
            year_candidates=(2025,), journal_title=None, publisher=None, volume=None, issue=None, pages=None,
            article_number=None, publication_type=None, version_type=None, doi="10.1/x", isbn=None, handle=None,
            urn=None, url=None, abstract_text=None, keywords=(), is_oa=None, oa_status=None, oa_url=None,
            license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value,
            retraction_evidence_json='{"crossref_update_to_present": false}', checked_utc="2026-11-28T00:00:00Z",
        )
        rec = reconcile_retraction_statuses([pr_ret, pr_none])
        self.assertEqual(rec["status"], ProviderRetractionStatus.RETRACTION_RECORDED.value)
        self.assertTrue(rec["positive_notice_visible"])
        self.assertTrue(rec["asymmetric_provider_coverage"])
        self.assertTrue(rec["review_required"])
        self.assertEqual(len(rec["evidence_entries"]), 2)

        pr_corr = ProviderRecord(
            provider="crossref", source_ref="s3", title="T", authors=(), institutions=(), publication_year=2025,
            year_candidates=(2025,), journal_title=None, publisher=None, volume=None, issue=None, pages=None,
            article_number=None, publication_type=None, version_type=None, doi="10.1/x", isbn=None, handle=None,
            urn=None, url=None, abstract_text=None, keywords=(), is_oa=None, oa_status=None, oa_url=None,
            license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.CORRECTION_RECORDED.value,
            retraction_evidence_json='{"update_to":[{"type":"correction"}]}', checked_utc="2026-11-28T00:00:00Z",
        )
        rec_conflict = reconcile_retraction_statuses([pr_ret, pr_corr])
        self.assertEqual(rec_conflict["status"], ProviderRetractionStatus.CONFLICTING_STATUS.value)
        self.assertTrue(rec_conflict["positive_notice_visible"])
        self.assertTrue(rec_conflict["review_required"])

        only_none = reconcile_retraction_statuses([pr_none])
        self.assertEqual(only_none["status"], ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value)
        self.assertEqual(reconcile_retraction_statuses([])["status"], ProviderRetractionStatus.NOT_CHECKED.value)

    def test_identity_match_confidence_provenance_conflicts_and_evidence_guards(self) -> None:
        base_hist = {
            "Record_ID": "ACAD_950",
            "Title": "Language Reforms in Latvia and Estonia",
            "Canonical_Year": "2023",
            "Journal_Title": "Baltic Policy Journal",
            "Publisher": "Academic Press",
            "Volume": "unavailable",
            "Issue": "unavailable",
            "Pages": "unavailable",
            "Article_Number": "unavailable",
            "DOI": "unavailable",
            "Handle": "unavailable",
            "URN": "unavailable",
            "Original_URL": "https://repo.example.org/item/950",
            "Publication_Type": "Journal Article",
            "Evidence_Depth": EvidenceDepth.METADATA_ONLY.value,
            "Citation_Readiness": CitationReadiness.METADATA_REVIEW_REQUIRED.value,
        }
        pr_title_only = ProviderRecord(
            provider="crossref", source_ref="mock://cr/1", title="Language Reforms in Latvia and Estonia",
            authors=("A. Author",), institutions=(), publication_year=2024, year_candidates=(2024,),
            journal_title="Baltic Policy Journal", publisher="Other Press", volume="12", issue="2", pages="1-15",
            article_number=None, publication_type="journal-article", version_type=None, doi="10.9999/new.1",
            isbn=None, handle=None, urn=None, url="https://other.example.org/diff", abstract_text="Some API abstract",
            keywords=(), is_oa=True, oa_status="gold", oa_url="https://other.example.org/diff.pdf",
            license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value, retraction_evidence_json="{}",
            checked_utc="2026-11-28T00:00:00Z",
        )
        conf = classify_match_confidence(base_hist, pr_title_only)
        self.assertEqual(conf, MatchConfidence.TITLE_ONLY_CANDIDATE)
        prov_fields = build_field_provenance(base_hist, pr_title_only, match_confidence=conf)
        self.assertTrue(all(f.review_required for f in prov_fields))
        self.assertTrue(all(f.conflict_status == "title_only_unverified_identity" for f in prov_fields))

        # Exact DOI preserves conflicting historical value instead of overwriting silently
        hist_doi = dict(base_hist, DOI="10.9999/new.1")
        conf_exact = classify_match_confidence(hist_doi, pr_title_only)
        self.assertEqual(conf_exact, MatchConfidence.EXACT_DOI)
        exact_fields = {f.field_name: f for f in build_field_provenance(hist_doi, pr_title_only, match_confidence=conf_exact)}
        self.assertEqual(exact_fields["Canonical_Year"].conflict_status, "conflict_with_historical")
        self.assertEqual(exact_fields["Canonical_Year"].original_historical_value, "2023")
        self.assertEqual(exact_fields["Canonical_Year"].provider_supplied_value, "2024")
        self.assertEqual(exact_fields["Volume"].conflict_status, "enrichment_candidate")

        # Evidence depth and citation readiness guards
        with self.assertRaises(ValueError):
            assert_no_optimistic_evidence_upgrade(
                base_hist,
                proposed_evidence_depth=EvidenceDepth.ABSTRACT_INSPECTED.value,
                proposed_citation_readiness=CitationReadiness.ABSTRACT_BASED_LIMITED_USE.value,
            )
        with self.assertRaises(ValueError):
            assert_no_optimistic_evidence_upgrade(
                base_hist,
                proposed_evidence_depth=EvidenceDepth.METADATA_ONLY.value,
                proposed_citation_readiness=CitationReadiness.READY_FOR_SPECIFIC_SUPPORTED_CLAIM.value,
            )

    def test_http_safety_bounded_pagination_redirects_streams_and_network_defaults(self) -> None:
        # 1. Network disabled by default
        default_client = ReliableHttpClient(policy=HttpPolicy(allow_live_network=False))
        with self.assertRaises(LiveNetworkDisabledError):
            default_client.request(HttpRequest(provider="crossref", method="GET", url="https://api.crossref.org/works"))

        # 2. Host allowlist blocks unrelated host
        host_client = ReliableHttpClient(
            policy=HttpPolicy(allowed_hosts=frozenset({"api.crossref.org"})),
            transport=lambda _r: HttpRawResponse(status_code=200, body=b"{}"),
        )
        bad_host = host_client.request(HttpRequest(provider="crossref", method="GET", url="https://evil.example.com/x"))
        self.assertEqual(bad_host.outcome, HttpOutcomeStatus.FAILED_HOST_NOT_ALLOWED)
        self.assertEqual(host_client.coverage_gaps[-1].reason_code, "HOST_NOT_ALLOWED")

        # 3. Cross-host redirect strips credentials & sensitive query params
        seen_redirect_reqs: list[HttpRequest] = []

        def redirect_transport(req: HttpRequest) -> HttpRawResponse:
            seen_redirect_reqs.append(req)
            if "api.openalex.org" in req.url:
                return HttpRawResponse(
                    status_code=302,
                    headers={"Location": "https://cdn.openalex.org/data?mailto=user@uni.edu&ok=1"},
                )
            return HttpRawResponse(status_code=200, body=b'{"ok":true}')

        redir_client = ReliableHttpClient(
            policy=HttpPolicy(allowed_hosts=frozenset({"api.openalex.org", "cdn.openalex.org"})),
            transport=redirect_transport,
            secrets_to_redact=("secret_key_99",),
        )
        r_res = redir_client.request(
            HttpRequest(
                provider="openalex",
                method="GET",
                url="https://api.openalex.org/works?mailto=user@uni.edu",
                headers={"Authorization": "Bearer secret_key_99", "Accept": "application/json"},
            )
        )
        self.assertEqual(r_res.outcome, HttpOutcomeStatus.SUCCESS)
        self.assertEqual(len(seen_redirect_reqs), 2)
        self.assertNotIn("Authorization", seen_redirect_reqs[1].headers)
        self.assertNotIn("mailto=", seen_redirect_reqs[1].url)
        self.assertIn("ok=1", seen_redirect_reqs[1].url)

        # 4. Bounded stream check BEFORE buffering unbounded bytes
        with self.assertRaises(ValueError):
            read_bounded_stream(io.BytesIO(b"A" * 100), max_bytes=50, chunk_size=16)
        self.assertEqual(read_bounded_stream(io.BytesIO(b"OK"), max_bytes=10), b"OK")

        # 5. Bounded pagination stops at max_pages & handles request budget cleanly
        eps = self._load_endpoints()
        page_num = {"n": 0}

        def paginated_transport(req: HttpRequest) -> HttpRawResponse:
            page_num["n"] += 1
            body = json.dumps(
                {
                    "message": {
                        "next-cursor": f"cursor-{page_num['n'] + 1}",
                        "items": [{"DOI": f"10.1000/page-{page_num['n']}", "title": [f"Title {page_num['n']}"]}],
                    }
                }
            ).encode("utf-8")
            return HttpRawResponse(status_code=200, body=body)

        pag_client = ReliableHttpClient(
            policy=HttpPolicy(allowed_hosts=frozenset({"api.crossref.org"}), max_requests_per_session=5),
            transport=paginated_transport,
        )
        adapter = CrossrefAdapter(endpoint=eps["crossref"], http_client=pag_client)
        q_res = adapter.fetch_paginated("Estonia Latvia", max_pages=2, max_requests=4)
        self.assertEqual(q_res.pages_fetched, 2)
        self.assertTrue(q_res.truncated_by_page_limit)
        self.assertEqual(len(q_res.records), 2)

    def test_synthetic_offline_replay_safe_exports_and_git_privacy(self) -> None:
        fx = json.loads((FIXTURES_DIR / "sanitized_phase_a4.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline"
            resume = baseline / "08_Search_Logs" / "raw_api_results_resume"
            resume.mkdir(parents=True)
            exports = root / "exports"
            exports.mkdir()

            (resume / "crossref_01_sample.json").write_text(
                json.dumps([{"api": "crossref", "doi": "10.5555/syn.sample.2009", "title": "Bronze Soldier", "year": 2009, "update_to": False}]),
                encoding="utf-8",
            )
            (resume / "openalex_01_sample.json").write_text(
                json.dumps(fx["openalex_official_page"]),
                encoding="utf-8",
            )

            v2_rec = {col: FieldSentinel.UNKNOWN.value for col in V2_SCHEMA_COLUMNS}
            v2_rec.update(
                {
                    "Record_ID": "ACAD_131",
                    "Schema_Version": SCHEMA_VERSION_V2,
                    "Title": "Bronze Soldier",
                    "DOI": "10.5555/syn.sample.2009",
                    "Publication_Type": "Journal Article",
                    "Evidence_Depth": EvidenceDepth.METADATA_ONLY.value,
                    "Citation_Readiness": CitationReadiness.METADATA_REVIEW_REQUIRED.value,
                    "Review_Required": True,
                }
            )
            v2_json = exports / "historical_v2.json"
            v2_json.write_text(json.dumps({"records": [v2_rec]}), encoding="utf-8")

            pm = SafePathManager(allowed_write_roots=[exports], readonly_roots=[baseline])
            res = run_offline_replay(baseline_dir=baseline, latest_v2_json=v2_json, path_manager=pm, exports_dir=exports)
            self.assertEqual(res.replay_report["v2_records_audited"], 1)
            self.assertEqual(res.replay_report["identity_match_confidence_counts"]["exact_doi"], 1)
            self.assertTrue(res.replay_report["metadata_only_and_identity_flags_preserved"])
            self.assertTrue(res.replay_report_export.path.exists())

        # Ensure private replay exports & Zotero RIS remain excluded from Git
        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/previous_snapshot.ris", "runtime_data/exports/phase_a4.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
