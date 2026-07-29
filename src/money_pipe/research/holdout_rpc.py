"""Restricted database-function boundary for research holdout consumption."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.research.manifest import ManifestError, TimeRange
from money_pipe.research.splits import (
    HoldoutGuard,
    HoldoutReceipt,
    bind_holdout_receipt,
)


class ResearchHoldoutConsumptionRpcStore:
    """Consume holdouts through one SECURITY DEFINER function, without table writes."""

    durable = True

    __slots__ = ("_sessions",)

    def __init__(self, sessions: Callable[[], Session]) -> None:
        if not callable(sessions):
            raise TypeError("holdout_rpc_session_factory_required")
        self._sessions = sessions

    def consume_once(
        self,
        *,
        evaluation_id: str,
        dataset_id: str,
        holdout: TimeRange,
        candidate_hash: str,
        risk_policy_hash: str,
        completed_trades: int,
        minimum_trades: int,
    ) -> HoldoutReceipt:
        guard = HoldoutGuard(
            holdout=holdout,
            frozen_candidate_hash=candidate_hash,
            minimum_trades=minimum_trades,
        )
        receipt = bind_holdout_receipt(
            guard.reveal(
                candidate_hash=candidate_hash,
                completed_trades=completed_trades,
            ),
            evaluation_id=evaluation_id,
            dataset_id=dataset_id,
            risk_policy_hash=risk_policy_hash,
            minimum_trades=minimum_trades,
        )
        if receipt.receipt_hash is None:
            raise ManifestError("canonical_holdout_receipt_required")
        parameters = {
            "candidate_hash": candidate_hash,
            "completed_trades": completed_trades,
            "dataset_id": dataset_id,
            "evaluation_id": evaluation_id,
            "holdout_end": holdout.end,
            "holdout_start": holdout.start,
            "minimum_trades": minimum_trades,
            "receipt_hash": receipt.receipt_hash,
            "risk_policy_hash": risk_policy_hash,
        }
        try:
            with self._sessions() as session, session.begin():
                stored_hash = session.scalar(
                    text(
                        """
                        SELECT research.consume_holdout_once(
                            :evaluation_id,
                            :dataset_id,
                            :holdout_start,
                            :holdout_end,
                            :candidate_hash,
                            :risk_policy_hash,
                            :completed_trades,
                            :minimum_trades,
                            :receipt_hash
                        )
                        """
                    ),
                    parameters,
                )
                if stored_hash != receipt.receipt_hash:
                    raise ManifestError("holdout_receipt_mismatch")
                return receipt
        except ManifestError:
            raise
        except IntegrityError:
            raise ManifestError("holdout_already_revealed") from None
        except SQLAlchemyError:
            raise ManifestError("holdout_store_unavailable") from None
