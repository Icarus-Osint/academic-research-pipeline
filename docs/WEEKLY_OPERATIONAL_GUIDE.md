# Weekly Operational Scheduling & Cloud Sync Guide

This guide documents controlled weekly academic candidate ingestion, read-only local cloud-sync bridging, persistent provider budgets, and Windows Task Scheduler integration using generic placeholders (`<REPO_ROOT>`, `<SYNC_SOURCE_DIR>`).

## 1. Architecture & Safety Controls

- **Read-Only Cloud Sync Bridge (`academic_pipeline/drive_bridge.py`):**
  - Reads synchronized top-level `.json`, `.jsonl`, and `.csv` files from a single designated discovery directory (`--drive-source-dir <SYNC_SOURCE_DIR>`) without deleting, renaming, or modifying source files.
  - Rejects symlinks/junctions, unsafe filenames, zero-byte or oversized (`> 5 MiB`) files, Markdown reports (`.md`), partial sync temp files (`.tmp`, `.part`, `.crdownload`), connection probes (`_connection_test*`, `production_data: false`), malformed schemas, and synthetic test DOIs (`10.5555/`, `10.9999/`, `example.org`).
  - Tracks ingested payload SHA-256 digests in `runtime_data/weekly_state/drive_bridge_state.json` after durable `atomic_write_bytes` staging into `runtime_data/inbox/mistral_discovery/`.
  - Fails clearly (exit code `2` + timestamped `Drive_Bridge_Ingestion_Log_*.log`) when `<SYNC_SOURCE_DIR>` is unavailable while preserving previously staged inbox files.
  - Secondary report/archive folders in a synced workspace are **never** automatically ingested.
- **Controlled Weekly Runner (`academic_pipeline/weekly_runner.py`):**
  - Loads the registered active reference library strictly read-only (`runtime_data/active_library_registry.json`), normalizes every incoming record to `Verification_Status="unverified_candidate"`, and deduplicates/flags conflicts via `deduplication.py` and `reading_calibration.py`.
  - Uses single-instance locking (`weekly.lock` with stale recovery), `900`-second wall-clock timeout, durable-output-first ledger commits (`processed_candidates.json`), and offline-does-not-block-live tracking (`verified_live` flag).
  - Writes six timestamped outputs atomically (`Weekly_Academic_Discovery_Report_*.md`, `Weekly_New_Academic_Candidates_*.xlsx`, `Weekly_Bibliographic_Verification_*.xlsx`, `Weekly_Metadata_Review_Queue_*.xlsx`, `Weekly_Provider_Usage_Report_*.json`, `Weekly_Execution_Log_*.log`).
  - Never calls external LLM APIs (Mistral/Gemini) and never auto-promotes candidates to the active library, Zotero, or NotebookLM.

## 2. Weekly API Request Budgets (`config/weekly_schedule.example.json`)

| Provider | Weekly Cap | Guardrail |
|---|---:|---|
| Crossref | 25 | `>= 1.0s` spacing; stop on `401`/`402`/`403`/`429` |
| OpenAlex | 25 | Singleton DOI lookups (`$0` nominal within free tier); immediate stop on non-zero cost or `401`/`402`/`429` |
| OpenAIRE Graph | 15 | `pid=` lookup (`60 req/hr` anonymous cap); stop on `403`/`429` |
| DOAJ | 15 | Exact `bibjson.identifier.id` queries (`>= 1.0s` spacing); stop on `429` |
| **Global Weekly Cap** | **80** | Persisted per ISO week in `weekly_budget_ledger.json`; resets weekly, never on retries/restarts |

Default execution stays offline (`allow_live_network=False`) unless `--allow-live-network` is passed explicitly. Empty inboxes consume `0` HTTP requests and emit a concise `no_change` report.

## 3. Sanitized Windows Task Scheduler Template

Replace `<REPO_ROOT>` and `<SYNC_SOURCE_DIR>` locally when registering; never commit usernames, local paths, Drive IDs, or credentials to Git:

```xml
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Controlled weekly academic candidate ingestion, deduplication, and bounded zero-cost bibliographic verification.</Description>
    <URI>\Academic Research Pipeline — Weekly</URI>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-04T14:00:00+03:00</StartBoundary>
      <Enabled>false</Enabled>
      <ScheduleByWeek>
        <DaysOfWeek>
          <Friday />
        </DaysOfWeek>
        <WeeksInterval>1</WeeksInterval>
      </ScheduleByWeek>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <AllowHardTerminate>true</AllowHardTerminate>
    <ExecutionTimeLimit>PT20M</ExecutionTimeLimit>
    <Enabled>false</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>&lt;REPO_ROOT&gt;\.venv\Scripts\python.exe</Command>
      <Arguments>-m academic_pipeline.weekly_runner --config-path config/weekly_schedule.example.json --drive-source-dir "&lt;SYNC_SOURCE_DIR&gt;"</Arguments>
      <WorkingDirectory>&lt;REPO_ROOT&gt;</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
```

> Add `--allow-live-network` only after local offline dry runs and bounded zero-cost live provider tests pass cleanly. Always review `Weekly_Metadata_Review_Queue_*.xlsx` manually before approving any candidate source.
