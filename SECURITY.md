# Security Policy

## Supported Scope

Security updates apply to the `main` branch of `Icarus-Osint/academic-research-pipeline`.

This repository provides a local/offline-first Python research pipeline and sanitized synthetic test fixtures. No hosted multi-tenant API or server deployment is operated by this repository.

## Reporting a Vulnerability

Please report suspected security vulnerabilities responsibly through **GitHub Private Vulnerability Reporting** (`Security` -> `Advisories` -> `Report a vulnerability` on this repository).

Please do **not** open public issues for undisclosed security vulnerabilities, and never include personal credentials, private thesis files, Zotero SQLite databases, or copyrighted full-text documents in reports.

Please include:

- Affected file path(s) and module or function name.
- Clear description of the security boundary or invariant affected.
- Minimal offline reproduction steps using synthetic inputs only.

## Security Safeguards in Scope

- Default-disabled outbound networking (`allow_live_network = False`) across `academic_pipeline/http_client.py` and `live_acceptance/stdlib_https_transport.py`.
- Allowed-host allowlisting, response size caps, secret/email log redaction, and HTTP redirect safety checks.
- Path traversal, symlink/junction, and collision-safe atomic export protections (`academic_pipeline/paths.py`, `academic_pipeline/atomic_io.py`).
- CSV/Excel formula-injection neutralization (`academic_pipeline/excel_workbooks.py`).
- Automated secret, SAST, and dependency scanning (`Gitleaks`, `Bandit`, `pip-audit`).

## Non-Goals

- Bypassing publisher paywalls, institutional logins, CAPTCHAs, or anti-bot restrictions.
- Direct SQLite mutation of live Zotero user databases.
