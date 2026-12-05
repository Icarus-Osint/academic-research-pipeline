"""Provider-independent HTTP reliability foundation (offline-tested against mocked transports)."""

from __future__ import annotations

import email.utils
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import BinaryIO, Callable, Iterable, Mapping
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


class LiveNetworkDisabledError(RuntimeError):
    """Raised whenever live network access is attempted while network access is disabled."""


class ResponseTooLargeError(ValueError):
    """Raised when a bounded HTTP response stream exceeds its byte limit."""


class HttpOutcomeStatus(str, Enum):
    SUCCESS = "success"
    SUCCESS_EMPTY = "success_empty"
    DEFERRED_COOLDOWN = "deferred_cooldown"
    FAILED_TIMEOUT = "failed_timeout"
    FAILED_RESPONSE_TOO_LARGE = "failed_response_too_large"
    FAILED_HTTP_ERROR = "failed_http_error"
    FAILED_ACCESS_RESTRICTED = "failed_access_restricted"
    FAILED_TRANSPORT = "failed_transport"
    FAILED_HOST_NOT_ALLOWED = "failed_host_not_allowed"
    FAILED_REQUEST_BUDGET_EXCEEDED = "failed_request_budget_exceeded"
    FAILED_REDIRECT_BLOCKED = "failed_redirect_blocked"


@dataclass(frozen=True)
class HttpRequest:
    provider: str
    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class HttpRawResponse:
    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    body_limit_exceeded: bool = False


@dataclass(frozen=True)
class CoverageGapRecord:
    provider: str
    reason_code: str
    detail: str
    target_ref: str


@dataclass(frozen=True)
class HttpPolicy:
    timeout_seconds: float = 10.0
    max_response_bytes: int = 5 * 1024 * 1024
    max_retries: int = 2
    base_backoff_seconds: float = 0.5
    max_retry_after_seconds: float = 30.0
    provider_max_response_bytes: Mapping[str, int] = field(default_factory=dict)
    provider_min_interval_seconds: Mapping[str, float] = field(default_factory=dict)
    eligible_retry_statuses: frozenset[int] = frozenset({429, 500, 502, 503, 504})
    allowed_hosts: frozenset[str] = frozenset()
    max_requests_per_session: int | None = None
    provider_max_requests: Mapping[str, int] = field(default_factory=dict)
    max_redirects: int = 3
    allow_live_network: bool = False

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        if self.max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be > 0")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.base_backoff_seconds < 0:
            raise ValueError("base_backoff_seconds must be >= 0")
        if self.max_retry_after_seconds < 0:
            raise ValueError("max_retry_after_seconds must be >= 0")
        if self.max_redirects < 0:
            raise ValueError("max_redirects must be >= 0")
        if self.max_requests_per_session is not None and self.max_requests_per_session <= 0:
            raise ValueError("max_requests_per_session must be > 0 when configured")
        for prov, cap in self.provider_max_requests.items():
            if cap <= 0:
                raise ValueError(f"provider_max_requests[{prov!r}] must be > 0 when configured")


@dataclass(frozen=True)
class HttpStructuredError:
    provider: str
    code: str
    message: str
    status_code: int | None = None
    retry_after_seconds: float | None = None
    attempts: int = 0
    deferred_until_utc: str | None = None


@dataclass(frozen=True)
class HttpResult:
    provider: str
    url: str
    outcome: HttpOutcomeStatus
    status_code: int | None = None
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    attempts: int = 0
    error: HttpStructuredError | None = None


_EMAIL_REDACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_AUTH_TOKEN_RE = re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-key", "cookie", "set-cookie", "from"})
_SENSITIVE_QUERY_KEYS = frozenset({"api_key", "apikey", "token", "secret", "mailto", "key", "password", "auth"})
_CAPTCHA_MARKERS = ("captcha", "verify you are human", "cf-turnstile", "g-recaptcha", "hcaptcha", "bot challenge")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def disabled_live_transport(req: HttpRequest) -> HttpRawResponse:
    """Fail-closed default transport enforcing zero live network calls unless explicitly enabled."""
    raise LiveNetworkDisabledError(f"Live network requests are disabled by default (provider={req.provider!r})")


def read_bounded_stream(stream: BinaryIO, max_bytes: int, chunk_size: int = 8192) -> bytes:
    """Read binary stream in bounded chunks and abort before buffering unbounded payloads."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be > 0")
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes - total
        to_read = min(chunk_size, remaining + 1)
        chunk = stream.read(to_read)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"Response stream exceeded max_response_bytes ({max_bytes})")
        chunks.append(chunk)
    return b"".join(chunks)


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse numeric seconds or RFC 7231 HTTP-date Retry-After header into non-negative seconds."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        seconds = float(cleaned)
        if seconds != seconds:  # NaN guard
            return None
        return max(0.0, seconds)
    except ValueError:
        pass

    try:
        dt = email.utils.parsedate_to_datetime(cleaned)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return max(0.0, (dt.astimezone(timezone.utc) - ref).total_seconds())


def _redact_url_queries(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    redacted_q: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() in _SENSITIVE_QUERY_KEYS:
            redacted_q.append((k, "[REDACTED]"))
        else:
            redacted_q.append((k, _EMAIL_REDACT_RE.sub("[REDACTED_EMAIL]", v)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(redacted_q, doseq=True), parts.fragment))


def _strip_sensitive_url_params(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _SENSITIVE_QUERY_KEYS]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept, doseq=True), parts.fragment))


def _strip_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_HEADERS}


def redact_sensitive_text(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Redact credentials, emails, bearer tokens, and sensitive query parameters from logs/errors."""
    masked = text
    for secret in extra_secrets:
        if secret:
            masked = masked.replace(secret, "[REDACTED_SECRET]")
    masked = _AUTH_TOKEN_RE.sub(lambda m: f"{m.group(1)} [REDACTED_TOKEN]", masked)
    masked = _EMAIL_REDACT_RE.sub("[REDACTED_EMAIL]", masked)
    masked = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|secret|mailto|key|password|auth)=)([^&\s]+)",
        r"\1[REDACTED]",
        masked,
    )
    return masked


def redact_headers(headers: Mapping[str, str], *, extra_secrets: Iterable[str] = ()) -> dict[str, str]:
    """Return a copy of headers with credentials and contact emails redacted."""
    clean: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _SENSITIVE_HEADERS:
            clean[k] = "[REDACTED]"
        else:
            clean[k] = redact_sensitive_text(str(v), extra_secrets=extra_secrets)
    return clean


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _looks_like_captcha_or_gate(response: HttpRawResponse) -> bool:
    if response.status_code in {403, 451}:
        return True
    if _get_header_ci(response.headers, "cf-mitigated") or _get_header_ci(response.headers, "x-captcha"):
        return True
    if response.body:
        sample = response.body[:4096].decode("utf-8", errors="ignore").lower()
        if any(marker in sample for marker in _CAPTCHA_MARKERS):
            return True
    return False


class ReliableHttpClient:
    """Provider-isolated HTTP client with timeouts, byte caps, Retry-After deferral, redirect safety, and redaction."""

    def __init__(
        self,
        *,
        policy: HttpPolicy,
        transport: Callable[[HttpRequest], HttpRawResponse] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        clock_fn: Callable[[], datetime] | None = None,
        secrets_to_redact: tuple[str, ...] = (),
    ) -> None:
        self.policy = policy
        self._transport = transport if transport is not None else disabled_live_transport
        self._sleep = sleep_fn if sleep_fn is not None else (lambda _s: None)
        self._clock = clock_fn if clock_fn is not None else (lambda: datetime.now(timezone.utc))
        self._secrets = secrets_to_redact
        self._cooldowns: dict[str, datetime] = {}
        self._last_request_at: dict[str, datetime] = {}
        self._coverage_gaps: list[CoverageGapRecord] = []
        self.requests_used: int = 0
        self.provider_requests_used: dict[str, int] = {}
        self._request_ledger: list[dict[str, Any]] = []

    @property
    def request_ledger(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._request_ledger)

    @property
    def coverage_gaps(self) -> tuple[CoverageGapRecord, ...]:
        return tuple(self._coverage_gaps)

    def get_provider_cooldown(self, provider: str) -> datetime | None:
        return self._cooldowns.get(provider)

    def _effective_byte_limit(self, provider: str) -> int:
        return self.policy.provider_max_response_bytes.get(provider, self.policy.max_response_bytes)

    def _is_host_allowed(self, host: str | None) -> bool:
        if not host:
            return False
        if not self.policy.allowed_hosts:
            return True
        allowed = {h.lower() for h in self.policy.allowed_hosts}
        return host.lower() in allowed

    def _record_gap(self, provider: str, reason_code: str, detail: str, safe_url: str) -> None:
        self._coverage_gaps.append(
            CoverageGapRecord(
                provider=provider,
                reason_code=reason_code,
                detail=redact_sensitive_text(detail, extra_secrets=self._secrets),
                target_ref=safe_url,
            )
        )

    def _enforce_rate_limit(self, provider: str) -> None:
        min_interval = self.policy.provider_min_interval_seconds.get(provider, 0.0)
        if min_interval <= 0:
            return
        last = self._last_request_at.get(provider)
        if last is None:
            return
        now = self._clock().astimezone(timezone.utc)
        elapsed = (now - last).total_seconds()
        if elapsed < min_interval:
            self._sleep(min_interval - elapsed)

    def _dispatch_with_redirects(
        self,
        *,
        provider: str,
        method: str,
        initial_url: str,
        initial_headers: Mapping[str, str],
        effective_timeout: float,
    ) -> tuple[HttpRawResponse | None, HttpResult | None, str]:
        current_url = initial_url
        current_headers = dict(initial_headers)
        hops = 0

        while True:
            provider_cap = self.policy.provider_max_requests.get(provider)
            provider_used = self.provider_requests_used.get(provider, 0)
            if provider_cap is not None and provider_used >= provider_cap:
                safe_u = _redact_url_queries(redact_sensitive_text(current_url, extra_secrets=self._secrets))
                msg = f"Provider {provider!r} request budget exceeded ({provider_cap})"
                self._record_gap(provider, "PROVIDER_REQUEST_BUDGET_EXCEEDED", msg, safe_u)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_u,
                        outcome=HttpOutcomeStatus.FAILED_REQUEST_BUDGET_EXCEEDED,
                        attempts=0,
                        error=HttpStructuredError(provider=provider, code="PROVIDER_REQUEST_BUDGET_EXCEEDED", message=msg),
                    ),
                    safe_u,
                )

            if (
                self.policy.max_requests_per_session is not None
                and self.requests_used >= self.policy.max_requests_per_session
            ):
                safe_u = _redact_url_queries(redact_sensitive_text(current_url, extra_secrets=self._secrets))
                msg = f"Session request budget exceeded ({self.policy.max_requests_per_session})"
                self._record_gap(provider, "REQUEST_BUDGET_EXCEEDED", msg, safe_u)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_u,
                        outcome=HttpOutcomeStatus.FAILED_REQUEST_BUDGET_EXCEEDED,
                        attempts=0,
                        error=HttpStructuredError(provider=provider, code="REQUEST_BUDGET_EXCEEDED", message=msg),
                    ),
                    safe_u,
                )

            self._enforce_rate_limit(provider)
            ts_utc = self._clock().astimezone(timezone.utc)
            self._last_request_at[provider] = ts_utc
            self.requests_used += 1
            self.provider_requests_used[provider] = provider_used + 1

            dispatched = HttpRequest(
                provider=provider,
                method=method.upper(),
                url=current_url,
                headers=current_headers,
                timeout_seconds=effective_timeout,
            )
            safe_u_attempt = _redact_url_queries(redact_sensitive_text(current_url, extra_secrets=self._secrets))
            try:
                resp = self._transport(dispatched)
            except Exception as exc:
                self._request_ledger.append(
                    {
                        "provider": provider,
                        "timestamp_utc": ts_utc.isoformat(),
                        "method": method.upper(),
                        "url": safe_u_attempt,
                        "redirect_hop": hops,
                        "status_code": None,
                        "response_bytes": 0,
                        "rate_limit_headers": {},
                        "error_type": type(exc).__name__,
                        "provider_requests_used": self.provider_requests_used[provider],
                        "session_requests_used": self.requests_used,
                    }
                )
                raise

            rl_headers = {
                k: v
                for k, v in redact_headers(resp.headers, extra_secrets=self._secrets).items()
                if any(tok in k.lower() for tok in ("rate", "retry-after", "limit", "remaining", "reset", "content-type", "cost", "credit"))
            }
            error_excerpt: str | None = None
            if resp.status_code >= 400 and resp.body:
                raw_snippet = " ".join(resp.body[:512].decode("utf-8", errors="replace").split())[:240]
                if raw_snippet:
                    error_excerpt = redact_sensitive_text(raw_snippet, extra_secrets=self._secrets)
            self._request_ledger.append(
                {
                    "provider": provider,
                    "timestamp_utc": ts_utc.isoformat(),
                    "method": method.upper(),
                    "url": safe_u_attempt,
                    "redirect_hop": hops,
                    "status_code": resp.status_code,
                    "response_bytes": len(resp.body),
                    "rate_limit_headers": rl_headers,
                    "error_type": "RESPONSE_TOO_LARGE" if resp.body_limit_exceeded else None,
                    "error_body_excerpt": error_excerpt,
                    "provider_requests_used": self.provider_requests_used[provider],
                    "session_requests_used": self.requests_used,
                }
            )

            if resp.body_limit_exceeded or resp.status_code not in _REDIRECT_STATUSES:
                safe_u = _redact_url_queries(redact_sensitive_text(current_url, extra_secrets=self._secrets))
                return resp, None, safe_u

            location = _get_header_ci(resp.headers, "location")
            if not location:
                safe_u = _redact_url_queries(redact_sensitive_text(current_url, extra_secrets=self._secrets))
                msg = "Redirect response missing Location header"
                self._record_gap(provider, "REDIRECT_BLOCKED", msg, safe_u)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_u,
                        outcome=HttpOutcomeStatus.FAILED_REDIRECT_BLOCKED,
                        status_code=resp.status_code,
                        headers=redact_headers(resp.headers, extra_secrets=self._secrets),
                        error=HttpStructuredError(
                            provider=provider,
                            code="REDIRECT_BLOCKED",
                            message=msg,
                            status_code=resp.status_code,
                        ),
                    ),
                    safe_u,
                )

            hops += 1
            next_url = urljoin(current_url, location.strip())
            parsed_cur = urlsplit(current_url)
            parsed_next = urlsplit(next_url)
            safe_next = _redact_url_queries(redact_sensitive_text(next_url, extra_secrets=self._secrets))

            if hops > self.policy.max_redirects:
                msg = f"Exceeded maximum redirect limit ({self.policy.max_redirects})"
                self._record_gap(provider, "REDIRECT_BLOCKED", msg, safe_next)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_next,
                        outcome=HttpOutcomeStatus.FAILED_REDIRECT_BLOCKED,
                        status_code=resp.status_code,
                        error=HttpStructuredError(
                            provider=provider,
                            code="REDIRECT_BLOCKED",
                            message=msg,
                            status_code=resp.status_code,
                        ),
                    ),
                    safe_next,
                )

            if parsed_next.scheme.lower() != "https" or not parsed_next.hostname:
                msg = "Blocked insecure or invalid redirect target scheme"
                self._record_gap(provider, "REDIRECT_BLOCKED", msg, safe_next)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_next,
                        outcome=HttpOutcomeStatus.FAILED_REDIRECT_BLOCKED,
                        status_code=resp.status_code,
                        error=HttpStructuredError(
                            provider=provider,
                            code="REDIRECT_BLOCKED",
                            message=msg,
                            status_code=resp.status_code,
                        ),
                    ),
                    safe_next,
                )

            if not self._is_host_allowed(parsed_next.hostname):
                msg = f"Redirect host {parsed_next.hostname!r} is outside allowed_hosts"
                self._record_gap(provider, "HOST_NOT_ALLOWED", msg, safe_next)
                return (
                    None,
                    HttpResult(
                        provider=provider,
                        url=safe_next,
                        outcome=HttpOutcomeStatus.FAILED_HOST_NOT_ALLOWED,
                        status_code=resp.status_code,
                        error=HttpStructuredError(
                            provider=provider,
                            code="HOST_NOT_ALLOWED",
                            message=msg,
                            status_code=resp.status_code,
                        ),
                    ),
                    safe_next,
                )

            # Never forward credentials or contact email to a different host across redirects
            if (parsed_cur.hostname or "").lower() != parsed_next.hostname.lower():
                current_headers = _strip_sensitive_headers(current_headers)
                next_url = _strip_sensitive_url_params(next_url)

            current_url = next_url

    def request(self, req: HttpRequest) -> HttpResult:
        """Execute a single request via mocked/injected transport following strict reliability rules."""
        provider = req.provider
        safe_url = _redact_url_queries(redact_sensitive_text(req.url, extra_secrets=self._secrets))
        parsed_req = urlsplit(req.url)

        if not self._is_host_allowed(parsed_req.hostname):
            msg = f"Host {parsed_req.hostname!r} is outside approved allowed_hosts"
            self._record_gap(provider, "HOST_NOT_ALLOWED", msg, safe_url)
            return HttpResult(
                provider=provider,
                url=safe_url,
                outcome=HttpOutcomeStatus.FAILED_HOST_NOT_ALLOWED,
                attempts=0,
                error=HttpStructuredError(provider=provider, code="HOST_NOT_ALLOWED", message=msg, attempts=0),
            )

        now = self._clock().astimezone(timezone.utc)
        cooldown_until = self._cooldowns.get(provider)
        if cooldown_until is not None and now < cooldown_until:
            remaining = max(0.0, (cooldown_until - now).total_seconds())
            msg = f"Provider {provider!r} is deferred in cooldown"
            self._record_gap(provider, "COOLDOWN_ACTIVE", msg, safe_url)
            return HttpResult(
                provider=provider,
                url=safe_url,
                outcome=HttpOutcomeStatus.DEFERRED_COOLDOWN,
                attempts=0,
                error=HttpStructuredError(
                    provider=provider,
                    code="COOLDOWN_ACTIVE",
                    message=msg,
                    retry_after_seconds=remaining,
                    attempts=0,
                    deferred_until_utc=cooldown_until.isoformat(),
                ),
            )

        effective_timeout = req.timeout_seconds if req.timeout_seconds is not None else self.policy.timeout_seconds
        if effective_timeout <= 0:
            raise ValueError("Effective request timeout_seconds must be > 0")

        byte_limit = self._effective_byte_limit(provider)
        max_attempts = 1 + self.policy.max_retries
        last_error: HttpStructuredError | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                resp, early_failure, effective_safe_url = self._dispatch_with_redirects(
                    provider=provider,
                    method=req.method,
                    initial_url=req.url,
                    initial_headers=req.headers,
                    effective_timeout=effective_timeout,
                )
            except LiveNetworkDisabledError:
                raise
            except TimeoutError as exc:
                last_error = HttpStructuredError(
                    provider=provider,
                    code="REQUEST_TIMEOUT",
                    message=redact_sensitive_text(str(exc) or "Request timed out", extra_secrets=self._secrets),
                    attempts=attempt,
                )
                if attempt < max_attempts:
                    self._sleep(self.policy.base_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                self._record_gap(provider, "REQUEST_TIMEOUT", last_error.message, safe_url)
                return HttpResult(
                    provider=provider,
                    url=safe_url,
                    outcome=HttpOutcomeStatus.FAILED_TIMEOUT,
                    attempts=attempt,
                    error=last_error,
                )
            except OSError as exc:
                msg = redact_sensitive_text(str(exc), extra_secrets=self._secrets)
                self._record_gap(provider, "TRANSPORT_ERROR", msg, safe_url)
                return HttpResult(
                    provider=provider,
                    url=safe_url,
                    outcome=HttpOutcomeStatus.FAILED_TRANSPORT,
                    attempts=attempt,
                    error=HttpStructuredError(
                        provider=provider,
                        code="TRANSPORT_ERROR",
                        message=msg,
                        attempts=attempt,
                    ),
                )

            if early_failure is not None:
                return HttpResult(
                    provider=early_failure.provider,
                    url=early_failure.url,
                    outcome=early_failure.outcome,
                    status_code=early_failure.status_code,
                    headers=early_failure.headers,
                    attempts=attempt if early_failure.outcome == HttpOutcomeStatus.FAILED_REDIRECT_BLOCKED else 0,
                    error=early_failure.error,
                )

            assert resp is not None
            safe_headers = redact_headers(resp.headers, extra_secrets=self._secrets)

            # Never bypass access controls or CAPTCHAs; stop immediately with zero retries
            if _looks_like_captcha_or_gate(resp):
                msg = "Access restriction or anti-bot/CAPTCHA gate encountered; stopping without bypass"
                self._record_gap(provider, "ACCESS_RESTRICTED", msg, effective_safe_url)
                return HttpResult(
                    provider=provider,
                    url=effective_safe_url,
                    outcome=HttpOutcomeStatus.FAILED_ACCESS_RESTRICTED,
                    status_code=resp.status_code,
                    headers=safe_headers,
                    attempts=attempt,
                    error=HttpStructuredError(
                        provider=provider,
                        code="ACCESS_RESTRICTED",
                        message=msg,
                        status_code=resp.status_code,
                        attempts=attempt,
                    ),
                )

            # Enforce response byte limits via Content-Length header and actual body size
            cl_raw = _get_header_ci(resp.headers, "content-length")
            if cl_raw is not None:
                try:
                    cl_val = int(cl_raw.strip())
                except ValueError:
                    cl_val = -1
                if cl_val < 0 or cl_val > byte_limit:
                    msg = f"Declared Content-Length is invalid or exceeds limit {byte_limit}"
                    self._record_gap(provider, "RESPONSE_TOO_LARGE", msg, effective_safe_url)
                    return HttpResult(
                        provider=provider,
                        url=effective_safe_url,
                        outcome=HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE,
                        status_code=resp.status_code,
                        headers=safe_headers,
                        attempts=attempt,
                        error=HttpStructuredError(
                            provider=provider,
                            code="RESPONSE_TOO_LARGE",
                            message=msg,
                            status_code=resp.status_code,
                            attempts=attempt,
                        ),
                    )

            if resp.body_limit_exceeded or len(resp.body) > byte_limit:
                msg = (
                    "Response exceeded the transport byte limit"
                    if resp.body_limit_exceeded
                    else f"Response body {len(resp.body)} bytes exceeds limit {byte_limit}"
                )
                self._record_gap(provider, "RESPONSE_TOO_LARGE", msg, effective_safe_url)
                return HttpResult(
                    provider=provider,
                    url=effective_safe_url,
                    outcome=HttpOutcomeStatus.FAILED_RESPONSE_TOO_LARGE,
                    status_code=resp.status_code,
                    headers=safe_headers,
                    attempts=attempt,
                    error=HttpStructuredError(
                        provider=provider,
                        code="RESPONSE_TOO_LARGE",
                        message=msg,
                        status_code=resp.status_code,
                        attempts=attempt,
                    ),
                )

            if 200 <= resp.status_code < 300:
                outcome = HttpOutcomeStatus.SUCCESS if resp.body else HttpOutcomeStatus.SUCCESS_EMPTY
                return HttpResult(
                    provider=provider,
                    url=effective_safe_url,
                    outcome=outcome,
                    status_code=resp.status_code,
                    body=resp.body,
                    headers=safe_headers,
                    attempts=attempt,
                    error=None,
                )

            now_resp = self._clock().astimezone(timezone.utc)
            retry_after = parse_retry_after(_get_header_ci(resp.headers, "retry-after"), now=now_resp)

            if resp.status_code in self.policy.eligible_retry_statuses:
                if retry_after is not None and retry_after > self.policy.max_retry_after_seconds:
                    until = now_resp + timedelta(seconds=retry_after)
                    self._cooldowns[provider] = until
                    msg = (
                        f"Retry-After ({retry_after:.2f}s) exceeds configured limit "
                        f"({self.policy.max_retry_after_seconds:.2f}s)"
                    )
                    self._record_gap(provider, "COOLDOWN_DEFERRED", msg, effective_safe_url)
                    return HttpResult(
                        provider=provider,
                        url=effective_safe_url,
                        outcome=HttpOutcomeStatus.DEFERRED_COOLDOWN,
                        status_code=resp.status_code,
                        headers=safe_headers,
                        attempts=attempt,
                        error=HttpStructuredError(
                            provider=provider,
                            code="COOLDOWN_DEFERRED",
                            message=msg,
                            status_code=resp.status_code,
                            retry_after_seconds=retry_after,
                            attempts=attempt,
                            deferred_until_utc=until.isoformat(),
                        ),
                    )

                if attempt < max_attempts:
                    delay = retry_after if retry_after is not None else self.policy.base_backoff_seconds * (2 ** (attempt - 1))
                    self._sleep(delay)
                    continue

            msg = f"HTTP request failed with status {resp.status_code}"
            if resp.body:
                snippet = " ".join(resp.body[:512].decode("utf-8", errors="replace").split())[:240]
                if snippet:
                    msg = f"{msg}: {redact_sensitive_text(snippet, extra_secrets=self._secrets)}"
            self._record_gap(provider, f"HTTP_{resp.status_code}", msg, effective_safe_url)
            return HttpResult(
                provider=provider,
                url=effective_safe_url,
                outcome=HttpOutcomeStatus.FAILED_HTTP_ERROR,
                status_code=resp.status_code,
                headers=safe_headers,
                attempts=attempt,
                error=HttpStructuredError(
                    provider=provider,
                    code=f"HTTP_{resp.status_code}",
                    message=msg,
                    status_code=resp.status_code,
                    retry_after_seconds=retry_after,
                    attempts=attempt,
                ),
            )

        assert last_error is not None
        self._record_gap(provider, last_error.code, last_error.message, safe_url)
        return HttpResult(
            provider=provider,
            url=safe_url,
            outcome=HttpOutcomeStatus.FAILED_TIMEOUT,
            attempts=max_attempts,
            error=last_error,
        )
