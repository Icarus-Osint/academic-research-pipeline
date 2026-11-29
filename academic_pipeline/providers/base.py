"""Shared provider interface, normalized provider record model, and bounded pagination runner."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from academic_pipeline.config import EndpointConfig
from academic_pipeline.http_client import (
    CoverageGapRecord,
    HttpOutcomeStatus,
    HttpRequest,
    ReliableHttpClient,
)
from academic_pipeline.identifiers import (
    normalize_doi,
    normalize_handle,
    normalize_isbn,
    normalize_multilingual_title,
    normalize_url,
    normalize_urn,
)


class ProviderRetractionStatus(str, Enum):
    NOT_CHECKED = "not_checked"
    NO_NOTICE_IN_CHECKED_METADATA = "no_notice_in_checked_metadata"
    CORRECTION_RECORDED = "correction_recorded"
    RETRACTION_RECORDED = "retraction_recorded"
    CONFLICTING_STATUS = "conflicting_status"


@dataclass(frozen=True)
class ProviderRecord:
    provider: str
    source_ref: str
    title: str | None
    authors: tuple[str, ...]
    institutions: tuple[str, ...]
    publication_year: int | None
    year_candidates: tuple[int, ...]
    journal_title: str | None
    publisher: str | None
    volume: str | None
    issue: str | None
    pages: str | None
    article_number: str | None
    publication_type: str | None
    version_type: str | None
    doi: str | None
    isbn: str | None
    handle: str | None
    urn: str | None
    url: str | None
    abstract_text: str | None
    keywords: tuple[str, ...]
    is_oa: bool | None
    oa_status: str | None
    oa_url: str | None
    license_url: str | None
    citation_count: int | None
    references_count: int | None
    relations: Mapping[str, Any]
    retraction_status: str
    retraction_evidence_json: str
    checked_utc: str
    parse_warnings: tuple[str, ...] = ()
    subtitle: str | None = None
    published_print_year: int | None = None
    published_online_year: int | None = None
    issued_year: int | None = None
    edition_number: str | None = None
    issns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderPageResult:
    records: tuple[ProviderRecord, ...]
    next_token: str | None = None
    malformed_count: int = 0
    parse_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderQueryResult:
    provider: str
    records: tuple[ProviderRecord, ...]
    pages_fetched: int
    requests_used: int
    truncated_by_page_limit: bool
    coverage_gaps: tuple[CoverageGapRecord, ...]
    malformed_count: int
    parse_errors: tuple[str, ...]


def clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = " ".join(value.split()).strip()
        return cleaned if cleaned else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def safe_norm_title(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    _, normalized = normalize_multilingual_title(text)
    return normalized or None


def safe_norm_doi(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    res = normalize_doi(text)
    return res.normalized if res.syntax_valid else None


def safe_norm_handle(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    res = normalize_handle(text)
    return res.normalized if res.syntax_valid else None


def safe_norm_isbn(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    res = normalize_isbn(text)
    return res.normalized if res.syntax_valid else None


def safe_norm_urn(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    res = normalize_urn(text)
    return res.normalized if res.syntax_valid else None


def safe_norm_url(value: Any) -> str | None:
    text = clean_optional_str(value)
    if not text:
        return None
    res = normalize_url(text)
    return res.normalized if res.syntax_valid else None


def parse_year_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 1800 <= value <= 2100 else None
    if isinstance(value, str):
        m = re.search(r"\b(18\d{2}|19\d{2}|20\d{2})\b", value.strip())
        if m:
            y = int(m.group(1))
            return y if 1800 <= y <= 2100 else None
    return None


def coerce_authors_tuple(raw_authors: Any) -> tuple[str, ...]:
    if isinstance(raw_authors, str):
        return tuple(p.strip() for p in re.split(r"\s*[;|]\s*", raw_authors) if p.strip())
    if isinstance(raw_authors, list):
        out: list[str] = []
        for item in raw_authors:
            if isinstance(item, str) and item.strip():
                out.append(" ".join(item.split()))
            elif isinstance(item, Mapping):
                full = clean_optional_str(item.get("fullName") or item.get("name") or item.get("display_name"))
                if not full:
                    given = clean_optional_str(item.get("given")) or ""
                    family = clean_optional_str(item.get("family")) or ""
                    full = f"{given} {family}".strip() or None
                if full:
                    out.append(full)
        return tuple(out)
    return ()


class AcademicProviderAdapter(ABC):
    """Reusable provider adapter wrapping centralized endpoints, HTTP safety, and bounded pagination."""

    provider_name: str = ""

    def __init__(
        self,
        *,
        endpoint: EndpointConfig,
        http_client: ReliableHttpClient,
        contact_email: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.http_client = http_client
        self.contact_email = contact_email
        self.api_key = api_key

    def build_headers(self, *, user_agent_prefix: str = "AcademicResearchPipeline/0.4") -> dict[str, str]:
        ua = f"{user_agent_prefix} (mailto:{self.contact_email})" if self.contact_email else user_agent_prefix
        headers = {"Accept": "application/json", "User-Agent": ua}
        if self.api_key and self.provider_name in {"openalex", "openaire"}:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def endpoint_host(self) -> str:
        return (urlsplit(self.endpoint.base_url).hostname or "").lower()

    @abstractmethod
    def build_lookup_url(self, identifier: str) -> str:
        """Return an official single-record lookup URL on this provider's base_url."""

    @abstractmethod
    def build_search_url(
        self,
        query: str,
        *,
        cursor_or_page: str | None = None,
        per_page: int = 20,
    ) -> str:
        """Return an official bounded search URL on this provider's base_url."""

    @abstractmethod
    def parse_response_json(
        self,
        payload: Any,
        *,
        source_ref: str,
        checked_utc: str,
    ) -> ProviderPageResult:
        """Parse an official provider JSON payload OR saved local snapshot into ProviderRecord items."""

    def parse_saved_snapshot(
        self,
        payload: Any,
        *,
        source_ref: str,
        checked_utc: str,
    ) -> ProviderPageResult:
        """Parse saved offline API JSON snapshots using the adapter's shared validation rules."""
        return self.parse_response_json(payload, source_ref=source_ref, checked_utc=checked_utc)

    def fetch_doi_lookup(self, doi: str, *, checked_utc: str | None = None) -> ProviderQueryResult:
        ts = checked_utc or datetime.now(timezone.utc).isoformat()
        url = self.build_lookup_url(doi.strip())
        req_before = self.http_client.requests_used
        gap_before = len(self.http_client.coverage_gaps)
        res = self.http_client.request(
            HttpRequest(provider=self.provider_name, method="GET", url=url, headers=self.build_headers())
        )
        used = self.http_client.requests_used - req_before
        new_gaps = self.http_client.coverage_gaps[gap_before:]

        if res.outcome != HttpOutcomeStatus.SUCCESS or not res.body:
            return ProviderQueryResult(
                provider=self.provider_name,
                records=(),
                pages_fetched=0,
                requests_used=used,
                truncated_by_page_limit=False,
                coverage_gaps=new_gaps,
                malformed_count=0,
                parse_errors=(),
            )

        try:
            payload = json.loads(res.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            gap = CoverageGapRecord(
                provider=self.provider_name,
                reason_code="MALFORMED_JSON",
                detail=f"Invalid JSON payload: {exc}",
                target_ref=res.url,
            )
            return ProviderQueryResult(
                provider=self.provider_name,
                records=(),
                pages_fetched=1,
                requests_used=used,
                truncated_by_page_limit=False,
                coverage_gaps=new_gaps + (gap,),
                malformed_count=1,
                parse_errors=(str(exc),),
            )

        page_res = self.parse_response_json(payload, source_ref=res.url, checked_utc=ts)
        return ProviderQueryResult(
            provider=self.provider_name,
            records=page_res.records,
            pages_fetched=1,
            requests_used=used,
            truncated_by_page_limit=False,
            coverage_gaps=new_gaps,
            malformed_count=page_res.malformed_count,
            parse_errors=page_res.parse_errors,
        )

    def fetch_paginated(
        self,
        query: str,
        *,
        max_pages: int = 3,
        max_requests: int = 5,
        per_page: int = 20,
        checked_utc: str | None = None,
    ) -> ProviderQueryResult:
        """Execute strictly bounded paginated retrieval over the injected ReliableHttpClient."""
        if max_pages <= 0 or max_requests <= 0:
            raise ValueError("max_pages and max_requests must be > 0")

        ts = checked_utc or datetime.now(timezone.utc).isoformat()
        all_records: list[ProviderRecord] = []
        parse_errors: list[str] = []
        malformed_total = 0
        pages_fetched = 0
        req_start = self.http_client.requests_used
        gap_start = len(self.http_client.coverage_gaps)
        extra_gaps: list[CoverageGapRecord] = []
        cursor_or_page: str | None = None
        seen_cursors: set[str] = set()
        truncated = False

        while pages_fetched < max_pages and (self.http_client.requests_used - req_start) < max_requests:
            url = self.build_search_url(query, cursor_or_page=cursor_or_page, per_page=per_page)
            res = self.http_client.request(
                HttpRequest(provider=self.provider_name, method="GET", url=url, headers=self.build_headers())
            )
            if res.outcome != HttpOutcomeStatus.SUCCESS:
                break

            pages_fetched += 1
            try:
                payload = json.loads(res.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                malformed_total += 1
                msg = f"Invalid JSON on page {pages_fetched}: {exc}"
                parse_errors.append(msg)
                extra_gaps.append(
                    CoverageGapRecord(
                        provider=self.provider_name,
                        reason_code="MALFORMED_JSON",
                        detail=msg,
                        target_ref=res.url,
                    )
                )
                break

            page_res = self.parse_response_json(payload, source_ref=res.url, checked_utc=ts)
            all_records.extend(page_res.records)
            malformed_total += page_res.malformed_count
            parse_errors.extend(page_res.parse_errors)

            if not page_res.records or not page_res.next_token:
                break
            if page_res.next_token in seen_cursors:
                extra_gaps.append(
                    CoverageGapRecord(
                        provider=self.provider_name,
                        reason_code="REPEATED_PAGINATION_TOKEN",
                        detail="Stopped pagination due to repeated cursor/next token",
                        target_ref=res.url,
                    )
                )
                break
            seen_cursors.add(page_res.next_token)
            cursor_or_page = page_res.next_token

            if pages_fetched >= max_pages or (self.http_client.requests_used - req_start) >= max_requests:
                truncated = True
                break

        used = self.http_client.requests_used - req_start
        gaps = self.http_client.coverage_gaps[gap_start:] + tuple(extra_gaps)
        return ProviderQueryResult(
            provider=self.provider_name,
            records=tuple(all_records),
            pages_fetched=pages_fetched,
            requests_used=used,
            truncated_by_page_limit=truncated,
            coverage_gaps=gaps,
            malformed_count=malformed_total,
            parse_errors=tuple(parse_errors),
        )
