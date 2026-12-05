# Contributing

Thank you for your interest in **Academic Research Pipeline**, a personal qualitative and comparative literature-curation research toolkit.

## Core Contribution Principles

1. **Offline-first & network-disabled defaults:** Keep `HttpPolicy.allow_live_network = False` and `StdlibHttpsTransport.allow_live_network = False` by default. All tests must pass offline with sockets blocked.
2. **Preserve epistemic & provenance boundaries:**
   - Never auto-promote `Evidence_Depth` from metadata or Open Access URLs alone.
   - Never auto-merge conflicting DOI/ISBN or title-only records; preserve conflict flags for manual review.
   - Never mutate Zotero SQLite databases directly.
3. **Strict privacy & copyright hygiene:**
   - Never commit `.env` files, personal Zotero RIS exports, full-text article PDFs, unpublished thesis drafts, supervisor notes, personal emails, or real cloud-sync folder/document identifiers.
   - Keep `tests/fixtures/` strictly synthetic and public-safe (`tests/test_publication_privacy.py` must continue to pass cleanly).

## Running Checks Before Opening a Pull Request

```bash
python -m compileall -q academic_pipeline live_acceptance tests
python -B -m unittest discover -s tests -t . -v
```

Please also verify that `Gitleaks`, `Bandit` (`-ll` Medium/High), and `pip-audit` pass with zero unexpected findings.
