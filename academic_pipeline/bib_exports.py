"""Portable Zotero-compatible RIS and BibTeX exporters preserving conflicts and privacy."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Mapping, Sequence

from academic_pipeline.schema_v2 import FieldSentinel

_SENTINELS = {s.value for s in FieldSentinel}

_RIS_TY_FROM_PUB = {
    "Journal Article": "JOUR",
    "Book": "BOOK",
    "Book Chapter": "CHAP",
    "PhD Thesis": "THES",
    "Master's Thesis": "THES",
    "Think Tank Report": "RPRT",
    "Policy Paper": "RPRT",
    "Official Report": "RPRT",
    "Working Paper": "RPRT",
    "Electronic Resource": "ELEC",
    "Conference Paper": "CONF",
}


def _safe_str(val: Any) -> str:
    txt = str(val or "").strip()
    return "" if txt.lower() in _SENTINELS else txt


def _split_pages(pages_str: str) -> tuple[str, str]:
    if not pages_str:
        return "", ""
    m = re.match(r"^\s*([A-Za-z0-9]+)\s*[-–]\s*([A-Za-z0-9]+)\s*$", pages_str)
    if m:
        return m.group(1), m.group(2)
    return pages_str.strip(), ""


def _parse_authors(rec: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return (authors, editors) preserving multiple entries cleanly."""
    try:
        arr = json.loads(str(rec.get("Authors_List_JSON") or "[]"))
    except json.JSONDecodeError:
        arr = []
    if not arr and str(rec.get("Authors") or "").strip():
        arr = [p.strip() for p in str(rec["Authors"]).split(";") if p.strip()]
    authors: list[str] = []
    editors: list[str] = []
    for entry in arr:
        e_str = str(entry).strip()
        if not e_str:
            continue
        if "(ed.)" in e_str.lower() or "(eds.)" in e_str.lower():
            cleaned = re.sub(r"\s*\(eds?\.\)\s*", "", e_str, flags=re.IGNORECASE).strip()
            if cleaned:
                editors.append(cleaned)
        else:
            authors.append(e_str)
    return authors, editors


def _conflict_note_text(rec: Mapping[str, Any]) -> str:
    cid = str(rec.get("Canonical_ID") or rec.get("Record_ID") or "")
    depth = str(rec.get("Evidence_Depth") or "metadata_only")
    readiness = str(rec.get("Citation_Readiness") or "metadata_review_required")
    conflict_status = str(rec.get("Metadata_Conflict_Status") or "none_detected")
    parts = [f"Canonical_ID={cid}", f"Evidence_Depth={depth}", f"Citation_Readiness={readiness}"]
    if conflict_status != "none_detected":
        parts.append(f"UNRESOLVED_CONFLICT={conflict_status}")
    year_note = _safe_str(rec.get("Year_Note"))
    if year_note:
        parts.append(f"Year_Note={year_note}")
    return " | ".join(parts)


def render_ris(records: Sequence[Mapping[str, Any]], *, include_conflict_notes: bool = True) -> str:
    """Export records to portable UTF-8 RIS without Zotero item keys or private attachment paths."""
    blocks: list[str] = []
    for rec in records:
        pub_type = str(rec.get("Publication_Type") or "")
        ris_ty = _RIS_TY_FROM_PUB.get(pub_type, "GEN")
        lines = [f"TY  - {ris_ty}"]

        authors, editors = _parse_authors(rec)
        for au in authors:
            lines.append(f"AU  - {au}")
        for ed in editors:
            lines.append(f"ED  - {ed}")

        title = _safe_str(rec.get("Title"))
        if title:
            lines.append(f"TI  - {title}")

        venue = _safe_str(rec.get("Journal_Title")) or _safe_str(rec.get("Book_or_Container_Title")) or _safe_str(rec.get("Journal_or_Publisher"))
        if venue:
            lines.append(f"T2  - {venue}")

        pub = _safe_str(rec.get("Publisher"))
        if pub:
            lines.append(f"PB  - {pub}")

        year = _safe_str(rec.get("Canonical_Year"))
        if year:
            lines.append(f"PY  - {year}")

        vol = _safe_str(rec.get("Volume"))
        if vol:
            lines.append(f"VL  - {vol}")
        iss = _safe_str(rec.get("Issue"))
        if iss:
            lines.append(f"IS  - {iss}")
        sp, ep = _split_pages(_safe_str(rec.get("Pages")))
        if sp:
            lines.append(f"SP  - {sp}")
        if ep:
            lines.append(f"EP  - {ep}")

        doi = _safe_str(rec.get("DOI"))
        if doi:
            lines.append(f"DO  - {doi}")
        isbn = _safe_str(rec.get("ISBN"))
        if isbn:
            lines.append(f"SN  - {isbn}")
        try:
            add_ids = json.loads(str(rec.get("Additional_Identifiers_JSON") or "[]"))
        except json.JSONDecodeError:
            add_ids = []
        for aid in add_ids:
            if isinstance(aid, str) and aid.startswith("ISSN:"):
                lines.append(f"SN  - {aid.split(':', 1)[1]}")

        url = _safe_str(rec.get("Original_URL"))
        if url and (url.startswith("http://") or url.startswith("https://")):
            lines.append(f"UR  - {url}")

        lang = _safe_str(rec.get("Publication_Language")) or _safe_str(rec.get("ISO_Language"))
        if lang:
            lines.append(f"LA  - {lang}")

        try:
            kws = json.loads(str(rec.get("Keywords_Tags_JSON") or "[]"))
        except json.JSONDecodeError:
            kws = []
        for kw in kws:
            if str(kw).strip():
                lines.append(f"KW  - {str(kw).strip()}")

        abstract = str(rec.get("Abstract_or_Description") or "").strip()
        if abstract and abstract.lower() not in _SENTINELS:
            lines.append(f"AB  - {abstract}")

        if include_conflict_notes:
            lines.append(f"N1  - {_conflict_note_text(rec)}")

        # Deliberately omit ID (never fabricate Zotero keys) and L1..L4 (never expose local attachment paths)
        lines.append("ER  - ")
        blocks.append("\n".join(lines))

    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _escape_bibtex_value(text: str) -> str:
    """Escape LaTeX special chars while keeping Unicode multilingual diacritics intact."""
    escaped = text.replace("\\", "\\textbackslash{}")
    for ch, repl in (("&", r"\&"), ("%", r"\%"), ("$", r"\$"), ("#", r"\#"), ("_", r"\_")):
        escaped = escaped.replace(ch, repl)
    return escaped


def _bibtex_key(rec: Mapping[str, Any], used_keys: set[str]) -> str:
    authors, editors = _parse_authors(rec)
    first = (authors or editors or ["anon"])[0]
    first_word = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", first.split(",")[0].split()[0]).encode("ascii", "ignore").decode("ascii").lower()) or "anon"
    year = re.sub(r"[^0-9]", "", _safe_str(rec.get("Canonical_Year"))) or "nd"
    cid = re.sub(r"[^a-z0-9]", "", str(rec.get("Canonical_ID") or rec.get("Record_ID") or "rec").lower())
    base = f"{first_word}{year}_{cid}"
    key = base
    suffix = 1
    while key in used_keys:
        suffix += 1
        key = f"{base}_{suffix}"
    used_keys.add(key)
    return key


def render_bibtex(records: Sequence[Mapping[str, Any]]) -> str:
    """Export records to portable UTF-8 BibTeX without local file paths or fabricated keys."""
    entries: list[str] = []
    used_keys: set[str] = set()

    for rec in records:
        pub_type = str(rec.get("Publication_Type") or "")
        if pub_type == "Journal Article":
            btype = "article"
        elif pub_type == "Book":
            btype = "book"
        elif pub_type == "Book Chapter":
            btype = "incollection"
        elif pub_type == "PhD Thesis":
            btype = "phdthesis"
        elif pub_type == "Master's Thesis":
            btype = "mastersthesis"
        elif pub_type in {"Think Tank Report", "Policy Paper", "Official Report", "Working Paper"}:
            btype = "techreport"
        else:
            btype = "misc"

        citekey = _bibtex_key(rec, used_keys)
        fields: list[tuple[str, str]] = []
        authors, editors = _parse_authors(rec)
        if authors:
            fields.append(("author", " and ".join(_escape_bibtex_value(a) for a in authors)))
        if editors:
            fields.append(("editor", " and ".join(_escape_bibtex_value(e) for e in editors)))

        title = _safe_str(rec.get("Title"))
        if title:
            fields.append(("title", _escape_bibtex_value(title)))

        year = _safe_str(rec.get("Canonical_Year"))
        if year:
            fields.append(("year", year))

        jtitle = _safe_str(rec.get("Journal_Title"))
        bcontainer = _safe_str(rec.get("Book_or_Container_Title"))
        pub = _safe_str(rec.get("Publisher"))
        if btype == "article" and jtitle:
            fields.append(("journal", _escape_bibtex_value(jtitle)))
        elif btype == "incollection" and bcontainer:
            fields.append(("booktitle", _escape_bibtex_value(bcontainer)))
        if pub:
            key_name = "institution" if btype == "techreport" else ("school" if btype in {"phdthesis", "mastersthesis"} else "publisher")
            fields.append((key_name, _escape_bibtex_value(pub)))

        vol = _safe_str(rec.get("Volume"))
        iss = _safe_str(rec.get("Issue"))
        pages = _safe_str(rec.get("Pages"))
        doi = _safe_str(rec.get("DOI"))
        isbn = _safe_str(rec.get("ISBN"))
        url = _safe_str(rec.get("Original_URL"))
        if vol:
            fields.append(("volume", _escape_bibtex_value(vol)))
        if iss:
            fields.append(("number", _escape_bibtex_value(iss)))
        if pages:
            fields.append(("pages", _escape_bibtex_value(pages.replace("-", "--"))))
        if doi:
            fields.append(("doi", _escape_bibtex_value(doi)))
        if isbn:
            fields.append(("isbn", _escape_bibtex_value(isbn)))
        if url and (url.startswith("http://") or url.startswith("https://")):
            fields.append(("url", _escape_bibtex_value(url)))

        fields.append(("note", _escape_bibtex_value(_conflict_note_text(rec))))

        body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields)
        entries.append(f"@{btype}{{{citekey},\n{body}\n}}")

    return "\n\n".join(entries) + ("\n" if entries else "")


def filter_new_zotero_sources(
    consolidated_records: Sequence[Mapping[str, Any]],
    manual_dup_groups: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Select ONLY consolidated sources absent from existing Zotero RIS and not quarantined by duplicate review."""
    quarantined_source_ids: set[str] = set()
    for g in manual_dup_groups:
        for mid in g.get("member_ids", []):
            quarantined_source_ids.add(str(mid))

    new_records: list[dict[str, Any]] = []
    quarantined_canonical_ids: list[str] = []

    for rec in consolidated_records:
        try:
            origins = set(json.loads(str(rec.get("Source_Origins_JSON") or "[]")))
        except json.JSONDecodeError:
            origins = set()
        if "zotero_ris_export" in origins:
            continue

        try:
            contrib = {str(x) for x in json.loads(str(rec.get("Contributing_Record_IDs_JSON") or "[]"))}
        except json.JSONDecodeError:
            contrib = set()
        if contrib & quarantined_source_ids:
            quarantined_canonical_ids.append(str(rec["Canonical_ID"]))
            continue

        new_records.append(dict(rec))

    return new_records, sorted(quarantined_canonical_ids)


def filter_citation_ready_records(consolidated_records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return ONLY records explicitly confirmed as citation-ready or manually approved."""
    return [
        dict(r)
        for r in consolidated_records
        if str(r.get("Citation_Readiness")) in {"ready_for_specific_supported_claim", "manually_approved"}
    ]


def build_citation_readiness_report_markdown(consolidated_records: Sequence[Mapping[str, Any]]) -> str:
    """Report citation readiness transparently; emit explicit zero notice when none are approved."""
    ready = filter_citation_ready_records(consolidated_records)
    counts: dict[str, int] = {}
    for r in consolidated_records:
        st = str(r.get("Citation_Readiness") or "unknown")
        counts[st] = counts.get(st, 0) + 1

    lines = [
        "# Atıf Hazırlığı Durum Raporu (Citation Readiness Report)",
        "",
        f"- **Toplam Kanonik Yayın:** **{len(consolidated_records)}**",
        f"- **Doğrudan Tezde Kesin İddia İçin Atfa Hazır / Onaylı Yayın Sayısı:** **{len(ready)}**",
        "",
        "## Güncel Dağılım",
    ]
    for k, v in sorted(counts.items()):
        lines.append(f"- `{k}`: **{v}**")

    if not ready:
        lines.extend(
            [
                "",
                "## Resmi Uyarı: Sıfır Onaylı Atıf Kaynağı",
                "",
                "Henüz hiçbir çalışma kullanıcı tarafından tam metin üzerinden iddia bazlı doğrulanıp onaylanmadığı için **onaylı atıf dışa aktarımı bilerek 0 kayıt** olarak raporlanmıştır.",
                "",
                "- Birincil öncelikli çalışma öğeleri dahi açık kullanıcı onayı ve destekleyici sayfa/alıntı kanıtı girilene kadar `partial_text_supported` konumunda tutulmaktadır.",
                "- İleride `Reading_Progress.xlsx` ve `Claim_Evidence_Register.csv` üzerinden kişisel doğrulama girildikten sonra uygun kayıtlar `manually_approved` / `ready_for_specific_supported_claim` olarak yükseltilecektir.",
            ]
        )

    return "\n".join(lines) + "\n"
