# Academic Research Pipeline

An offline-first, evidence-aware Python toolkit for managing qualitative and comparative academic literature curation, bibliographic verification, Zotero RIS deduplication and reconciliation, conservative metadata enrichment, and research tracking.

> **Epistemic & Scope Disclaimer:** This toolkit does **not** automatically verify full-text scholarly arguments, replace close reading, write verified thesis prose, mutate live Zotero SQLite databases, or run LLM pipelines (`Mistral` / external LLM integration is **not** implemented). Every analytical claim and citation requires manual inspection of primary and full-text sources by the researcher.

---

## Table of Contents
1. [Project Overview & Research Problem](#1-project-overview--research-problem)
2. [System Architecture](#2-system-architecture)
3. [Academic Source Discovery & Bibliographic Verification](#3-academic-source-discovery--bibliographic-verification)
4. [Persistent Identifier Matching, Deduplication & Conflict Detection](#4-persistent-identifier-matching-deduplication--conflict-detection)
5. [Reversible Enrichment & Evidence-Depth Classification](#5-reversible-enrichment--evidence-depth-classification)
6. [Citation-Readiness Limitations](#6-citation-readiness-limitations)
7. [Zotero Inventory Reconciliation & Selective Sync Prep](#7-zotero-inventory-reconciliation--selective-sync-prep)
8. [Excel Reporting & NotebookLM Preparation](#8-excel-reporting--notebooklm-preparation)
9. [API Cost Controls, Offline-First Design & Privacy Integrity](#9-api-cost-controls-offline-first-design--privacy-integrity)
10. [Installation, Configuration & Safe Usage](#10-installation-configuration--safe-usage)
11. [Current Limitations & Non-Goals](#11-current-limitations--non-goals)

---

## 1. Project Overview & Research Problem

Qualitative and comparative social-science researchers frequently combine records across manual spreadsheets, institutional repository exports, Zotero RIS libraries, and open bibliographic indexes (`Crossref`, `OpenAlex`, `OpenAIRE`, `DOAJ`). Without strict provenance controls, typical workflows suffer from:
- **Silent metadata overwrites**, where print vs. online-first years, edited-book vs. monograph labels, or book reviews vs. original books are collapsed.
- **Zotero duplicate explosion**, caused by bulk RIS re-imports or stub entries colliding with richer peer-reviewed records.
- **False epistemic confidence**, where abstract availability or an Open Access PDF link is mistaken for inspected full-text evidence.
- **Spreadsheet formula risks & lost reading notes**, when CSV/Excel exports regenerate over researcher notes or leave leading `=`, `+`, `-`, `@` formulas unescaped.

This project addresses these issues with deterministic, reversible, audit-first Python modules that keep private project datasets completely separated from source control.

---

## 2. System Architecture

```mermaid
flowchart TD
    A["Curated Historical Records & Zotero RIS Exports (runtime_data/, Git-ignored)"] --> B["Schema v2 Migration & Identifier Normalization (schema_v2.py, identifiers.py)"]
    B --> C["Anti-Transitive Deduplication & Conflict Preservation (deduplication.py, consolidation.py)"]
    C --> D["Configurable Priority Scoring & Core Reading Calibration (reading_calibration.py, reading_management.py)"]
    C --> E["Network-Gated Provider Adapters: Crossref / OpenAlex / OpenAIRE / DOAJ (http_client.py, providers/)"]
    E --> F["Bibliographic Verification & Conflict Subclassification (verification.py, bibliographic_workflow.py, bulk_enrichment.py)"]
    F --> G["Conflict Normalization & Conservative Missing-Field Enrichment (phase_a9_3_quality.py, phase_a9_4_finalization.py)"]
    G --> H["Versioned Candidate Exports & Revertible Manifests (atomic_io.py, excel_workbooks.py)"]
    G --> I["Final Offline Zotero Reconciliation & Selective Update Lists (zotero_reconciliation.py, zotero_final_reconciliation.py)"]
    D --> J["Read-Only Reading Tracker Preservation & NotebookLM Prep (reading_management.py, notebooklm_prep.py)"]
```

---

## 3. Academic Source Discovery & Bibliographic Verification

- **Modular Free/Open Provider Adapters** (`academic_pipeline/providers/`):
  - `CrossrefAdapter` (`api.crossref.org`): Extracts structured `published-print`, `published-online`, `issued`, `subtitle`, `edition-number`, `ISSN`, and `update-to` correction/retraction records.
  - `OpenAlexAdapter` (`api.openalex.org`): Reconstructs inverted-index abstracts safely and surfaces `is_retracted` plus Open Access URL signals.
  - `OpenAIREAdapter` (`api.openaire.eu/graph`): Uses `pid=` DOI queries with automatic circuit-breaking on HTTP `400` malformed-identifier responses.
  - `DOAJAdapter` (`doaj.org/api/v4`): Queries Open Access metadata using explicit `bibjson.identifier.id` DOI syntax.
- **Exact Identity Validation** (`verification.py`, `bibliographic_workflow.py`): Rejects ISSN-only collisions or unvalidated first-search hits (`MatchConfidence.NO_MATCH`) unless identifier or strict title+author rules agree.

---

## 4. Persistent Identifier Matching, Deduplication & Conflict Detection

- **Canonical Identifier Hygiene** (`academic_pipeline/identifiers.py`): Normalizes DOIs (including SICI strings and percent-encoded URIs), Handles, URNs, ISBN-10/13 checksums, and tracking-stripped URLs (`utm_*`, `fbclid`, `gclid`).
- **Anti-Transitive Deduplication** (`academic_pipeline/deduplication.py`):
  - Only exact identifier cliques with compatible title, author, publication type, and `VersionType` are grouped as `confirmed_duplicate`.
  - Records sharing a DOI or ISBN across diverging titles, book reviews vs. original books (`VersionType.BOOK_REVIEW`), editions, or years are quarantined as `conflicting_identity` or `related_distinct_publication`.
  - Records sharing only title+author without persistent identifiers are quarantined as `probable_duplicate` or `possible_duplicate_manual_review` — **never** auto-merged.
- **Metadata Conflict Detection & Normalization** (`phase_a9_3_quality.py`, `bibliographic_workflow.py`): Separates stylistic variants (`Category A` comparison-only normalizations) from substantive year, edition, type, title, or publisher disagreements (`Category C` manual review).

---

## 5. Reversible Enrichment & Evidence-Depth Classification

- **Conservative Multi-Provider Enrichment** (`phase_a9_4_finalization.py`):
  - Applies **only** missing-field updates for `Volume`, `Issue`, and `Pages` when `Audit_Status == "adequately_supported"`, `Match_Confidence == "exact_doi"`, at least two independent providers agree identically on the non-null value, no blocking conflicts exist on the record, HTML entities/pipe-separated strings are absent, and the field matches publication-type semantics (`Volume`/`Issue` strictly on serials; page ranges/elocators on articles or book chapters).
  - Never downgrades specific publication types (`PhD Thesis`, `Master's Thesis`, `Journal Article`) to generic labels like `"publication"`.
  - Exports an accompanying `Applied_Metadata_Change_Manifest_*.json` supporting deterministic `rollback_versioned_library()` verification back to historical values.
- **Strict `Evidence_Depth` Separation** (`evidence.py`): Tracks `metadata_only`, `abstract_inspected`, `partial_text_inspected`, `full_text_inspected`, and `evidence_unknown`. Open Access PDF links or metadata confirmation **never** advance `Evidence_Depth`.

---

## 6. Citation-Readiness Limitations

- `Citation_Readiness` (`citation_readiness.py`) requires explicit evidence depth and zero unresolved retraction/correction/identity flags.
- High relevance priority scores or manual researcher reading notes **never** auto-upgrade `Citation_Readiness` to ready/approved status.
- Any retraction or correction notice automatically holds records at `metadata_review_required`.

---

## 7. Zotero Inventory Reconciliation & Selective Sync Prep

- **Read-Only RIS Parsing** (`zotero_ris.py`): Parses UTF-8/BOM RIS inventories including multiline continuations, captures truncated blocks for inspection, strips raw Zotero keys/local `L1` attachment paths in exports, and renders deterministic UTF-8 RIS and BibTeX outputs (`bib_exports.py`).
- **Two-Stage Reconciliation** (`zotero_reconciliation.py`, `zotero_final_reconciliation.py`):
  - Reconciles updated Zotero RIS snapshots against curated canonical records without touching Zotero's SQLite database.
  - Flags confirmed DOI duplicates (e.g., stub `ELEC` vs. complete `JOUR`) with manual Desktop merge instructions while holding title-only pairs separate (`DO_NOT_AUTO_MERGE`).
  - Classifies approved library improvements against current Zotero items into `already_synchronized`, `supported_missing_field_update`, `conflicting_existing_value`, `ambiguous_record_match`, and `manual_approval_deferred`.

---

## 8. Excel Reporting & NotebookLM Preparation

- **Formula-Safe Excel Workbooks & CSV** (`excel_workbooks.py`, `phase_a9_2_workbooks.py`, `phase_a9_4_outputs.py`): Neutralizes leading `=`, `+`, `-`, `@`, tab, and carriage-return characters to prevent formula injection while generating structured `.xlsx` approval workbooks, reading queues, and trackers.
- **Non-Destructive Reading Progress Preservation** (`reading_management.py`): Reads researcher edits from prior tracker workbooks strictly read-only, archives notes when items leave the core reading subset (`Archived Reading History`), and surfaces conflicting workbook edits (`Tracker Conflict Review`).
- **NotebookLM Preparation** (`notebooklm_prep.py`): Generates configurable thematic manifests and epistemic-tagged Markdown prompt templates (`[Kaynak Beyanı]`, `[Yazar Argümanı]`, `[Model Yorumu]`). Never uploads files automatically to NotebookLM.

---

## 9. API Cost Controls, Offline-First Design & Privacy Integrity

- **Offline-First & Default-Disabled Network** (`http_client.py`, `stdlib_https_transport.py`): Both `HttpPolicy.allow_live_network` and `StdlibHttpsTransport.allow_live_network` default to `False`. Raising `LiveNetworkDisabledError` prevents unintended network traffic; offline tests enforce `_BlockedSocket`.
- **Hard Session & Per-Provider Budgets**: Bounded retry/backoff, allowed-host allowlisting, secret/email redaction in logs (`[REDACTED_EMAIL]`), response byte limits, and zero-cost tracking (only free open scholarly APIs are implemented).
- **Atomic Exports & Baseline Integrity** (`atomic_io.py`, `backup_integrity.py`, `paths.py`): Uses exclusive staging + `fsync` + SHA-256 verification + `os.link` atomic publication (fail-closed if target exists) plus symlink/junction rejection and SHA-256 baseline verification.
- **Strict Git Exclusion**: `.gitignore` blocks `.env`, `.venv/`, `runtime_data/`, `.ris`, `.bib`, `.xlsx`, `.csv`, `.pdf`, `.sqlite`, and private logs.

---

## 10. Installation, Configuration & Safe Usage

### Requirements
- **Python:** Configured for `>=3.12` (`.github/workflows/ci.yml` targets Python `3.12` and `3.13` on Ubuntu and Windows; local development tests validated offline on `Python 3.15`).
- **Pinned Dependencies:** Pure-Python `openpyxl==3.1.5` and `et-xmlfile==2.0.0` (`requirements-core.txt`).

### Isolated Setup
```bash
python -m venv .venv
# Activate your virtual environment, then install pinned dependencies only:
python -m pip install --no-deps -r requirements-core.txt
python -m pip check
```

### Offline Verification
```bash
python -m compileall -q academic_pipeline live_acceptance tests
python -B -m unittest discover -s tests -t . -v
```

### Safe Example Configuration
Copy `config/pipeline.example.json`, `config/research_profile.example.json`, and `.env.example` locally when customizing a research project. Keep `allow_live_network: false` until an explicit bounded verification run is approved, and store all private `.ris`/`.xlsx`/`.json` inputs inside Git-ignored `runtime_data/`.

```python
from pathlib import Path
from academic_pipeline.paths import SafePathManager
from academic_pipeline.zotero_reconciliation import reconcile_updated_zotero_inventory

pm = SafePathManager(
    allowed_write_roots=[Path("runtime_data/exports")],
    readonly_roots=[Path("runtime_data")],
)
# Inspect Zotero RIS inventory safely offline without modifying Zotero:
# reconcile_updated_zotero_inventory(...)
```

---

## 11. Current Limitations & Non-Goals

- **No Automated Full-Text Verification:** Cannot read copyrighted publisher PDFs or independently verify qualitative scholarly claims.
- **No Automatic Zotero Writing:** Does not write to Zotero SQLite or execute automatic RIS re-imports / merges.
- **No LLM / Mistral Integration:** Zero LLM SDKs or runtime LLM API calls are implemented or bundled (`google-genai`, `mistralai`, etc. are not installed).
- **No Production Server Deployment:** Designed strictly as a local/CI CLI and Python research toolkit, not a multi-tenant web service.
- **CI Runner Execution Status:** `.github/workflows/ci.yml` is validated offline locally; GitHub-hosted runs on `ubuntu-latest`/`windows-latest` will execute once connected to a remote repository and immutable action commit SHAs are pinned.
