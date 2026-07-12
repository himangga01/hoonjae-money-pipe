"""Typed, fail-closed runtime configuration."""

import re
from enum import StrEnum
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigurationError(ValueError):
    """Report a safe runtime configuration rejection reason."""


_CANONICAL_SHA256_REFERENCE = re.compile(r"sha256:[0-9a-f]{64}\Z")
TESTNET_GATE_REST_URL = "https://api-testnet.gateapi.io/api/v4"
LIVE_GATE_REST_URL = "https://api.gateio.ws/api/v4"


def is_canonical_sha256_reference(value: str) -> bool:
    """Return whether a value is a lowercase, content-only SHA-256 reference."""
    return _CANONICAL_SHA256_REFERENCE.fullmatch(value) is not None


class Environment(StrEnum):
    """Exchange execution environment."""

    TESTNET = "testnet"
    LIVE = "live"


class CredentialScope(StrEnum):
    """Isolated credential purpose for one runtime."""

    TESTNET = "testnet"
    LIVE_SPOT = "live_spot"
    LIVE_FUTURES = "live_futures"


class Settings(BaseSettings):
    """Runtime settings containing references, never credential values."""

    model_config = SettingsConfigDict(
        env_prefix="MONEY_PIPE_",
        extra="forbid",
        frozen=True,
    )

    environment: Environment = Environment.TESTNET
    credential_scope: CredentialScope = CredentialScope.TESTNET
    gate_base_url: str = TESTNET_GATE_REST_URL
    gate_secret_file: Path = Field(repr=False)
    live_locked: bool = True

    def validate_runtime(self) -> None:
        """Reject mixed environments and any config-only live unlock."""
        endpoint = urlsplit(self.gate_base_url)

        if self.environment is Environment.TESTNET:
            if not _is_exact_gate_endpoint(endpoint, expected_host="api-testnet.gateapi.io"):
                raise ConfigurationError("testnet_host_required")
            if self.credential_scope is not CredentialScope.TESTNET:
                raise ConfigurationError("credential_scope_mismatch")
        else:
            if not _is_exact_gate_endpoint(endpoint, expected_host="api.gateio.ws"):
                raise ConfigurationError("live_host_required")
            if self.credential_scope is CredentialScope.TESTNET:
                raise ConfigurationError("credential_scope_mismatch")

        if not self.live_locked:
            raise ConfigurationError("live_lock_evidence_required")


def _is_exact_gate_endpoint(endpoint: SplitResult, *, expected_host: str) -> bool:
    try:
        port = endpoint.port
    except ValueError:
        return False
    return (
        endpoint.scheme.casefold() == "https"
        and (endpoint.hostname or "").casefold() == expected_host
        and endpoint.username is None
        and endpoint.password is None
        and port is None
        and endpoint.path == "/api/v4"
        and not endpoint.query
        and not endpoint.fragment
    )
