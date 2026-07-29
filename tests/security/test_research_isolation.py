"""Research-runtime isolation and least-privilege policy contracts."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from money_pipe.security.isolation import (
    ResearchIsolationError,
    ResearchRuntimeBoundary,
    attest_research_isolation,
)

ROOT = Path(__file__).resolve().parents[2]
DIGEST = "sha256:" + ("a" * 64)
IMAGE = "registry.example/money-pipe-research@" + DIGEST


def _boundary() -> ResearchRuntimeBoundary:
    return ResearchRuntimeBoundary(
        image_reference=IMAGE,
        os_uid=10002,
        database_role="money_pipe_research_only",
        network_name="research_internal",
        network_internal=True,
        root_filesystem_read_only=True,
        dataset_read_only=True,
        strategy_artifact_read_only=True,
        promotion_evidence_read_only=True,
        artifact_digest=DIGEST,
        artifact_signature_verified=True,
        mounted_secret_names=frozenset(
            {
                "research_database_url",
                "research_artifact_digest",
                "research_artifact_signature",
                "research_artifact_trust",
            }
        ),
        environment_names=frozenset(
            {
                "MONEY_PIPE_EXECUTION_MODE",
                "MONEY_PIPE_LIVE_LOCKED",
                "MONEY_PIPE_DATABASE_ROLE",
            }
        ),
        exchange_egress_enabled=False,
        docker_socket_mounted=False,
        operational_outbox_access=False,
        promotion_write_enabled=False,
    )


@pytest.mark.security
def test_valid_research_boundary_produces_secret_free_attestation() -> None:
    attestation = attest_research_isolation(_boundary())

    assert attestation.schema == "RESEARCH_ISOLATION_V1"
    assert attestation.image_digest == DIGEST
    assert attestation.database_role == "money_pipe_research_only"
    assert attestation.network_name == "research_internal"
    assert attestation.boundary_hash.startswith("sha256:")
    assert "database_url" not in repr(attestation).lower()


@pytest.mark.security
@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"image_reference": "money-pipe-research:latest"}, "digest_pinned_image_required"),
        ({"os_uid": 0}, "dedicated_nonroot_os_identity_required"),
        ({"database_role": "money_pipe_app"}, "dedicated_research_database_role_required"),
        ({"network_name": "default"}, "dedicated_internal_network_required"),
        ({"network_internal": False}, "dedicated_internal_network_required"),
        ({"root_filesystem_read_only": False}, "read_only_runtime_required"),
        ({"dataset_read_only": False}, "read_only_dataset_required"),
        ({"strategy_artifact_read_only": False}, "signed_read_only_artifact_required"),
        ({"promotion_evidence_read_only": False}, "promotion_evidence_read_only_required"),
        ({"artifact_digest": "sha256:abc"}, "canonical_artifact_digest_required"),
        ({"artifact_signature_verified": False}, "signed_read_only_artifact_required"),
        (
            {"mounted_secret_names": frozenset({"gate_live_api_key"})},
            "research_secret_allowlist_violation",
        ),
        (
            {"environment_names": frozenset({"GATE_LIVE_SECRET"})},
            "research_environment_allowlist_violation",
        ),
        ({"exchange_egress_enabled": True}, "exchange_egress_forbidden"),
        ({"docker_socket_mounted": True}, "docker_socket_forbidden"),
        ({"operational_outbox_access": True}, "operational_outbox_access_forbidden"),
        ({"promotion_write_enabled": True}, "promotion_write_forbidden"),
    ],
)
def test_research_boundary_fails_closed_for_every_forbidden_capability(
    mutation: dict[str, object],
    code: str,
) -> None:
    with pytest.raises(ResearchIsolationError, match=code):
        attest_research_isolation(replace(_boundary(), **mutation))


@pytest.mark.security
def test_research_egress_policy_is_default_deny_and_gate_write_free() -> None:
    path = ROOT / "deploy/policies/research-egress.json"
    policy = json.loads(path.read_text(encoding="utf-8"))

    assert policy["schema"] == "RESEARCH_EGRESS_V1"
    assert policy["default_action"] == "DENY"
    assert policy["allowed_destinations"] == [
        {
            "service": "postgres-research",
            "protocol": "tcp",
            "port": 5432,
            "purpose": "research-data-only",
        }
    ]
    assert policy["exchange_endpoints_allowed"] is False
    assert policy["docker_socket_allowed"] is False


@pytest.mark.security
def test_research_database_role_is_nonprivileged_and_cannot_reach_operations() -> None:
    sql = (ROOT / "deploy/policies/research-role.sql").read_text(encoding="utf-8")

    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN NOREPLICATION NOBYPASSRLS" in sql
    assert "REVOKE ALL ON SCHEMA operational FROM money_pipe_research_only;" in sql
    assert "REVOKE ALL ON TABLE operational.outbox_message" in sql
    assert "REVOKE ALL ON TABLE operational.promotion_decision" in sql
    assert "GRANT SELECT ON ALL TABLES IN SCHEMA research" in sql
    assert "GRANT INSERT" not in sql
    assert "SECURITY DEFINER" in sql
    assert "GRANT EXECUTE ON FUNCTION research.consume_holdout_once" in sql


def test_research_compose_bootstraps_separate_admin_and_login_runtime_role() -> None:
    compose = (ROOT / "deploy/compose.research.yaml").read_text(encoding="utf-8")
    sql = (ROOT / "deploy/policies/research-role.sql").read_text(encoding="utf-8")

    assert "POSTGRES_USER: money_pipe_research_bootstrap" in compose
    assert "/docker-entrypoint-initdb.d/010-research-role.sql" in compose
    assert "money_pipe_research_only" in compose
    assert "LOGIN" in sql
    assert "NOLOGIN" not in sql
    assert "current_user" in compose
    assert "has_table_privilege" in compose
    assert "has_function_privilege" in compose


def test_testnet_compose_is_standalone_and_unassembled_adapter_is_profile_gated() -> None:
    compose = (ROOT / "deploy/compose.testnet.yaml").read_text(encoding="utf-8")
    runbook = (ROOT / "docs/operations/testnet-runbook.md").read_text(encoding="utf-8")

    assert "profiles:" in compose
    assert "adapter-not-assembled" in compose
    assert "-f compose.yaml -f deploy/compose.testnet.yaml" not in runbook
    assert "-f deploy/compose.testnet.yaml" in runbook
