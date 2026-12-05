"""Publication repository privacy and network-default regression tests (Phase A10 gate)."""

from __future__ import annotations

import re
import socket
import subprocess
import unittest
from pathlib import Path

from academic_pipeline.http_client import HttpPolicy
from academic_pipeline.weekly_runner import WeeklyBudgetPolicy
from live_acceptance.stdlib_https_transport import StdlibHttpsTransport

REPO_ROOT = Path(__file__).resolve().parent.parent
_DOI_RE = re.compile(r"10\.\d{4,9}/[A-Za-z0-9._;()/:+-]+")
_ALLOWED_SYNTHETIC_PREFIXES = ("10.5555/", "10.9999/", "10.1000/", "10.1234/", "10.1/")
_PRIVATE_PATH_RE = re.compile(r"[A-Za-z]:\\{1,4}" + "Users" + r"\\{1,4}|" + "One" + "Drive", re.I)
_SECRET_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|xoxb-[A-Za-z0-9-]{20,}")
_FORBIDDEN_EXTS = (".ris", ".xlsx", ".xls", ".csv", ".pdf", ".docx", ".bib", ".env", ".zip", ".log", ".sqlite")


class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network sockets are disabled during publication privacy tests")


class PublicationPrivacyTests(unittest.TestCase):
    _orig_socket = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_socket = socket.socket
        socket.socket = _BlockedSocket  # type: ignore[assignment]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_socket is not None:
            socket.socket = cls._orig_socket

    def test_tracked_publication_files_have_zero_real_dois_secrets_or_private_paths(self) -> None:
        tracked = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "ls-files"],
            text=True,
            encoding="utf-8",
        ).splitlines()
        self.assertGreater(len(tracked), 50)
        for rel in tracked:
            self.assertFalse(rel.lower().endswith(_FORBIDDEN_EXTS), f"Private file type tracked: {rel}")
            self.assertFalse(rel.startswith(("runtime_data/", "data/", "backups/")), f"Private directory tracked: {rel}")
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(_PRIVATE_PATH_RE.search(txt), f"Private path found in {rel}")
            self.assertIsNone(_SECRET_RE.search(txt), f"Secret token pattern found in {rel}")
            for match in _DOI_RE.findall(txt):
                # Allow version/date-like numeric false positives only if explicitly a test regex doc, never real registrant prefixes
                self.assertTrue(
                    any(match.lower().startswith(p) for p in _ALLOWED_SYNTHETIC_PREFIXES),
                    f"Non-synthetic DOI {match!r} found in publication file {rel}",
                )

    def test_network_access_is_disabled_by_default(self) -> None:
        self.assertFalse(HttpPolicy().allow_live_network)
        self.assertFalse(WeeklyBudgetPolicy().allow_live_network)
        self.assertFalse(StdlibHttpsTransport().allow_live_network)


if __name__ == "__main__":
    unittest.main()
