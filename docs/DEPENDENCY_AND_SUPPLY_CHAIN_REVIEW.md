# Dependency & Supply-Chain Review (Phase A7)

This project keeps its runtime dependency surface intentionally minimal inside an isolated local `.venv`, separate from global Python and separate from any unrelated news automation environments.

## 1. Installed & Pinned Packages

| Package | Exact Installed Version | Purpose | License | `Requires-Python` | Transitive Dependencies | Source Link |
|---|---|---|---|---|---|---|
| `openpyxl` | `3.1.5` | Multilingual `.xlsx` research workbook generation & non-overwriting `Reading_Progress` parsing | `MIT` | `>=3.8` | `et-xmlfile` | `https://openpyxl.readthedocs.io` |
| `et-xmlfile` | `2.0.0` | Streaming XML support required by `openpyxl` | `MIT` | `>=3.8` | `None` | `https://foss.heptapod.net/openpyxl/et_xmlfile` |
| `pip` *(tooling only)* | `26.2.2` | Local package installation & `pip check` | `MIT` | `>=3.10` | `None` | `https://pip.pypa.io/` |

- **Zero LLM / External SDK Dependencies:** `requirements-core.txt` contains zero references to `google-genai`, `google-auth`, `mistralai`, `beautifulsoup4`, or HTTP client libraries (`urllib.request` is unused offline; HTTP orchestration uses injectable transport interfaces with `allow_live_network=False`).
- **Consistency Check:** `python -m pip check` reports `No broken requirements found.`

## 2. Maintenance & Security Considerations

- **Supported Scope Only:** `openpyxl` parses XML inside `.xlsx` archives; while this pipeline reads only locally created researcher workbooks inside trusted `runtime_data/exports/`, untrusted third-party `.xlsx` files should never be opened without validation (`read_only=True`, `data_only=False` used defensively in `load_reading_progress_files`).
- **Spreadsheet Formula-Injection Hardening:** Both CSV exports (`serialize_csv_rows`) and `.xlsx` cell builders (`_excel_safe`) neutralize leading `=`, `+`, `-`, `@`, tab, and CR triggers with a leading single quote (`'`), while JSON archives stay lossless.
- **No Unfounded "Zero-Vulnerability" Claim:** Passing `pip check` confirms installed dependency-tree consistency **only**. It **does not** prove the absence of CVEs or transitive supply-chain vulnerabilities. No external vulnerability auditing tools (`pip-audit`, etc.) were installed in this phase without explicit approval.
