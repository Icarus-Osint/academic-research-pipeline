"""Crossref REST API adapter preserving dates, volume/issue/pages, relations, and update-to notices."""

from __future__ import annotations

import json
from typing import Any, Mapping
from urllib.parse import quote, urlencode

from academic_pipeline.providers.base import (
    AcademicProviderAdapter,
    ProviderPageResult,
    ProviderRecord,
    ProviderRetractionStatus,
    clean_optional_str,
    coerce_authors_tuple,
    parse_year_int,
    safe_norm_doi,
    safe_norm_isbn,
    safe_norm_title,
    safe_norm_url,
)


class CrossrefAdapter(AcademicProviderAdapter):
    provider_name = "crossref"

    def build_lookup_url(self, identifier: str) -> str:
        base = self.endpoint.base_url.rstrip("/")
        clean_id = identifier.strip()
        params = {"mailto": self.contact_email} if self.contact_email else {}
        q = f"?{urlencode(params)}" if params else ""
        return f"{base}/works/{quote(clean_id, safe='/')}{q}"

    def build_search_url(
        self,
        query: str,
        *,
        cursor_or_page: str | None = None,
        per_page: int = 20,
    ) -> str:
        base = self.endpoint.base_url.rstrip("/")
        params: dict[str, Any] = {
            "query": query,
            "rows": min(max(1, per_page), 100),
            "cursor": cursor_or_page or "*",
        }
        if self.contact_email:
            params["mailto"] = self.contact_email
        return f"{base}/works?{urlencode(params)}"

    def _extract_date_parts(
        self, item: Mapping[str, Any]
    ) -> tuple[int | None, tuple[int, ...], int | None, int | None, int | None]:
        candidates: list[int] = []
        field_years: dict[str, int | None] = {}
        for field in ("published-print", "published-online", "issued", "published", "created"):
            block = item.get(field)
            y: int | None = None
            if isinstance(block, Mapping):
                parts = block.get("date-parts")
                if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                    y = parse_year_int(parts[0][0])
                    if y is not None and y not in candidates:
                        candidates.append(y)
            field_years[field] = y
        direct_y = parse_year_int(item.get("year"))
        if direct_y is not None and direct_y not in candidates:
            candidates.insert(0, direct_y)
        return (
            (candidates[0] if candidates else None),
            tuple(candidates),
            field_years.get("published-print"),
            field_years.get("published-online"),
            field_years.get("issued"),
        )

    def _extract_dates(self, item: Mapping[str, Any]) -> tuple[int | None, tuple[int, ...]]:
        pub_y, candidates, _, _, _ = self._extract_date_parts(item)
        return pub_y, candidates

    def _extract_retraction(self, item: Mapping[str, Any]) -> tuple[str, str]:
        if "update-to" in item:
            upd = item.get("update-to")
        elif "update_to" in item:
            upd = item.get("update_to")
        else:
            return ProviderRetractionStatus.NOT_CHECKED.value, "{}"

        if isinstance(upd, list):
            if not upd:
                return ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value, "[]"
            raw_json = json.dumps(upd, ensure_ascii=False)
            lowered = raw_json.lower()
            status = (
                ProviderRetractionStatus.RETRACTION_RECORDED.value
                if "retract" in lowered
                else ProviderRetractionStatus.CORRECTION_RECORDED.value
            )
            return status, raw_json

        if upd is False:
            return (
                ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value,
                json.dumps({"crossref_update_to_present": False}),
            )

        if upd is True or (isinstance(upd, Mapping) and upd):
            raw_json = json.dumps(upd, ensure_ascii=False)
            status = (
                ProviderRetractionStatus.RETRACTION_RECORDED.value
                if "retract" in raw_json.lower()
                else ProviderRetractionStatus.CORRECTION_RECORDED.value
            )
            return status, raw_json

        return ProviderRetractionStatus.NOT_CHECKED.value, "{}"

    def _parse_item(self, item: Mapping[str, Any], *, source_ref: str, checked_utc: str) -> ProviderRecord | None:
        raw_title = item.get("title")
        if isinstance(raw_title, list):
            title = safe_norm_title(raw_title[0] if raw_title else None)
        else:
            title = safe_norm_title(raw_title)

        doi = safe_norm_doi(item.get("DOI") or item.get("doi"))
        if not title and not doi:
            return None

        warnings: list[str] = []
        raw_authors = item.get("author") if "author" in item else item.get("authors")
        authors = coerce_authors_tuple(raw_authors)
        pub_year, year_candidates, print_year, online_year, issued_year = self._extract_date_parts(item)
        if len(year_candidates) > 1:
            warnings.append(f"Multiple Crossref date candidates: {list(year_candidates)}")

        raw_subtitle = item.get("subtitle")
        if isinstance(raw_subtitle, list):
            subtitle = safe_norm_title(raw_subtitle[0] if raw_subtitle else None)
        else:
            subtitle = safe_norm_title(raw_subtitle)
        edition_number = clean_optional_str(item.get("edition-number") or item.get("edition_number"))

        issn_raw = item.get("ISSN") if "ISSN" in item else item.get("issn")
        issns: list[str] = []
        if isinstance(issn_raw, list):
            for iv in issn_raw:
                cv = clean_optional_str(iv)
                if cv and cv not in issns:
                    issns.append(cv)
        elif clean_optional_str(issn_raw):
            issns.append(str(clean_optional_str(issn_raw)))

        container_raw = item.get("container-title")
        if isinstance(container_raw, list):
            journal_title = clean_optional_str(container_raw[0] if container_raw else None)
        else:
            journal_title = clean_optional_str(container_raw or item.get("journal_or_publisher"))

        publisher = clean_optional_str(item.get("publisher"))
        isbn_raw = item.get("ISBN") if "ISBN" in item else item.get("isbn")
        if isinstance(isbn_raw, list):
            isbn = safe_norm_isbn(isbn_raw[0] if isbn_raw else None)
        else:
            isbn = safe_norm_isbn(isbn_raw)

        license_url = None
        lic = item.get("license")
        if isinstance(lic, list) and lic and isinstance(lic[0], Mapping):
            license_url = safe_norm_url(lic[0].get("URL"))

        relations = dict(item.get("relation")) if isinstance(item.get("relation"), Mapping) else {}
        retraction_status, retraction_json = self._extract_retraction(item)

        cit_count = item.get("is-referenced-by-count")
        if not isinstance(cit_count, int):
            cit_count = item.get("citations") if isinstance(item.get("citations"), int) else None
        ref_count = item.get("references-count")
        if not isinstance(ref_count, int):
            ref_count = item.get("ref_count") if isinstance(item.get("ref_count"), int) else None

        return ProviderRecord(
            provider=self.provider_name,
            source_ref=source_ref,
            title=title,
            authors=authors,
            institutions=(),
            publication_year=pub_year,
            year_candidates=year_candidates,
            journal_title=journal_title,
            publisher=publisher,
            volume=clean_optional_str(item.get("volume")),
            issue=clean_optional_str(item.get("issue")),
            pages=clean_optional_str(item.get("page")),
            article_number=clean_optional_str(item.get("article-number")),
            publication_type=clean_optional_str(item.get("type")),
            version_type=None,
            doi=doi,
            isbn=isbn,
            handle=None,
            urn=None,
            url=safe_norm_url(item.get("URL") or item.get("url")),
            abstract_text=clean_optional_str(item.get("abstract")),
            keywords=(),
            is_oa=None,
            oa_status=None,
            oa_url=None,
            license_url=license_url,
            citation_count=cit_count,
            references_count=ref_count,
            relations=relations,
            retraction_status=retraction_status,
            retraction_evidence_json=retraction_json,
            checked_utc=checked_utc,
            parse_warnings=tuple(warnings),
            subtitle=subtitle,
            published_print_year=print_year,
            published_online_year=online_year,
            issued_year=issued_year,
            edition_number=edition_number,
            issns=tuple(issns),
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
        elif isinstance(payload, Mapping) and isinstance(payload.get("message"), Mapping):
            msg = payload["message"]
            if isinstance(msg.get("items"), list):
                items = msg["items"]
                next_token = clean_optional_str(msg.get("next-cursor"))
            else:
                items = [msg]
        else:
            return ProviderPageResult(records=(), malformed_count=1, parse_errors=("Unrecognized Crossref JSON payload",))

        records: list[ProviderRecord] = []
        malformed = 0
        errors: list[str] = []
        for idx, raw_item in enumerate(items):
            if not isinstance(raw_item, Mapping):
                malformed += 1
                errors.append(f"Crossref item[{idx}] is not a JSON object")
                continue
            parsed = self._parse_item(raw_item, source_ref=source_ref, checked_utc=checked_utc)
            if parsed is None:
                malformed += 1
                errors.append(f"Crossref item[{idx}] missing both title and valid DOI")
                continue
            records.append(parsed)

        return ProviderPageResult(
            records=tuple(records),
            next_token=next_token,
            malformed_count=malformed,
            parse_errors=tuple(errors),
        )
