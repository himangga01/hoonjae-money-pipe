"""A structlog-compatible processor with a strict scalar allowlist."""

import re
from datetime import datetime
from uuid import UUID

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc

_SYMBOL = re.compile(r"[A-Z0-9]{2,20}_[A-Z0-9]{2,20}\Z")
_LEVELS = frozenset({"debug", "info", "warning", "error", "critical"})
_ALLOWED_EVENTS = frozenset(
    {
        "audit.appended",
        "intent.validated",
        "live.relocked",
        "order.reconciled",
        "order.submitted",
        "payload.tombstoned",
        "reconciliation.completed",
        "reconciliation.started",
        "risk.paused",
        "service.started",
        "service.stopped",
        "telegram.delivery_delayed",
    }
)
_ALLOWED_REASON_CODES = frozenset(
    {
        "audit_gap",
        "credential_rejected",
        "kill_switch",
        "live_locked",
        "reconciliation_required",
        "risk_limit",
        "stale_evidence",
    }
)
_ENUM_FIELDS: dict[str, frozenset[str]] = {
    "environment": frozenset({"testnet", "live"}),
    "mode": frozenset({"MANUAL", "AUTOMATED"}),
    "market_type": frozenset({"SPOT", "PERPETUAL"}),
    "live_state": frozenset({"LOCKED", "CANDIDATE", "UNLOCKED", "LATCHED"}),
}
_UUID_FIELDS = frozenset({"correlation_id", "intent_id", "order_id", "outbox_id"})
_HASH_FIELDS = frozenset({"hashed_subaccount", "execution_attestation_id"})
_EPOCH_FIELDS = frozenset({"live_epoch", "risk_policy_epoch", "incident_epoch", "sequence"})


def secret_safe_event_processor(
    _logger: object,
    method_name: str,
    event_dict: dict[str, object],
) -> dict[str, object]:
    """Return a new dictionary containing only validated operational fields."""
    event = event_dict.get("event")
    safe: dict[str, object] = {
        "event": event
        if isinstance(event, str) and event in _ALLOWED_EVENTS
        else "unsafe_event_redacted",
        "level": method_name if method_name in _LEVELS else "info",
    }

    reason_code = event_dict.get("reason_code")
    if isinstance(reason_code, str) and reason_code in _ALLOWED_REASON_CODES:
        safe["reason_code"] = reason_code

    for field, allowed in _ENUM_FIELDS.items():
        value = event_dict.get(field)
        if isinstance(value, str) and value in allowed:
            safe[field] = value

    symbol = event_dict.get("symbol")
    if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol):
        safe["symbol"] = symbol

    for field in _UUID_FIELDS:
        value = event_dict.get(field)
        if isinstance(value, str) and _is_canonical_uuid(value):
            safe[field] = value

    for field in _HASH_FIELDS:
        value = event_dict.get(field)
        if isinstance(value, str) and is_canonical_sha256_reference(value):
            safe[field] = value

    for field in _EPOCH_FIELDS:
        value = event_dict.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            safe[field] = value

    timestamp = event_dict.get("timestamp")
    if isinstance(timestamp, datetime):
        try:
            ensure_utc(timestamp)
        except TypeError, ValueError:
            pass
        else:
            safe["timestamp"] = timestamp.isoformat()

    return safe


def _is_canonical_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False
