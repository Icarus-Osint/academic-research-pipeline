"""Reusable syntax normalization for academic identifiers without optimistic identity merging."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class IdentifierKind(str, Enum):
    DOI = "doi"
    HANDLE = "handle"
    ISBN10 = "isbn10"
    ISBN13 = "isbn13"
    URN = "urn"
    URL = "url"


@dataclass(frozen=True)
class NormalizedIdentifier:
    kind: IdentifierKind
    original: str
    normalized: str | None
    canonical_uri: str | None
    syntax_valid: bool
    bibliographically_verified: bool = False
    warnings: tuple[str, ...] = ()
    error: str | None = None


_DOI_PREFIX_RE = re.compile(
    r"^(?:(?:https?://(?:dx\.|www\.)?doi\.org/)|(?:urn:doi:)|(?:doi:\s*))",
    re.IGNORECASE,
)
_DOI_CORE_RE = re.compile(r"^10\.\d{4,9}/[^\s\x00-\x1f]+$")
_DOI_IN_HANDLE_RE = re.compile(r"^10\.\d{4,9}/")

_HANDLE_PREFIX_RE = re.compile(
    r"^(?:(?:https?://hdl\.handle\.net/)|(?:info:hdl/)|(?:hdl:\s*)|(?:handle:\s*))",
    re.IGNORECASE,
)
_HANDLE_CORE_RE = re.compile(r"^\d+(?:\.\d+)*/[^\s\x00-\x1f]+$")

_ISBN_PREFIX_RE = re.compile(r"^(?:isbn(?:-?1[03])?\s*[:\s]\s*)", re.IGNORECASE)
_URN_RE = re.compile(r"^urn:([A-Za-z0-9][A-Za-z0-9-]{0,30}[A-Za-z0-9]):([^\s\x00-\x1f]+)$", re.IGNORECASE)

_TRACKING_PARAM_EXACT = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "yclid",
        "_ga",
        "_gl",
        "igshid",
        "ref_src",
        "ref_url",
    }
)

_NON_MERGEABLE_RELATIONS = frozenset(
    {
        "distinct_edition",
        "translation",
        "preprint_vs_published",
        "book_review_vs_book",
        "encyclopedia_entry_vs_book",
        "unknown",
    }
)


def normalize_doi(raw: str) -> NormalizedIdentifier:
    """Normalize a DOI string or resolver URL while preserving suffix punctuation."""
    original = raw if isinstance(raw, str) else str(raw)
    cleaned = unicodedata.normalize("NFC", original).strip()
    warnings: list[str] = []

    if not cleaned:
        return NormalizedIdentifier(
            kind=IdentifierKind.DOI,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="DOI value is empty",
        )

    is_resolver_url = bool(re.match(r"^https?://(?:dx\.|www\.)?doi\.org/", cleaned, re.IGNORECASE))
    stripped = _DOI_PREFIX_RE.sub("", cleaned).strip()

    if is_resolver_url:
        # Decode resolver slash encodings (%2F) without mutating actual DOI punctuation
        stripped = re.sub(r"%2f", "/", stripped, flags=re.IGNORECASE)
        if "#" in stripped:
            stripped = stripped.split("#", 1)[0]
            warnings.append("Removed URL fragment from doi.org resolver input")
        if "?" in stripped:
            stripped = stripped.split("?", 1)[0]
            warnings.append("Removed query string from doi.org resolver input")

    if not _DOI_CORE_RE.match(stripped):
        return NormalizedIdentifier(
            kind=IdentifierKind.DOI,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            warnings=tuple(warnings),
            error="Invalid DOI syntax: expected '10.<4-9 digits>/<non-empty suffix>'",
        )

    normalized = stripped.lower()
    return NormalizedIdentifier(
        kind=IdentifierKind.DOI,
        original=original,
        normalized=normalized,
        canonical_uri=f"https://doi.org/{normalized}",
        syntax_valid=True,
        bibliographically_verified=False,
        warnings=tuple(warnings),
    )


def normalize_handle(raw: str) -> NormalizedIdentifier:
    """Normalize a repository Handle identifier without absorbing bare DOIs."""
    original = raw if isinstance(raw, str) else str(raw)
    cleaned = unicodedata.normalize("NFC", original).strip()
    warnings: list[str] = []

    if not cleaned:
        return NormalizedIdentifier(
            kind=IdentifierKind.HANDLE,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="Handle value is empty",
        )

    has_explicit_handle_prefix = bool(_HANDLE_PREFIX_RE.match(cleaned))
    stripped = _HANDLE_PREFIX_RE.sub("", cleaned).strip()

    if "#" in stripped:
        stripped = stripped.split("#", 1)[0]
        warnings.append("Removed fragment from Handle URI")
    if "?" in stripped and has_explicit_handle_prefix:
        stripped = stripped.split("?", 1)[0]
        warnings.append("Removed query string from Handle URI")

    if _DOI_IN_HANDLE_RE.match(stripped) and not has_explicit_handle_prefix:
        return NormalizedIdentifier(
            kind=IdentifierKind.HANDLE,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            warnings=("Bare 10.x identifier looks like a DOI; use normalize_doi() or explicit hdl: prefix",),
            error="Bare DOI namespace rejected by normalize_handle()",
        )

    if not _HANDLE_CORE_RE.match(stripped):
        return NormalizedIdentifier(
            kind=IdentifierKind.HANDLE,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            warnings=tuple(warnings),
            error="Invalid Handle syntax: expected '<numeric_prefix>/<non-empty suffix>'",
        )

    return NormalizedIdentifier(
        kind=IdentifierKind.HANDLE,
        original=original,
        normalized=stripped,
        canonical_uri=f"https://hdl.handle.net/{stripped}",
        syntax_valid=True,
        bibliographically_verified=False,
        warnings=tuple(warnings),
    )


def _valid_isbn10(digits: str) -> bool:
    if len(digits) != 10:
        return False
    if not digits[:9].isdigit() or not (digits[9].isdigit() or digits[9] == "X"):
        return False
    total = 0
    for idx, ch in enumerate(digits):
        val = 10 if ch == "X" else int(ch)
        total += (10 - idx) * val
    return total % 11 == 0


def _valid_isbn13(digits: str) -> bool:
    if len(digits) != 13 or not digits.isdigit():
        return False
    if not (digits.startswith("978") or digits.startswith("979")):
        return False
    total = sum((1 if idx % 2 == 0 else 3) * int(ch) for idx, ch in enumerate(digits))
    return total % 10 == 0


def normalize_isbn(raw: str) -> NormalizedIdentifier:
    """Validate and normalize ISBN-10 or ISBN-13 strictly separately (no silent conversion)."""
    original = raw if isinstance(raw, str) else str(raw)
    cleaned = _ISBN_PREFIX_RE.sub("", original.strip())
    compact = re.sub(r"[\s-]+", "", cleaned).upper()

    if len(compact) == 10:
        valid = _valid_isbn10(compact)
        return NormalizedIdentifier(
            kind=IdentifierKind.ISBN10,
            original=original,
            normalized=compact if valid else None,
            canonical_uri=f"urn:isbn:{compact}" if valid else None,
            syntax_valid=valid,
            bibliographically_verified=False,
            error=None if valid else "Invalid ISBN-10 checksum or characters",
        )

    if len(compact) == 13:
        valid = _valid_isbn13(compact)
        return NormalizedIdentifier(
            kind=IdentifierKind.ISBN13,
            original=original,
            normalized=compact if valid else None,
            canonical_uri=f"urn:isbn:{compact}" if valid else None,
            syntax_valid=valid,
            bibliographically_verified=False,
            error=None if valid else "Invalid ISBN-13 prefix or checksum",
        )

    return NormalizedIdentifier(
        kind=IdentifierKind.ISBN13,
        original=original,
        normalized=None,
        canonical_uri=None,
        syntax_valid=False,
        bibliographically_verified=False,
        error="Invalid ISBN length: expected 10 or 13 digits",
    )


def normalize_urn(raw: str) -> NormalizedIdentifier:
    """Validate and normalize an RFC 8141 URN (`urn:<NID>:<NSS>`)."""
    original = raw if isinstance(raw, str) else str(raw)
    cleaned = unicodedata.normalize("NFC", original).strip()
    m = _URN_RE.match(cleaned)
    if not m:
        return NormalizedIdentifier(
            kind=IdentifierKind.URN,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="Invalid URN syntax: expected 'urn:<NID>:<NSS>'",
        )
    nid = m.group(1).lower()
    nss = m.group(2)
    normalized = f"urn:{nid}:{nss}"
    warnings = ("URN uses 'doi' namespace; consider normalize_doi() for DOI normalization",) if nid == "doi" else ()
    return NormalizedIdentifier(
        kind=IdentifierKind.URN,
        original=original,
        normalized=normalized,
        canonical_uri=normalized,
        syntax_valid=True,
        bibliographically_verified=False,
        warnings=warnings,
    )


def _is_tracking_param(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_PARAM_EXACT


def normalize_url(raw: str) -> NormalizedIdentifier:
    """Normalize HTTP/HTTPS URLs by removing tracking parameters while keeping meaningful queries."""
    original = raw if isinstance(raw, str) else str(raw)
    cleaned = unicodedata.normalize("NFC", original).strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return NormalizedIdentifier(
            kind=IdentifierKind.URL,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="URL is empty or contains whitespace/control characters",
        )

    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        return NormalizedIdentifier(
            kind=IdentifierKind.URL,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error=f"Malformed URL: {exc}",
        )

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return NormalizedIdentifier(
            kind=IdentifierKind.URL,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="URL must use http or https with a valid hostname",
        )

    try:
        port = parts.port
    except ValueError:
        return NormalizedIdentifier(
            kind=IdentifierKind.URL,
            original=original,
            normalized=None,
            canonical_uri=None,
            syntax_valid=False,
            bibliographically_verified=False,
            error="URL contains an invalid port",
        )

    host = parts.hostname.lower()
    netloc = f"{host}:{port}" if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ) else host
    if parts.username is not None:
        auth = parts.username if parts.password is None else f"{parts.username}:{parts.password}"
        netloc = f"{auth}@{netloc}"

    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    new_query = urlencode(kept_params, doseq=True)
    normalized = urlunsplit((scheme, netloc, parts.path, new_query, ""))

    warnings = ("Removed URL fragment",) if parts.fragment else ()
    return NormalizedIdentifier(
        kind=IdentifierKind.URL,
        original=original,
        normalized=normalized,
        canonical_uri=normalized,
        syntax_valid=True,
        bibliographically_verified=False,
        warnings=warnings,
    )


def identifiers_match_exact(a: NormalizedIdentifier, b: NormalizedIdentifier) -> bool:
    """Return True only when two identifiers share the exact same IdentifierKind and normalized value."""
    if not (a.syntax_valid and b.syntax_valid):
        return False
    if a.kind != b.kind:
        return False
    return a.normalized is not None and a.normalized == b.normalized


def can_auto_merge_works(*, relation: str) -> bool:
    """Conservatively block automatic merging of editions, translations, preprints, or reviews."""
    cleaned = relation.strip().lower()
    if cleaned in _NON_MERGEABLE_RELATIONS:
        return False
    return cleaned == "exact_same_manifestation"


def normalize_multilingual_title(title: str) -> tuple[str, str]:
    """Return (original_preserved, NFC-whitespace-normalized_title) preserving Baltic/Russian/Turkish diacritics."""
    normalized = unicodedata.normalize("NFC", " ".join(title.split()))
    return (title, normalized)


def normalized_doi_lower(raw: str | None) -> str:
    """Return the lowercase normalized DOI, or an empty string when the input is missing or invalid."""
    if not raw:
        return ""
    return (normalize_doi(str(raw)).normalized or "").lower()
