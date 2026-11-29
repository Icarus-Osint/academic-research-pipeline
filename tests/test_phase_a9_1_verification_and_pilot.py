"""Offline regression tests for Phase A9.1 verification workflow, provider fixes, and pilot controls."""

from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from academic_pipeline.bibliographic_workflow import (
    ConflictSubclassification,
    ProposalClassification,
    audit_mandatory_conflicts,
    build_enrichment_proposals,
    build_six_academic_queues,
    evaluate_epistemic_tiers,
    load_latest_verification_checkpoint,
    save_verification_checkpoint,
    select_best_validated_candidate,
    summarize_credit_and_cost_ledger,
)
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
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.providers import (
    CrossrefAdapter,
    DOAJAdapter,
    OpenAIREAdapter,
    OpenAlexAdapter,
    ProviderRecord,
    ProviderRetractionStatus,
)
from academic_pipeline.schema_v2 import CitationReadiness
from academic_pipeline.verification import MatchConfidence, reconcile_retraction_statuses
from live_acceptance.phase_a9_1_pilot import (
    GLOBAL_MAX_REQUESTS_A9_1,
    PROVIDER_REQUEST_BUDGETS_A9_1,
    run_phase_a9_1_pilot,
)
from tests.test_zotero_inventory_reconciliation import _canon

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during offline Phase A9.1 tests")


class PhaseA91VerificationAndPilotTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def _endpoints(self):
        return load_config(
            REPO_ROOT / "config" / "pipeline.example.json",
            env_path=REPO_ROOT / ".env.example",
            environ={},
            workspace_root=REPO_ROOT,
        ).endpoints

    def test_corrected_provider_lookup_syntax_and_openaire_auto_disable_on_400(self) -> None:
        eps = self._endpoints()
        calls: list[str] = []

        def transport(req: HttpRequest) -> HttpRawResponse:
            calls.append(req.url)
            if req.provider == "openaire":
                return HttpRawResponse(status_code=400, headers={}, body=b'{"error":"invalid parameter pid syntax"}')
            if req.provider == "doaj":
                return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"results": []}).encode("utf-8"))
            return HttpRawResponse(status_code=200, headers={}, body=b"{}")

        client = ReliableHttpClient(
            policy=HttpPolicy(
                allowed_hosts=frozenset({"api.crossref.org", "api.openalex.org", "api.openaire.eu", "doaj.org"}),
                allow_live_network=True,
                max_retries=0,
            ),
            transport=transport,
        )
        oaire = OpenAIREAdapter(endpoint=eps["openaire"], http_client=client)
        doaj = DOAJAdapter(endpoint=eps["doaj"], http_client=client)
        cr = CrossrefAdapter(endpoint=eps["crossref"], http_client=client)
        oa = OpenAlexAdapter(endpoint=eps["openalex"], http_client=client)

        self.assertEqual(
            oaire.build_lookup_url("10.5555/syn.oaire.11"),
            "https://api.openaire.eu/graph/v3/research-products?pid=10.5555%2Fsyn.oaire.11&pageSize=5",
        )
        self.assertEqual(
            doaj.build_lookup_url("10.5555/syn.oaire.11"),
            "https://doaj.org/api/v4/search/articles/bibjson.identifier.id%3A%2210.5555%2Fsyn.oaire.11%22?page=1&pageSize=5",
        )
        self.assertIn("bibjson.title%3A%22Estonian%20Sample%22", doaj.build_exact_title_search_url('Estonian "Sample"'))
        self.assertEqual(oa.build_lookup_url("10.5555/syn.oaire.11"), "https://api.openalex.org/works/https://doi.org/10.5555/syn.oaire.11")

        # OpenAIRE HTTP 400 auto-disables further DOI lookups and preserves redacted error snippet
        q1 = oaire.fetch_doi_lookup("10.5555/syn.oaire.11", checked_utc="2026-11-29T00:00:00Z")
        self.assertFalse(oaire.doi_lookup_enabled)
        self.assertEqual(q1.requests_used, 1)
        self.assertIn("invalid parameter pid syntax", client.request_ledger[-1]["error_body_excerpt"])
        calls_before_second = len(calls)
        q2 = oaire.fetch_doi_lookup("10.5555/syn.ora.test", checked_utc="2026-11-29T00:00:00Z")
        self.assertEqual(len(calls), calls_before_second)
        self.assertEqual(q2.requests_used, 0)
        self.assertEqual(q2.coverage_gaps[0].reason_code, "DOI_LOOKUP_DISABLED")

        # Crossref structured dates, subtitle, edition-number, ISSN extraction
        parsed_cr = cr.parse_response_json(
            {
                "message": {
                    "DOI": "10.5555/syn.book.0000",
                    "type": "edited-book",
                    "title": ["Security"],
                    "subtitle": ["A New Framework"],
                    "edition-number": "2",
                    "ISSN": ["1234-5678"],
                    "published-print": {"date-parts": [[1998]]},
                    "published-online": {"date-parts": [[2022]]},
                    "issued": {"date-parts": [[1997]]},
                }
            },
            source_ref="mock://cr",
            checked_utc="2026-11-29T00:00:00Z",
        )
        rec = parsed_cr.records[0]
        self.assertEqual(rec.published_print_year, 1998)
        self.assertEqual(rec.published_online_year, 2022)
        self.assertEqual(rec.issued_year, 1997)
        self.assertEqual(rec.subtitle, "A New Framework")
        self.assertEqual(rec.edition_number, "2")
        self.assertEqual(rec.issns, ("1234-5678",))

    def test_identity_validation_rejects_first_result_mismatch_and_issn_only_match(self) -> None:
        hist = _canon("CON_901", "Transition to Estonian Instruction", "Sample Author", "2025", doi="10.9999/est.2025.1")
        hist["Additional_Identifiers_JSON"] = '["ISSN:1234-567X"]'
        wrong_first = ProviderRecord(
            provider="doaj", source_ref="mock://doaj/0", title="Unrelated Baltic Essay",
            authors=("Other Person",), institutions=(), publication_year=2010, year_candidates=(2010,),
            journal_title="Journal X", publisher="Pub", volume="4", issue="1", pages="1-10",
            article_number=None, publication_type="article", version_type=None, doi="10.9999/other.2010",
            isbn=None, handle=None, urn=None, url=None, abstract_text="Abs", keywords=(), is_oa=True,
            oa_status="open_access", oa_url="https://example.org/other.pdf", license_url=None,
            citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value, retraction_evidence_json="{}",
            checked_utc="2026-11-29T00:00:00Z", issns=("1234-567X",),
        )
        best, conf, notes = select_best_validated_candidate(hist, [wrong_first])
        self.assertIsNone(best)
        self.assertEqual(conf, MatchConfidence.NO_MATCH)
        self.assertTrue(any("ISSN match is venue metadata only" in n for n in notes))

        exact_second = ProviderRecord(
            provider="doaj", source_ref="mock://doaj/1", title="Transition to Estonian Instruction",
            authors=("Sample Author",), institutions=(), publication_year=2025, year_candidates=(2025,),
            journal_title="Journal X", publisher="Pub", volume="13", issue="2", pages="51-76",
            article_number=None, publication_type="article", version_type=None, doi="10.9999/est.2025.1",
            isbn=None, handle=None, urn=None, url=None, abstract_text="Abs", keywords=(), is_oa=True,
            oa_status="open_access", oa_url="https://example.org/est.pdf", license_url=None,
            citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value, retraction_evidence_json="{}",
            checked_utc="2026-11-29T00:00:00Z", issns=("1234-567X",),
        )
        best2, conf2, _ = select_best_validated_candidate(hist, [wrong_first, exact_second])
        self.assertEqual(conf2, MatchConfidence.EXACT_DOI)
        self.assertIsNotNone(best2)
        self.assertEqual(best2.volume, "13")

    def test_all_six_proposal_classifications_and_conflict_distinctions(self) -> None:
        hist = _canon("CON_902", "Security: A New Framework for Analysis", "TheoristSec, A.; TheoristSec, B.; TheoristSec, C.", "1998", doi="10.5555/syn.book.0001")
        hist["Publication_Type"] = "Book"
        hist["Volume"] = "unavailable"
        hist["Issue"] = "unavailable"
        hist["Pages"] = "unavailable"
        hist["Journal_Title"] = "unavailable"

        # 1. Identity mismatch + No provider coverage
        m_props = build_enrichment_proposals(
            hist, None, match_confidence=MatchConfidence.NO_MATCH, provider_name="doaj",
            checked_utc="2026-11-29T00:00:00Z", rejection_notes=["Rejected candidate due to DOI mismatch"],
        )
        self.assertEqual(m_props[0].classification, ProposalClassification.IDENTITY_MISMATCH.value)

        n_props = build_enrichment_proposals(
            hist, None, match_confidence=MatchConfidence.NO_MATCH, provider_name="openaire",
            checked_utc="2026-11-29T00:00:00Z", rejection_notes=[],
        )
        self.assertEqual(n_props[0].classification, ProposalClassification.NO_PROVIDER_COVERAGE.value)

        # 2. Title-only -> insufficient_evidence
        pr_title = ProviderRecord(
            provider="openalex", source_ref="mock://oa/title", title="Security: A New Framework for Analysis",
            authors=("TheoristSec, A.",), institutions=(), publication_year=1997, year_candidates=(1997,),
            journal_title=None, publisher="Lynne Rienner", volume="1", issue=None, pages=None,
            article_number=None, publication_type="book", version_type=None, doi=None, isbn=None, handle=None,
            urn=None, url=None, abstract_text=None, keywords=(), is_oa=False, oa_status="closed",
            oa_url=None, license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value, retraction_evidence_json="{}",
            checked_utc="2026-11-29T00:00:00Z",
        )
        ins_props = build_enrichment_proposals(
            hist, pr_title, match_confidence=MatchConfidence.TITLE_ONLY_CANDIDATE,
            provider_name="openalex", checked_utc="2026-11-29T00:00:00Z",
        )
        self.assertTrue(all(p.classification == ProposalClassification.INSUFFICIENT_EVIDENCE.value for p in ins_props))

        # 3. Exact DOI with edition/year conflict, book vs edited-book, subtitle split, consistent DOI, enrichment candidate Volume, missing Pages
        pr_exact = ProviderRecord(
            provider="crossref", source_ref="mock://cr/exact", title="Security",
            subtitle="A New Framework for Analysis",
            authors=("TheoristSec, A.",), institutions=(), publication_year=1997, year_candidates=(1997, 2022),
            published_print_year=None, published_online_year=2022, issued_year=1997,
            journal_title=None, publisher="Lynne Rienner Publishers", volume="1", issue=None, pages=None,
            article_number=None, publication_type="edited-book", version_type=None, doi="10.5555/syn.book.0001",
            isbn=None, handle=None, urn=None, url=None, abstract_text="Abs", keywords=(), is_oa=False,
            oa_status=None, oa_url=None, license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value,
            retraction_evidence_json="[]", checked_utc="2026-11-29T00:00:00Z",
        )
        by_field = {
            p.field_name: p
            for p in build_enrichment_proposals(
                hist, pr_exact, match_confidence=MatchConfidence.EXACT_DOI,
                provider_name="crossref", checked_utc="2026-11-29T00:00:00Z",
            )
        }
        self.assertEqual(by_field["DOI"].classification, ProposalClassification.CONSISTENT_EXISTING_METADATA.value)
        self.assertEqual(by_field["Title"].conflict_subclassification, ConflictSubclassification.SUBTITLE_SPLIT_VARIANT.value)
        self.assertEqual(by_field["Canonical_Year"].classification, ProposalClassification.UNRESOLVED_CONFLICT.value)
        self.assertEqual(by_field["Canonical_Year"].conflict_subclassification, ConflictSubclassification.EDITION_OR_EBOOK_REISSUE_YEAR.value)
        self.assertEqual(by_field["Publication_Type"].conflict_subclassification, ConflictSubclassification.BOOK_VS_EDITED_BOOK.value)
        self.assertEqual(by_field["Volume"].classification, ProposalClassification.SUPPORTED_ENRICHMENT_CANDIDATE.value)
        self.assertEqual(by_field["Pages"].classification, ProposalClassification.NO_PROVIDER_COVERAGE.value)

        # Online-first vs print issue year distinction
        hist_art = _canon("CON_903", "Case Study", "A. Author", "2012", doi="10.5555/syn.000000")
        pr_art = ProviderRecord(
            provider="crossref", source_ref="mock://cr/art", title="Case Study", authors=("A. Author",),
            institutions=(), publication_year=2013, year_candidates=(2013, 2012),
            published_print_year=2013, published_online_year=2012, issued_year=2013,
            journal_title="JBS", publisher="P", volume="44", issue="3", pages="1-10",
            article_number=None, publication_type="journal-article", version_type=None, doi="10.5555/syn.000000",
            isbn=None, handle=None, urn=None, url=None, abstract_text=None, keywords=(), is_oa=False,
            oa_status=None, oa_url=None, license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value, retraction_evidence_json="{}",
            checked_utc="2026-11-29T00:00:00Z",
        )
        yr_prop = {
            p.field_name: p
            for p in build_enrichment_proposals(hist_art, pr_art, match_confidence=MatchConfidence.EXACT_DOI, provider_name="crossref", checked_utc="2026-11-29T00:00:00Z")
        }["Canonical_Year"]
        self.assertEqual(yr_prop.conflict_subclassification, ConflictSubclassification.ONLINE_FIRST_VS_PRINT_ISSUE_YEAR.value)
        self.assertEqual(yr_prop.original_value, "2012")
        self.assertTrue(yr_prop.manual_review_required)

    def test_mandatory_conflicts_six_queues_retraction_and_credit_cost_accounting(self) -> None:
        c132 = _canon("CON_132", "Article A", "Author A", "2012", doi="10.5555/syn.art.2012")
        c132["Record_ID"] = "ACAD_132"
        c114 = _canon("CON_114", "Book B", "Author B", "1998", doi="10.5555/syn.sec.1998")
        c114["Record_ID"] = "ACAD_114"
        c178 = _canon("CON_178", "Review C", "Reviewer C", "2008", doi="10.5555/syn.rev.2008")
        c178["Record_ID"] = "ACAD_178"
        c178["Special_Case_Flags_JSON"] = '["book_review_not_original_book"]'
        c178["Metadata_Conflict_Status"] = "identity_mismatch_review"
        c179 = _canon("CON_179", "Entry D", "Author D", "unknown", doi="10.5555/syn.hb.2007")
        c179["Record_ID"] = "ACAD_179"
        c179["Special_Case_Flags_JSON"] = '["secondary_encyclopedia_entry_not_original_work"]'
        c179["Metadata_Conflict_Status"] = "identity_mismatch_review"
        dup_grps = [{"group_id": "GRP_PROB_001", "decision": "probable_duplicate", "member_ids": ["ZOT_036", "ZOT_069"], "conflict_notes": ["stub"], "rationale": "Exact title match"}]

        audit = audit_mandatory_conflicts([c132, c114, c178, c179], duplicate_groups=dup_grps)
        cases = {x["case_id"]: x for x in audit["mandatory_record_conflicts"]}
        self.assertEqual(cases["ACAD_178_CON_178"]["conflict_subclassification"], ConflictSubclassification.BOOK_REVIEW_NOT_ORIGINAL_BOOK.value)
        self.assertEqual(cases["ACAD_179_CON_179"]["conflict_subclassification"], ConflictSubclassification.SECONDARY_COMMENTARY_NOT_ORIGINAL_WORK.value)
        self.assertFalse(any(x["historical_value_overwritten"] for x in audit["mandatory_record_conflicts"]))
        self.assertEqual(len(audit["unresolved_zotero_duplicate_groups"]), 1)

        queues = build_six_academic_queues([c132, c114, c178, c179], core40_order=["CON_114", "CON_132"], mandatory_conflict_report=audit)
        self.assertEqual(len(queues["A_core_academic_reading_priority"]), 2)
        self.assertEqual(len(queues["F_manual_claim_level_verification"]), 2)
        self.assertTrue(any(q["canonical_id"] == "GRP_PROB_001" for q in queues["D_metadata_conflicts"]))

        # Credit and cost accounting separates nominal free credits from $0.00 billed cost
        credit = summarize_credit_and_cost_ledger(
            [
                {"provider": "openalex", "status_code": 200, "redirect_hop": 0, "rate_limit_headers": {"X-RateLimit-Cost-USD": "0", "X-RateLimit-Remaining-USD": "0.1"}},
                {"provider": "openalex", "status_code": 200, "redirect_hop": 0, "rate_limit_headers": {"X-RateLimit-Cost-USD": "0.001", "X-RateLimit-Remaining-USD": "0.099"}},
            ],
            provider_budgets=PROVIDER_REQUEST_BUDGETS_A9_1,
        )
        self.assertAlmostEqual(credit["total_nominal_free_credits_usd"], 0.001)
        self.assertEqual(credit["actual_incremental_billed_cost_usd"], 0.0)
        self.assertEqual(credit["per_provider"]["openalex"]["latest_remaining_usd"], 0.099)

        # Asymmetric retraction handling
        pr_pos = ProviderRecord(
            provider="crossref", source_ref="s1", title="T", authors=(), institutions=(), publication_year=2025, year_candidates=(2025,),
            journal_title=None, publisher=None, volume=None, issue=None, pages=None, article_number=None, publication_type=None,
            version_type=None, doi="10.1/a", isbn=None, handle=None, urn=None, url=None, abstract_text=None, keywords=(),
            is_oa=None, oa_status=None, oa_url=None, license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.RETRACTION_RECORDED.value, retraction_evidence_json="[]", checked_utc="t",
        )
        pr_none = ProviderRecord(
            provider="openalex", source_ref="s2", title="T", authors=(), institutions=(), publication_year=2025, year_candidates=(2025,),
            journal_title=None, publisher=None, volume=None, issue=None, pages=None, article_number=None, publication_type=None,
            version_type=None, doi="10.1/a", isbn=None, handle=None, urn=None, url=None, abstract_text=None, keywords=(),
            is_oa=None, oa_status=None, oa_url=None, license_url=None, citation_count=None, references_count=None, relations={},
            retraction_status=ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value, retraction_evidence_json="{}", checked_utc="t",
        )
        ret = reconcile_retraction_statuses([pr_pos, pr_none])
        self.assertEqual(ret["status"], ProviderRetractionStatus.RETRACTION_RECORDED.value)
        self.assertTrue(ret["asymmetric_provider_coverage"])
        self.assertTrue(ret["review_required"])

    def test_resumable_checkpoint_and_pilot_budget_and_privacy_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root / "inputs"
            exports = root / "exports"
            cps = root / "checkpoints"
            inputs.mkdir()
            exports.mkdir()
            cps.mkdir()

            recs = [
                _canon("CON_114", "Security", "Buzan", "1998", doi="10.5555/syn.sec.1998", depth="metadata_only"),
                _canon("CON_180", "Estonian School", "Author", "2013", doi="10.5555/syn.oaire.11", depth="abstract_inspected"),
            ]
            con = inputs / "con.json"
            con.write_text(json.dumps({"records": recs}), encoding="utf-8")
            pm = SafePathManager(allowed_write_roots=[exports, cps], readonly_roots=[inputs])

            # Must fail closed by default when allow_live_network=False
            with self.assertRaises(LiveNetworkDisabledError):
                run_phase_a9_1_pilot(
                    repo_root=REPO_ROOT,
                    consolidated_json_path=con,
                    path_manager=pm,
                    exports_dir=exports,
                    checkpoints_dir=cps,
                    core40_order_override=["CON_114", "CON_180"],
                    allow_live_network=False,
                )

            # Seed checkpoint showing CON_114 Crossref & OpenAlex already done -> resume must NOT re-request CON_114!
            save_verification_checkpoint(
                pm,
                cps,
                {
                    "pilot_id": "phase_a9_1_pilot",
                    "completed_ops": [["CON_114", "crossref"], ["CON_114", "openalex"]],
                    "provider_requests_used": {"crossref": 1, "openalex": 1, "doaj": 0, "openaire": 0},
                    "ledger_entries": [
                        {"provider": "crossref", "status_code": 200, "response_bytes": 100, "redirect_hop": 0, "url": "https://api.crossref.org/works/10.5555/syn.sec.1998"},
                        {"provider": "openalex", "status_code": 200, "response_bytes": 100, "redirect_hop": 0, "url": "https://api.openalex.org/works/https://doi.org/10.5555/syn.sec.1998"},
                    ],
                    "coverage_gaps": [],
                    "proposals": [],
                    "pilot_results_by_cid": {
                        "CON_114": {
                            "canonical_id": "CON_114",
                            "thematic_bucket": "Foundational Theory",
                            "doi": "10.5555/syn.sec.1998",
                            "original_title": "Security",
                            "original_year": "1998",
                            "historical_evidence_depth": "metadata_only",
                            "historical_citation_readiness": "metadata_review_required",
                            "selection_reason": "resume test",
                            "provider_outcomes": {"crossref": {"status_code": 200}, "openalex": {"status_code": 200}},
                            "retraction_reconciliation": {},
                        }
                    },
                },
            )
            self.assertIsNotNone(load_latest_verification_checkpoint(cps))

            requested_urls: list[str] = []

            def mock_transport(req: HttpRequest) -> HttpRawResponse:
                requested_urls.append(req.url)
                if req.provider == "openaire":
                    return HttpRawResponse(status_code=400, headers={}, body=b'{"error":"bad pid"}')
                if req.provider == "crossref":
                    return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"message": {"DOI": "10.5555/syn.oaire.11", "title": ["Estonian School"], "published-print": {"date-parts": [[2013]]}}}).encode("utf-8"))
                if req.provider == "openalex":
                    return HttpRawResponse(status_code=200, headers={"X-RateLimit-Cost-USD": "0", "X-RateLimit-Remaining-USD": "0.1"}, body=json.dumps({"id": "https://openalex.org/W1", "doi": "https://doi.org/10.5555/syn.oaire.11", "title": "Estonian School", "publication_year": 2013, "is_retracted": False, "open_access": {"is_oa": True}}).encode("utf-8"))
                return HttpRawResponse(status_code=200, headers={}, body=json.dumps({"results": [{"bibjson": {"title": "Estonian School", "year": "2013", "identifier": [{"type": "doi", "id": "10.5555/syn.oaire.11"}]}}]}).encode("utf-8"))

            res = run_phase_a9_1_pilot(
                repo_root=REPO_ROOT,
                consolidated_json_path=con,
                path_manager=pm,
                exports_dir=exports,
                checkpoints_dir=cps,
                core40_order_override=["CON_114", "CON_180"],
                allow_live_network=True,
                resume_from_checkpoint=True,
                transport_override=mock_transport,
            )
            self.assertFalse(any("9781685853808" in u for u in requested_urls))
            self.assertFalse(res.summary["openaire_doi_lookup_enabled_after"])
            self.assertLessEqual(res.summary["global_requests_used"], GLOBAL_MAX_REQUESTS_A9_1)
            self.assertEqual(res.summary["citation_ready_approved_count"], 0)
            self.assertEqual(len(res.exports), 10)  # 9 required reports/plans + companion sanitized CSV

        chk = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "runtime_data/checkpoints/Phase_A9_1_Checkpoint_x.json", "runtime_data/exports/Phase_A9_1_Pilot_Report_x.md"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0)


if __name__ == "__main__":
    unittest.main()
