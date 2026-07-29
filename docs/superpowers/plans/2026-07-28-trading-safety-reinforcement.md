# 거래 실행 안전성 보강 구현 계획

> **에이전트 작업자:** 이 계획을 구현할 때는 `superpowers:subagent-driven-development`를 우선 사용하고, 별도 세션에서 실행할 때만 `superpowers:executing-plans`를 사용한다. 각 작업은 `superpowers:test-driven-development`의 RED → GREEN 순서를 지킨다.

**목표:** 승인된 `MANUAL_EXECUTION_SAFETY_REINFORCEMENT_V1` 설계를 현재 T028/T037/T038 작업 묶음에 반영하여 Gate 계약 수량, 모호한 주문 결과, 장기 주문 재조정, 첫 부분체결 보호, durable Telegram 확인, 전송 fence, 회계·감사·보고를 fail-closed로 구현한다.

**아키텍처:** Decimal 기반 도메인 모델이 venue 수량과 경제적 base 수량을 분리한다. PostgreSQL transactional outbox의 전달 ACK와 거래소 주문 상태는 별도 lifecycle로 관리한다. 계정 advisory lock과 canonical execution-control 행을 잡은 상태에서만 외부 POST를 시작한다. POST 이후의 권위 REST 조회는 durable reconciliation queue가 terminal 및 fill 안정화 시점까지 수행한다. 첫 양의 owned quantity가 생기는 transaction은 원장·보호 generation·후속 outbox·감사를 함께 저장한다. Telegram receipt, preview, confirmation, intent와 polling watermark도 단일 transaction 경계에 둔다.

**기술 스택:** CPython 3.14, uv 0.11, Decimal, dataclass/Protocol, Pydantic 2, SQLAlchemy 2 async, asyncpg, Alembic, HTTPX, pytest

## 전역 제약

- `.specify/memory/constitution.md` 2.0.0과 승인된 설계 문서가 최우선이다.
- 현재 working tree의 기존 T028/T037/T038 변경을 보존하고, 명시된 파일만 stage한다.
- 새 Markdown은 한국어를 먼저 쓰고 구분선 뒤에 구조화 영문을 둔다.
- float, API key, Gate secret, Telegram bot token, 평문 Telegram ID, raw nonce, 원문 signal은 새 저장·로그·감사 필드에 넣지 않는다.
- live는 계속 잠근다. Python capability와 fake/in-memory 테스트를 process/OS/DB-role 격리 증거로 표현하지 않는다.
- Gate websocket은 재조정 시간을 앞당기는 힌트일 뿐 주문·체결의 권위 원본이 아니다.
- 모호한 POST는 같은 client text로 재전송하지 않는다.
- 이번 승인으로 실행할 테스트는 각 작업에 명시한 `pytest --no-cov` targeted RED/GREEN뿐이다.
- 전체 pytest, coverage, Ruff, mypy, 실제 PostgreSQL 18, 실제 Gate testnet은 별도 승인 전 실행하지 않는다.
- 실제 PostgreSQL 경쟁·migration 검증이 없으므로 해당 항목은 구현 후에도 `UNVERIFIED_REAL_POSTGRESQL`로 남긴다.

## 공통 잠금 순서

모든 SQL writer는 교착을 피하기 위해 아래 순서를 고정한다.

```text
account advisory lock
→ execution_control FOR UPDATE
→ order_intent / authority fields FOR UPDATE
→ risk_reservation FOR UPDATE
→ order_reconciliation FOR UPDATE
→ exchange_order / order_leg / protection_generation FOR UPDATE
→ outbox_message FOR UPDATE
→ audit tail FOR UPDATE
```

`claim_next()`의 queue claim transaction만 `FOR UPDATE SKIP LOCKED`를 사용하고 즉시 commit한다. 일반 권위 조회나 상태 merge에 `SKIP LOCKED`를 사용하지 않는다.

## 한국어 실행 계획

### Task 1: `0001` 동결과 `0002` 안전 스키마

#### Files

- Modify: `alembic/versions/0001_core_schema.py`
- Create: `alembic/versions/0002_manual_execution_safety.py`
- Modify: `src/money_pipe/persistence/models.py`
- Modify: `tests/contract/persistence/test_schema_contract.py`

#### Interfaces

```python
revision = "0002_manual_execution_safety"
down_revision = "0001_core_schema"
```

`0002`는 현재 `0001`에 섞인 `manual_order_payload`, `risk_reservation`, outbox의 `exchange_order_id`, `submission_sequence`, `request_started_at`, 관련 FK/index와 다음 안전 스키마를 유일하게 추가한다.

```text
telegram_update_receipt
manual_preview
manual_confirmation
execution_control
execution_incident
order_reconciliation
```

기존 테이블에는 다음 의미를 추가한다.

```text
exchange_order:
  requested_venue_quantity, venue_quantity_unit, quanto_multiplier,
  venue_state, cumulative_venue_fill, finish_as,
  terminal_at, last_reconciled_at

exchange_order_update:
  venue_state, cumulative_venue_fill,
  evidence_source(POST_RESPONSE|AUTHORITATIVE_READ), result_hash

fill:
  venue_quantity, quantity_unit, quote_quantity, close_venue_quantity,
  liquidity_role, settle_currency,
  point_fee_amount/currency, gt_fee_amount/currency,
  rebate_amount/currency

protection_generation:
  quantity_unit, next_exit_sequence,
  active_stop_exchange_order_id, pending_stop_exchange_order_id, updated_at

exit_attempt:
  quantity_unit, reduce_only
```

`execution_control`은 계정별 canonical control bundle이며 `execution_attestation_id`, `live_state`, `live_epoch`, `risk_policy_epoch`, `state`, `incident_epoch`, `reason`, `version`을 포함한다.

- [ ] **Step 1: migration lineage와 금지 컬럼 RED 계약을 작성한다.**

```python
def test_0001_is_frozen_and_0002_is_sole_forward_revision() -> None:
    baseline = (MIGRATIONS / "0001_core_schema.py").read_text(encoding="utf-8")
    normalized = baseline.replace("\r\n", "\n").encode()
    assert hashlib.sha256(normalized).hexdigest() == (
        "eb8eb19b841f2724116a282b6bb245fd08a22b9d7788576b06dbe477720274ef"
    )
    revision_0002 = (MIGRATIONS / "0002_manual_execution_safety.py").read_text(
        encoding="utf-8"
    )
    assert 'revision = "0002_manual_execution_safety"' in revision_0002
    assert 'down_revision = "0001_core_schema"' in revision_0002


def test_manual_confirmation_contains_hashes_and_refs_only() -> None:
    columns = set(Base.metadata.tables["manual_confirmation"].columns)
    assert {"nonce_hash", "telegram_receipt_ref", "preview_id"} <= columns
    assert {"nonce", "raw_text", "telegram_user_id", "telegram_chat_id"}.isdisjoint(
        columns
    )
```

Run:

`uv run pytest --no-cov tests/contract/persistence/test_schema_contract.py -q`

Expected: FAIL because `0001` is modified, `0002` and new tables do not exist, and two existing assertions still inspect `0001`.

- [ ] **Step 2: `0001_core_schema.py`를 committed baseline blob과 동일하게 복원한다.**

복원 기준은 Git blob `99578161c0211a77fa133857fb5cdd12bf7d65e2`와 위 LF-normalized SHA-256이다. destructive checkout은 사용하지 않고 diff를 `apply_patch`로 되돌린다.

- [ ] **Step 3: SQLAlchemy 모델에 신규 행과 제약을 추가한다.**

핵심 제약:

```text
unique telegram update_id
unique nullable callback_query_id, stored value must be sha256:<64hex>
unique telegram_receipt_ref
unique (preview_id, nonce_hash)
unique (environment, hashed_account) execution control
unique exchange_order_id reconciliation
nonnegative fencing_token and same_snapshot_count
one active protection generation per intent
evidence_source excludes WEBSOCKET_HINT
```

- [ ] **Step 4: `0002_manual_execution_safety.py`에 forward-only DDL과 역순 downgrade를 작성한다.**

legacy perpetual row에 multiplier를 추측해 채우지 않는다. 알 수 없는 legacy perpetual row는 `quanto_multiplier=NULL`로 유지하고 신규 노출을 pause하는 incident 대상이 되도록 한다.

- [ ] **Step 5: 기존 schema 계약의 신규 DDL 검색 대상을 `0001`에서 `0002`로 바꾼다.**

- [ ] **Step 6: targeted schema 계약을 통과시킨다.**

Run:

`uv run pytest --no-cov tests/contract/persistence/test_schema_contract.py -q`

Expected: PASS. 실제 PostgreSQL upgrade는 실행하지 않았으므로 결과에 포함하지 않는다.

- [ ] **Step 7: migration/model 변경만 명시적으로 commit한다.**

Run:

`git add alembic/versions/0001_core_schema.py alembic/versions/0002_manual_execution_safety.py src/money_pipe/persistence/models.py tests/contract/persistence/test_schema_contract.py`

Run:

`git commit -m "feat: add manual execution safety schema"`

### Task 2: venue 수량과 경제적 base 수량 분리

#### Files

- Create: `src/money_pipe/domain/quantity.py`
- Modify: `src/money_pipe/domain/enums.py`
- Modify: `src/money_pipe/exchange/gate/market.py`
- Modify: `src/money_pipe/risk/preview.py`
- Modify: `src/money_pipe/execution/manual_service.py`
- Modify: `src/money_pipe/execution/pre_send.py`
- Modify: `src/money_pipe/execution/gate_sender.py`
- Modify: `tests/contract/gate/test_market_contract.py`
- Modify: `tests/unit/risk/test_manual_policy.py`
- Modify: `tests/unit/execution/test_pre_send.py`
- Modify: `tests/unit/execution/test_gate_sender.py`

#### Interfaces

`VenueQuantityUnit`은 `domain/enums.py`, `FuturesExecutionTerms`는 `domain/quantity.py`에 정의한다.

```python
class VenueQuantityUnit(StrEnum):
    BASE_ASSET = "BASE_ASSET"
    CONTRACT = "CONTRACT"


@dataclass(frozen=True, slots=True)
class FuturesExecutionTerms:
    symbol: str
    metadata_hash: str
    quanto_multiplier: Decimal
    contract_quantum: Decimal
    contract_min: Decimal
    contract_max: Decimal
    price_tick: Decimal
```

```python
class PreviewRequest:
    futures_execution_terms: FuturesExecutionTerms | None


class OrderPreview:
    venue_quantity_unit: VenueQuantityUnit
    venue_quantity_quantum: Decimal
    venue_entry_quantities: tuple[Decimal, ...]
    economic_base_entry_quantities: tuple[Decimal, ...]
    venue_target_quantities: tuple[Decimal, ...]
    economic_base_target_quantities: tuple[Decimal, ...]
    futures_execution_terms: FuturesExecutionTerms | None
```

기존 `entry_quantities`와 `target_quantities`가 외부 호출부에 필요하면 경제적 base 수량을 반환하는 read-only 호환 property로만 유지하고 Gate wire payload에는 사용하지 않는다.

- [ ] **Step 1: multiplier/quantum/min/max와 preview 수량 분리 RED를 작성한다.**

```python
def test_perpetual_preview_separates_contracts_from_economic_base_with_multiplier() -> None:
    terms = FuturesExecutionTerms(
        symbol="BTC_USDT",
        metadata_hash=HASH,
        quanto_multiplier=Decimal("0.0001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.1"),
    )
    preview = build_preview(perpetual_request(terms, notional="100", price="1000"))
    assert preview.venue_quantity_unit is VenueQuantityUnit.CONTRACT
    assert preview.venue_entry_quantities == (Decimal("1000"),)
    assert preview.economic_base_entry_quantities == (Decimal("0.1"),)
```

추가 RED:

```text
test_perpetual_execution_terms_bind_multiplier_quantum_min_max_and_metadata_hash
test_perpetual_preview_rejects_missing_or_mismatched_execution_terms
test_spot_preview_keeps_base_as_venue_and_economic_quantity
test_envelope_round_trip_binds_exact_futures_execution_terms
test_pre_send_rejects_multiplier_quantum_min_or_max_drift_even_with_reused_hash
test_futures_plan_wires_only_venue_contract_quantity
```

Run:

`uv run pytest --no-cov tests/contract/gate/test_market_contract.py tests/unit/risk/test_manual_policy.py tests/unit/execution/test_pre_send.py tests/unit/execution/test_gate_sender.py -q`

Expected: FAIL because 수량 단위 DTO와 분리 필드가 없고 futures plan이 base 수량을 `size`로 사용한다.

- [ ] **Step 2: Gate contract metadata를 `FuturesExecutionTerms`로 변환한다.**

정수 계약은 quantum `1`을 사용한다. decimal 계약은 기존 testnet capability attestation으로 검증된 quantum만 허용한다. `order_size_min`을 quantum으로 추정하지 않는다.

- [ ] **Step 3: preview 계산과 canonical codec을 구현한다.**

```python
raw_contracts = (quote_notional / authoritative_price) / terms.quanto_multiplier
venue_contracts = quantize_toward_zero(raw_contracts, terms.contract_quantum)
economic_base = abs(venue_contracts) * terms.quanto_multiplier
```

notional, stop loss, gap-stressed loss는 `economic_base * price`로 다시 계산한다. terms와 두 수량 집합을 preview hash 및 sealed envelope에 포함한다.

- [ ] **Step 4: `ManualMarketSnapshot`에서 terms를 전달하고 Gate plan은 venue 수량만 사용하게 한다.**

```python
FuturesOrder(
    contract=leg.symbol,
    size=leg.venue_quantity,
    price=leg.price,
    reduce_only=leg.reduce_only,
)
```

- [ ] **Step 5: 수량 targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/contract/gate/test_market_contract.py tests/unit/risk/test_manual_policy.py tests/unit/execution/test_pre_send.py tests/unit/execution/test_gate_sender.py -q`

Expected: PASS.

- [ ] **Step 6: 수량 변경만 commit한다.**

Run:

`git add src/money_pipe/domain/quantity.py src/money_pipe/domain/enums.py src/money_pipe/exchange/gate/market.py src/money_pipe/risk/preview.py src/money_pipe/execution/manual_service.py src/money_pipe/execution/pre_send.py src/money_pipe/execution/gate_sender.py tests/contract/gate/test_market_contract.py tests/unit/risk/test_manual_policy.py tests/unit/execution/test_pre_send.py tests/unit/execution/test_gate_sender.py`

Run:

`git commit -m "fix: bind gate contracts to economic quantities"`

### Task 3: POST와 권위 조회 결과의 typed 분리

#### Files

- Modify: `src/money_pipe/exchange/gate/models.py`
- Modify: `src/money_pipe/exchange/gate/client.py`
- Modify: `src/money_pipe/exchange/gate/__init__.py`
- Modify: `src/money_pipe/execution/gate_result.py`
- Modify: `src/money_pipe/execution/gate_sender.py`
- Modify: `tests/contract/gate/test_rest_signing.py`
- Modify: `tests/contract/gate/test_trigger_recovery.py`
- Modify: `tests/contract/gate/test_spot_recovery.py`

#### Interfaces

`GateSubmissionOutcome`, `VenueOrderState`, `GateAuthoritativeOrderSnapshot`, `GateOrderReadResult`는 `execution/gate_result.py`의 canonical normalized 타입으로 정의하고 Gate adapter가 이를 안쪽 경계 타입으로 사용한다.

```python
class GateSubmissionOutcome(StrEnum):
    NOT_SENT = "NOT_SENT"
    POST_DEFINITIVE_REJECTION = "POST_DEFINITIVE_REJECTION"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    RECONCILED_OPEN = "RECONCILED_OPEN"
    RECONCILED_PARTIAL = "RECONCILED_PARTIAL"
    RECONCILED_TERMINAL = "RECONCILED_TERMINAL"
    READ_UNAVAILABLE = "READ_UNAVAILABLE"


class VenueOrderState(StrEnum):
    PERSISTED = "PERSISTED"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    LIQUIDATED = "LIQUIDATED"
    AUTO_DELEVERAGED = "AUTO_DELEVERAGED"


@dataclass(frozen=True, slots=True)
class GateAuthoritativeOrderSnapshot:
    gate_order_id: str
    client_text: str
    venue_state: VenueOrderState
    requested_venue_quantity: Decimal
    cumulative_venue_fill: Decimal
    left_venue_quantity: Decimal
    fills: tuple[NormalizedGateFill, ...]
    finish_as: str | None
    observed_at: datetime
    snapshot_hash: str


@dataclass(frozen=True, slots=True)
class GateOrderReadResult:
    outcome: GateSubmissionOutcome
    snapshot: GateAuthoritativeOrderSnapshot | None
    error_label: str | None
```

`GateDefinitiveRejectionError`는 transport가 수행된 직접 POST의 검증된 business 4xx에만 사용한다. POST 전 validation/signing은 `NOT_SENT`, POST timeout/connection/408/429/5xx는 `SUBMISSION_UNKNOWN`, 이후 GET의 signing/4xx/5xx/timeout은 `READ_UNAVAILABLE`이다.

기존 `GateVenueState`의 모호한 `SUBMITTED/RECONCILED/ORDER_OPEN` 표현은 `VenueOrderState`로 교체한다. `GateOrderReadResult`는 `RECONCILED_*`일 때 반드시 snapshot을, `READ_UNAVAILABLE`일 때 snapshot 없이 redacted error label만 가진다.

- [ ] **Step 1: 모호 POST와 read 실패 분리 RED를 작성한다.**

```python
async def test_unknown_post_followed_by_get_failure_is_not_rejected() -> None:
    result = await client.create_futures_order(order)
    assert result.outcome is GateSubmissionOutcome.READ_UNAVAILABLE
    assert transport.post_calls == 1
    assert transport.replacement_post_calls == 0
```

추가 RED:

```text
test_futures_unknown_post_looks_up_fixed_text_before_listing
test_duplicate_family_409_reconciles_existing_without_second_post
test_order_not_found_never_allows_replacement
test_spot_unknown_post_read_failure_remains_unknown
```

Run:

`uv run pytest --no-cov tests/contract/gate/test_rest_signing.py tests/contract/gate/test_trigger_recovery.py tests/contract/gate/test_spot_recovery.py -q`

Expected: FAIL because 현재 일반 4xx 및 후속 read 오류가 definitive rejection으로 승격될 수 있고 fixed text 직접 조회가 우선되지 않는다.

- [ ] **Step 2: write와 read request path를 분리하고 phase별 예외를 구현한다.**

- [ ] **Step 3: duplicate 계열을 reconcile-only로 분류한다.**

허용 목록:

```python
_RECONCILE_EXISTING_LABELS = frozenset(
    {"DUPLICATE_REQUEST", "ORDER_EXISTS", "REPEATED_CREATION"}
)
```

HTTP 409나 label 자체를 성공으로 간주하지 않는다. client text로 기존 주문을 권위 조회했을 때만 상태를 전진시킨다.

- [ ] **Step 4: Gate ID 우선, 없으면 fixed client text 직접 조회를 구현한다.**

`ORDER_NOT_FOUND` 한 번으로 replacement를 허용하지 않는다. list fallback은 직접 조회가 불가능한 API 경계에서만 사용한다.

- [ ] **Step 5: Gate outcome targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/contract/gate/test_rest_signing.py tests/contract/gate/test_trigger_recovery.py tests/contract/gate/test_spot_recovery.py -q`

Expected: PASS.

- [ ] **Step 6: Gate outcome 변경만 commit한다.**

Run:

`git add src/money_pipe/exchange/gate/models.py src/money_pipe/exchange/gate/client.py src/money_pipe/exchange/gate/__init__.py src/money_pipe/execution/gate_result.py src/money_pipe/execution/gate_sender.py tests/contract/gate/test_rest_signing.py tests/contract/gate/test_trigger_recovery.py tests/contract/gate/test_spot_recovery.py`

Run:

`git commit -m "fix: preserve ambiguous gate submission outcomes"`

### Task 4: canonical 체결, 통화별 회계와 보고

#### Files

- Modify: `src/money_pipe/exchange/gate/models.py`
- Modify: `src/money_pipe/exchange/gate/client.py`
- Modify: `src/money_pipe/execution/gate_result.py`
- Modify: `src/money_pipe/execution/gate_sender.py`
- Modify: `src/money_pipe/execution/accounting.py`
- Modify: `src/money_pipe/reporting/preview.py`
- Modify: `src/money_pipe/reporting/trade.py`
- Modify: `tests/contract/gate/test_market_contract.py`
- Modify: `tests/contract/gate/test_spot_recovery.py`
- Modify: `tests/unit/execution/test_targets_and_stop.py`
- Modify: `tests/unit/reporting/test_preview_report.py`
- Modify: `tests/unit/reporting/test_trade_report.py`

#### Interfaces

```python
class GateCostKind(StrEnum):
    FEE = "FEE"
    REBATE = "REBATE"


@dataclass(frozen=True, slots=True)
class GateCost:
    source_ref: str
    kind: GateCostKind
    currency: str
    amount: Decimal


class GateOrderResult:
    venue_state: VenueOrderState
    quantity_unit: VenueQuantityUnit
    quanto_multiplier: Decimal
    costs: tuple[GateCost, ...]
```

`GateOrderResult.build()`는 fill을 `(event_time, gate_trade_id)` 순으로 정렬한 뒤 hash를 만든다. spot multiplier는 `1`, perpetual multiplier는 sealed terms의 값이다.

```python
@dataclass(frozen=True, slots=True)
class CurrencyAmount:
    currency: str
    amount: Decimal


class TradeReport:
    order_venue_quantity: Decimal
    order_economic_base_quantity: Decimal
    filled_venue_quantity: Decimal
    filled_economic_base_quantity: Decimal
    fee_breakdown: tuple[CurrencyAmount, ...]
    rebate_breakdown: tuple[CurrencyAmount, ...]
    fee_usdt_equivalent: Decimal | None
```

- [ ] **Step 1: contract fill·spot 비용·강제 종료 RED를 작성한다.**

```python
def test_perpetual_report_uses_multiplier_for_slippage() -> None:
    report = trade_report_from_gate_result(
        result=futures_result(
            contracts="1000",
            multiplier="0.0001",
            reference_price="1000",
            fill_price="1002",
        ),
        **REPORT_INPUTS,
    )
    assert report.filled_economic_base_quantity == Decimal("0.1")
    assert report.slippage == Decimal("0.2")
```

추가 RED:

```text
test_futures_fill_preserves_close_size_role_fee_and_point_fee
test_spot_fill_uses_deal_and_preserves_every_fee_currency
test_spot_order_rebate_is_not_fabricated_as_a_fill_rebate
test_owned_quantity_applies_only_base_fee_and_order_rebate
test_quote_gt_point_flows_do_not_change_owned_base
test_order_rebate_replay_is_idempotent_and_conflict_fails_closed
test_report_lists_quote_gt_and_third_currency_costs_without_fabricated_usdt
test_liquidation_and_adl_render_distinct_critical_alerts
test_gate_result_sorts_fills_by_event_time_then_trade_id
```

Run:

`uv run pytest --no-cov tests/contract/gate/test_market_contract.py tests/contract/gate/test_spot_recovery.py tests/unit/execution/test_targets_and_stop.py tests/unit/reporting/test_preview_report.py tests/unit/reporting/test_trade_report.py -q`

Expected: FAIL because result hash에 단위가 없고, 선물 slippage가 contract 수를 base 수처럼 사용하며, 보고가 제3 통화 비용을 거부하거나 임의 USDT 값으로 요구한다.

- [ ] **Step 2: Gate DTO가 futures `close_size`, `role`, `point_fee`, `settle_currency`와 spot `deal`, `role`, `point_fee`, `gt_fee`, order rebate를 보존하게 한다.**

- [ ] **Step 3: canonical result에 수량 단위, multiplier, 비용 흐름과 정렬을 결속한다.**

- [ ] **Step 4: owned 원장을 통화 흐름별 멱등 source로 확장한다.**

owned base 계산은 아래 항목만 반영한다.

```text
base fill
- base fee
+ base rebate
- owned exit
```

quote, GT, POINT, 제3 통화 비용은 통화별 원장과 보고에 남기되 owned base를 바꾸지 않는다. order-level rebate는 fill에 배분하지 않고 Gate order ID source로 한 번 기록한다.

- [ ] **Step 5: liquidation과 ADL을 일반 취소·실패와 분리한다.**

```text
finish_as=liquidated        → CRITICAL_LIQUIDATION
finish_as=auto_deleveraged → CRITICAL_ADL
```

- [ ] **Step 6: 통화별 보고와 `TESTNET_ONLY_UNVERIFIED` 보호 표시를 구현한다.**

환율 근거가 없는 통화가 있으면 `fee_usdt_equivalent=None`이며 원 통화 breakdown만 렌더링한다.

- [ ] **Step 7: 회계·보고 targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/contract/gate/test_market_contract.py tests/contract/gate/test_spot_recovery.py tests/unit/execution/test_targets_and_stop.py tests/unit/reporting/test_preview_report.py tests/unit/reporting/test_trade_report.py -q`

Expected: PASS.

- [ ] **Step 8: 체결·회계·보고 변경만 commit한다.**

Run:

`git add src/money_pipe/exchange/gate/models.py src/money_pipe/exchange/gate/client.py src/money_pipe/execution/gate_result.py src/money_pipe/execution/gate_sender.py src/money_pipe/execution/accounting.py src/money_pipe/reporting/preview.py src/money_pipe/reporting/trade.py tests/contract/gate/test_market_contract.py tests/contract/gate/test_spot_recovery.py tests/unit/execution/test_targets_and_stop.py tests/unit/reporting/test_preview_report.py tests/unit/reporting/test_trade_report.py`

Run:

`git commit -m "fix: preserve gate fill accounting semantics"`

### Task 5: account execution control과 locked send fence

#### Files

- Create: `src/money_pipe/execution/execution_control.py`
- Modify: `src/money_pipe/execution/outbox.py`
- Modify: `src/money_pipe/execution/dispatcher.py`
- Modify: `src/money_pipe/persistence/repository.py`
- Modify: `tests/unit/execution/test_outbox.py`
- Modify: `tests/unit/execution/test_dispatcher_rejection.py`
- Modify: `tests/unit/persistence/test_durable_manual_uow.py`
- Modify: `tests/chaos/test_outbox_crash_boundaries.py`

#### Interfaces

```python
class ExecutionControlState(StrEnum):
    RUNNING = "RUNNING"
    PAUSE_NEW_EXPOSURE = "PAUSE_NEW_EXPOSURE"
    LATCHED_CRITICAL = "LATCHED_CRITICAL"


@dataclass(frozen=True, slots=True)
class ExecutionAccount:
    environment: str
    hashed_account: str


@dataclass(frozen=True, slots=True)
class ExecutionControl:
    account: ExecutionAccount
    state: ExecutionControlState
    live_state: str
    authority: AuthorityEpochs
    incident_epoch: int
    reason: str
    version: int
    updated_at: datetime
```

```python
class LockedSendFence(Protocol):
    message: OutboxMessage
    account: ExecutionAccount
    control: ExecutionControl

    async def mark_submission_unknown(
        self,
        *,
        reason: str,
        occurred_at: datetime,
    ) -> None: ...


class OutboxRepository(Protocol):
    def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ) -> AsyncContextManager[LockedSendFence | None]: ...

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None: ...
```

- [ ] **Step 1: 외부 POST 동안 lock 유지와 pause RED를 작성한다.**

```python
async def test_database_loss_before_post_never_calls_sender() -> None:
    repository.fail_before_fence_yield = True
    outcome = await dispatcher.dispatch_once(capability=authority)
    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == []


async def test_unknown_after_post_pauses_account() -> None:
    sender.error = TimeoutError()
    await dispatcher.dispatch_once(capability=authority)
    assert repository.control.state is ExecutionControlState.PAUSE_NEW_EXPOSURE
    assert repository.open_incident.reason == "gate_submission_unknown"
```

추가 RED:

```text
test_send_holds_account_lock_through_external_post
test_paused_account_blocks_new_exposure_but_allows_reconciliation
test_latched_critical_never_auto_recovers
test_recovery_requires_matching_incident_epoch_version_and_reconciliation_ref
```

Run:

`uv run pytest --no-cov tests/unit/execution/test_outbox.py tests/unit/execution/test_dispatcher_rejection.py tests/unit/persistence/test_durable_manual_uow.py tests/chaos/test_outbox_crash_boundaries.py -q`

Expected: FAIL because `verify_send_fence()` transaction이 POST 전에 종료되고 canonical DB execution control이 없다.

- [ ] **Step 2: execution-control 도메인과 in-memory reference adapter를 구현한다.**

- [ ] **Step 3: SQL `hold_send_fence()`를 고정 lock 순서로 구현한다.**

context가 yield되기 전에 DB 연결이 끊기면 POST하지 않는다. POST timeout/connection loss가 발생하면 먼저 같은 session의 `LockedSendFence.mark_submission_unknown()`으로 incident, account pause, audit를 저장한다.

- [ ] **Step 4: 같은 session 저장도 불명확할 때만 idempotent fallback을 호출한다.**

context 안에서 별도 transaction을 열지 않는다. 같은 advisory lock을 다시 잡아 self-deadlock을 만들 수 있기 때문이다.

- [ ] **Step 5: pause가 exposure-increasing outbox만 차단하게 한다.**

reconciliation, protection, cancel, reduce-only exit은 pause 중에도 허용한다. `LATCHED_CRITICAL`은 자동 복구하지 않는다.

- [ ] **Step 6: send-fence targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/unit/execution/test_outbox.py tests/unit/execution/test_dispatcher_rejection.py tests/unit/persistence/test_durable_manual_uow.py tests/chaos/test_outbox_crash_boundaries.py -q`

Expected: PASS. 실제 PostgreSQL advisory-lock 경쟁은 아직 검증되지 않았다.

- [ ] **Step 7: execution control과 fence 변경만 commit한다.**

Run:

`git add src/money_pipe/execution/execution_control.py src/money_pipe/execution/outbox.py src/money_pipe/execution/dispatcher.py src/money_pipe/persistence/repository.py tests/unit/execution/test_outbox.py tests/unit/execution/test_dispatcher_rejection.py tests/unit/persistence/test_durable_manual_uow.py tests/chaos/test_outbox_crash_boundaries.py`

Run:

`git commit -m "feat: hold account fence through gate submission"`

### Task 6: durable open-order reconciliation

#### Files

- Create: `src/money_pipe/execution/reconciliation.py`
- Modify: `src/money_pipe/exchange/gate/client.py`
- Modify: `src/money_pipe/execution/gate_sender.py`
- Modify: `src/money_pipe/execution/outbox.py`
- Modify: `src/money_pipe/persistence/repository.py`
- Create: `tests/unit/execution/test_reconciliation.py`
- Modify: `tests/unit/persistence/test_durable_manual_uow.py`

#### Interfaces

```python
@dataclass(frozen=True, slots=True)
class ReconciliationClaim:
    exchange_order_id: str
    lease_owner: str
    lease_until: datetime
    fencing_token: int


@dataclass(frozen=True, slots=True)
class ReconciliationContext:
    exchange_order_id: str
    gate_order_id: str | None
    client_text: str
    prior_submission_outcome: GateSubmissionOutcome
    requested_venue_quantity: Decimal
    venue_quantity_unit: VenueQuantityUnit
    quanto_multiplier: Decimal | None


@dataclass(frozen=True, slots=True)
class ReconciliationMergeResult:
    exchange_order_id: str
    venue_state: VenueOrderState
    new_fill_ids: tuple[str, ...]
    authoritative_owned_quantity: Decimal
    protection_generation: int | None
    completed: bool
    next_poll_at: datetime | None
```

```python
class OrderReconciliationRepository(Protocol):
    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at: datetime,
    ) -> None: ...

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> ReconciliationClaim | None: ...

    async def load_context(
        self,
        claim: ReconciliationClaim,
    ) -> ReconciliationContext: ...

    async def merge_snapshot(
        self,
        claim: ReconciliationClaim,
        snapshot: GateAuthoritativeOrderSnapshot,
        *,
        now: datetime,
        poll_after: timedelta,
        fill_stability_window: timedelta,
    ) -> ReconciliationMergeResult: ...

    async def defer(
        self,
        claim: ReconciliationClaim,
        *,
        now: datetime,
        next_poll_at: datetime,
        error_label: str,
    ) -> None: ...
```

```python
class GateOrderReader(Protocol):
    async def read_order(
        self,
        context: ReconciliationContext,
    ) -> GateOrderReadResult: ...


class OrderReconciler:
    async def reconcile_once(self) -> ReconciliationMergeResult | None: ...
```

- [ ] **Step 1: ACK 이후 late fill과 stale fence RED를 작성한다.**

```python
async def test_acked_open_order_accepts_late_partial_then_full_fill() -> None:
    first = await reconciler.reconcile_once()
    second = await reconciler.reconcile_once()
    assert first.new_fill_ids == ("101",)
    assert second.new_fill_ids == ("102",)
    assert sender.post_calls == 0
    assert second.venue_state is VenueOrderState.FILLED
```

추가 RED:

```text
test_acked_open_result_is_scheduled_instead_of_treated_as_terminal
test_read_unavailable_defers_without_changing_prior_submission_outcome
test_reconciliation_merge_rejects_stale_fence_without_mutation
test_cancelled_order_waits_for_fill_stability_and_repeated_snapshot_hash
test_websocket_hint_only_advances_next_poll_at
```

Run:

`uv run pytest --no-cov tests/unit/execution/test_reconciliation.py tests/unit/persistence/test_durable_manual_uow.py -q`

Expected: FAIL because ACKED open 주문을 계속 조회하는 durable queue와 fence가 없다.

- [ ] **Step 2: reconciliation DTO, service와 in-memory reference repository를 구현한다.**

Gate ID가 있으면 ID만 조회하고, 없을 때 fixed client text를 사용한다. `READ_UNAVAILABLE`은 `defer()`만 호출한다.

- [ ] **Step 3: SQL schedule/claim/load/defer/merge adapter를 구현한다.**

`claim_next()`만 `FOR UPDATE SKIP LOCKED`를 사용한다. `merge_snapshot()`은 account lock과 claim fencing token을 다시 검증한다.

- [ ] **Step 4: outbox ACK가 open/partial 주문을 reconciliation queue에 upsert하게 한다.**

outbox ACK는 delivery evidence일 뿐 venue terminal 상태가 아니다.

- [ ] **Step 5: terminal 안정화 규칙을 구현한다.**

완료 조건:

```text
venue terminal
AND now >= fill_stable_after
AND same_snapshot_count >= 2
```

snapshot hash가 바뀌면 stability window와 count를 다시 시작한다.

- [ ] **Step 6: reconciliation targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/unit/execution/test_reconciliation.py tests/unit/persistence/test_durable_manual_uow.py -q`

Expected: PASS.

- [ ] **Step 7: reconciliation 변경만 commit한다.**

Run:

`git add src/money_pipe/execution/reconciliation.py src/money_pipe/exchange/gate/client.py src/money_pipe/execution/gate_sender.py src/money_pipe/execution/outbox.py src/money_pipe/persistence/repository.py tests/unit/execution/test_reconciliation.py tests/unit/persistence/test_durable_manual_uow.py`

Run:

`git commit -m "feat: reconcile acknowledged orders until stable terminal"`

### Task 7: 첫 부분체결 atomic merge와 persisted protection

#### Files

- Modify: `src/money_pipe/execution/protection.py`
- Modify: `src/money_pipe/execution/reconciliation.py`
- Modify: `src/money_pipe/persistence/repository.py`
- Modify: `tests/unit/execution/test_targets_and_stop.py`
- Create: `tests/unit/execution/test_partial_fill_protection.py`
- Modify: `tests/unit/persistence/test_durable_manual_uow.py`

#### Interfaces

```python
@dataclass(frozen=True, slots=True)
class ProtectionSnapshot:
    intent_id: str
    generation: int
    protected_quantity: Decimal
    next_exit_sequence: int
    active_stop_exchange_order_id: str | None
    pending_stop_exchange_order_id: str | None
    latched_critical: bool


@dataclass(frozen=True, slots=True)
class ProtectionPlan:
    generation: int
    desired_quantity: Decimal
    target_quantities: tuple[Decimal, ...]
    quantity_unit: VenueQuantityUnit
    reduce_only: bool
    create_before_cancel: bool
```

```python
def plan_owned_quantity(
    self,
    current: ProtectionSnapshot | None,
    *,
    intent_id: str,
    authoritative_owned: Decimal,
    target_count: int,
    quantity_quantum: Decimal,
    quantity_unit: VenueQuantityUnit,
) -> ProtectionPlan: ...
```

공용 SQL merge:

```python
class OrderEvidenceSource(StrEnum):
    POST_RESPONSE = "POST_RESPONSE"
    AUTHORITATIVE_READ = "AUTHORITATIVE_READ"


@dataclass(frozen=True, slots=True)
class OrderMergeResult:
    exchange_order_id: str
    venue_state: VenueOrderState
    result_hash: str
    new_fill_ids: tuple[str, ...]
    authoritative_owned_quantity: Decimal
    protection_generation: int | None


async def _merge_order_snapshot(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    leg: OrderLegRow,
    snapshot: GateAuthoritativeOrderSnapshot,
    evidence_source: OrderEvidenceSource,
    now: datetime,
    audit_writer: SqlAlchemyAuditWriter,
) -> OrderMergeResult: ...
```

- [ ] **Step 1: 첫 partial fill atomicity와 protection RED를 작성한다.**

```python
async def test_first_partial_fill_persists_every_protection_effect_atomically() -> None:
    result = await repository.merge_snapshot(claim, partial_fill_snapshot, now=NOW)
    assert result.new_fill_ids == ("501",)
    assert result.authoritative_owned_quantity > 0
    assert result.protection_generation == 1
    assert database.has_owned_ledger("501")
    assert database.has_stop_outbox(intent_id)
    assert database.has_causal_audit("fill.observed")
```

추가 RED:

```text
test_first_positive_owned_creates_generation_one_and_late_fill_resizes_same_generation
test_replacement_plan_never_cancels_old_protection_first
test_perpetual_exit_uses_contract_quantity_and_reduce_only
test_first_partial_fill_rolls_back_all_side_effects_when_audit_append_fails
test_replayed_snapshot_hash_and_trade_id_do_not_duplicate_side_effects
```

Run:

`uv run pytest --no-cov tests/unit/execution/test_targets_and_stop.py tests/unit/execution/test_partial_fill_protection.py tests/unit/persistence/test_durable_manual_uow.py -q`

Expected: FAIL because 현재 `_persist_gate_result()`는 update/fill/order/leg만 병합하고 protection coordinator는 process-local 상태다.

- [ ] **Step 2: protection coordinator를 persisted snapshot 비교 planner로 바꾼다.**

첫 양의 owned quantity는 generation 1을 만든다. late fill은 같은 generation의 desired/protected quantity를 늘린다. futures protection은 contract 수량과 `reduce_only=True`를 강제한다.

- [ ] **Step 3: replace-before-cancel outbox 순서를 구현한다.**

새 pending stop을 생성한 뒤 그 stop의 WORKING 권위 증거가 merge되기 전에는 기존 active stop cancel outbox를 생성하지 않는다.

- [ ] **Step 4: direct POST ACK와 reconciliation이 같은 `_merge_order_snapshot()`을 사용하게 한다.**

한 transaction에서 아래 순서를 완료한다.

```text
snapshot hash idempotency
→ immutable exchange update
→ venue trade fill dedupe
→ order / leg / intent state
→ owned/currency ledger
→ protection generation
→ target/stop/cancel outbox
→ causal audit
→ reconciliation stability fields
```

어느 단계든 실패하면 전체 rollback한다.

- [ ] **Step 5: 부분체결 targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/unit/execution/test_targets_and_stop.py tests/unit/execution/test_partial_fill_protection.py tests/unit/persistence/test_durable_manual_uow.py -q`

Expected: PASS. Gate venue가 첫 체결과 보호 주문을 원자적으로 보장한다는 주장은 하지 않는다.

- [ ] **Step 6: protection/merge 변경만 commit한다.**

Run:

`git add src/money_pipe/execution/protection.py src/money_pipe/execution/reconciliation.py src/money_pipe/persistence/repository.py tests/unit/execution/test_targets_and_stop.py tests/unit/execution/test_partial_fill_protection.py tests/unit/persistence/test_durable_manual_uow.py`

Run:

`git commit -m "feat: atomically protect first partial fills"`

### Task 8: transaction-local audit와 durable confirmation UoW

#### Files

- Create: `src/money_pipe/persistence/audit.py`
- Create: `src/money_pipe/persistence/confirmation.py`
- Modify: `src/money_pipe/audit/chain.py`
- Modify: `src/money_pipe/control/confirmation.py`
- Modify: `src/money_pipe/risk/preview.py`
- Modify: `src/money_pipe/persistence/repository.py`
- Create: `tests/unit/persistence/test_audit_writer.py`
- Create: `tests/unit/persistence/test_durable_confirmation.py`
- Modify: `tests/unit/risk/test_manual_policy.py`

#### Interfaces

```python
class ConfirmationNonceIssuer(Protocol):
    def issue(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str,
    ) -> str: ...


class HmacConfirmationNonceIssuer:
    def __init__(self, secret: bytes) -> None: ...
```

```python
class SqlAlchemyAuditWriter:
    async def append(
        self,
        session: AsyncSession,
        draft: AuditEventDraft,
        *,
        recorded_at: datetime,
    ) -> AuditEvent: ...
```

```python
class ReceiptOutcome(StrEnum):
    REJECTED = "REJECTED"
    PREVIEW_ISSUED = "PREVIEW_ISSUED"
    INTENT_PERSISTED = "INTENT_PERSISTED"


class PersistDisposition(StrEnum):
    CREATED = "CREATED"
    EXISTING = "EXISTING"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


@dataclass(frozen=True, slots=True)
class TelegramUpdateReceipt:
    update_id: int
    update_kind: str
    callback_query_ref: str | None
    telegram_receipt_ref: str
    principal_ref: str
    chat_ref: str
    received_at: datetime


@dataclass(frozen=True, slots=True)
class DurableManualPreview:
    preview: OrderPreview
    parser_result_hash: str
    authority: AuthorityEpochs
    hashed_account: str
    principal_ref: str
    chat_ref: str


@dataclass(frozen=True, slots=True)
class ConfirmAndPersistCommand:
    receipt: TelegramUpdateReceipt
    preview_id: str
    nonce_hash: str
    current_quote: Quote
    current_context: PreviewContext
    expected_authority: AuthorityEpochs
    intent: OrderIntentRecord
    outboxes: tuple[OutboxMessage, ...]
    envelope: ManualPreSendEnvelope
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class ReceiptResult:
    outcome: ReceiptOutcome
    preview_id: str | None
    intent_id: str | None


@dataclass(frozen=True, slots=True)
class IssuePreviewResult:
    disposition: PersistDisposition
    preview_id: str


@dataclass(frozen=True, slots=True)
class ConfirmAndPersistResult:
    disposition: PersistDisposition
    preview_id: str
    intent_id: str


class ManualCommandUnitOfWork(Protocol):
    async def reject_receipt(
        self,
        receipt: TelegramUpdateReceipt,
        *,
        source_hash: str,
        parser_result_hash: str,
        error_codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> ReceiptResult: ...

    async def issue_preview(
        self,
        receipt: TelegramUpdateReceipt,
        pending: DurableManualPreview,
        confirmation: Confirmation,
        *,
        source_hash: str,
        recorded_at: datetime,
    ) -> IssuePreviewResult: ...

    async def load_pending(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None: ...

    async def confirm_and_persist(
        self,
        command: ConfirmAndPersistCommand,
        *,
        capability: OrderAuthorityCapability,
    ) -> ConfirmAndPersistResult: ...

    async def result_by_receipt_or_preview(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str | None = None,
    ) -> ReceiptResult | None: ...

    async def next_polling_offset(self) -> int: ...
```

- [ ] **Step 1: audit transaction과 HMAC nonce RED를 작성한다.**

```python
def test_duplicate_receipt_reissues_nonce_without_plaintext_storage() -> None:
    first = issuer.issue(telegram_receipt_ref=RECEIPT, preview_id=PREVIEW_ID)
    restarted = HmacConfirmationNonceIssuer(SAME_SECRET)
    second = restarted.issue(telegram_receipt_ref=RECEIPT, preview_id=PREVIEW_ID)
    stored = {
        "nonce_hash": confirmation_nonce_hash(first),
        "telegram_receipt_ref": RECEIPT,
        "preview_id": PREVIEW_ID,
    }
    assert first == second
    assert "nonce" not in stored
    assert first not in stored.values()
```

추가 RED:

```text
test_sql_audit_writer_uses_callers_transaction_and_locks_tail
test_sql_audit_writer_rejects_missing_or_later_causal_parent
test_issue_preview_commits_receipt_preview_confirmation_and_audit_atomically
test_duplicate_receipt_returns_existing_preview_without_new_rows
test_failed_confirm_transaction_leaves_confirmation_pending_and_no_order_rows
test_lost_confirm_commit_ack_reuses_existing_intent_by_receipt_and_preview
test_polling_offset_advances_only_after_domain_commit
```

Run:

`uv run pytest --no-cov tests/unit/persistence/test_audit_writer.py tests/unit/persistence/test_durable_confirmation.py tests/unit/risk/test_manual_policy.py -q`

Expected: FAIL because SQL audit writer와 durable receipt/preview/confirmation transaction port가 없다.

- [ ] **Step 2: audit hash 계산을 pure `build_audit_event()`로 추출한다.**

SQL writer는 transaction을 열거나 commit하지 않는다. 호출자 session에서 audit advisory lock, tail `FOR UPDATE`, causal parent 선행 여부를 확인한 뒤 `AuditEventRow`를 add한다.

- [ ] **Step 3: deterministic HMAC nonce issuer와 pure confirmation validation을 구현한다.**

HMAC 입력 domain은 `MANUAL_CONFIRM_V1`, receipt ref, preview ID다. secret과 생성 nonce는 DB, audit, 로그에 남기지 않는다.

- [ ] **Step 4: preview canonical `to_canonical_bytes()`와 `from_canonical_bytes()`를 공용화한다.**

`pre_send.py`와 durable preview 저장소가 같은 codec을 사용하며 round-trip 뒤 preview hash가 같아야 한다.

- [ ] **Step 5: receipt/preview/confirmation UoW를 단일 transaction으로 구현한다.**

`confirm_and_persist()`는 account lock을 잡고 receipt, preview, confirmation을 `FOR UPDATE`한 뒤 validation, `PENDING→CONSUMED` CAS, intent/payload/reservation/legs/orders/outboxes, confirmation-intent link, audit, watermark를 함께 commit한다.

- [ ] **Step 6: duplicate와 commit-unknown 복구를 구현한다.**

동일 receipt/preview 재호출은 `EXISTING`과 기존 intent ID를 반환한다. commit 응답이 불명확하면 `OUTCOME_UNKNOWN`을 반환하고 `result_by_receipt_or_preview()`로 정확한 ID를 조회한다.

- [ ] **Step 7: audit/confirmation targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/unit/persistence/test_audit_writer.py tests/unit/persistence/test_durable_confirmation.py tests/unit/risk/test_manual_policy.py -q`

Expected: PASS.

- [ ] **Step 8: audit/confirmation 저장 변경만 commit한다.**

Run:

`git add src/money_pipe/persistence/audit.py src/money_pipe/persistence/confirmation.py src/money_pipe/audit/chain.py src/money_pipe/control/confirmation.py src/money_pipe/risk/preview.py src/money_pipe/persistence/repository.py tests/unit/persistence/test_audit_writer.py tests/unit/persistence/test_durable_confirmation.py tests/unit/risk/test_manual_policy.py`

Run:

`git commit -m "feat: persist manual confirmation and causal audit"`

### Task 9: Telegram router, service와 구조적 authority 조립

#### Files

- Modify: `src/money_pipe/control/telegram/manual_router.py`
- Modify: `src/money_pipe/execution/manual_service.py`
- Modify: `src/money_pipe/execution/authority.py`
- Modify: `tests/integration/test_manual_signal_journey.py`
- Modify: `tests/security/test_order_authority_boundary.py`
- Create: `tests/unit/control/test_manual_receipt_router.py`

#### Interfaces

Task 8의 `persistence.confirmation.TelegramUpdateReceipt`를 router와 service가 그대로 재사용한다. ingress는 raw callback query ID를 즉시 SHA-256 ref로 바꾸고 service에는 이 DTO만 전달한다.

- [ ] **Step 1: restart, replay와 rollback semantics RED를 작성한다.**

기존에 “authority/live-lock 실패 후 confirmation이 소비된다”고 기대하는 두 테스트를 아래 의미로 교체한다.

```text
test_authority_change_does_not_consume_confirmation_or_create_intent
test_live_lock_does_not_consume_confirmation_or_create_exposure
test_duplicate_receipt_after_service_restart_reuses_preview_and_intent
test_parser_rejection_commits_receipt_audit_and_watermark
test_unauthorized_update_never_creates_receipt_or_advances_watermark
test_concurrent_confirm_cas_creates_one_intent
```

Run:

`uv run pytest --no-cov tests/unit/control/test_manual_receipt_router.py tests/integration/test_manual_signal_journey.py tests/security/test_order_authority_boundary.py -q`

Expected: FAIL because router와 service가 process-local set/dict를 사용하고 confirmation을 durable intent transaction 전에 소비한다.

- [ ] **Step 2: router의 `_consumed_callback_refs`와 `_consumed_confirmation_refs`를 제거한다.**

dedupe와 polling offset은 `ManualCommandUnitOfWork`의 durable 결과만 사용한다. 인증되지 않은 update는 receipt를 만들거나 watermark를 전진시키지 않는다.

- [ ] **Step 3: service의 `_pending`과 `_confirmed_commands`를 durable load/result lookup으로 교체한다.**

parser reject도 raw text 없이 source hash, parser result hash, error code만 `reject_receipt()`에 전달한다.

- [ ] **Step 4: deterministic command 조립과 persistence 예외 경계를 분리한다.**

ID/envelope/Gate plan 생성 오류는 commit unknown으로 분류하지 않는다. 오직 DB commit 응답이 불명확한 경우만 `OUTCOME_UNKNOWN`과 account pause incident를 사용한다.

- [ ] **Step 5: authority capability를 composition-root 구조 표식으로 제한한다.**

private minter import allowlist와 direct-write keyword-only capability 검사를 `confirm_and_persist()`와 `hold_send_fence()`까지 확장한다. 같은 Python process 공격자를 차단한다거나 live 격리 증거라고 표현하지 않는다.

- [ ] **Step 6: router/service/security targeted 테스트를 통과시킨다.**

Run:

`uv run pytest --no-cov tests/unit/control/test_manual_receipt_router.py tests/integration/test_manual_signal_journey.py tests/security/test_order_authority_boundary.py -q`

Expected: PASS.

- [ ] **Step 7: router/service/authority 변경만 commit한다.**

Run:

`git add src/money_pipe/control/telegram/manual_router.py src/money_pipe/execution/manual_service.py src/money_pipe/execution/authority.py tests/unit/control/test_manual_receipt_router.py tests/integration/test_manual_signal_journey.py tests/security/test_order_authority_boundary.py`

Run:

`git commit -m "feat: make manual telegram execution restart safe"`

### Task 10: 승인 범위 통합 여정과 작업 상태 반영

#### Files

- Modify: `tests/integration/test_manual_signal_journey.py`
- Create: `tests/integration/test_manual_order_reconciliation_journey.py`
- Modify: `specs/001-personal-crypto-trading/tasks.md`

#### 검증 여정

```text
authenticated Telegram receipt
→ parse
→ quantity-explicit preview
→ durable confirmation
→ atomic intent/outbox persistence
→ locked fake Gate POST
→ ACKED but WORKING
→ late partial fill reconciliation
→ owned ledger + protection generation 1
→ late full fill and protection resize
→ stable terminal
→ per-currency critical-safe report
→ causal audit replay
```

- [ ] **Step 1: end-to-end RED 여정을 작성한다.**

```python
async def test_manual_order_reconciles_and_protects_without_resubmission() -> None:
    prepared = await router.prepare(RECEIPT, SIGNAL_TEXT)
    confirmed = await router.confirm(CONFIRM_RECEIPT, prepared.preview_id, prepared.nonce)
    await dispatcher.dispatch_once(capability=authority)
    await reconciler.reconcile_once()
    await reconciler.reconcile_once()
    report = await reporting.for_intent(confirmed.intent_id)
    assert fake_gate.post_calls == 1
    assert report.order_status is OrderReportStatus.FILLED
    assert persistence.protection_generation(confirmed.intent_id) == 1
    assert persistence.audit_path(confirmed.intent_id) == (
        "telegram.receipt.accepted",
        "signal.parser.accepted",
        "manual.preview.issued",
        "manual.confirmation.consumed",
        "order.intent.persisted",
        "gate.submission.acknowledged",
        "fill.observed",
        "protection.generation.changed",
        "gate.order.reconciled",
    )
```

Run:

`uv run pytest --no-cov tests/integration/test_manual_signal_journey.py tests/integration/test_manual_order_reconciliation_journey.py -q`

Expected: FAIL until every Task 2–9 seam is wired together.

- [ ] **Step 2: integration composition을 최소 수정하여 여정을 통과시킨다.**

- [ ] **Step 3: 승인된 전체 targeted 묶음을 한 번 실행한다.**

Run:

`uv run pytest --no-cov tests/contract/persistence/test_schema_contract.py tests/contract/gate/test_rest_signing.py tests/contract/gate/test_market_contract.py tests/contract/gate/test_trigger_recovery.py tests/contract/gate/test_spot_recovery.py tests/unit/risk/test_manual_policy.py tests/unit/execution/test_pre_send.py tests/unit/execution/test_gate_sender.py tests/unit/execution/test_outbox.py tests/unit/execution/test_dispatcher_rejection.py tests/unit/execution/test_reconciliation.py tests/unit/execution/test_partial_fill_protection.py tests/unit/execution/test_targets_and_stop.py tests/unit/persistence/test_durable_manual_uow.py tests/unit/persistence/test_audit_writer.py tests/unit/persistence/test_durable_confirmation.py tests/unit/control/test_manual_receipt_router.py tests/unit/reporting/test_preview_report.py tests/unit/reporting/test_trade_report.py tests/security/test_order_authority_boundary.py tests/chaos/test_outbox_crash_boundaries.py tests/integration/test_manual_signal_journey.py tests/integration/test_manual_order_reconciliation_journey.py -q`

Expected: PASS.

- [ ] **Step 4: 통과한 증거에 한해서 T028, T037, T038을 완료 표시한다.**

T039는 private auth, webhook 금지, 전체 polling adapter 계약까지 완료된 것이 아니므로 이번 bundle에서 완료 표시하지 않는다.

- [ ] **Step 5: 실제 검증 제외 항목을 명시한다.**

```text
UNVERIFIED_REAL_POSTGRESQL_18
UNVERIFIED_REAL_GATE_TESTNET
UNVERIFIED_FULL_REGRESSION
UNVERIFIED_COVERAGE
UNVERIFIED_RUFF
UNVERIFIED_MYPY
LIVE_LOCKED
```

- [ ] **Step 6: 통합 여정과 task 상태만 commit한다.**

Run:

`git add tests/integration/test_manual_signal_journey.py tests/integration/test_manual_order_reconciliation_journey.py specs/001-personal-crypto-trading/tasks.md`

Run:

`git commit -m "test: complete manual execution safety journey"`

## 완료 조건

- `0001`의 LF-normalized hash가 baseline과 같고 모든 forward schema가 `0002`에만 있다.
- futures preview, wire order, fill, ledger와 report가 contract와 economic base를 명시적으로 구분한다.
- unknown POST 이후 어떤 read 실패도 definitive rejection이나 reservation release로 바뀌지 않는다.
- outbox ACK 이후 open/partial 주문이 terminal 및 fill 안정화까지 durable하게 재조정된다.
- 첫 양의 owned quantity transaction에 ledger, protection generation, 후속 outbox와 causal audit가 함께 존재한다.
- account pause/epoch 변경과 외부 POST 사이가 계정 lock으로 fenced 된다.
- duplicate Telegram receipt, restart, concurrent confirm이 새 preview나 intent를 만들지 않는다.
- 제3 통화 비용, liquidation, ADL이 손실 없이 보고된다.
- 승인된 targeted 테스트만 PASS하며 실행하지 않은 검증은 성공으로 표현하지 않는다.
- live는 잠금 상태를 유지한다.

---

## AI-Structured English

```yaml
plan:
  id: MANUAL_EXECUTION_SAFETY_REINFORCEMENT_IMPLEMENTATION_V1
  date: 2026-07-28
  governing_sources:
    - .specify/memory/constitution.md
    - docs/superpowers/specs/2026-07-28-trading-safety-reinforcement-design.md
  implementation_mode:
    preferred: superpowers:subagent-driven-development
    tdd: targeted_red_green
  live_state: LOCKED

invariants:
  quantity:
    spot_venue_unit: BASE_ASSET
    perpetual_venue_unit: CONTRACT
    perpetual_economic_base: abs(contracts) * quanto_multiplier
  submission:
    definitive_rejection_source: verified_direct_post_business_response_only
    blind_replacement: prohibited
  outbox:
    ack_semantics: delivery_evidence_persisted
    terminal_semantics: separate_durable_reconciliation
  protection:
    first_positive_owned_requires_generation: true
    late_fill: resize_current_generation
    futures_reduce_only: true
  confirmation:
    consume_and_persist: one_transaction
    plaintext_nonce_storage: prohibited
    replay_key: [telegram_receipt_ref, preview_id]
  audit:
    transaction_owner: caller
    raw_signal_storage: prohibited
    plaintext_telegram_identity: prohibited

lock_order:
  - account_advisory_lock
  - execution_control
  - intent_authority
  - risk_reservation
  - order_reconciliation
  - exchange_order_leg_protection
  - outbox
  - audit_tail

tasks:
  - id: 1
    name: immutable_0001_and_safety_0002
    produces:
      - 0002_manual_execution_safety
      - canonical_execution_control_schema
      - durable_confirmation_schema
      - reconciliation_schema
  - id: 2
    name: explicit_quantity_semantics
    produces:
      - VenueQuantityUnit
      - FuturesExecutionTerms
      - venue_and_economic_preview_quantities
  - id: 3
    name: typed_gate_submission_and_read_outcomes
    produces:
      - GateSubmissionOutcome
      - GateOrderReadResult
  - id: 4
    name: canonical_fill_accounting_and_reporting
    produces:
      - quantity_bound_result_hash
      - per_currency_costs
      - critical_liquidation_and_adl_reports
  - id: 5
    name: account_execution_control_and_locked_send_fence
    produces:
      - ExecutionControl
      - LockedSendFence
      - account_wide_pause
  - id: 6
    name: durable_order_reconciliation
    produces:
      - OrderReconciler
      - SqlAlchemyOrderReconciliationRepository
      - terminal_fill_stability
  - id: 7
    name: atomic_partial_fill_protection
    produces:
      - persisted_protection_plan
      - atomic_snapshot_merge
  - id: 8
    name: transactional_audit_and_confirmation
    produces:
      - SqlAlchemyAuditWriter
      - ManualCommandUnitOfWork
      - HmacConfirmationNonceIssuer
  - id: 9
    name: restart_safe_telegram_service
    produces:
      - durable_receipt_router
      - structural_authority_composition
  - id: 10
    name: targeted_integration_and_task_evidence
    updates_tasks: [T028, T037, T038]
    intentionally_not_completed: [T039]

approved_test_lane:
  command_style: uv run pytest --no-cov <targeted paths> -q
  excluded:
    - full_pytest
    - coverage_gate
    - ruff
    - mypy
    - real_postgresql_18
    - real_gate_testnet

completion_evidence:
  - immutable_0001
  - explicit_contract_vs_base_quantity
  - no_false_definitive_rejection
  - durable_open_order_reconciliation
  - atomic_first_partial_fill_protection
  - durable_confirmation_and_watermark
  - locked_account_send_fence
  - per_currency_accounting
  - causal_audit_replay
  - live_remains_locked
```
