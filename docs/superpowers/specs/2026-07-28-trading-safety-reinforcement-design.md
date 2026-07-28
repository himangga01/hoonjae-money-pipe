# 수동 거래 실행 안전성 보강 설계

**작성일**: 2026-07-28
**대상 기능**: `001-personal-crypto-trading`의 T028, T037, T038 및 직접 연결된 실행 안전 경계
**설계 상태**: 사용자 방향 승인 완료, 작성 문서 최종 검토 대기
**기준 헌장**: `.specify/memory/constitution.md` 1.1.0
**실거래 상태**: 기본 잠금 유지

## 한국어 설계

### 1. 목표

현재 수동 테스트넷 거래 구현에서 발견된 주문 단위, 불명확한 주문 결과, 장기 주문 재조정,
부분체결 보호, Telegram 확인 영속성, 감사와 보고 결함을 보강한다.

완료 후 시스템은 다음 조건을 만족해야 한다.

- Gate USDT 무기한 선물의 계약 수와 기초자산 수량을 혼동하지 않는다.
- 외부 주문 요청 결과가 불명확하면 확정 거절이나 재전송으로 바꾸지 않는다.
- outbox 전달 완료 뒤에도 열린 거래소 주문을 terminal 상태까지 계속 재조정한다.
- 첫 부분체결부터 목표·손절 보호 계획을 영속적으로 생성한다.
- commit 결과 불명확, 권위 변경, Telegram 중복과 프로세스 재시작을 fail-closed로 처리한다.
- 현물 base 수수료·리베이트와 선물 계약 승수를 반영해 수량과 비용을 보고한다.
- 검증되지 않은 원자 보호와 프로세스 격리는 실거래 자격으로 인정하지 않는다.

### 2. 범위와 제외 범위

#### 이번 보강 범위

- T028/T037/T038 구현을 병합 가능한 안전 기준으로 보강
- 현재 변경된 `0001`을 원복하고 순방향 `0002` migration 추가
- Gate 계약 단위와 결과 상태 모델 정정
- durable order reconciliation과 부분체결 보호 조립
- account-wide 신규 노출 pause와 복구 상관 ID
- durable Telegram receipt/confirmation CAS
- 거래 인과관계 audit event와 보고 정정
- targeted RED/GREEN 테스트 실행

#### 이번 보강에서 제외

- live unlock과 bounded-live activation
- 자동 전략 승격과 수익성 검증
- 전체 Telegram 명령 표면
- 연구 worker와 전체 trading runtime 배포
- Gate가 첫 부분체결부터 원자 보호를 보장한다는 미검증 주장
- 전체 저장소 회귀·coverage·실제 PostgreSQL 18·실제 Gate testnet 실행

제외 항목은 안전 조건을 약화하지 않는다. 증거가 없으면 기능을 허용하는 대신 `LIVE_LOCKED` 또는
`TESTNET_ONLY_UNVERIFIED`로 고정한다.

### 3. 공식 자료에서 확정한 전제

1. Gate futures 주문의 `size`는 코인 수량이 아니라 계약 수다. 계약 하나의 기초자산 수량은
   `quanto_multiplier`다.
2. Gate custom `text` 조회는 보존 시간이 제한되므로 Gate order ID를 발견하는 즉시 영속화하고,
   불명 상태에서는 같은 `text`를 재전송하지 않는다.
3. Gate는 `DUPLICATE_REQUEST`, `ORDER_EXISTS`, `REPEATED_CREATION`과 같은 중복 계열 결과를
   문서화한다. 불명확한 POST 뒤 이 결과는 확정 거절이 아니라 기존 주문 조회 신호다.
4. Gate futures의 `finish_as`에는 `liquidated`와 `auto_deleveraged`가 있으며 일반 취소와 구분해야 한다.
5. Gate spot 체결 수수료 통화는 base, quote 또는 다른 통화일 수 있고 별도 리베이트 통화가 존재한다.
6. Telegram `getUpdates`는 중복 update를 피하기 위해 처리 완료 watermark 다음 offset을 사용해야 한다.
7. PostgreSQL `SKIP LOCKED`는 다중 consumer queue claim에 적합하지만 일반 권위 조회에는 적합하지 않다.
   권위·reservation·control 행은 `FOR UPDATE`로 잠가야 한다.
8. 이미 적용 가능한 Alembic revision을 수정하는 대신 새 revision이 이전 revision을
   `down_revision`으로 참조해야 한다.

참조:

- [Gate Futures API](https://www.gate.com/docs/developers/apiv4/en/futures/)
- [Gate Spot API](https://www.gate.com/docs/developers/apiv4/en/spot/)
- [Gate API v4 공통 오류](https://www.gate.com/docs/developers/apiv4/en/)
- [Telegram Bot API](https://core.telegram.org/bots/api)
- [PostgreSQL 18 SELECT locking](https://www.postgresql.org/docs/18/sql-select.html)
- [PostgreSQL 18 transaction isolation](https://www.postgresql.org/docs/18/transaction-iso.html)
- [Alembic tutorial](https://alembic.sqlalchemy.org/en/latest/tutorial.html)

### 4. 핵심 불변식

#### 4.1 수량

- `venue_quantity`는 Gate wire 수량이다.
  - spot: base asset 수량
  - perpetual: signed 계약 수
- `economic_base_quantity`는 경제적 기초자산 수량이다.
  - spot: `abs(venue_quantity)`
  - perpetual: `abs(venue_quantity) × quanto_multiplier`
- perpetual 명목 금액은
  `economic_base_quantity × authoritative_price`다.
- perpetual adverse slippage는
  `adverse_price_delta × filled_contracts × quanto_multiplier`다.
- preview, sealed envelope, logical submission, exchange order와 report가 동일한 metadata hash와
  `quanto_multiplier`를 사용해야 한다.
- `quanto_multiplier`, contract quantum, min/max가 없거나 preview 시점과 달라지면 제출을 거부한다.

#### 4.2 outbox와 거래소 주문 상태 분리

- outbox `ACKED`는 외부 전달 결과가 저장됐다는 뜻이며 거래소 주문 terminal을 의미하지 않는다.
- 거래소 주문은 별도의 상태를 가진다.

```text
PERSISTED
-> SUBMISSION_UNKNOWN
-> WORKING
-> PARTIALLY_FILLED
-> FILLED | CANCELLED | FAILED | LIQUIDATED | AUTO_DELEVERAGED
```

- `WORKING`, `PARTIALLY_FILLED`, 방금 `CANCELLED`된 주문은 durable reconciliation 대상이다.
- cancel 이후에도 fill 안정화 window가 끝날 때까지 late fill을 조회한다.
- order delivery, venue order, leg와 intent 상태를 같은 enum 값으로 재사용하지 않는다.

#### 4.3 불명확한 주문 결과

- 직접 POST가 반환한 검증된 business 4xx만 확정 거절 후보가 된다.
- POST 전 local validation/signing 실패는 `NOT_SENT`이며 예약을 안전하게 해제할 수 있다.
- POST timeout, connection loss, 408, 429, 5xx는 `SUBMISSION_UNKNOWN`이다.
- 불명 POST 뒤 실행한 GET의 signing, 4xx, 5xx, timeout은 원 POST를 확정 거절로 바꾸지 않는다.
- 중복 계열 오류는 `RECONCILE_EXISTING`으로 분류한다.
- `ORDER_NOT_FOUND` 한 번만으로 replacement를 허용하지 않는다.
- replacement는 이번 범위에서 항상 금지한다.

#### 4.4 체결과 보호

- `(environment, hashed_account, gate_trade_id)`로 체결을 중복 제거한다.
- 새 체결 병합 transaction은 다음을 모두 포함한다.
  - immutable exchange update와 fill
  - exchange order, leg, intent 상태
  - owned quantity ledger
  - protection generation
  - target/stop/cancel outbox
  - causal audit event
- 첫 양수 owned quantity가 생기면 보호 generation이 반드시 존재해야 한다.
- spot owned quantity는
  `base fills - base fee + base rebate - exits`다.
- quote 또는 제3 통화 수수료는 owned quantity를 바꾸지 않고 통화별 비용 ledger에 기록한다.
- perpetual 보호와 종료 주문은 계약 수를 사용하고 `reduce_only=true`를 강제한다.
- Gate 원자 보호 capability가 검증되지 않은 경로는 testnet-only다.

#### 4.5 confirmation과 Telegram receipt

- `telegram_update_id`와 `callback_query_id`는 DB unique다.
- 같은 `telegram_receipt_ref`는 서로 다른 preview를 발급할 수 없다.
- confirmation은 `PENDING -> CONSUMED` CAS만 허용한다.
- confirmation 소비, intent/reservation/order/outbox 생성은 한 transaction이다.
- DB commit 전에는 Telegram polling offset을 증가시키지 않는다.
- commit 응답이 불명확하면 동일 receipt와 preview ID로 durable 결과를 조회한다.

#### 4.6 권위와 최종 send fence

- Python underscore 함수나 객체 identity는 보안 경계로 주장하지 않는다.
- 현재 번들에서는 order authority를 composition root 내부 구조적 capability로 제한한다.
- 같은 계좌의 submission과 live-lock/epoch/pause 변경자는 동일한 bounded DB advisory lock을 사용한다.
- 최종 제출자는 advisory lock을 잡은 상태에서 canonical control, authority, reservation과 outbox를
  `FOR UPDATE`로 다시 확인한 뒤 POST한다.
- lock 유지 중 DB 연결을 잃으면 POST하지 않는다.
- 외부 call이 시작된 뒤 연결이나 응답을 잃으면 `SUBMISSION_UNKNOWN`과 account-wide pause로 전환한다.
- 실거래 자격에는 별도 order-writer 프로세스와 OS/DB identity 격리 증거가 추가로 필요하다.

### 5. 구성요소 설계

#### 5.1 `FuturesExecutionTerms`

선택된 계약 metadata에서 다음 불변 DTO를 만든다.

```text
symbol
metadata_hash
quanto_multiplier
contract_quantum
contract_min
contract_max
price_tick
```

`ManualMarketSnapshot`, preview와 `ManualPreSendEnvelope`가 이 DTO를 결속한다. preview는 진입별
`economic_base_quantity`와 `venue_quantity`를 함께 가진다. Gate plan은 `venue_quantity`만 wire
payload에 사용한다.

#### 5.2 typed Gate outcome

예외의 발생 위치와 의미를 보존하는 결과 타입을 둔다.

```text
NOT_SENT
POST_DEFINITIVE_REJECTION
SUBMISSION_UNKNOWN
RECONCILED_OPEN
RECONCILED_PARTIAL
RECONCILED_TERMINAL
READ_UNAVAILABLE
```

`ManualGateSender`는 불명 POST 이후 read 실패를 `POST_DEFINITIVE_REJECTION`으로 변환할 수 없다.
dispatcher는 `SUBMISSION_UNKNOWN`과 `READ_UNAVAILABLE`을 계속 reconciliation queue에 남긴다.

#### 5.3 `OrderReconciliationRepository`

`order_reconciliation` 행을 `next_poll_at, lease_owner, lease_until, fencing_token`으로 claim한다.
consumer 경쟁에만 `FOR UPDATE SKIP LOCKED`를 사용한다. claim한 주문을 Gate order ID 우선,
없으면 고정 client text로 조회한다.

재조정 결과 저장은 claim fence를 검사한 뒤 한 transaction에서 수행한다. terminal 뒤에도
`fill_stable_after`까지 조회하고 마지막 snapshot hash가 반복 일치해야 완료한다.

#### 5.4 `ProtectionCoordinator`

새 owned quantity를 입력받아 현재 protection generation과 원하는 보호 계획을 비교한다.

- 첫 체결: generation 1 생성
- late fill: 현재 generation의 protected quantity와 목표 배분 갱신
- 손절 또는 강제 종료: 새 exit attempt sequence 발급
- 보호 주문 교체: 기존 보호를 먼저 지우는 무보호 window를 만들지 않음
- futures: signed contract size와 `reduce_only=true`
- spot: intent-owned ledger 한도 이내 base 매도

Gate attached/position-bound 보호는 검증 capability가 있을 때만 live evidence로 인정한다. 로컬
reconciliation이 생성한 보호는 testnet 기능이며 live 안전 증거를 대체하지 않는다.

#### 5.5 `ExecutionControlRepository`

계좌별 control 상태를 저장한다.

```text
RUNNING
PAUSE_NEW_EXPOSURE
LATCHED_CRITICAL
```

commit outcome unknown, orphan state, protection 실패, authority mismatch가 신규 노출 pause를 발생시킨다.
기존 보호·취소·reconciliation 작업은 pause 중에도 계속 실행한다.

#### 5.6 durable manual confirmation

메모리 `ConfirmationBook`의 기본 구현을 PostgreSQL adapter로 교체한다. 서비스는
`confirm_and_persist()` transaction port를 사용해 receipt/preview/confirmation을 잠그고 intent 전체를
저장한다. 같은 request의 재호출은 기존 intent ID를 반환하거나 outcome-unknown 상태를 반환하며 새
intent를 만들지 않는다.

#### 5.7 감사

다음 사건을 같은 domain transaction에서 append-only audit chain에 추가한다.

- Telegram receipt accepted/replayed
- parser result accepted/rejected
- preview issued
- confirmation consumed
- intent persisted
- submission unknown
- Gate result reconciled
- fill observed
- protection generation changed
- definitive rejection
- liquidation/ADL
- account-wide pause/recovery

원문, API key, Telegram 평문 ID와 nonce는 저장하지 않는다. source hash, redacted payload ref,
confirmation hash와 causal parent만 저장한다.

#### 5.8 보고와 회계

- perpetual fill과 slippage를 multiplier로 경제 단위 변환
- spot base fee/rebate를 owned quantity에 반영
- quote/GT/제3 통화 비용을 통화별로 표시
- 환산 근거가 없으면 임의 USDT 환산을 금지
- `finish_as=liquidated`는 `CRITICAL_LIQUIDATION`
- `finish_as=auto_deleveraged`는 `CRITICAL_ADL`
- fill은 `(event_time, gate_trade_id)`로 정렬한 뒤 canonical hash와 report 생성
- preview/report에는 `TESTNET_ONLY_UNVERIFIED` 보호 상태 표시

### 6. 데이터베이스 변경

기존 `0001_core_schema.py`는 기준 커밋 상태로 복원한다. 새 `0002`가 현재 working tree의 신규
manual/outbox 변경과 아래 보강을 모두 순방향으로 적용한다.

#### 신규 또는 확장 엔터티

- `telegram_update_receipt`
  - unique `update_id`
  - unique nullable `callback_query_id`
  - unique `telegram_receipt_ref`
  - committed watermark
- `manual_confirmation`
  - unique `(preview_id, nonce_hash)`
  - unique `telegram_receipt_ref`
  - 상태, expiry, consumed time, intent ID
- `execution_control`
  - unique environment/account
  - state, incident epoch, reason, version
- `execution_incident`
  - incident ID, correlation refs, state, opened/resolved time
- `order_reconciliation`
  - unique exchange order ID
  - next poll, lease/fence, stable-after, last snapshot hash
- `owned_quantity_ledger`
  - unique source event identity
  - fill, base fee, base rebate, exit delta

#### 기존 엔터티 확장

- `exchange_order`
  - venue quantity unit
  - quanto multiplier
  - normalized venue state
  - cumulative fill
  - terminal/last reconciled time
- `exchange_order_update`
  - normalized state와 별도 evidence source
  - unique result hash
- `fill`
  - venue quantity
  - quantity unit
  - fee/rebate amount와 currency
- `order_preview` 또는 sealed payload
  - futures execution terms
- `outbox_message`
  - 기존 신규 컬럼과 exchange-order FK를 `0002`로 이동

### 7. 오류 처리

| 사건 | 저장 상태 | 신규 노출 | 사용자 보고 |
| --- | --- | --- | --- |
| POST 전 validation/signing 실패 | `NOT_SENT` | 해당 요청 거부 | 결정론적 오류 |
| POST timeout/connection loss | `SUBMISSION_UNKNOWN` | 계좌 pause | 결과 조정 중 |
| 불명 POST 뒤 GET 실패 | `SUBMISSION_UNKNOWN` | 계좌 pause 유지 | 조회 실패, 재전송 금지 |
| 직접 POST 확정 business 거절 | `FAILED` | 예약 해제 가능 | 구조화 거절 이유 |
| ACK된 열린 주문 | `WORKING` + reconciliation | 정책 내 차단/순차 진행 | 열린 주문 |
| 첫 부분체결 | `PARTIALLY_FILLED` | 후속 진입은 보호 확인 전 차단 | 체결·보호 상태 |
| 보호 생성 실패 | `LATCHED_CRITICAL` | 금지 | 최상위 경고 |
| liquidation/ADL | critical terminal | 금지 | 강제청산/ADL 별도 경고 |
| DB commit 응답 불명 | incident + pause | 금지 | correlation ref와 복구 상태 |
| Telegram duplicate/restart | 기존 결과 재사용 | 추가 상태 변경 없음 | 기존 처리 결과 |

### 8. RED/GREEN 검증 범위

사용자가 승인한 targeted 실행만 수행한다. 각 production 변경 전에 재현 테스트를 작성하고 예상
이유로 실패한 것을 확인한다.

1. perpetual `quanto_multiplier=0.0001` 주문 계약 수와 slippage
2. contract quantum/min/max 경계와 metadata 변경 거부
3. POST unknown 뒤 GET 4xx/signing/timeout이 definitive rejection이 되지 않음
4. duplicate 계열 응답이 read-only reconciliation으로 전환
5. ACK된 open order의 late partial/full fill
6. cancel/fill race와 fill 안정화 window
7. 첫 partial fill transaction의 ledger/protection/outbox/audit 원자성
8. spot base fee/rebate owned quantity
9. atomic send fence와 epoch/pause 경쟁
10. commit outcome unknown의 account-wide pause와 exact-ID recovery
11. Telegram duplicate receipt, nonce CAS와 재시작
12. liquidation/ADL 및 제3 통화 fee 보고
13. `0001 -> 0002` schema contract

실제 PostgreSQL 18, 실제 Gate testnet, 전체 pytest/coverage/ruff/mypy 실행은 별도 승인이 있기 전까지
수행하거나 통과했다고 기록하지 않는다.

### 9. 구현 파일 경계

#### 수정

- `src/money_pipe/exchange/gate/models.py`
- `src/money_pipe/exchange/gate/client.py`
- `src/money_pipe/execution/gate_result.py`
- `src/money_pipe/execution/gate_sender.py`
- `src/money_pipe/execution/manual_service.py`
- `src/money_pipe/execution/dispatcher.py`
- `src/money_pipe/execution/pre_send.py`
- `src/money_pipe/execution/protection.py`
- `src/money_pipe/persistence/models.py`
- `src/money_pipe/persistence/repository.py`
- `src/money_pipe/control/confirmation.py`
- `src/money_pipe/control/telegram/manual_router.py`
- `src/money_pipe/reporting/preview.py`
- `src/money_pipe/reporting/trade.py`

#### 생성

- `alembic/versions/0002_manual_execution_safety.py`
- `src/money_pipe/execution/reconciliation.py`
- `src/money_pipe/execution/execution_control.py`
- `src/money_pipe/persistence/confirmation.py`

테스트 파일은 기존 도메인별 파일에 회귀 사례를 추가하고, 장기 주문 재조정은 별도 integration
파일로 분리한다. 구현 중 파일 책임이 달라지지 않는 한 무관한 리팩터링은 하지 않는다.

### 10. 완료 기준

- 모든 targeted 테스트가 RED를 거쳐 GREEN이 된다.
- 기존 `0001`은 기준 커밋과 동일하고 모든 신규 schema가 `0002`에 있다.
- perpetual 주문·체결·보고에서 계약 수와 base 수량이 명시적으로 구분된다.
- 불명확한 POST 뒤 어떤 read 실패도 확정 거절이나 예약 해제로 이어지지 않는다.
- ACK된 open order가 terminal과 fill 안정화까지 durable하게 재조정된다.
- 양수 owned quantity에는 protection generation과 보호 상태가 존재한다.
- Telegram duplicate/restart가 새 preview, confirmation 또는 intent를 만들지 않는다.
- audit chain이 parser→confirmation→intent→Gate→fill→protection 인과관계를 재생할 수 있다.
- liquidation/ADL과 다중 통화 비용이 손실 없이 보고된다.
- live는 계속 잠겨 있고 미검증 보호는 testnet-only로 표시된다.

---

## AI-Structured English

```yaml
design:
  id: MANUAL_EXECUTION_SAFETY_REINFORCEMENT_V1
  date: 2026-07-28
  scope:
    tasks: [T028, T037, T038]
    coupled_boundaries:
      - gate_quantity_semantics
      - durable_order_reconciliation
      - first_partial_fill_protection
      - durable_confirmation
      - atomic_send_fence
      - causal_audit
      - accounting_report
  live:
    default: LOCKED
    unverified_atomic_protection: TESTNET_ONLY

quantity_model:
  venue_quantity:
    spot: base_asset_units
    perpetual: signed_contract_count
  economic_base_quantity:
    spot: abs(venue_quantity)
    perpetual: abs(venue_quantity) * quanto_multiplier
  perpetual_notional: economic_base_quantity * authoritative_price
  perpetual_adverse_slippage: adverse_price_delta * filled_contracts * quanto_multiplier
  required_binding:
    - metadata_hash
    - quanto_multiplier
    - contract_quantum
    - contract_min
    - contract_max

submission_outcomes:
  NOT_SENT:
    reservation_release: allowed
  POST_DEFINITIVE_REJECTION:
    source: direct_verified_post_response_only
  SUBMISSION_UNKNOWN:
    blind_retry: prohibited
    owner_release: prohibited
    account_new_exposure: paused
  READ_UNAVAILABLE:
    original_post_disposition: unchanged
  duplicate_labels:
    - DUPLICATE_REQUEST
    - ORDER_EXISTS
    - REPEATED_CREATION
  duplicate_action: reconcile_existing

state_separation:
  outbox_acked_means: delivery_evidence_persisted
  outbox_acked_does_not_mean: venue_order_terminal
  venue_states:
    - PERSISTED
    - SUBMISSION_UNKNOWN
    - WORKING
    - PARTIALLY_FILLED
    - FILLED
    - CANCELLED
    - FAILED
    - LIQUIDATED
    - AUTO_DELEVERAGED

reconciliation:
  durable_table: order_reconciliation
  claim:
    queue_lock: FOR_UPDATE_SKIP_LOCKED
    fields: [lease_owner, lease_until, fencing_token, next_poll_at]
  authoritative_reads:
    identity_priority: [gate_order_id, fixed_client_text]
    websocket: hint_only
  terminal_condition:
    - venue_terminal
    - fill_stability_window_elapsed
    - repeated_snapshot_hash_match
  merge_transaction:
    - immutable_exchange_update
    - deduplicated_fills
    - order_leg_intent_state
    - owned_quantity_ledger
    - protection_generation
    - target_stop_cancel_outbox
    - causal_audit_event

protection:
  first_positive_owned_quantity_requires_generation: true
  spot_owned_formula: base_fills - base_fee + base_rebate - exits
  futures_exit:
    quantity_unit: contracts
    reduce_only: true
  local_reconciliation_protection:
    live_evidence: false
  venue_atomic_capability:
    default: UNVERIFIED
    live_eligible_only_after_contract_evidence: true

confirmation:
  durable_uniques:
    - telegram_update_id
    - callback_query_id
    - telegram_receipt_ref
    - [preview_id, nonce_hash]
  transition: PENDING_to_CONSUMED_CAS
  transaction:
    - consume_confirmation
    - persist_intent
    - persist_reservation
    - persist_orders
    - persist_outbox
  telegram_offset: committed_watermark_plus_one

send_fence:
  scope: environment_and_hashed_account
  synchronization: bounded_database_advisory_lock
  locked_rows:
    - execution_control
    - authority_epochs
    - live_lock
    - risk_reservation
    - outbox_message
  on_database_connection_loss_before_post: do_not_send
  on_unknown_after_post: pause_and_reconcile

accounting:
  fill_identity: [environment, hashed_account, gate_trade_id]
  fill_sort: [event_time, gate_trade_id]
  third_currency_fee:
    fabricated_conversion: prohibited
    report: per_currency_breakdown
  critical_finish_as:
    liquidated: CRITICAL_LIQUIDATION
    auto_deleveraged: CRITICAL_ADL

migration:
  immutable_baseline: 0001_core_schema
  new_revision: 0002_manual_execution_safety
  down_revision: 0001_core_schema

testing:
  approved_lane: targeted_red_green
  excluded_without_separate_approval:
    - full_regression
    - coverage
    - ruff
    - mypy
    - real_postgresql_18
    - real_gate_testnet

acceptance:
  - no_perpetual_contract_base_unit_confusion
  - no_unknown_post_to_false_definitive_rejection
  - acked_open_orders_reconciled_until_stable_terminal
  - positive_owned_quantity_has_protection_state
  - duplicate_telegram_receipt_cannot_create_new_intent
  - causal_audit_replay_is_complete
  - live_remains_locked
```
