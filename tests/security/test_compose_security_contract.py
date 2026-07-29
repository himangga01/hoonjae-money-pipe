"""Fail-closed deployment scaffold contracts."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    Path("compose.yaml"),
    Path("deploy/compose.testnet.yaml"),
    Path("deploy/compose.research.yaml"),
)


def _read(relative_path: Path) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _load_compose(relative_path: Path) -> dict[str, object]:
    document = yaml.safe_load(_read(relative_path))
    assert isinstance(document, dict)
    return document


@pytest.mark.security
@pytest.mark.parametrize("relative_path", COMPOSE_FILES)
def test_postgresql_18_volume_uses_version_aware_parent(
    relative_path: Path,
) -> None:
    """PostgreSQL 18 persists its version-specific PGDATA below the parent volume."""
    compose = _read(relative_path)

    assert "/var/lib/postgresql/data" not in compose
    assert re.search(r"- [a-z_]+:/var/lib/postgresql(?:\s|$)", compose)


@pytest.mark.security
def test_research_image_requires_an_immutable_digest() -> None:
    """Research startup must fail interpolation when image or digest is absent."""
    compose = _read(Path("deploy/compose.research.yaml"))

    required_digest_image = re.compile(
        r'image: "\$\{MONEY_PIPE_RESEARCH_IMAGE:\?[^}]+\}'
        r"@sha256:\$\{MONEY_PIPE_RESEARCH_IMAGE_DIGEST:\?[^}]+\}\""
    )
    assert required_digest_image.search(compose)
    assert "money-pipe-research:local" not in compose


@pytest.mark.security
def test_research_artifact_is_read_only_and_verified_before_worker_start() -> None:
    """Artifact, signature, and trust root must be external and verified at entrypoint."""
    compose = _read(Path("deploy/compose.research.yaml"))

    assert "signed_strategy_artifact:/research/strategy:ro" in compose
    assert "MONEY_PIPE_RESEARCH_ARTIFACT_PATH: /research/strategy/strategy.tar.zst" in compose
    assert "MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE:" in compose
    assert "MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE:" in compose
    assert "MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE:" in compose
    for external_resource in (
        "signed_strategy_artifact",
        "research_artifact_digest",
        "research_artifact_signature",
        "research_artifact_trust",
    ):
        assert f"{external_resource}:" in compose
        assert f"- {external_resource}" in compose

    assert 'MONEY_PIPE_LIVE_LOCKED: "true"' in compose
    assert 'MONEY_PIPE_EXCHANGE_EGRESS_ENABLED: "false"' in compose
    assert 'MONEY_PIPE_PROMOTION_WRITE_ENABLED: "false"' in compose
    assert "internal: true" in compose
    assert "docker.sock" not in compose


@pytest.mark.security
def test_research_worker_passes_fixed_cli_argv_through_verifier() -> None:
    """Compose must supply a non-empty exec-form command for the verifier to exec."""
    compose = _load_compose(Path("deploy/compose.research.yaml"))
    services = compose.get("services")
    assert isinstance(services, dict)
    worker = services.get("research-worker")
    assert isinstance(worker, dict)

    assert worker.get("entrypoint") == [
        "/bin/sh",
        "/opt/money-pipe/verify-research-artifact.sh",
    ]
    command = worker.get("command")
    assert command == [
        "python",
        "-m",
        "money_pipe.research.worker",
        "validate-boundary",
    ]
    assert isinstance(command, list)
    assert command
    assert all(isinstance(argument, str) and argument for argument in command)

    verifier = _read(Path("deploy/research/verify-research-artifact.sh"))
    assert 'exec "$@"' in verifier


@pytest.mark.security
def test_research_verifier_orders_digest_signature_then_exec() -> None:
    """No worker command may execute before both integrity checks succeed."""
    verifier_path = ROOT / "deploy/research/verify-research-artifact.sh"

    assert verifier_path.is_file()
    verifier = verifier_path.read_text(encoding="utf-8")
    assert "set -eu" in verifier
    assert "set -x" not in verifier
    assert "|| true" not in verifier

    digest_check = verifier.index("sha256sum")
    signature_check = verifier.index("openssl dgst -sha256 -verify")
    worker_exec = verifier.index('exec "$@"')
    assert digest_check < signature_check < worker_exec


@pytest.mark.security
def test_ci_runs_compose_security_and_posix_syntax_contracts() -> None:
    """The cross-platform gate retains static security checks and Linux shell parsing."""
    workflow = _read(Path(".github/workflows/ci.yml"))

    assert "tests/security" in workflow
    assert "/bin/sh -n deploy/research/verify-research-artifact.sh" in workflow


@pytest.mark.security
def test_research_verifier_keeps_posix_line_endings() -> None:
    """Windows checkouts must not convert the Linux entrypoint to CRLF."""
    attributes_path = ROOT / ".gitattributes"

    assert attributes_path.is_file()
    attributes = attributes_path.read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in attributes.splitlines()
