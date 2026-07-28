"""DSR_V1과 10-partition PBO_CSCV_V1 골든 테스트."""

from decimal import Decimal

import pytest

from money_pipe.research.manifest import ManifestError
from money_pipe.research.statistics import (
    cscv_partition_sizes,
    deflated_sharpe_ratio,
    pbo_cscv_v1,
)


def test_dsr_v1_matches_the_paper_equation_standard_normal_baseline() -> None:
    probability = deflated_sharpe_ratio(
        candidate_sharpe=Decimal("1"),
        sample_count=2,
        skewness=Decimal("0"),
        pearson_kurtosis=Decimal("1"),
        trial_sharpes=(Decimal("0"),),
        correlation_eigenvalues=(Decimal("1"),),
    )

    assert abs(probability - Decimal("0.8413447460685429")) < Decimal("1e-15")


def test_cscv_uses_ten_chronological_partitions_and_all_252_splits() -> None:
    rows = tuple(tuple(Decimal("0") for _ in range(10)) for _ in range(252))
    trial_ids = tuple(f"trial-{index:02d}" for index in range(10))

    result = pbo_cscv_v1(rows, trial_ids=trial_ids)

    assert cscv_partition_sizes(252) == (26, 26, 25, 25, 25, 25, 25, 25, 25, 25)
    assert result.split_count == 252
    assert result.selected_trial_ids == ("trial-00",) * 252
    assert set(result.lambdas) == {Decimal("0")}
    assert result.probability == Decimal("1")


@pytest.mark.parametrize(
    ("rows", "trial_ids", "code"),
    [
        (
            tuple(tuple(Decimal("0") for _ in range(9)) for _ in range(200)),
            tuple(f"t-{index}" for index in range(9)),
            "pbo_minimum_trials_required",
        ),
        (
            tuple(tuple(Decimal("0") for _ in range(10)) for _ in range(199)),
            tuple(f"t-{index}" for index in range(10)),
            "pbo_partition_rows_required",
        ),
        (
            ((Decimal("0"),) * 10, (Decimal("0"),) * 9),
            tuple(f"t-{index}" for index in range(10)),
            "rectangular_return_matrix_required",
        ),
    ],
)
def test_pbo_rejects_invalid_or_incomplete_matrix(
    rows: tuple[tuple[Decimal, ...], ...],
    trial_ids: tuple[str, ...],
    code: str,
) -> None:
    with pytest.raises(ManifestError, match=code):
        pbo_cscv_v1(rows, trial_ids=trial_ids)
