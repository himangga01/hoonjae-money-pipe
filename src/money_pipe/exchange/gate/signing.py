"""Exact-byte Gate REST API v4 signing."""

import hashlib
import hmac
from dataclasses import dataclass, field

from money_pipe.exchange.gate.models import GateContractError


class GateSigningError(GateContractError):
    """Safe signing/configuration failure containing only a stable code."""


@dataclass(frozen=True, slots=True)
class SignedGateRequest:
    """Headers and the exact body object whose digest was signed."""

    headers: dict[str, str] = field(repr=False)
    body: bytes


def sign_request(
    *,
    api_key: str,
    api_secret: bytes,
    method: str,
    path: str,
    query: str,
    body: bytes,
    timestamp_seconds: int,
    request_expiry_ms: int,
) -> SignedGateRequest:
    """Sign with seconds while sending Gate's request expiry in Unix milliseconds."""
    _validate_inputs(
        api_key=api_key,
        api_secret=api_secret,
        method=method,
        path=path,
        query=query,
        body=body,
        timestamp_seconds=timestamp_seconds,
        request_expiry_ms=request_expiry_ms,
    )
    body_hash = hashlib.sha512(body).hexdigest()
    signing_text = f"{method}\n{path}\n{query}\n{body_hash}\n{timestamp_seconds}".encode("ascii")
    signature = hmac.new(api_secret, signing_text, hashlib.sha512).hexdigest()
    return SignedGateRequest(
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "KEY": api_key,
            "Timestamp": str(timestamp_seconds),
            "SIGN": signature,
            "X-Gate-Exptime": str(request_expiry_ms),
            "X-Gate-Size-Decimal": "1",
        },
        body=body,
    )


def _validate_inputs(
    *,
    api_key: str,
    api_secret: bytes,
    method: str,
    path: str,
    query: str,
    body: bytes,
    timestamp_seconds: int,
    request_expiry_ms: int,
) -> None:
    if not isinstance(api_key, str) or not api_key:
        raise GateSigningError("api_key_required")
    if not isinstance(api_secret, bytes) or not api_secret:
        raise GateSigningError("api_secret_bytes_required")
    if not isinstance(method, str) or method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        raise GateSigningError("canonical_http_method_required")
    if not isinstance(path, str) or not path.startswith("/api/v4/") or "?" in path:
        raise GateSigningError("api_v4_path_required")
    if not isinstance(query, str) or query.startswith("?") or "\n" in query:
        raise GateSigningError("original_query_required")
    if not isinstance(body, bytes):
        raise GateSigningError("exact_body_bytes_required")
    if (
        isinstance(timestamp_seconds, bool)
        or not isinstance(timestamp_seconds, int)
        or timestamp_seconds <= 0
    ):
        raise GateSigningError("positive_timestamp_seconds_required")
    if (
        isinstance(request_expiry_ms, bool)
        or not isinstance(request_expiry_ms, int)
        or request_expiry_ms <= timestamp_seconds * 1_000
    ):
        raise GateSigningError("future_request_expiry_ms_required")
