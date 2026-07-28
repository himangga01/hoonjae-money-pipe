"""Decimal DSR_V1 and deterministic 10-partition PBO_CSCV_V1."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import combinations

from money_pipe.research.manifest import ManifestError, canonical_hash
from money_pipe.research.metrics import nonannualized_sharpe

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_PI = Decimal(
    "3.141592653589793238462643383279502884197169399375105820974944592307816406"
)
_EULER_GAMMA = Decimal(
    "0.57721566490153286060651209008240243104215933593992"
)


@dataclass(frozen=True, slots=True)
class DsrResult:
    """DSR probability and its reproducible intermediate evidence."""

    probability: Decimal
    candidate_sharpe: Decimal
    benchmark_sharpe: Decimal
    effective_trials: Decimal
    skewness: Decimal
    pearson_kurtosis: Decimal


@dataclass(frozen=True, slots=True)
class PboResult:
    """All CSCV lambdas, selected trials, and full matrix identity."""

    probability: Decimal
    lambdas: tuple[Decimal, ...]
    selected_trial_ids: tuple[str, ...]
    split_count: int
    matrix_hash: str


def deflated_sharpe_ratio(
    *,
    candidate_sharpe: Decimal,
    sample_count: int,
    skewness: Decimal,
    pearson_kurtosis: Decimal,
    trial_sharpes: tuple[Decimal, ...],
    correlation_eigenvalues: tuple[Decimal, ...],
) -> Decimal:
    """Evaluate the normative DSR_V1 probability from paper-equation inputs."""
    return deflated_sharpe_result(
        candidate_sharpe=candidate_sharpe,
        sample_count=sample_count,
        skewness=skewness,
        pearson_kurtosis=pearson_kurtosis,
        trial_sharpes=trial_sharpes,
        correlation_eigenvalues=correlation_eigenvalues,
    ).probability


def deflated_sharpe_result(
    *,
    candidate_sharpe: Decimal,
    sample_count: int,
    skewness: Decimal,
    pearson_kurtosis: Decimal,
    trial_sharpes: tuple[Decimal, ...],
    correlation_eigenvalues: tuple[Decimal, ...],
) -> DsrResult:
    """Return DSR with effective trial count and benchmark Sharpe."""
    for value in (candidate_sharpe, skewness, pearson_kurtosis):
        _finite(value)
    if isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count < 2:
        raise ManifestError("dsr_sample_count_required")
    if not isinstance(trial_sharpes, tuple) or not trial_sharpes:
        raise ManifestError("trial_sharpes_required")
    if not isinstance(correlation_eigenvalues, tuple) or not correlation_eigenvalues:
        raise ManifestError("correlation_eigenvalues_required")
    for value in trial_sharpes:
        _finite(value)
    for value in correlation_eigenvalues:
        _finite(value)
        if value < 0:
            raise ManifestError("nonnegative_correlation_eigenvalue_required")
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        eigen_sum = sum(correlation_eigenvalues, start=_ZERO)
        eigen_square_sum = sum(
            (value * value for value in correlation_eigenvalues),
            start=_ZERO,
        )
        if eigen_sum <= 0 or eigen_square_sum <= 0:
            raise ManifestError("positive_correlation_spectrum_required")
        effective = (eigen_sum * eigen_sum) / eigen_square_sum
        effective = min(Decimal(len(trial_sharpes)), max(_ONE, effective))
        benchmark = _ZERO
        if effective > _ONE:
            if len(trial_sharpes) < 2:
                raise ManifestError("trial_sharpe_variance_required")
            variance = _sample_variance(trial_sharpes)
            e = _ONE.exp()
            first = normal_ppf(_ONE - _ONE / effective)
            second = normal_ppf(_ONE - _ONE / (effective * e))
            benchmark = variance.sqrt() * (
                (_ONE - _EULER_GAMMA) * first + _EULER_GAMMA * second
            )
        denominator_squared = (
            _ONE
            - skewness * candidate_sharpe
            + ((pearson_kurtosis - _ONE) / Decimal(4))
            * candidate_sharpe
            * candidate_sharpe
        )
        if denominator_squared <= 0:
            raise ManifestError("nonpositive_dsr_denominator")
        statistic = (
            (candidate_sharpe - benchmark)
            * Decimal(sample_count - 1).sqrt()
            / denominator_squared.sqrt()
        )
        probability = normal_cdf(statistic)
        if not probability.is_finite() or not (_ZERO <= probability <= _ONE):
            raise ManifestError("nonfinite_dsr_probability")
        return DsrResult(
            probability=probability,
            candidate_sharpe=candidate_sharpe,
            benchmark_sharpe=benchmark,
            effective_trials=effective,
            skewness=skewness,
            pearson_kurtosis=pearson_kurtosis,
        )


def dsr_v1(
    candidate_returns: tuple[Decimal, ...],
    trial_return_matrix: tuple[tuple[Decimal, ...], ...],
) -> DsrResult:
    """Derive every DSR input from aligned preregistered pre-holdout OOS returns."""
    rows, columns = _validate_matrix(trial_return_matrix, minimum_columns=1)
    if len(candidate_returns) != rows:
        raise ManifestError("aligned_candidate_returns_required")
    for value in candidate_returns:
        _finite(value)
    candidate = nonannualized_sharpe(candidate_returns)
    if candidate is None or not candidate.is_finite():
        raise ManifestError("finite_candidate_sharpe_required")
    trial_columns = tuple(
        tuple(trial_return_matrix[row][column] for row in range(rows))
        for column in range(columns)
    )
    sharpes = tuple(_finite_sharpe(column) for column in trial_columns)
    return deflated_sharpe_result(
        candidate_sharpe=candidate,
        sample_count=rows,
        skewness=sample_skewness(candidate_returns),
        pearson_kurtosis=sample_pearson_kurtosis(candidate_returns),
        trial_sharpes=sharpes,
        correlation_eigenvalues=correlation_eigenvalues(trial_return_matrix),
    )


def pbo_cscv_v1(
    return_matrix: tuple[tuple[Decimal, ...], ...],
    *,
    trial_ids: tuple[str, ...],
) -> PboResult:
    """Evaluate all 252 symmetric 5/5 splits with stable tie ranking."""
    rows, columns = _validate_matrix(return_matrix, minimum_columns=10)
    if rows < 200:
        raise ManifestError("pbo_partition_rows_required")
    if (
        not isinstance(trial_ids, tuple)
        or len(trial_ids) != columns
        or not all(isinstance(trial_id, str) and trial_id for trial_id in trial_ids)
        or len(set(trial_ids)) != columns
    ):
        raise ManifestError("canonical_trial_ids_required")
    sizes = cscv_partition_sizes(rows)
    if min(sizes) < 20:
        raise ManifestError("pbo_partition_rows_required")
    partitions: list[tuple[tuple[Decimal, ...], ...]] = []
    cursor = 0
    for size in sizes:
        partitions.append(return_matrix[cursor : cursor + size])
        cursor += size

    lambdas: list[Decimal] = []
    selected: list[str] = []
    for is_indices in combinations(range(10), 5):
        is_set = frozenset(is_indices)
        is_rows = tuple(
            row
            for partition_index, partition in enumerate(partitions)
            if partition_index in is_set
            for row in partition
        )
        oos_rows = tuple(
            row
            for partition_index, partition in enumerate(partitions)
            if partition_index not in is_set
            for row in partition
        )
        is_sharpes = _matrix_sharpes(is_rows, columns)
        best = max(is_sharpes)
        winner_id = min(
            trial_ids[index] for index, value in enumerate(is_sharpes) if value == best
        )
        winner = trial_ids.index(winner_id)
        selected.append(winner_id)
        oos_sharpes = _matrix_sharpes(oos_rows, columns)
        selected_value = oos_sharpes[winner]
        lower = sum(value < selected_value for value in oos_sharpes)
        equal = sum(value == selected_value for value in oos_sharpes)
        rank = Decimal(lower) + (Decimal(equal) + _ONE) / _TWO
        omega = rank / Decimal(columns + 1)
        lambdas.append((omega / (_ONE - omega)).ln())
    probability = Decimal(sum(value <= 0 for value in lambdas)) / Decimal(len(lambdas))
    matrix_payload = {
        "rows": [
            [canonical_decimal(value) for value in row]
            for row in return_matrix
        ],
        "schema_version": "PBO_CSCV_V1",
        "trial_ids": list(trial_ids),
    }
    return PboResult(
        probability=probability,
        lambdas=tuple(lambdas),
        selected_trial_ids=tuple(selected),
        split_count=len(lambdas),
        matrix_hash=canonical_hash(matrix_payload),
    )


def cscv_partition_sizes(row_count: int) -> tuple[int, ...]:
    """Split T rows into ten chronological partitions, earliest receiving remainder."""
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 0:
        raise ManifestError("nonnegative_matrix_row_count_required")
    base, remainder = divmod(row_count, 10)
    return tuple(base + (1 if index < remainder else 0) for index in range(10))


def sample_skewness(values: tuple[Decimal, ...]) -> Decimal:
    """Bias-corrected Fisher-Pearson sample skewness."""
    _validate_vector(values, minimum=3)
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        mean = sum(values, start=_ZERO) / Decimal(len(values))
        variance = _sample_variance(values)
        if variance == 0:
            return _ZERO
        standard = variance.sqrt()
        total = sum((((value - mean) / standard) ** 3 for value in values), start=_ZERO)
        count = Decimal(len(values))
        return count * total / ((count - _ONE) * (count - _TWO))


def sample_pearson_kurtosis(values: tuple[Decimal, ...]) -> Decimal:
    """Unbiased Pearson non-excess sample kurtosis."""
    _validate_vector(values, minimum=4)
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        count = Decimal(len(values))
        mean = sum(values, start=_ZERO) / count
        second_sum = sum(((value - mean) ** 2 for value in values), start=_ZERO)
        if second_sum == 0:
            return Decimal(3)
        fourth_sum = sum(((value - mean) ** 4 for value in values), start=_ZERO)
        biased_excess = count * fourth_sum / (second_sum * second_sum) - Decimal(3)
        unbiased_excess = (
            (count - _ONE)
            / ((count - _TWO) * (count - Decimal(3)))
            * ((count + _ONE) * biased_excess + Decimal(6))
        )
        return unbiased_excess + Decimal(3)


def correlation_eigenvalues(
    matrix: tuple[tuple[Decimal, ...], ...],
) -> tuple[Decimal, ...]:
    """Jacobi eigenvalues of the aligned Pearson correlation matrix."""
    rows, columns = _validate_matrix(matrix, minimum_columns=1)
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        column_values = tuple(
            tuple(matrix[row][column] for row in range(rows))
            for column in range(columns)
        )
        means = tuple(
            sum(column, start=_ZERO) / Decimal(rows) for column in column_values
        )
        sums = tuple(
            sum(((value - mean) ** 2 for value in column), start=_ZERO)
            for column, mean in zip(column_values, means, strict=True)
        )
        correlation = [[_ZERO for _ in range(columns)] for _ in range(columns)]
        for left in range(columns):
            correlation[left][left] = _ONE
            for right in range(left + 1, columns):
                if sums[left] == 0 or sums[right] == 0:
                    value = _ZERO
                else:
                    covariance_sum = sum(
                        (
                            (matrix[row][left] - means[left])
                            * (matrix[row][right] - means[right])
                            for row in range(rows)
                        ),
                        start=_ZERO,
                    )
                    value = covariance_sum / (sums[left] * sums[right]).sqrt()
                    value = min(_ONE, max(-_ONE, value))
                correlation[left][right] = value
                correlation[right][left] = value
        return _jacobi_eigenvalues(correlation)


def normal_cdf(value: Decimal) -> Decimal:
    """Standard-normal CDF using a high-precision Decimal erf series."""
    _finite(value)
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        x = value / _TWO.sqrt()
        term = x
        total = x
        threshold = Decimal(1).scaleb(-(context.prec + 8))
        for index in range(1, 2000):
            term *= -(x * x) / Decimal(index)
            addition = term / Decimal(2 * index + 1)
            total += addition
            if abs(addition) < threshold:
                break
        else:
            raise ManifestError("normal_cdf_did_not_converge")
        erf = _TWO / _PI.sqrt() * total
        result = (_ONE + erf) / _TWO
        return min(_ONE, max(_ZERO, result))


def normal_ppf(probability: Decimal) -> Decimal:
    """Deterministic Decimal inverse standard-normal CDF by monotone bisection."""
    _finite(probability)
    if probability <= 0 or probability >= 1:
        raise ManifestError("open_unit_probability_required")
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        low = Decimal(-10)
        high = Decimal(10)
        threshold = Decimal(1).scaleb(-(context.prec - 8))
        while high - low > threshold:
            midpoint = (low + high) / _TWO
            if normal_cdf(midpoint) < probability:
                low = midpoint
            else:
                high = midpoint
        return (low + high) / _TWO


def canonical_decimal(value: Decimal) -> str:
    """Local exact fixed-point representation used only in matrix evidence."""
    _finite(value)
    if value.is_zero():
        return "0"
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def _matrix_sharpes(
    rows: tuple[tuple[Decimal, ...], ...],
    columns: int,
) -> tuple[Decimal, ...]:
    return tuple(
        _ranking_sharpe(tuple(row[column] for row in rows))
        for column in range(columns)
    )


def _ranking_sharpe(values: tuple[Decimal, ...]) -> Decimal:
    value = nonannualized_sharpe(values)
    if value is None:
        raise ManifestError("pbo_sharpe_undefined")
    return value


def _finite_sharpe(values: tuple[Decimal, ...]) -> Decimal:
    value = nonannualized_sharpe(values)
    if value is None or not value.is_finite():
        if all(item == 0 for item in values):
            return _ZERO
        raise ManifestError("finite_trial_sharpe_required")
    return value


def _sample_variance(values: tuple[Decimal, ...]) -> Decimal:
    count = Decimal(len(values))
    mean = sum(values, start=_ZERO) / count
    return sum(((value - mean) ** 2 for value in values), start=_ZERO) / (
        count - _ONE
    )


def _validate_vector(values: tuple[Decimal, ...], *, minimum: int) -> None:
    if not isinstance(values, tuple) or len(values) < minimum:
        raise ManifestError("statistical_sample_too_small")
    for value in values:
        _finite(value)


def _validate_matrix(
    matrix: tuple[tuple[Decimal, ...], ...],
    *,
    minimum_columns: int,
) -> tuple[int, int]:
    if not isinstance(matrix, tuple) or not matrix:
        raise ManifestError("rectangular_return_matrix_required")
    if not all(isinstance(row, tuple) for row in matrix):
        raise ManifestError("rectangular_return_matrix_required")
    columns = len(matrix[0])
    if columns < minimum_columns:
        if minimum_columns == 10:
            raise ManifestError("pbo_minimum_trials_required")
        raise ManifestError("return_matrix_columns_required")
    if any(len(row) != columns for row in matrix):
        raise ManifestError("rectangular_return_matrix_required")
    for row in matrix:
        for value in row:
            _finite(value)
    return len(matrix), columns


def _jacobi_eigenvalues(matrix: list[list[Decimal]]) -> tuple[Decimal, ...]:
    size = len(matrix)
    if size == 1:
        return (_ONE,)
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        tolerance = Decimal("1e-50")
        for _ in range(size * size * 100):
            pivot_left = 0
            pivot_right = 1
            largest = abs(matrix[pivot_left][pivot_right])
            for left in range(size):
                for right in range(left + 1, size):
                    candidate = abs(matrix[left][right])
                    if candidate > largest:
                        largest = candidate
                        pivot_left, pivot_right = left, right
            if largest <= tolerance:
                break
            left = pivot_left
            right = pivot_right
            off_diagonal = matrix[left][right]
            tau = (matrix[right][right] - matrix[left][left]) / (
                _TWO * off_diagonal
            )
            sign = _ONE if tau >= 0 else -_ONE
            tangent = sign / (abs(tau) + (_ONE + tau * tau).sqrt())
            cosine = _ONE / (_ONE + tangent * tangent).sqrt()
            sine = tangent * cosine
            left_diagonal = matrix[left][left]
            right_diagonal = matrix[right][right]
            matrix[left][left] = (
                cosine * cosine * left_diagonal
                - _TWO * sine * cosine * off_diagonal
                + sine * sine * right_diagonal
            )
            matrix[right][right] = (
                sine * sine * left_diagonal
                + _TWO * sine * cosine * off_diagonal
                + cosine * cosine * right_diagonal
            )
            matrix[left][right] = _ZERO
            matrix[right][left] = _ZERO
            for index in range(size):
                if index in {left, right}:
                    continue
                original_left = matrix[index][left]
                original_right = matrix[index][right]
                rotated_left = cosine * original_left - sine * original_right
                rotated_right = sine * original_left + cosine * original_right
                matrix[index][left] = rotated_left
                matrix[left][index] = rotated_left
                matrix[index][right] = rotated_right
                matrix[right][index] = rotated_right
        values: list[Decimal] = []
        for index in range(size):
            value = matrix[index][index]
            if value < 0 and abs(value) <= Decimal("1e-40"):
                value = _ZERO
            if value < 0:
                raise ManifestError("negative_correlation_eigenvalue")
            values.append(value)
        return tuple(sorted(values, reverse=True))


def _finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ManifestError("finite_decimal_required")
