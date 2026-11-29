"""OpenAlex API adapter with abstract_inverted_index reconstruction, institutions, OA, and is_retracted."""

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
    safe_norm_title,
    safe_norm_url,
)


def reconstruct_abstract_from_inverted_index(inverted_index: Any) -> tuple[str | None, tuple[str, ...]]:
    """Safely reconstruct plain text from OpenAlex abstract_inverted_index without crashing on bad tokens."""
    if inverted_index is None:
        return None, ()
    if not isinstance(inverted_index, Mapping):
        return None, ("abstract_inverted_index is not a JSON object",)
    if not inverted_index:
        return None, ()

    positions: list[tuple[int, str]] = []
    warnings: list[str] = []
    for token, idx_list in inverted_index.items():
        if not isinstance(token, str) or not isinstance(idx_list, list):
            warnings.append("Skipped non-string token or non-list position array in inverted index")
            continue
        for pos in idx_list:
            if isinstance(pos, int) and not isinstance(pos, bool) and pos >= 0:
                positions.append((pos, token))
            else:
                warnings.append("Skipped invalid negative or non-integer word position in inverted index")

    if not positions:
        return None, tuple(dict.fromkeys(warnings))

    positions.sort(key=lambda pair: pair[0])
    reconstructed = " ".join(word for _, word in positions).strip()
    return (reconstructed or None), tuple(dict.fromkeys(warnings))


class OpenAlexAdapter(AcademicProviderAdapter):
    provider_name = "openalex"

    def build_lookup_url(self, identifier: str) -> str:
        base = self.endpoint.base_url.rstrip("/")
        clean_id = identifier.strip()
        target = clean_id if clean_id.startswith("http") else f"https://doi.org/{clean_id}"
        params: dict[str, Any] = {}
        if self.contact_email:
            params["mailto"] = self.contact_email
        q = f"?{urlencode(params)}" if params else ""
        return f"{base}/works/{quote(target, safe=':/')}{q}"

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
            "per-page": min(max(1, per_page), 100),
        }
        if cursor_or_page:
            params["cursor"] = cursor_or_page
        else:
            params["page"] = 1
        if self.contact_email:
            params["mailto"] = self.contact_email
        return f"{base}/works?{urlencode(params)}"

    def _parse_item(self, item: Mapping[str, Any], *, source_ref: str, checked_utc: str) -> ProviderRecord | None:
        title = safe_norm_title(item.get("title") or item.get("display_name"))
        doi = safe_norm_doi(item.get("doi") or (item.get("ids") or {}).get("doi"))
        if not title and not doi:
            return None

        warnings: list[str] = []
        authors: list[str] = []
        institutions: list[str] = []

        authorships = item.get("authorships")
        if isinstance(authorships, list):
            for entry in authorships:
                if not isinstance(entry, Mapping):
                    continue
                author_obj = entry.get("author")
                if isinstance(author_obj, Mapping):
                    a_name = clean_optional_str(author_obj.get("display_name"))
                    if a_name:
                        authors.append(a_name)
                inst_list = entry.get("institutions")
                if isinstance(inst_list, list):
                    for inst in inst_list:
                        if isinstance(inst, Mapping):
                            i_name = clean_optional_str(inst.get("display_name"))
                            if i_name and i_name not in institutions:
                                institutions.append(i_name)
        if not authors:
            authors = list(coerce_authors_tuple(item.get("authors")))

        pub_year = parse_year_int(item.get("publication_year") or item.get("year"))
        year_candidates = (pub_year,) if pub_year is not None else ()

        journal_title = None
        publisher = clean_optional_str(item.get("publisher"))
        issns: list[str] = []
        primary_loc = item.get("primary_location")
        if isinstance(primary_loc, Mapping):
            src = primary_loc.get("source")
            if isinstance(src, Mapping):
                journal_title = clean_optional_str(src.get("display_name"))
                if not publisher:
                    publisher = clean_optional_str(src.get("host_organization_name"))
                issn_l = clean_optional_str(src.get("issn_l"))
                if issn_l and issn_l not in issns:
                    issns.append(issn_l)
                issn_list = src.get("issn")
                if isinstance(issn_list, list):
                    for iv in issn_list:
                        cv = clean_optional_str(iv)
                        if cv and cv not in issns:
                            issns.append(cv)
        if not journal_title:
            journal_title = clean_optional_str(item.get("journal_or_publisher") or item.get("container_or_publisher"))

        biblio = item.get("biblio") if isinstance(item.get("biblio"), Mapping) else {}
        volume = clean_optional_str(biblio.get("volume"))
        issue = clean_optional_str(biblio.get("issue"))
        first_p = clean_optional_str(biblio.get("first_page"))
        last_p = clean_optional_str(biblio.get("last_page"))
        pages = f"{first_p}-{last_p}" if first_p and last_p else (first_p or None)

        abstract_text = clean_optional_str(item.get("abstract"))
        if not abstract_text and "abstract_inverted_index" in item:
            abstract_text, abs_warn = reconstruct_abstract_from_inverted_index(item.get("abstract_inverted_index"))
            warnings.extend(abs_warn)

        oa_block = item.get("open_access") if isinstance(item.get("open_access"), Mapping) else {}
        is_oa = oa_block.get("is_oa") if isinstance(oa_block.get("is_oa"), bool) else item.get("is_oa")
        if not isinstance(is_oa, bool):
            is_oa = None
        oa_status = clean_optional_str(oa_block.get("oa_status") or item.get("oa_status"))
        oa_url = safe_norm_url(oa_block.get("oa_url") or item.get("oa_url"))

        retracted_flag = item.get("is_retracted")
        if retracted_flag is True:
            ret_status = ProviderRetractionStatus.RETRACTION_RECORDED.value
            ret_ev = json.dumps({"is_retracted": True})
        elif retracted_flag is False:
            ret_status = ProviderRetractionStatus.NO_NOTICE_IN_CHECKED_METADATA.value
            ret_ev = json.dumps({"is_retracted": False})
        else:
            ret_status = ProviderRetractionStatus.NOT_CHECKED.value
            ret_ev = "{}"

        cit_count = item.get("cited_by_count")
        if not isinstance(cit_count, int):
            cit_count = item.get("citations") if isinstance(item.get("citations"), int) else None

        refs = item.get("referenced_works")
        ref_count = len(refs) if isinstance(refs, list) else (
            item.get("referenced_works_count") if isinstance(item.get("referenced_works_count"), int) else None
        )

        kw_items = item.get("concepts") or item.get("topics") or []
        keywords = tuple(
            k
            for k in (
                clean_optional_str(c.get("display_name")) if isinstance(c, Mapping) else None for c in kw_items
            )
            if k
        )

        return ProviderRecord(
            provider=self.provider_name,
            source_ref=source_ref,
            title=title,
            authors=tuple(authors),
            institutions=tuple(institutions),
            publication_year=pub_year,
            year_candidates=year_candidates,
            journal_title=journal_title,
            publisher=publisher,
            volume=volume,
            issue=issue,
            pages=pages,
            article_number=None,
            publication_type=clean_optional_str(item.get("type")),
            version_type=clean_optional_str(
                primary_loc.get("version") if isinstance(primary_loc, Mapping) else None
            ),
            doi=doi,
            isbn=None,
            handle=None,
            urn=None,
            url=safe_norm_url(item.get("id") if str(item.get("id", "")).startswith("http") else item.get("url")),
            abstract_text=abstract_text,
            keywords=keywords[:10],
            is_oa=is_oa,
            oa_status=oa_status,
            oa_url=oa_url,
            license_url=clean_optional_str(primary_loc.get("license") if isinstance(primary_loc, Mapping) else None),
            citation_count=cit_count,
            references_count=ref_count,
            relations={"referenced_works_count": ref_count} if ref_count is not None else {},
            retraction_status=ret_status,
            retraction_evidence_json=ret_ev,
            checked_utc=checked_utc,
            parse_warnings=tuple(warnings),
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
        elif isinstance(payload, Mapping) and isinstance(payload.get("results"), list):
            items = payload["results"]
            meta = payload.get("meta")
            if isinstance(meta, Mapping):
                next_token = clean_optional_str(meta.get("next_cursor"))
        elif isinstance(payload, Mapping) and ("id" in payload or "title" in payload):
            items = [payload]
        else:
            return ProviderPageResult(records=(), malformed_count=1, parse_errors=("Unrecognized OpenAlex JSON payload",))

        records: list[ProviderRecord] = []
        malformed = 0
        errors: list[str] = []
        for idx, raw_item in enumerate(items):
            if not isinstance(raw_item, Mapping):
                malformed += 1
                errors.append(f"OpenAlex item[{idx}] is not a JSON object")
                continue
            parsed = self._parse_item(raw_item, source_ref=source_ref, checked_utc=checked_utc)
            if parsed is None:
                malformed += 1
                errors.append(f"OpenAlex item[{idx}] missing both title and valid DOI")
                continue
            records.append(parsed)

        return ProviderPageResult(
            records=tuple(records),
            next_token=next_token,
            malformed_count=malformed,
            parse_errors=tuple(errors),
        )
