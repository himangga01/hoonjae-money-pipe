"""Fail-closed runtime and Gate credential configuration tests."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from money_pipe.config import CredentialScope, Environment, Settings
from money_pipe.promotion.live_lock import (
    LiveAuthorityError,
    LiveLock,
    LiveState,
    SubmissionAuthorityEvidence,
)
from money_pipe.security.credentials import (
    CredentialPolicyError,
    GateCredentialPreflight,
    GatePermission,
    attest_gate_credentials,
)

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"
HASH_C = f"sha256:{'c' * 64}"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": Environment.TESTNET,
        "credential_scope": CredentialScope.TESTNET,
        "gate_base_url": "https://api-testnet.gateapi.io/api/v4",
        "gate_secret_file": Path("/run/secrets/synthetic-gate-reference"),
    }
    values.update(overrides)
    return Settings(**values)


def _preflight(**overrides: object) -> GateCredentialPreflight:
    values: dict[str, object] = {
        "environment": Environment.TESTNET,
        "credential_scope": CredentialScope.TESTNET,
        "permissions": frozenset({GatePermission.READ, GatePermission.SPOT_TRADE}),
        "ip_allowlist_attested": True,
        "dedicated_subaccount_attested": True,
        "sole_writer_attested": True,
        "hashed_subaccount": HASH_A,
    }
    values.update(overrides)
    return GateCredentialPreflight(**values)


def test_testnet_configuration_accepts_a_testnet_host() -> None:
    settings = _settings()

    settings.validate_runtime()


@pytest.mark.parametrize(
    "untrusted_url",
    [
        "https://fake-testnet.example/api/v4",
        "http://api-testnet.gateapi.io/api/v4",
        "https://caller@api-testnet.gateapi.io/api/v4",
        "https://api-testnet.gateapi.io:443/api/v4",
        "https://api-testnet.gateapi.io/api/v4.evil",
        "https://api-testnet.gateapi.io/api/v4?redirect=1",
    ],
)
def test_testnet_configuration_rejects_non_allowlisted_endpoints(
    untrusted_url: str,
) -> None:
    settings = _settings(gate_base_url=untrusted_url)

    with pytest.raises(ValueError, match="testnet_host_required"):
        settings.validate_runtime()


def test_testnet_configuration_rejects_a_live_host() -> None:
    settings = _settings(gate_base_url="https://api.gateio.ws/api/v4")

    with pytest.raises(ValueError, match="testnet_host_required"):
        settings.validate_runtime()


def test_testnet_configuration_rejects_live_credentials() -> None:
    settings = _settings(credential_scope=CredentialScope.LIVE_SPOT)

    with pytest.raises(ValueError, match="credential_scope_mismatch"):
        settings.validate_runtime()


def test_live_configuration_rejects_a_testnet_host() -> None:
    settings = _settings(
        environment=Environment.LIVE,
        credential_scope=CredentialScope.LIVE_SPOT,
    )

    with pytest.raises(ValueError, match="live_host_required"):
        settings.validate_runtime()


def test_live_configuration_rejects_testnet_credentials() -> None:
    settings = _settings(
        environment=Environment.LIVE,
        gate_base_url="https://api.gateio.ws/api/v4",
    )

    with pytest.raises(ValueError, match="credential_scope_mismatch"):
        settings.validate_runtime()


def test_live_configuration_remains_locked_with_an_isolated_live_scope() -> None:
    settings = _settings(
        environment=Environment.LIVE,
        credential_scope=CredentialScope.LIVE_FUTURES,
        gate_base_url="https://api.gateio.ws/api/v4",
    )

    settings.validate_runtime()
    assert settings.live_locked is True


def test_runtime_configuration_cannot_disable_the_live_lock() -> None:
    settings = _settings(live_locked=False)

    with pytest.raises(ValueError, match="live_lock_evidence_required"):
        settings.validate_runtime()


def test_secret_file_reference_is_redacted_from_settings_repr() -> None:
    marker = "synthetic-secret-reference-marker"
    settings = _settings(gate_secret_file=Path("/run/secrets") / marker)

    rendered = repr(settings)

    assert marker not in rendered
    assert "gate_secret_file" not in rendered


@pytest.mark.parametrize(
    "forbidden_permission",
    [GatePermission.WITHDRAWAL, GatePermission.WALLET],
)
def test_gate_credentials_reject_forbidden_permissions(
    forbidden_permission: GatePermission,
) -> None:
    preflight = _preflight(
        permissions=frozenset({GatePermission.READ, forbidden_permission}),
    )

    with pytest.raises(CredentialPolicyError, match="forbidden_permission"):
        attest_gate_credentials(preflight)


def test_gate_credentials_require_an_ip_allowlist_attestation() -> None:
    preflight = _preflight(ip_allowlist_attested=False)

    with pytest.raises(CredentialPolicyError, match="ip_allowlist_required"):
        attest_gate_credentials(preflight)


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("dedicated_subaccount_attested", "dedicated_subaccount_required"),
        ("sole_writer_attested", "sole_writer_required"),
    ],
)
def test_gate_credentials_require_dedicated_sole_writer_attestations(
    field: str,
    reason: str,
) -> None:
    preflight = _preflight(**{field: False})

    with pytest.raises(CredentialPolicyError, match=reason):
        attest_gate_credentials(preflight)


def test_valid_gate_preflight_produces_an_immutable_attestation() -> None:
    attestation = attest_gate_credentials(_preflight())

    assert attestation.ip_allowlist_attested is True
    assert attestation.dedicated_subaccount_attested is True
    assert attestation.sole_writer_attested is True
    with pytest.raises(FrozenInstanceError):
        attestation.sole_writer_attested = False  # type: ignore[misc]


def test_gate_credentials_require_a_hashed_subaccount_identity() -> None:
    preflight = _preflight(hashed_subaccount="sha256:not-a-canonical-digest")

    with pytest.raises(CredentialPolicyError, match="hashed_subaccount_required"):
        attest_gate_credentials(preflight)


def test_gate_credentials_reject_unknown_permission_values() -> None:
    preflight = _preflight(permissions=frozenset({"unknown_permission"}))

    with pytest.raises(CredentialPolicyError, match="unknown_permission"):
        attest_gate_credentials(preflight)


def test_live_spot_credentials_reject_mixed_futures_permission() -> None:
    preflight = _preflight(
        environment=Environment.LIVE,
        credential_scope=CredentialScope.LIVE_SPOT,
        permissions=frozenset(
            {GatePermission.READ, GatePermission.SPOT_TRADE, GatePermission.FUTURES_TRADE}
        ),
    )

    with pytest.raises(CredentialPolicyError, match="credential_scope_mismatch"):
        attest_gate_credentials(preflight)


def test_live_submission_without_evidence_is_rejected() -> None:
    lock = LiveLock.locked()

    with pytest.raises(LiveAuthorityError, match="authority_evidence_required"):
        lock.require_submission_authority(None)


def _authority_evidence(**overrides: object) -> SubmissionAuthorityEvidence:
    values: dict[str, object] = {
        "execution_attestation_id": HASH_A,
        "live_epoch": 3,
        "risk_policy_epoch": 4,
        "approval_event_hash": HASH_B,
    }
    values.update(overrides)
    return SubmissionAuthorityEvidence(**values)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"live_epoch": 2}, "stale_live_epoch"),
        ({"risk_policy_epoch": 3}, "stale_risk_policy_epoch"),
        (
            {"execution_attestation_id": HASH_C},
            "stale_execution_attestation",
        ),
        (
            {"approval_event_hash": "sha256:not-a-canonical-digest"},
            "approval_evidence_required",
        ),
        ({}, "live_locked"),
    ],
)
def test_live_submission_rejects_stale_or_locked_authority(
    overrides: dict[str, object],
    reason: str,
) -> None:
    lock = LiveLock.candidate_for_evidence_review(live_epoch=3, risk_policy_epoch=4)
    lock.bind_attestation(HASH_A)

    assert lock.risk_policy_epoch == 4
    with pytest.raises(LiveAuthorityError, match=reason):
        lock.require_submission_authority(_authority_evidence(**overrides))


def test_live_lock_rejects_negative_epochs() -> None:
    with pytest.raises(ValueError, match="epoch_must_be_non_negative"):
        LiveLock.locked(live_epoch=-1)


def test_unlocked_live_lock_cannot_be_constructed_from_caller_input() -> None:
    with pytest.raises(LiveAuthorityError, match="verified_live_transition_required"):
        LiveLock(
            state=LiveState.UNLOCKED,
            live_epoch=0,
            reason_code="caller_supplied",
        )
