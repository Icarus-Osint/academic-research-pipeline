# Python Compatibility & CI Support Matrix

> **Verification Boundary Notice:** Local offline verification ran inside an isolated virtual environment (`Python 3.15` on Windows 11). Target GitHub-hosted runners (`ubuntu-latest`, `windows-latest` with Python `3.12` and `3.13`) are configured in `.github/workflows/ci.yml` and await upstream execution once pushed to a remote repository.

## 1. Compatibility Matrix (Locally Validated vs. Planned CI Targets)

| Target Platform | Python Version | Status | Verification Scope |
|---|---|---|---|
| **Windows 11 (`win-amd64`)** | **Python 3.15** | **Locally Tested** | `compileall`, `pip check`, full offline `unittest discover`, synthetic fixtures, and privacy gates pass inside isolated `.venv` (`openpyxl==3.1.5`, `et-xmlfile==2.0.0`). |
| **Windows (`windows-latest`)** | **Python 3.12 / 3.13** | **Configured for CI (Pending Remote Run)** | `requires-python = ">=3.12"` in `pyproject.toml`; pure stdlib core plus pinned pure-Python `openpyxl==3.1.5` and `et-xmlfile==2.0.0`. |
| **Ubuntu (`ubuntu-latest`)** | **Python 3.12 / 3.13** | **Configured for CI (Pending Remote Run)** | Platform-independent atomic POSIX/Windows staging in `academic_pipeline/atomic_io.py`; awaits remote Ubuntu runner execution. |

## 2. CI Security & Cost Controls (`.github/workflows/ci.yml`)

- **Least Privilege:** Top-level `permissions: contents: read`, `persist-credentials: false`, zero repository secrets, and zero `pull_request_target` triggers.
- **Zero Live API Usage:** All tests execute offline with `socket.socket` monkeypatched to block network I/O and rely exclusively on synthetic JSON/RIS test fixtures.
- **Pinned Dependencies:** Installs via `python -m pip install --no-deps -r requirements-core.txt` followed by `python -m pip check`.
- **Action Commit SHAs:** Workflow actions are pinned to verified immutable commit SHAs (`actions/checkout@11d5960a326750d5838078e36cf38b85af677262` [v4] and `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065` [v5]).
