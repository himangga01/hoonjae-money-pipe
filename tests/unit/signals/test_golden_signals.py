"""Golden signal examples from the approved grammar contract."""

from decimal import Decimal
from pathlib import Path

import pytest

from money_pipe.signals.models import CurrentPriceCondition, SignalErrorCode, SignalStatus
from money_pipe.signals.parser import parse_signal

FIXTURES = Path(__file__).parents[2] / "fixtures" / "signals"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.unit
def test_vvv_golden_signal_is_valid_and_preserves_source_spans() -> None:
    text = _fixture("vvv.txt")

    signal = parse_signal(text)

    assert signal.status is SignalStatus.VALID
    assert signal.symbol == "VVV_USDT"
    assert signal.direction == "LONG"
    assert signal.market_candidates == ("PERPETUAL",)
    assert signal.leverage_lower == 4
    assert signal.leverage_upper == 5
    assert signal.selected_leverage == 4
    assert signal.current_price_condition is CurrentPriceCondition.QUOTED_OR_CURRENT
    assert [item.value for item in signal.entries] == [Decimal("0.0048"), Decimal("0.0044")]
    assert [item.weight for item in signal.entries] == [Decimal("0.5"), Decimal("0.5")]
    assert [item.value for item in signal.targets] == [
        Decimal("0.0054"),
        Decimal("0.0060"),
        Decimal("0.0068"),
    ]
    assert signal.stop is not None
    assert text[signal.stop.span.start : signal.stop.span.end] == "0.0039"
    assert len(signal.excluded_spans) == 1
    assert text[signal.excluded_spans[0].start : signal.excluded_spans[0].end].startswith("/원화")


@pytest.mark.unit
def test_astr_032_target_is_rejected_by_price_outlier_v1() -> None:
    signal = parse_signal(_fixture("astr_outlier.txt"))

    assert signal.status is SignalStatus.REJECTED
    assert SignalErrorCode.PRICE_OUTLIER_V1 in signal.error_codes


@pytest.mark.unit
def test_krw_mutation_has_zero_influence_on_order_fields_and_hash() -> None:
    baseline = parse_signal(_fixture("vvv.txt"))
    mutation = parse_signal(_fixture("krw_mutation.txt"))

    assert mutation.status is SignalStatus.VALID
    assert mutation.order_fields == baseline.order_fields
    assert mutation.order_fields_hash == baseline.order_fields_hash


@pytest.mark.unit
def test_identical_inputs_have_identical_canonical_output() -> None:
    text = _fixture("vvv.txt")

    first = parse_signal(text)
    second = parse_signal(text)

    assert first == second
    assert first.canonical_order_fields == second.canonical_order_fields
