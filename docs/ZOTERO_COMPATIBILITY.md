# Zotero Compatibility Specification (Phase A3 Preparation)

This document defines how the `v2.0` schema prepares lossless compatibility with RIS and BibTeX exports without importing Zotero records or leaking private local paths in Phase A3.

## Private Future Input Status

- A private Zotero RIS export is staged locally inside the Git-ignored `runtime_data/` directory for future **Phase A5** ingestion.
- **Zero parsing, merging, deduplication, or Git tracking** of that RIS file occurs in Phase A3.
- Do not embed private local attachment paths (`C:\...` or user directories) in Git-tracked code, config files, tests, or future bibliographic exports (`Local_Attachment_Ref` remains `"unavailable"` or relative anonymized reference keys).

## `v2.0` Field Mapping Readiness for RIS & BibTeX

| Concept | `v2.0` Column(s) | Notes |
|---|---|---|
| Source Provenance | `Source_Origin`, `Zotero_Source_Key`, `Original_Record_Reference` | Tracks `zotero_ris_import` vs `historical_v1_csv_migration` separately |
| Multiple Authors | `Authors`, `Authors_List_JSON` | Preserves semicolon-delimited string and structured JSON array |
| Publication Type | `Publication_Type`, `Version_Type` | Supports `JOUR`, `BOOK`, `CHAP`, `THES`, `RPRT` mappings in Phase A5/A6 |
| Identifiers | `DOI`, `ISBN`, `Handle`, `URN`, `Additional_Identifiers_JSON` | Preserves DOI/ISBN separately without equating editions |
| Container & Publisher | `Journal_Title`, `Book_or_Container_Title`, `Publisher` | Separates journal articles from edited book chapters |
| Volume / Issue / Pages | `Volume`, `Issue`, `Pages`, `Article_Number` | Populated only from verified metadata; sentinels (`not_applicable`/`unavailable`) otherwise |
| Publication Date | `Canonical_Year`, `Year_Note` | Preserves printed vs metadata/re-indexed date differences |
| Abstract & Content | `Abstract_or_Description`, `Evidence_Depth`, `Claim_Provenance` | Prevents unverified AI notes from posing as Zotero abstracts |
| Language & Tags | `ISO_Language`, `Keywords_Tags_JSON` | Accommodates RIS `LA` / `KW` fields cleanly in Phase A5 |
| Attachments | `Local_Attachment_Ref` | Stores sentinel or non-personal key only; never raw local user paths |
