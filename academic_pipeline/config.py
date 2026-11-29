"""Centralized JSON configuration and stdlib .env loader for Academic Research Pipeline."""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse


class ConfigValidationError(ValueError):
    """Raised when configuration templates, runtime overrides, or environment variables are invalid."""


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_PERSONAL_PATH_RE = re.compile(
    "(?:[A-Za-z]:[/\\\\]|/)(?:" + "Users" + "|" + "home" + ")[/\\\\]",
    re.IGNORECASE,
)
_PLACEHOLDER_PATTERNS = (
    "replace_with_",
    "your_name@",
    "placeholder",
    "changeme",
    "your_email",
)
_PLACEHOLDER_DOMAINS = (
    ".example",
    "example.com",
    "example.org",
    "example.net",
)


def is_placeholder_value(value: str | None) -> bool:
    """Return True when a configuration or environment string is empty or a template placeholder."""
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return True
    if any(pat in lowered for pat in _PLACEHOLDER_PATTERNS):
        return True
    if "@" in lowered:
        domain = lowered.rsplit("@", 1)[-1]
        if any(domain.endswith(suf) or domain == suf.lstrip(".") for suf in _PLACEHOLDER_DOMAINS):
            return True
    return False


def parse_dotenv_file(path: Path) -> dict[str, str]:
    """Parse a .env file using Python standard library only without mutating os.environ."""
    if not path.exists():
        raise FileNotFoundError(f"Environment file not found: {path}")
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            raise ConfigValidationError(f"Invalid .env syntax at line {lineno}: missing '='")
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            raise ConfigValidationError(f"Invalid environment variable name at line {lineno}: {key!r}")
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        parsed[key] = val
    return parsed


def _require_non_empty_str(mapping: Mapping[str, Any], key: str, section: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ConfigValidationError(f"{section}.{key} must be a non-empty string")
    if _PERSONAL_PATH_RE.search(val):
        raise ConfigValidationError(f"{section}.{key} must not contain personal filesystem paths")
    return val.strip()


def _require_str_tuple(mapping: Mapping[str, Any], key: str, section: str) -> tuple[str, ...]:
    val = mapping.get(key)
    if not isinstance(val, list) or not val:
        raise ConfigValidationError(f"{section}.{key} must be a non-empty list of strings")
    items: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            raise ConfigValidationError(f"{section}.{key}[{idx}] must be a non-empty string")
        items.append(item.strip())
    return tuple(items)


def _require_positive_float(mapping: Mapping[str, Any], key: str, section: str) -> float:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigValidationError(f"{section}.{key} must be a number")
    num = float(val)
    if not math.isfinite(num) or num <= 0:
        raise ConfigValidationError(f"{section}.{key} must be finite and > 0")
    return num


def _require_non_negative_int(mapping: Mapping[str, Any], key: str, section: str) -> int:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigValidationError(f"{section}.{key} must be an integer >= 0")
    return val


def _require_positive_int(mapping: Mapping[str, Any], key: str, section: str) -> int:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ConfigValidationError(f"{section}.{key} must be an integer > 0")
    return val


@dataclass(frozen=True)
class ResearchSettings:
    thesis_topic: str
    methodology: str
    focus_countries: tuple[str, ...]
    regional_comparison_countries: tuple[str, ...]
    external_context_countries: tuple[str, ...]
    themes: tuple[str, ...]
    languages: tuple[str, ...]


@dataclass(frozen=True)
class PathSettings:
    workspace_root: Path
    runtime_data_dir: Path
    checkpoints_dir: Path
    exports_dir: Path
    logs_dir: Path
    readonly_baseline_env: str
    readonly_baseline_dir: Path | None = None


@dataclass(frozen=True)
class EndpointConfig:
    name: str
    base_url: str
    enabled: bool
    requires_contact_email: bool
    requests_per_second: float
    max_response_bytes: int
    adapter_status: str = "planned_unimplemented"
    in_historical_baseline: bool = True


@dataclass(frozen=True)
class RequestPolicySettings:
    allow_live_network: bool
    timeout_seconds: float
    max_response_bytes: int
    max_retries: int
    base_backoff_seconds: float
    max_retry_after_seconds: float
    user_agent_prefix: str


@dataclass(frozen=True)
class SchemaSettings:
    active_version: str
    historical_csv_columns: int
    next_planned_version: str
    evidence_depth_levels: tuple[str, ...]
    claim_provenance_levels: tuple[str, ...]


@dataclass(frozen=True)
class PrivateRuntimeSettings:
    contact_email_env: str
    contact_email: str | None
    llm_provider: str | None

    @property
    def has_contact_email(self) -> bool:
        return self.contact_email is not None

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "contact_email_env": self.contact_email_env,
            "contact_email": "[REDACTED_EMAIL]" if self.contact_email else None,
            "has_contact_email": self.has_contact_email,
            "llm_provider": self.llm_provider,
        }

    def __repr__(self) -> str:
        safe_email = "[REDACTED_EMAIL]" if self.contact_email else None
        return (
            f"PrivateRuntimeSettings(contact_email_env={self.contact_email_env!r}, "
            f"contact_email={safe_email!r}, llm_provider={self.llm_provider!r})"
        )


@dataclass(frozen=True)
class PipelineConfig:
    config_version: str
    research: ResearchSettings
    paths: PathSettings
    endpoints: dict[str, EndpointConfig]
    request_policy: RequestPolicySettings
    schema: SchemaSettings
    private_runtime: PrivateRuntimeSettings


def _resolve_relative_path(raw: str, root: Path, key_name: str) -> Path:
    if "\x00" in raw:
        raise ConfigValidationError(f"paths.{key_name} must not contain null bytes")
    p = Path(raw)
    if p.is_absolute():
        raise ConfigValidationError(f"paths.{key_name} must be a relative workspace path, not absolute")
    if ".." in p.parts:
        raise ConfigValidationError(f"paths.{key_name} must not contain '..' traversal")
    return root / p


def load_config(
    config_path: Path,
    *,
    env_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    workspace_root: Path | None = None,
) -> PipelineConfig:
    """Load, validate, and separate academic configuration without fabricating credentials."""
    try:
        raw_text = config_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigValidationError(f"Failed to read valid JSON config from {config_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigValidationError("Top-level configuration must be a JSON object")

    required_sections = ("research", "paths", "endpoints", "request_policy", "schema", "private_runtime")
    for sec in required_sections:
        if not isinstance(data.get(sec), dict):
            raise ConfigValidationError(f"Missing or invalid configuration section: {sec!r}")

    config_version = _require_non_empty_str(data, "config_version", "root")

    # 1. Research settings (preserving qualitative comparative design)
    r_raw = data["research"]
    methodology = _require_non_empty_str(r_raw, "methodology", "research")
    if "hypothesis_testing" in methodology.lower():
        raise ConfigValidationError("research.methodology must remain qualitative and argument-driven")
    research = ResearchSettings(
        thesis_topic=_require_non_empty_str(r_raw, "thesis_topic", "research"),
        methodology=methodology,
        focus_countries=_require_str_tuple(r_raw, "focus_countries", "research"),
        regional_comparison_countries=_require_str_tuple(r_raw, "regional_comparison_countries", "research"),
        external_context_countries=_require_str_tuple(r_raw, "external_context_countries", "research"),
        themes=_require_str_tuple(r_raw, "themes", "research"),
        languages=_require_str_tuple(r_raw, "languages", "research"),
    )

    # Merge .env values cleanly (explicit environ overrides .env)
    merged_env: dict[str, str] = {}
    if env_path is not None:
        merged_env.update(parse_dotenv_file(env_path))
    source_env = os.environ if environ is None else environ
    for k, v in source_env.items():
        merged_env[k] = v

    # 2. Input and output paths
    p_raw = data["paths"]
    root = (workspace_root or config_path.resolve().parent.parent).resolve()
    runtime_data_env_override = merged_env.get("ACADEMIC_RUNTIME_DATA_DIR", "").strip()
    runtime_rel = runtime_data_env_override or _require_non_empty_str(p_raw, "runtime_data_dir", "paths")
    readonly_env_key = _require_non_empty_str(p_raw, "readonly_baseline_env", "paths")
    raw_baseline = merged_env.get(readonly_env_key, "").strip()
    readonly_baseline_dir = Path(raw_baseline) if raw_baseline and not is_placeholder_value(raw_baseline) else None
    paths = PathSettings(
        workspace_root=root,
        runtime_data_dir=_resolve_relative_path(runtime_rel, root, "runtime_data_dir"),
        checkpoints_dir=_resolve_relative_path(
            _require_non_empty_str(p_raw, "checkpoints_dir", "paths"), root, "checkpoints_dir"
        ),
        exports_dir=_resolve_relative_path(
            _require_non_empty_str(p_raw, "exports_dir", "paths"), root, "exports_dir"
        ),
        logs_dir=_resolve_relative_path(_require_non_empty_str(p_raw, "logs_dir", "paths"), root, "logs_dir"),
        readonly_baseline_env=readonly_env_key,
        readonly_baseline_dir=readonly_baseline_dir,
    )

    # 3. API endpoint settings
    e_raw = data["endpoints"]
    if not e_raw:
        raise ConfigValidationError("endpoints section must define at least one provider template")
    endpoints: dict[str, EndpointConfig] = {}
    for name, ep in e_raw.items():
        if not isinstance(ep, dict):
            raise ConfigValidationError(f"endpoints.{name} must be an object")
        base_url = _require_non_empty_str(ep, "base_url", f"endpoints.{name}")
        parsed_url = urlparse(base_url)
        if parsed_url.scheme != "https" or not parsed_url.netloc:
            raise ConfigValidationError(f"endpoints.{name}.base_url must be a valid https:// URL")
        enabled = ep.get("enabled")
        req_email = ep.get("requires_contact_email")
        if not isinstance(enabled, bool) or not isinstance(req_email, bool):
            raise ConfigValidationError(f"endpoints.{name}.enabled and requires_contact_email must be booleans")
        adapter_status = ep.get("adapter_status", "planned_unimplemented")
        if not isinstance(adapter_status, str) or not adapter_status.strip():
            raise ConfigValidationError(f"endpoints.{name}.adapter_status must be a non-empty string")
        in_hist = ep.get("in_historical_baseline", True)
        if not isinstance(in_hist, bool):
            raise ConfigValidationError(f"endpoints.{name}.in_historical_baseline must be a boolean")
        endpoints[name] = EndpointConfig(
            name=name,
            base_url=base_url,
            enabled=enabled,
            requires_contact_email=req_email,
            requests_per_second=_require_positive_float(ep, "requests_per_second", f"endpoints.{name}"),
            max_response_bytes=_require_positive_int(ep, "max_response_bytes", f"endpoints.{name}"),
            adapter_status=adapter_status.strip(),
            in_historical_baseline=in_hist,
        )

    # 4. Request policy settings
    rp_raw = data["request_policy"]
    allow_live = rp_raw.get("allow_live_network")
    if not isinstance(allow_live, bool):
        raise ConfigValidationError("request_policy.allow_live_network must be a boolean")
    request_policy = RequestPolicySettings(
        allow_live_network=allow_live,
        timeout_seconds=_require_positive_float(rp_raw, "timeout_seconds", "request_policy"),
        max_response_bytes=_require_positive_int(rp_raw, "max_response_bytes", "request_policy"),
        max_retries=_require_non_negative_int(rp_raw, "max_retries", "request_policy"),
        base_backoff_seconds=_require_positive_float(rp_raw, "base_backoff_seconds", "request_policy"),
        max_retry_after_seconds=_require_positive_float(rp_raw, "max_retry_after_seconds", "request_policy"),
        user_agent_prefix=_require_non_empty_str(rp_raw, "user_agent_prefix", "request_policy"),
    )

    # 5. Schema version settings
    s_raw = data["schema"]
    hist_cols = _require_positive_int(s_raw, "historical_csv_columns", "schema")
    if hist_cols != 19:
        raise ConfigValidationError("schema.historical_csv_columns must preserve the 19-column v1 baseline")
    schema = SchemaSettings(
        active_version=_require_non_empty_str(s_raw, "active_version", "schema"),
        historical_csv_columns=hist_cols,
        next_planned_version=_require_non_empty_str(s_raw, "next_planned_version", "schema"),
        evidence_depth_levels=_require_str_tuple(s_raw, "evidence_depth_levels", "schema"),
        claim_provenance_levels=_require_str_tuple(s_raw, "claim_provenance_levels", "schema"),
    )

    # 6. Private runtime settings
    pr_raw = data["private_runtime"]
    contact_env = _require_non_empty_str(pr_raw, "contact_email_env", "private_runtime")
    llm_provider = pr_raw.get("llm_provider")
    if llm_provider is not None:
        raise ConfigValidationError("private_runtime.llm_provider must be null in Phase A2")
    raw_contact = merged_env.get(contact_env)
    contact_email: str | None = None
    if raw_contact is not None and not is_placeholder_value(raw_contact):
        cleaned_email = raw_contact.strip()
        if not _EMAIL_RE.match(cleaned_email):
            raise ConfigValidationError(f"{contact_env} is not a valid email address")
        contact_email = cleaned_email

    private_runtime = PrivateRuntimeSettings(
        contact_email_env=contact_env,
        contact_email=contact_email,
        llm_provider=llm_provider,
    )

    return PipelineConfig(
        config_version=config_version,
        research=research,
        paths=paths,
        endpoints=endpoints,
        request_policy=request_policy,
        schema=schema,
        private_runtime=private_runtime,
    )
