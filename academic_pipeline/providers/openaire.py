"""OpenAIRE Graph API adapter for repository records, European dissertations, PIDs, and access metadata."""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import quote, urlencode

from academic_pipeline.http_client import CoverageGapRecord
from academic_pipeline.providers.base import (
    AcademicProviderAdapter,
    ProviderPageResult,
    ProviderQueryResult,
    ProviderRecord,
    ProviderRetractionStatus,
    clean_optional_str,
    coerce_authors_tuple,
    parse_year_int,
    safe_norm_doi,
    safe_norm_handle,
    safe_norm_title,
    safe_norm_url,
    safe_norm_urn,
)


class OpenAIREAdapter(AcademicProviderAdapter):
    provider_name = "openaire"

    def __init__(self, *, doi_lookup_enabled: bool = True, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.doi_lookup_enabled = doi_lookup_enabled

    def build_lookup_url(self, identifier: str) -> str:
        base = self.endpoint.base_url.rstrip("/")
        clean_id = identifier.strip()
        if clean_id.startswith("10.") or clean_id.lower().startswith("urn:") or clean_id.startswith("10062/") or clean_id.lower().startswith(("hdl:", "handle:")):
            return f"{base}/v3/research-products?{urlencode({'pid': clean_id, 'pageSize': 5})}"
        return f"{base}/v3/research-products/{quote(clean_id, safe='')}"

    def fetch_doi_lookup(self, doi: str, *, checked_utc: str | None = None) -> ProviderQueryResult:
        if not self.doi_lookup_enabled:
            gap = CoverageGapRecord(
                provider=self.provider_name,
                reason_code="DOI_LOOKUP_DISABLED",
                detail="OpenAIRE DOI lookup disabled until supported endpoint syntax is confirmed.",
                target_ref=doi.strip(),
            )
            return ProviderQueryResult(
                provider=self.provider_name,
                records=(),
                pages_fetched=0,
                requests_used=0,
                truncated_by_page_limit=False,
                coverage_gaps=(gap,),
                malformed_count=0,
                parse_errors=(),
            )
        ledger_before = len(self.http_client.request_ledger)
        res = super().fetch_doi_lookup(doi, checked_utc=checked_utc)
        for entry in self.http_client.request_ledger[ledger_before:]:
            if entry.get("provider") == self.provider_name and entry.get("status_code") == 400:
                self.doi_lookup_enabled = False
                break
        return res

    def build_search_url(
        self,
        query: str,
        *,
        cursor_or_page: str | None = None,
        per_page: int = 20,
    ) -> str:
        base = self.endpoint.base_url.rstrip("/")
        params: dict[str, Any] = {
            "search": query,
            "pageSize": min(max(1, per_page), 100),
        }
        if cursor_or_page:
            params["cursor"] = cursor_or_page
        return f"{base}/v3/research-products?{urlencode(params)}"

    def _parse_item(self, item: Mapping[str, Any], *, source_ref: str, checked_utc: str) -> ProviderRecord | None:
        title = safe_norm_title(item.get("mainTitle") or item.get("title"))
        doi = safe_norm_doi(item.get("doi"))
        handle = None
        urn = None

        pids = item.get("pids")
        if isinstance(pids, list):
            for pid in pids:
                if not isinstance(pid, Mapping):
                    continue
                scheme = str(pid.get("scheme") or "").lower()
                val = pid.get("value")
                if scheme == "doi" and not doi:
                    doi = safe_norm_doi(val)
                elif scheme == "handle" and not handle:
                    handle = safe_norm_handle(val)
                elif scheme == "urn" and not urn:
                    urn = safe_norm_urn(val)

        if not handle and isinstance(item.get("url"), str):
            handle = safe_norm_handle(item.get("url"))

        if not title and not doi and not handle:
            return None

        authors = coerce_authors_tuple(item.get("authors"))
        pub_year = parse_year_int(item.get("publicationDate") or item.get("year"))
        container = item.get("container") if isinstance(item.get("container"), Mapping) else {}
        journal_title = clean_optional_str(
            container.get("name") or item.get("journal_or_publisher")
        )
        publisher = clean_optional_str(item.get("publisher"))

        descriptions = item.get("descriptions")
        if isinstance(descriptions, list) and descriptions:
            abstract_text = clean_optional_str(descriptions[0])
        else:
            abstract_text = clean_optional_str(item.get("abstract"))

        oa_status = clean_optional_str(item.get("oa_status") or item.get("bestAccessRight"))
        oa_url = None
        url = safe_norm_url(item.get("url"))
        license_url = None
        instances = item.get("instances")
        if isinstance(instances, list):
            for inst in instances:
                if not isinstance(inst, Mapping):
                    continue
                if not oa_status:
                    oa_status = clean_optional_str((inst.get("accessRight") or {}).get("code") if isinstance(inst.get("accessRight"), Mapping) else inst.get("accessRight"))
                if not license_url:
                    license_url = clean_optional_str(inst.get("license"))
                urls = inst.get("urls") or []
                if isinstance(urls, list) and urls:
                    if not url:
                        url = safe_norm_url(urls[0])
                    if oa_status and "open" in oa_status.lower() and not oa_url:
                        oa_url = safe_norm_url(urls[0])

        is_oa = True if (oa_status and "open" in oa_status.lower()) else None
        relations = {"rels": item.get("rels")} if isinstance(item.get("rels"), list) else {}

        sp = clean_optional_str(container.get("sp"))
        ep = clean_optional_str(container.get("ep"))
        pages = f"{sp}-{ep}" if sp and ep else sp

        return ProviderRecord(
            provider=self.provider_name,
            source_ref=source_ref,
            title=title,
            authors=authors,
            institutions=(),
            publication_year=pub_year,
            year_candidates=(pub_year,) if pub_year is not None else (),
            journal_title=journal_title,
            publisher=publisher,
            volume=clean_optional_str(container.get("vol")),
            issue=clean_optional_str(container.get("iss")),
            pages=pages,
            article_number=None,
            publication_type=clean_optional_str(item.get("type")),
            version_type=None,
            doi=doi,
            isbn=None,
            handle=handle,
            urn=urn,
            url=url,
            abstract_text=abstract_text,
            keywords=(),
            is_oa=is_oa,
            oa_status=oa_status,
            oa_url=oa_url,
            license_url=license_url,
            citation_count=None,
            references_count=None,
            relations=relations,
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value,
            retraction_evidence_json="{}",
            checked_utc=checked_utc,
        )

    def parse_response_json(
        self,
        payload: Any,
        *,
        source_ref: str,
        checked_utc: str,
    ) -> ProviderPageResult:
        items: list[Any]
        next_token: str | None = None

        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, Mapping) and isinstance(payload.get("results"), list):
            items = payload["results"]
            header = payload.get("header")
            if isinstance(header, Mapping):
                next_token = clean_optional_str(header.get("nextCursor"))
        elif isinstance(payload, Mapping) and ("mainTitle" in payload or "title" in payload):
            items = [payload]
        else:
            return ProviderPageResult(records=(), malformed_count=1, parse_errors=("Unrecognized OpenAIRE JSON payload",))

        records: list[ProviderRecord] = []
        malformed = 0
        errors: list[str] = []
        for idx, raw_item in enumerate(items):
            if not isinstance(raw_item, Mapping):
                malformed += 1
                errors.append(f"OpenAIRE item[{idx}] is not a JSON object")
                continue
            parsed = self._parse_item(raw_item, source_ref=source_ref, checked_utc=checked_utc)
            if parsed is None:
                malformed += 1
                errors.append(f"OpenAIRE item[{idx}] missing title and repository/DOI identifiers")
                continue
            records.append(parsed)

        return ProviderPageResult(
            records=tuple(records),
            next_token=next_token,
            malformed_count=malformed,
            parse_errors=tuple(errors),
        )
