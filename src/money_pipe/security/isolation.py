"""Fail-closed research-runtime isolation attestations."""

import hashlib
import json
import re
from dataclasses import dataclass

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError

RESEARCH_ISOLATION_SCHEMA = "RESEARCH_ISOLATION_V1"
RESEARCH_DATABASE_ROLE = "money_pipe_research_only"
RESEARCH_NETWORK = "research_internal"
_DIGEST_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}$")
_ALLOWED_SECRETS = frozenset(
    {
        "research_database_url",
        "research_artifact_digest",
        "research_artifact_signature",
        "research_artifact_trust",
        "research_postgres_password",
    }
)
_ALLOWED_ENVIRONMENT_NAMES = frozenset(
    {
        "MONEY_PIPE_DATABASE_ROLE",
        "MONEY_PIPE_DATABASE_URL_FILE",
        "MONEY_PIPE_DATASET_ROOT",
        "MONEY_PIPE_EXCHANGE_EGRESS_ENABLED",
        "MONEY_PIPE_EXECUTION_MODE",
        "MONEY_PIPE_LIVE_LOCKED",
        "MONEY_PIPE_PROMOTION_EVIDENCE_ROOT",
        "MONEY_PIPE_PROMOTION_WRITE_ENABLED",
        "MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE",
        "MONEY_PIPE_RESEARCH_ARTIFACT_PATH",
        "MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE",
        "MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE",
        "MONEY_PIPE_RESEARCH_OUTPUT",
    }
)


class ResearchIsolationError(SafeDomainError):
    """A research worker requested a prohibited runtime capability."""


@dataclass(frozen=True, slots=True)
class ResearchRuntimeBoundary:
    """Secret-free observations of one proposed research runtime."""

    image_reference: str
    os_uid: int
    database_role: str
    network_name: str
    network_internal: bool
    root_filesystem_read_only: bool
    dataset_read_only: bool
    strategy_artifact_read_only: bool
    promotion_evidence_read_only: bool
    artifact_digest: str
    artifact_signature_verified: bool
    mounted_secret_names: frozenset[str]
    environment_names: frozenset[str]
    exchange_egress_enabled: bool
    docker_socket_mounted: bool
    operational_outbox_access: bool
    promotion_write_enabled: bool


@dataclass(frozen=True, slots=True)
class ResearchIsolationAttestation:
    """Canonical proof that a worker passed every local isolation boundary."""

    schema: str
    image_digest: str
    database_role: str
    network_name: str
    os_uid: int
    boundary_hash: str


def attest_research_isolation(
    boundary: ResearchRuntimeBoundary,
) -> ResearchIsolationAttestation:
    """Return a secret-free attestation or reject the worker before startup."""
    if not isinstance(boundary, ResearchRuntimeBoundary):
        raise ResearchIsolationError("research_runtime_boundary_required")
    if not _DIGEST_IMAGE.fullmatch(boundary.image_reference):
        raise ResearchIsolationError("digest_pinned_image_required")
    if (
        isinstance(boundary.os_uid, bool)
        or not isinstance(boundary.os_uid, int)
        or boundary.os_uid <= 0
    ):
        raise ResearchIsolationError("dedicated_nonroot_os_identity_required")
    if boundary.database_role != RESEARCH_DATABASE_ROLE:
        raise ResearchIsolationError("dedicated_research_database_role_required")
    if boundary.network_name != RESEARCH_NETWORK or boundary.network_internal is not True:
        raise ResearchIsolationError("dedicated_internal_network_required")
    if boundary.root_filesystem_read_only is not True:
        raise ResearchIsolationError("read_only_runtime_required")
    if boundary.dataset_read_only is not True:
        raise ResearchIsolationError("read_only_dataset_required")
    if boundary.strategy_artifact_read_only is not True:
        raise ResearchIsolationError("signed_read_only_artifact_required")
    if boundary.promotion_evidence_read_only is not True:
        raise ResearchIsolationError("promotion_evidence_read_only_required")
    if not is_canonical_sha256_reference(boundary.artifact_digest):
        raise ResearchIsolationError("canonical_artifact_digest_required")
    if boundary.image_reference.rsplit("@", maxsplit=1)[1] != boundary.artifact_digest:
        raise ResearchIsolationError("image_digest_binding_mismatch")
    if boundary.artifact_signature_verified is not True:
        raise ResearchIsolationError("signed_read_only_artifact_required")
    _require_name_set(boundary.mounted_secret_names, code="research_secret_names_required")
    if not boundary.mounted_secret_names <= _ALLOWED_SECRETS:
        raise ResearchIsolationError("research_secret_allowlist_violation")
    _require_name_set(
        boundary.environment_names,
        code="research_environment_names_required",
    )
    if not boundary.environment_names <= _ALLOWED_ENVIRONMENT_NAMES:
        raise ResearchIsolationError("research_environment_allowlist_violation")
    if boundary.exchange_egress_enabled is not False:
        raise ResearchIsolationError("exchange_egress_forbidden")
    if boundary.docker_socket_mounted is not False:
        raise ResearchIsolationError("docker_socket_forbidden")
    if boundary.operational_outbox_access is not False:
        raise ResearchIsolationError("operational_outbox_access_forbidden")
    if boundary.promotion_write_enabled is not False:
        raise ResearchIsolationError("promotion_write_forbidden")

    digest = boundary.image_reference.rsplit("@", maxsplit=1)[1]
    canonical = json.dumps(
        (
            RESEARCH_ISOLATION_SCHEMA,
            digest,
            boundary.os_uid,
            boundary.database_role,
            boundary.network_name,
            sorted(boundary.mounted_secret_names),
            sorted(boundary.environment_names),
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return ResearchIsolationAttestation(
        schema=RESEARCH_ISOLATION_SCHEMA,
        image_digest=digest,
        database_role=boundary.database_role,
        network_name=boundary.network_name,
        os_uid=boundary.os_uid,
        boundary_hash="sha256:" + hashlib.sha256(canonical).hexdigest(),
    )


def _require_name_set(value: object, *, code: str) -> None:
    if (
        not isinstance(value, frozenset)
        or any(not isinstance(item, str) or not item for item in value)
    ):
        raise ResearchIsolationError(code)
