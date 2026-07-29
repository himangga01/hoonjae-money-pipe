"""Atomic SQLAlchemy adapter for one-time final-holdout consumption."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc
from money_pipe.persistence.models import HoldoutConsumptionRow
from money_pipe.research.manifest import ManifestError, TimeRange
from money_pipe.research.splits import (
    HoldoutGuard,
    HoldoutReceipt,
    bind_holdout_receipt,
)


class SqlAlchemyHoldoutConsumptionStore:
    """Durably reveal each evaluation holdout at most once."""

    durable = True

    __slots__ = ("_clock", "_sessions")

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        clock: Callable[[], datetime],
    ) -> None:
        if not callable(sessions) or not callable(clock):
            raise TypeError("holdout_store_dependencies_required")
        self._sessions = sessions
        self._clock = clock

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
        if (
            not is_canonical_sha256_reference(evaluation_id)
            or not is_canonical_sha256_reference(dataset_id)
            or not is_canonical_sha256_reference(candidate_hash)
            or not is_canonical_sha256_reference(risk_policy_hash)
        ):
            raise ManifestError("canonical_sha256_reference_required")
        guard = HoldoutGuard(
            holdout=holdout,
            frozen_candidate_hash=candidate_hash,
            minimum_trades=minimum_trades,
        )
        now = ensure_utc(self._clock())
        try:
            with self._sessions() as session, session.begin():
                existing = session.get(
                    HoldoutConsumptionRow,
                    evaluation_id,
                    with_for_update=True,
                )
                if existing is not None:
                    raise ManifestError("holdout_already_revealed")
                interval_owner = session.scalar(
                    select(HoldoutConsumptionRow.evaluation_id)
                    .where(
                        HoldoutConsumptionRow.dataset_id == dataset_id,
                        HoldoutConsumptionRow.holdout_start == holdout.start,
                        HoldoutConsumptionRow.holdout_end == holdout.end,
                    )
                    .with_for_update()
                )
                if interval_owner is not None:
                    raise ManifestError("holdout_already_revealed")
                bare_receipt = guard.reveal(
                    candidate_hash=candidate_hash,
                    completed_trades=completed_trades,
                )
                receipt = bind_holdout_receipt(
                    bare_receipt,
                    evaluation_id=evaluation_id,
                    dataset_id=dataset_id,
                    risk_policy_hash=risk_policy_hash,
                    minimum_trades=minimum_trades,
                )
                session.add(
                    HoldoutConsumptionRow(
                        evaluation_id=evaluation_id,
                        dataset_id=dataset_id,
                        holdout_start=holdout.start,
                        holdout_end=holdout.end,
                        candidate_hash=candidate_hash,
                        risk_policy_hash=risk_policy_hash,
                        completed_trades=completed_trades,
                        minimum_trades=minimum_trades,
                        receipt_hash=receipt.receipt_hash,
                        consumed_at=now,
                    )
                )
                session.flush()
                return receipt
        except ManifestError:
            raise
        except IntegrityError:
            raise ManifestError("holdout_already_revealed") from None
        except SQLAlchemyError:
            raise ManifestError("holdout_store_unavailable") from None
