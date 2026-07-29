"""연구 worker 최소 실행 경계의 fail-closed 단위 계약."""

from pathlib import Path

import pytest

from money_pipe.research.worker import (
    ResearchWorkerBoundaryError,
    validate_boundary,
)


def _environment(root: Path) -> dict[str, str]:
    dataset = root / "input"
    output = root / "output"
    evidence = root / "evidence"
    strategy = root / "strategy.tar.zst"
    database_url = root / "database-url"
    digest = root / "digest"
    signature = root / "signature"
    trust = root / "trust"
    for directory in (dataset, output, evidence):
        directory.mkdir()
    for file in (strategy, database_url, digest, signature, trust):
        file.write_text("opaque", encoding="utf-8")
    return {
        "MONEY_PIPE_EXECUTION_MODE": "research",
        "MONEY_PIPE_LIVE_LOCKED": "true",
        "MONEY_PIPE_EXCHANGE_EGRESS_ENABLED": "false",
        "MONEY_PIPE_PROMOTION_WRITE_ENABLED": "false",
        "MONEY_PIPE_DATABASE_ROLE": "money_pipe_research_only",
        "MONEY_PIPE_DATABASE_URL_FILE": str(database_url),
        "MONEY_PIPE_DATASET_ROOT": str(dataset),
        "MONEY_PIPE_RESEARCH_OUTPUT": str(output),
        "MONEY_PIPE_PROMOTION_EVIDENCE_ROOT": str(evidence),
        "MONEY_PIPE_RESEARCH_ARTIFACT_PATH": str(strategy),
        "MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE": str(digest),
        "MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE": str(signature),
        "MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE": str(trust),
    }


def test_worker_entrypoint_validates_a_promotion_write_free_boundary(
    tmp_path: Path,
) -> None:
    attestation = validate_boundary(_environment(tmp_path))

    assert attestation == {
        "database_role": "money_pipe_research_only",
        "promotion_write": False,
        "schema": "RESEARCH_WORKER_BOUNDARY_V1",
        "status": "READY",
    }


def test_worker_entrypoint_rejects_promotion_write_enablement(tmp_path: Path) -> None:
    environment = _environment(tmp_path)
    environment["MONEY_PIPE_PROMOTION_WRITE_ENABLED"] = "true"

    with pytest.raises(
        ResearchWorkerBoundaryError,
        match="research_promotion_write_forbidden",
    ):
        validate_boundary(environment)
