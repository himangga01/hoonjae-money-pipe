"""Atomic in-process model for account-wide exposure reservations."""

from dataclasses import dataclass, replace
from decimal import Decimal
from threading import RLock

from money_pipe.domain.enums import MarketType
from money_pipe.risk.policy import ManualRiskPolicy, RiskRequest, RiskSnapshot


class ReservationConflictError(RuntimeError):
    """Reservation failed closed before persistence or venue submission."""


@dataclass(frozen=True, slots=True)
class ExposureReservation:
    """One active preview reservation."""

    preview_id: str
    owner_key: tuple[MarketType, str]
    request: RiskRequest


class ReservationBook:
    """Reference port model; database adapters must provide equivalent row locking."""

    def __init__(self, policy: ManualRiskPolicy) -> None:
        self._policy = policy
        self._lock = RLock()
        self._by_preview: dict[str, ExposureReservation] = {}
        self._by_owner: dict[tuple[MarketType, str], str] = {}

    def reserve(
        self, preview_id: str, request: RiskRequest, snapshot: RiskSnapshot
    ) -> ExposureReservation:
        """Atomically reserve the owner and all account-wide risk dimensions."""
        if not preview_id:
            raise ReservationConflictError("preview_id_required")
        owner = (
            request.market,
            request.base_asset if request.market is MarketType.SPOT else request.symbol,
        )
        with self._lock:
            if existing := self._by_preview.get(preview_id):
                return existing
            if owner in self._by_owner:
                raise ReservationConflictError("active_owner_conflict")
            combined = self._with_active(snapshot)
            decision = self._policy.evaluate(request, combined)
            if not decision.allowed:
                raise ReservationConflictError(decision.codes[0].value)
            reservation = ExposureReservation(preview_id, owner, request)
            self._by_preview[preview_id] = reservation
            self._by_owner[owner] = preview_id
            return reservation

    def release(self, preview_id: str) -> None:
        """Idempotently release one reservation."""
        with self._lock:
            reservation = self._by_preview.pop(preview_id, None)
            if reservation is not None:
                self._by_owner.pop(reservation.owner_key, None)

    def active(self, preview_id: str) -> ExposureReservation | None:
        """Read one active reservation."""
        with self._lock:
            return self._by_preview.get(preview_id)

    def _with_active(self, snapshot: RiskSnapshot) -> RiskSnapshot:
        requests = tuple(item.request for item in self._by_preview.values())
        return replace(
            snapshot,
            aggregate_open_risk=snapshot.aggregate_open_risk
            + sum(
                (max(item.planned_loss, item.gap_stressed_loss) for item in requests), Decimal(0)
            ),
            spot_budget=snapshot.spot_budget
            + sum((item.spot_budget for item in requests), Decimal(0)),
            futures_margin=snapshot.futures_margin
            + sum((item.futures_margin for item in requests), Decimal(0)),
            futures_notional=snapshot.futures_notional
            + sum((item.futures_notional for item in requests), Decimal(0)),
            manual_intents=snapshot.manual_intents + len(requests),
        )
