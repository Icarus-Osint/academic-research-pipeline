"""DOAJ v4 API adapter for open-access journal articles, abstracts, keywords, and licenses."""

from __future__ import annotations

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
    safe_norm_title,
    safe_norm_url,
)


class DOAJAdapter(AcademicProviderAdapter):
    provider_name = "doaj"

    def build_lookup_url(self, identifier: str) -> str:
        base = self.endpoint.base_url.rstrip("/")
        clean_id = identifier.strip()
        norm_doi = safe_norm_doi(clean_id)
        if norm_doi:
            query_expr = f'bibjson.identifier.id:"{norm_doi}"'
            return f"{base}/search/articles/{quote(query_expr, safe='')}?{urlencode({'page': '1', 'pageSize': 5})}"
        return f"{base}/articles/{quote(clean_id, safe='')}"

    def build_exact_title_search_url(self, title: str, *, per_page: int = 5) -> str:
        base = self.endpoint.base_url.rstrip("/")
        clean_title = " ".join((title or "").replace('"', " ").split()).strip()
        query_expr = f'bibjson.title:"{clean_title}"'
        params = {"page": "1", "pageSize": min(max(1, per_page), 100)}
        return f"{base}/search/articles/{quote(query_expr, safe='')}?{urlencode(params)}"

    def build_search_url(
        self,
        query: str,
        *,
        cursor_or_page: str | None = None,
        per_page: int = 20,
    ) -> str:
        base = self.endpoint.base_url.rstrip("/")
        page = cursor_or_page or "1"
        params = {"page": page, "pageSize": min(max(1, per_page), 100)}
        return f"{base}/search/articles/{quote(query, safe='')}?{urlencode(params)}"

    def _parse_item(self, item: Mapping[str, Any], *, source_ref: str, checked_utc: str) -> ProviderRecord | None:
        if isinstance(item.get("bibjson"), Mapping):
            bj = item["bibjson"]
            title = safe_norm_title(bj.get("title"))
            authors = coerce_authors_tuple(bj.get("author"))
            pub_year = parse_year_int(bj.get("year"))

            doi = None
            issns: list[str] = []
            identifiers = bj.get("identifier")
            if isinstance(identifiers, list):
                for ident in identifiers:
                    if not isinstance(ident, Mapping):
                        continue
                    id_type = str(ident.get("type") or "").lower()
                    id_val = clean_optional_str(ident.get("id"))
                    if id_type == "doi" and not doi:
                        doi = safe_norm_doi(id_val)
                    elif id_type in {"issn", "pissn", "eissn"} and id_val and id_val not in issns:
                        # Journal-level ISSN preserved only as venue metadata, never as article identity.
                        issns.append(id_val)

            if not title and not doi:
                return None

            journal_obj = bj.get("journal") if isinstance(bj.get("journal"), Mapping) else {}
            journal_title = clean_optional_str(journal_obj.get("title"))
            publisher = clean_optional_str(journal_obj.get("publisher"))
            volume = clean_optional_str(journal_obj.get("volume"))
            issue = clean_optional_str(journal_obj.get("number"))
            sp = clean_optional_str(journal_obj.get("start_page"))
            ep = clean_optional_str(journal_obj.get("end_page"))
            pages = f"{sp}-{ep}" if sp and ep else sp

            oa_url = None
            url = None
            links = bj.get("link")
            if isinstance(links, list):
                for lk in links:
                    if isinstance(lk, Mapping):
                        u = safe_norm_url(lk.get("url"))
                        if u and not url:
                            url = u
                        if u and str(lk.get("type") or "").lower() == "fulltext" and not oa_url:
                            oa_url = u

            license_url = None
            lic = journal_obj.get("license")
            if isinstance(lic, list) and lic and isinstance(lic[0], Mapping):
                license_url = safe_norm_url(lic[0].get("url"))

            kw_raw = bj.get("keywords")
            keywords = tuple(clean_optional_str(k) for k in kw_raw if clean_optional_str(k)) if isinstance(kw_raw, list) else ()
            abstract_text = clean_optional_str(bj.get("abstract"))
            pub_type = "article"
            oa_status = "open_access"
            is_oa = True
            issns_tuple = tuple(issns)
        else:
            # Historical saved DOAJ flat snapshot schema
            title = safe_norm_title(item.get("title"))
            doi = safe_norm_doi(item.get("doi"))
            if not title and not doi:
                return None
            authors = coerce_authors_tuple(item.get("authors"))
            pub_year = parse_year_int(item.get("year"))
            journal_title = clean_optional_str(item.get("journal_or_publisher"))
            publisher = clean_optional_str(item.get("publisher"))
            volume = None
            issue = None
            pages = None
            url = safe_norm_url(item.get("url"))
            oa_status = clean_optional_str(item.get("oa_status"))
            oa_url = url if (oa_status and "open" in oa_status.lower()) else None
            license_url = None
            keywords = ()
            abstract_text = clean_optional_str(item.get("abstract"))
            pub_type = clean_optional_str(item.get("type"))
            is_oa = True if (oa_status and "open" in oa_status.lower()) else None
            issns_tuple = ()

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
            volume=volume,
            issue=issue,
            pages=pages,
            article_number=None,
            publication_type=pub_type,
            version_type=None,
            doi=doi,
            isbn=None,
            handle=None,
            urn=None,
            url=url,
            abstract_text=abstract_text,
            keywords=keywords,
            is_oa=is_oa,
            oa_status=oa_status,
            oa_url=oa_url,
            license_url=license_url,
            citation_count=None,
            references_count=None,
            relations={},
            retraction_status=ProviderRetractionStatus.NOT_CHECKED.value,
            retraction_evidence_json="{}",
            checked_utc=checked_utc,
            issns=issns_tuple,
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
            if clean_optional_str(payload.get("next")):
                page_val = payload.get("page")
                if isinstance(page_val, int):
                    next_token = str(page_val + 1)
                else:
                    next_token = "2"
        elif isinstance(payload, Mapping) and isinstance(payload.get("bibjson"), Mapping):
            items = [payload]
        else:
            return ProviderPageResult(records=(), malformed_count=1, parse_errors=("Unrecognized DOAJ JSON payload",))

        records: list[ProviderRecord] = []
        malformed = 0
        errors: list[str] = []
        for idx, raw_item in enumerate(items):
            if not isinstance(raw_item, Mapping):
                malformed += 1
                errors.append(f"DOAJ item[{idx}] is not a JSON object")
                continue
            parsed = self._parse_item(raw_item, source_ref=source_ref, checked_utc=checked_utc)
            if parsed is None:
                malformed += 1
                errors.append(f"DOAJ item[{idx}] missing title and valid DOI")
                continue
            records.append(parsed)

        return ProviderPageResult(
            records=tuple(records),
            next_token=next_token,
            malformed_count=malformed,
            parse_errors=tuple(errors),
        )
