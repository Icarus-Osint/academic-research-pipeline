"""Minimal standard-library HTTPS live transport compatible with ReliableHttpClient."""

from __future__ import annotations

import http.client
import ssl
from urllib.parse import urlsplit

from academic_pipeline.http_client import (
    HttpRawResponse,
    HttpRequest,
    LiveNetworkDisabledError,
    ResponseTooLargeError,
    read_bounded_stream,
)

APPROVED_LIVE_HOSTS: frozenset[str] = frozenset(
    {
        "api.crossref.org",
        "api.openalex.org",
        "api.openaire.eu",
        "doaj.org",
    }
)


class StdlibHttpsTransport:
    """Strict HTTPS-only stdlib transport with TLS verification, host allowlist, timeouts, and 5 MiB bound."""

    def __init__(
        self,
        *,
        allow_live_network: bool = False,
        allowed_hosts: frozenset[str] = APPROVED_LIVE_HOSTS,
        max_response_bytes: int = 5 * 1024 * 1024,
        default_timeout_seconds: float = 10.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.allow_live_network = allow_live_network
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.max_response_bytes = max_response_bytes
        self.default_timeout_seconds = default_timeout_seconds
        if ssl_context is not None:
            self.ssl_context = ssl_context
        else:
            ctx = ssl.create_default_context()
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.check_hostname = True
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            self.ssl_context = ctx

    def __call__(self, req: HttpRequest) -> HttpRawResponse:
        if not self.allow_live_network:
            raise LiveNetworkDisabledError(
                f"Live network access is disabled for provider {req.provider!r} (allow_live_network=False)"
            )

        parsed = urlsplit(req.url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise OSError(f"Insecure or invalid scheme for live request: {parsed.scheme!r}")

        host = parsed.hostname.lower()
        if host not in self.allowed_hosts:
            raise OSError(f"Host {host!r} is outside approved live allowlist")

        try:
            port = parsed.port
        except ValueError as exc:
            raise OSError("Invalid port for live HTTPS request") from exc
        if port is not None and port != 443:
            raise OSError("Live HTTPS requests require port 443")
        timeout = req.timeout_seconds if req.timeout_seconds is not None else self.default_timeout_seconds
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        conn = http.client.HTTPSConnection(host, port=443, timeout=timeout, context=self.ssl_context)
        try:
            conn.request(req.method.upper(), target, headers=dict(req.headers))
            resp = conn.getresponse()
            header_pairs = resp.getheaders()
            headers = dict(header_pairs)
            lengths = [value for name, value in header_pairs if name.lower() == "content-length"]
            if lengths:
                try:
                    declared = {int(value.strip()) for value in lengths}
                except ValueError:
                    declared = set()
                if len(declared) != 1 or not 0 <= next(iter(declared)) <= self.max_response_bytes:
                    return HttpRawResponse(status_code=resp.status, headers=headers, body_limit_exceeded=True)
            try:
                body = read_bounded_stream(resp, max_bytes=self.max_response_bytes)
            except ResponseTooLargeError:
                return HttpRawResponse(status_code=resp.status, headers=headers, body_limit_exceeded=True)
            return HttpRawResponse(status_code=resp.status, headers=headers, body=body)
        finally:
            conn.close()
