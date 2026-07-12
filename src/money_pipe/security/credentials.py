"""Fail-closed Gate credential preflight attestations."""

from dataclasses import dataclass
from enum import StrEnum

from money_pipe.config import CredentialScope, Environment, is_canonical_sha256_reference


class CredentialPolicyError(ValueError):
    """Report a safe credential policy rejection reason."""


class GatePermission(StrEnum):
    """Gate API-key permission categories used by the preflight."""

    READ = "read"
    SPOT_TRADE = "spot_trade"
    FUTURES_TRADE = "futures_trade"
    WITHDRAWAL = "withdrawal"
    WALLET = "wallet"


@dataclass(frozen=True, slots=True)
class GateCredentialPreflight:
    """Observed Gate controls before a credential can be selected."""

    environment: Environment
    credential_scope: CredentialScope
    permissions: frozenset[GatePermission]
    ip_allowlist_attested: bool
    dedicated_subaccount_attested: bool
    sole_writer_attested: bool
    hashed_subaccount: str


@dataclass(frozen=True, slots=True)
class GateCredentialAttestation:
    """Immutable result of a successful local credential preflight."""

    environment: Environment
    credential_scope: CredentialScope
    permissions: tuple[GatePermission, ...]
    ip_allowlist_attested: bool
    dedicated_subaccount_attested: bool
    sole_writer_attested: bool
    hashed_subaccount: str


def attest_gate_credentials(preflight: GateCredentialPreflight) -> GateCredentialAttestation:
    """Fail closed unless every least-privilege control is attested."""
    if any(not isinstance(permission, GatePermission) for permission in preflight.permissions):
        raise CredentialPolicyError("unknown_permission")
    forbidden = {GatePermission.WITHDRAWAL, GatePermission.WALLET}
    if preflight.permissions & forbidden:
        raise CredentialPolicyError("forbidden_permission")
    if not preflight.ip_allowlist_attested:
        raise CredentialPolicyError("ip_allowlist_required")
    if not preflight.dedicated_subaccount_attested:
        raise CredentialPolicyError("dedicated_subaccount_required")
    if not preflight.sole_writer_attested:
        raise CredentialPolicyError("sole_writer_required")
    if not is_canonical_sha256_reference(preflight.hashed_subaccount):
        raise CredentialPolicyError("hashed_subaccount_required")
    if not _scope_matches(preflight):
        raise CredentialPolicyError("credential_scope_mismatch")

    return GateCredentialAttestation(
        environment=preflight.environment,
        credential_scope=preflight.credential_scope,
        permissions=tuple(sorted(preflight.permissions, key=str)),
        ip_allowlist_attested=True,
        dedicated_subaccount_attested=True,
        sole_writer_attested=True,
        hashed_subaccount=preflight.hashed_subaccount,
    )


def _scope_matches(preflight: GateCredentialPreflight) -> bool:
    if preflight.environment is Environment.TESTNET:
        return preflight.credential_scope is CredentialScope.TESTNET
    if preflight.credential_scope is CredentialScope.LIVE_SPOT:
        return (
            GatePermission.SPOT_TRADE in preflight.permissions
            and GatePermission.FUTURES_TRADE not in preflight.permissions
        )
    if preflight.credential_scope is CredentialScope.LIVE_FUTURES:
        return (
            GatePermission.FUTURES_TRADE in preflight.permissions
            and GatePermission.SPOT_TRADE not in preflight.permissions
        )
    return False
