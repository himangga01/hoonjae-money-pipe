"""SELECT-only 연구 role의 제한된 holdout 소비 함수 경계."""

from datetime import UTC, datetime, timedelta
from typing import Any

from money_pipe.research.holdout_rpc import ResearchHoldoutConsumptionRpcStore
from money_pipe.research.manifest import TimeRange

NOW = datetime(2026, 7, 29, 10, 0, tzinfo=UTC)


def _hash(marker: str) -> str:
    return "sha256:" + marker * 64


class _ScalarSession:
    def __init__(self) -> None:
        self.parameters: dict[str, Any] | None = None

    def __enter__(self) -> "_ScalarSession":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def begin(self) -> "_ScalarSession":
        return self

    def scalar(self, statement: object, parameters: dict[str, Any]) -> str:
        assert "research.consume_holdout_once" in str(statement)
        self.parameters = parameters
        return parameters["receipt_hash"]


def test_rpc_store_uses_only_the_narrow_consume_function() -> None:
    session = _ScalarSession()
    store = ResearchHoldoutConsumptionRpcStore(lambda: session)

    receipt = store.consume_once(
        evaluation_id=_hash("1"),
        dataset_id=_hash("2"),
        holdout=TimeRange(NOW - timedelta(days=365), NOW),
        candidate_hash=_hash("3"),
        risk_policy_hash=_hash("4"),
        completed_trades=40,
        minimum_trades=30,
    )

    assert session.parameters is not None
    assert session.parameters["receipt_hash"] == receipt.receipt_hash
    assert receipt.dataset_id == _hash("2")
