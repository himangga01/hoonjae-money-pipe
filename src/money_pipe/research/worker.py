"""Minimal executable research worker boundary; live and promotion writes stay denied."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path


class ResearchWorkerBoundaryError(RuntimeError):
    """A required isolation setting or mounted resource is absent."""


_EXACT_ENVIRONMENT = {
    "MONEY_PIPE_EXECUTION_MODE": "research",
    "MONEY_PIPE_LIVE_LOCKED": "true",
    "MONEY_PIPE_EXCHANGE_EGRESS_ENABLED": "false",
    "MONEY_PIPE_PROMOTION_WRITE_ENABLED": "false",
    "MONEY_PIPE_DATABASE_ROLE": "money_pipe_research_only",
}
_FILE_ENVIRONMENT = (
    "MONEY_PIPE_DATABASE_URL_FILE",
    "MONEY_PIPE_RESEARCH_ARTIFACT_PATH",
    "MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE",
    "MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE",
    "MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE",
)
_DIRECTORY_ENVIRONMENT = (
    "MONEY_PIPE_DATASET_ROOT",
    "MONEY_PIPE_RESEARCH_OUTPUT",
    "MONEY_PIPE_PROMOTION_EVIDENCE_ROOT",
)


def validate_boundary(environment: Mapping[str, str]) -> dict[str, object]:
    """Validate only capability metadata and mount presence; never read secrets."""
    if environment.get("MONEY_PIPE_PROMOTION_WRITE_ENABLED") != "false":
        raise ResearchWorkerBoundaryError("research_promotion_write_forbidden")
    for name, required in _EXACT_ENVIRONMENT.items():
        if environment.get(name) != required:
            raise ResearchWorkerBoundaryError(
                f"research_boundary_value_invalid:{name}"
            )
    for name in _FILE_ENVIRONMENT:
        value = environment.get(name)
        if not value or not Path(value).is_file():
            raise ResearchWorkerBoundaryError(
                f"research_boundary_file_missing:{name}"
            )
    for name in _DIRECTORY_ENVIRONMENT:
        value = environment.get(name)
        if not value or not Path(value).is_dir():
            raise ResearchWorkerBoundaryError(
                f"research_boundary_directory_missing:{name}"
            )
    return {
        "database_role": "money_pipe_research_only",
        "promotion_write": False,
        "schema": "RESEARCH_WORKER_BOUNDARY_V1",
        "status": "READY",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="money-pipe-research-worker")
    parser.add_argument(
        "command",
        choices=("validate-boundary",),
        nargs="?",
        default="validate-boundary",
    )
    parser.parse_args(argv)
    try:
        attestation = validate_boundary(os.environ)
    except ResearchWorkerBoundaryError as exc:
        sys.stderr.write(f"{exc}\n")
        return 78
    sys.stdout.write(
        json.dumps(attestation, separators=(",", ":"), sort_keys=True) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
