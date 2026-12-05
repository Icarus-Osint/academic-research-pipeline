# Academic Research Pipeline

[![Offline Verification CI](https://github.com/Icarus-Osint/academic-research-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/Icarus-Osint/academic-research-pipeline/actions/workflows/ci.yml)
[![Security CI](https://github.com/Icarus-Osint/academic-research-pipeline/actions/workflows/security.yml/badge.svg)](https://github.com/Icarus-Osint/academic-research-pipeline/actions/workflows/security.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

An offline-first, evidence-aware Python research automation toolkit for qualitative and comparative academic literature curation, bibliographic verification, Zotero RIS deduplication and reconciliation, conservative metadata enrichment, and structured reading tracking.

> **Epistemic & Scope Disclaimer:** Built as a personal academic research support project, this toolkit does **not** automatically verify full-text scholarly arguments, replace close reading, write verified thesis prose, mutate live Zotero SQLite databases, or run LLM pipelines (`Mistral` / external LLM integration is **not** implemented). Every analytical claim and citation requires manual inspection of primary and full-text sources by the researcher.

---

## Table of Contents
1. [Project Overview, Objectives & Practical Use Cases](#1-project-overview-objectives--practical-use-cases)
2. [System Architecture & Technology Stack](#2-system-architecture--technology-stack)
3. [Academic Source Discovery & Bibliographic Verification](#3-academic-source-discovery--bibliographic-verification)
4. [Persistent Identifier Matching, Deduplication & Conflict Detection](#4-persistent-identifier-matching-deduplication--conflict-detection)
5. [Reversible Enrichment & Evidence-Depth Classification](#5-reversible-enrichment--evidence-depth-classification)
6. [Citation-Readiness Limitations](#6-citation-readiness-limitations)
7. [Zotero Inventory Reconciliation & Selective Sync Prep](#7-zotero-inventory-reconciliation--selective-sync-prep)
8. [Excel Reporting & NotebookLM Preparation](#8-excel-reporting--notebooklm-preparation)
9. [API Cost Controls, Security CI & Privacy Integrity](#9-api-cost-controls-security-ci--privacy-integrity)
10. [Installation, Configuration & Synthetic Usage](#10-installation-configuration--synthetic-usage)
11. [Current Limitations & Non-Goals](#11-current-limitations--non-goals)
12. [License, Third-Party Rights & Responsible Use](#12-license-third-party-rights--responsible-use)
13. [Author, Maintainer & Citation](#13-author-maintainer--citation)

---

## 1. Project Overview, Objectives & Practical Use Cases

Qualitative and comparative social-science researchers frequently combine records across manual spreadsheets, institutional repository exports, Zotero RIS libraries, and open bibliographic indexes (`Crossref`, `OpenAlex`, `OpenAIRE`, `DOAJ`). Without strict provenance controls, typical workflows suffer from:
- **Silent metadata overwrites**, where print vs. online-first years, edited-book vs. monograph labels, or book reviews vs. original books are collapsed.
- **Zotero duplicate explosion**, caused by bulk RIS re-imports or stub entries colliding with richer peer-reviewed records.
- **False epistemic confidence**, where abstract availability or an Open Access PDF link is mistaken for inspected full-text evidence.
- **Spreadsheet formula risks & lost reading notes**, when CSV/Excel exports regenerate over researcher notes or leave leading `=`, `+`, `-`, `@` formulas unescaped.

This project addresses these issues with deterministic, reversible, audit-first Python modules that keep private project datasets completely separated from source control. Practical use cases include periodic candidate triage for thesis literature reviews, reproducible Excel reading-queue generation with note preservation, and non-destructive Zotero RIS duplicate detection.

---

## 2. System Architecture & Technology Stack

```mermaid
flowchart TD
    S["Synced Cloud Folder (<SYNC_SOURCE_DIR>)"] -->|Read-Only Validated Copy| B0["Drive Bridge & SHA-256 Ledger (drive_bridge.py)"]
    B0 --> I0["Local Candidate Inbox (runtime_data/inbox/, Git-ignored)"]
    I0 --> W0["Controlled Weekly Runner & Budget Ledger (weekly_runner.py)"]
    A["Curated Historical Records & Zotero RIS Exports (runtime_data/, Git-ignored)"] --> B["Schema v2 Migration & Identifier Normalization (schema_v2.py, identifiers.py)"]
    B --> C["Anti-Transitive Deduplication & Conflict Preservation (deduplication.py, consolidation.py)"]
    W0 --> C
    C --> D["Configurable Priority Scoring & Core Reading Calibration (reading_calibration.py, reading_management.py)"]
    C --> E["Network-Gated Provider Adapters: Crossref / OpenAlex / OpenAIRE / DOAJ (http_client.py, providers/)"]
    W0 --> E
    E --> F["Bibliographic Verification & Conflict Subclassification (verification.py, bibliographic_workflow.py, bulk_enrichment.py)"]
    F --> G["Conflict Normalization & Conservative Missing-Field Enrichment (phase_a9_3_quality.py, phase_a9_4_finalization.py)"]
    G --> H["Versioned Candidate Exports & Revertible Manifests (atomic_io.py, excel_workbooks.py)"]
    W0 --> H
    G --> I["Final Offline Zotero Reconciliation & Selective Update Lists (zotero_reconciliation.py, zotero_final_reconciliation.py)"]
    D --> J["Read-Only Reading Tracker Preservation & NotebookLM Prep (reading_management.py, notebooklm_prep.py)"]
```

### Technology Stack & Repository Structure

| Component | Details |
|---|---|
| Language & Runtime | Python `>=3.12` (CI tested on `3.12` and `3.13`; local dev validated on `3.15`) |
| Pinned Dependencies (`requirements-core.txt`) | `openpyxl==3.1.5`, `et-xmlfile==2.0.0` (stdlib HTTP/HTTPS transport, zero LLM SDKs) |
| Open Scholarly APIs (Network-Gated) | `Crossref`, `OpenAlex`, `OpenAIRE`, `DOAJ` (`allow_live_network=False` by default) |
| Regression & Security CI | `unittest` (`92` offline socket-blocked tests), `Gitleaks 8.30.1`, `Bandit 1.9.4`, `pip-audit 2.10.1` |

```text
academic-research-pipeline/
├── .github/workflows/
│   ├── ci.yml                     # 4-matrix offline unit, privacy & export tests (Ubuntu/Windows, Py 3.12/3.13)
│   └── security.yml               # Standalone Gitleaks 8.30.1, Bandit 1.9.4 & pip-audit 2.10.1
├── .gitignore                     # Default-deny allowlist blocking .ris/.bib/.xlsx/.csv/.pdf/.env/runtime_data
├── CONTRIBUTING.md
├── LICENSE                        # MIT License
├── README.md
├── SECURITY.md
├── academic_pipeline/             # Core offline-first verification, dedup, workbook & Zotero reconciliation modules
│   └── providers/                 # Network-gated Crossref, OpenAlex, OpenAIRE, DOAJ adapters
├── config/                        # Sanitized JSON configuration schemas & templates (*.example.json)
├── docs/                          # Compatibility, supply-chain, Zotero & weekly operational guides
├── live_acceptance/               # Explicitly bounded live-acceptance runners (network off by default)
├── pyproject.toml
├── requirements-core.txt          # Pinned pure-Python dependencies only
└── tests/
    ├── fixtures/                  # Sanitized synthetic JSON/RIS fixtures only
    └── test_*.py                  # 92 offline unit, privacy & acceptance regression tests
```

---

## 3. Academic Source Discovery & Bibliographic Verification

- **Modular Free/Open Provider Adapters** (`academic_pipeline/providers/`):
  - `CrossrefAdapter` (`api.crossref.org`): Extracts structured `published-print`, `published-online`, `issued`, `subtitle`, `edition-number`, `ISSN`, and `update-to` correction/retraction records.
  - `OpenAlexAdapter` (`api.openalex.org`): Reconstructs inverted-index abstracts safely and surfaces `is_retracted` plus Open Access URL signals.
  - `OpenAIREAdapter` (`api.openaire.eu/graph`): Uses `pid=` DOI queries with automatic circuit-breaking on HTTP `400` malformed-identifier responses.
  - `DOAJAdapter` (`doaj.org/api/v4`): Queries Open Access metadata using explicit `bibjson.identifier.id` DOI syntax.
- **Exact Identity Validation** (`verification.py`, `bibliographic_workflow.py`): Rejects ISSN-only collisions or unvalidated first-search hits (`MatchConfidence.NO_MATCH`) unless identifier or strict title+author rules agree.
- **Controlled Weekly Candidate Discovery & Read-Only Cloud Sync Bridge** (`weekly_runner.py`, `drive_bridge.py`):
  - **External Candidate Ingestion:** Reads `.json`, `.jsonl`, and `.csv` discovery exports matching `config/mistral_inbox_schema.example.json` without executing any Mistral/Gemini LLM API calls; every record enters strictly as `unverified_candidate` / `metadata_review_required`.
  - **Read-Only Cloud Drive Bridge (`drive_bridge.py`):** Optionally monitors one designated local Google Drive for Desktop sync folder (`--drive-source-dir <SYNC_SOURCE_DIR>`) strictly read-only, rejecting symlinks, unsafe filenames, `.md`/temp files (`.tmp`, `.part`, `.crdownload`), connection probes (`_connection_test.json`, `production_data: false`), malformed payloads, and synthetic test DOIs while preventing duplicate imports via persistent SHA-256 tracking (`drive_bridge_state.json`) and atomic file staging. Separate archive folders are **never** automatically ingested.
  - **Persistent Weekly Budgets & Safe Resumption:** Tracks cumulative ISO-week HTTP requests (`weekly_budget_ledger.json`; default caps Crossref `25`, OpenAlex `25`, OpenAIRE `15`, DOAJ `15`, total `80`, `\$0.00` ceiling), commits `processed_candidates.json` only after durable export creation, preserves offline dry runs without blocking later live verification, and routes all additions through manual review workbooks (`Weekly_Metadata_Review_Queue_*.xlsx`).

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

## 9. API Cost Controls, Security CI & Privacy Integrity

- **Offline-First & Default-Disabled Network** (`http_client.py`, `stdlib_https_transport.py`): Both `HttpPolicy.allow_live_network` and `StdlibHttpsTransport.allow_live_network` default to `False`. Raising `LiveNetworkDisabledError` prevents unintended network traffic; offline tests enforce `_BlockedSocket`.
- **Hard Session & Per-Provider Budgets**: Bounded retry/backoff, allowed-host allowlisting, secret/email redaction in logs (`[REDACTED_EMAIL]`), response byte limits, and zero-cost tracking (only free open scholarly APIs are implemented).
- **Atomic Exports & Baseline Integrity** (`atomic_io.py`, `backup_integrity.py`, `paths.py`): Uses exclusive staging + `fsync` + SHA-256 verification + `os.link` atomic publication (fail-closed if target exists) plus symlink/junction rejection and SHA-256 baseline verification.
- **Automated Regression & Security CI:** `.github/workflows/ci.yml` executes `compileall`, `pip check`, all `92` offline unit tests, privacy gates (`test_publication_privacy`), and synthetic export checks across Ubuntu and Windows (`Python 3.12` / `3.13`). `.github/workflows/security.yml` runs SHA-256-verified standalone `Gitleaks 8.30.1` across full Git history and working tree, `Bandit 1.9.4` (Medium/High gate), and `pip-audit 2.10.1`.
- **Strict Git Exclusion**: `.gitignore` blocks `.env`, `.venv/`, `runtime_data/`, `.ris`, `.bib`, `.xlsx`, `.csv`, `.pdf`, `.sqlite`, and private logs.

---

## 10. Installation, Configuration & Synthetic Usage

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

### Offline Verification (92 Tests, Zero Secrets)
```bash
python -m compileall -q academic_pipeline live_acceptance tests
python -B -m unittest discover -s tests -t . -v
```

### Safe Example Configuration & Synthetic Replay
Copy `config/pipeline.example.json`, `config/research_profile.example.json`, `config/weekly_schedule.example.json`, `config/mistral_inbox_schema.example.json`, and `.env.example` locally when customizing a research project. Keep `allow_live_network: false` until an explicit bounded verification run is approved, and store all private `.ris`/`.xlsx`/`.json` inputs inside Git-ignored `runtime_data/`. For scheduled weekly runs on Windows Task Scheduler, see `docs/WEEKLY_OPERATIONAL_GUIDE.md` (`IgnoreNew`, `PT20M` / `900s` timeout, least privilege, and zero credentials in CLI arguments).

```python
import json
from pathlib import Path
from academic_pipeline.paths import SafePathManager
from academic_pipeline.zotero_reconciliation import reconcile_updated_zotero_inventory

pm = SafePathManager(
    allowed_write_roots=[Path("runtime_data/exports")],
    readonly_roots=[Path("runtime_data")],
)
# Inspect bundled synthetic fixtures completely offline:
synthetic = json.loads(Path("tests/fixtures/sanitized_records.json").read_text(encoding="utf-8"))
# reconcile_updated_zotero_inventory(...)
```

CLI weekly dry-run or scheduled entry point:
```bash
python -m academic_pipeline.weekly_runner --config-path config/weekly_schedule.example.json
# Optional read-only sync pre-step (offline unless --allow-live-network is explicitly passed):
# python -m academic_pipeline.weekly_runner --config-path config/weekly_schedule.example.json --drive-source-dir "<SYNC_SOURCE_DIR>"
```

---

## 11. Current Limitations & Non-Goals

- **No Automated Full-Text Verification:** Cannot read copyrighted publisher PDFs or independently verify qualitative scholarly claims.
- **No Automatic Library Promotion or Zotero Writing:** Candidates from weekly runs are queued strictly for manual academic approval and are never auto-promoted into the active library or written to Zotero SQLite.
- **No LLM / Mistral API Integration:** Zero LLM SDKs or runtime LLM API calls are implemented or bundled (`google-genai`, `mistralai`, etc. are not installed); external discovery files are treated as untrusted candidate metadata.
- **Isolated Sync Source Only:** `drive_bridge.py` ingests validated candidate files strictly from the single configured discovery inbox directory; secondary report/archive folders remain uningested unless separate validated schemas are introduced.
- **Offline CI vs. Unattended Runtime Scope:** Unit tests, privacy gates, and GitHub Actions CI run strictly offline against synthetic fixtures (`_BlockedSocket`); unattended scheduled runs require local desktop session availability, active local sync mounting, and explicit live-budget authorization.
- **No Production Server Deployment:** Designed strictly as a local/CI CLI and Python research toolkit, not a multi-tenant web service.

---

## 12. License, Third-Party Rights & Responsible Use

- **License:** Original source code, configuration templates, synthetic fixtures, and documentation in this repository are licensed under the **MIT License** ([`LICENSE`](LICENSE)).
- **Third-Party Content Exclusion:** The MIT License grants **no** rights to copyrighted academic publications, publisher PDFs, external bibliographic databases or API terms (`Crossref`, `OpenAlex`, `OpenAIRE`, `DOAJ`), institutional/Zotero trademarks, or private/unpublished thesis materials (all excluded from this repository).
- **Responsible Use:** Comply with open scholarly API rate limits and terms of service, keep private research libraries excluded in `runtime_data/`, and manually verify every scholarly citation against primary full-text sources.
- **AI-Assisted Development Disclosure:** Portions of module scaffolding, test suites, refactoring phases, and documentation were developed iteratively with AI coding-assistant support under human research specification, privacy auditing, and offline verification.

---

## 13. Author, Maintainer & Citation

- **Author & Maintainer:** **Erdem Dönmezkuş (ICARUS)** — project initiator and maintainer responsible for the qualitative research workflow design, epistemic guardrails, bibliographic verification rules, and ongoing repository stewardship.
- **GitHub:** [https://github.com/Icarus-Osint](https://github.com/Icarus-Osint)
- **LinkedIn:** [https://www.linkedin.com/in/erdem-donmezkus3423a/](https://www.linkedin.com/in/erdem-donmezkus3423a/)
- **Citation:** Structured citation metadata is provided in [`CITATION.cff`](CITATION.cff) (CFF `1.2.0`), accessible via GitHub's **"Cite this repository"** widget. When referencing this toolkit in scholarly work, please cite the software (`v1.0.0`) rather than automated candidate metadata, and note that primary full-text verification remains manual.
