# 데이터 모델: 개인용 Telegram Gate 자동거래 서비스

**작성일**: 2026-07-12  
**상태**: 승인 명세 기반 Phase 1 설계  
**정밀도**: 금액·가격·수량·비율은 모두 `Decimal`/PostgreSQL `NUMERIC`; float 영속화 금지

## 한국어 데이터 모델

### 공통 타입과 규칙

- 모든 시각은 UTC `timestamptz`이며 naive datetime을 거부한다.
- 내부 ID는 UUIDv7 호환 sortable UUID, 외부 ID는 원문 문자열로 보존한다.
- content hash는 SHA-256 32바이트, 표시할 때만 lowercase hex를 사용한다.
- 상태 행은 optimistic `version`과 `updated_at`을 가지며 거래소 event version과 내부 version을 섞지 않는다.
- 삭제 대신 상태 전이와 append-only 사건을 사용한다. TTL payload 삭제는 tombstone을 추가한다.
- 사용자 숫자 ID, chat ID와 subaccount identity는 암호학적 hash 또는 별도 비밀 저장소 참조로만
  감사·로그에 노출한다.

### 1. 권한과 실행 기준

#### AuthorizedUser

| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `id` | UUID | 내부 식별자 |
| `telegram_user_id_secret_ref` | text | 비밀 저장소 참조; 평문 로그 금지 |
| `telegram_chat_id_secret_ref` | text | private chat 한 개 |
| `identity_hash` | bytes32 | immutable 숫자 ID tuple hash |
| `enabled` | bool | false면 모든 상태 변경 차단 |
| `created_at`, `disabled_at` | UTC datetime | 변경은 audit event와 결속 |

#### LiveLock

| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `environment` | enum | `TESTNET` 또는 `LIVE`; 기본 `TESTNET` |
| `state` | enum | `LOCKED`, `CANDIDATE`, `UNLOCKED`, `LATCHED` |
| `live_epoch` | bigint | relock마다 단조 증가 |
| `incident_epoch` | bigint | 사건·재개마다 단조 증가 |
| `reason_code` | text | 구조화된 차단 이유 |
| `evidence_id`, `approval_event_id` | UUID nullable | 둘 다 없으면 unlock 금지 |

초기 상태는 `LOCKED`. 이 구현 범위에서는 증거가 없는 `UNLOCKED` 전이를 항상 거부한다.

#### RiskPolicy

불변 버전과 hash, 적용 환경·모드, equity 기준, intent당 planned loss, aggregate risk, spot budget,
futures margin/notional, leverage, concurrent intent, daily loss, drawdown, data age, clock skew와 mismatch
한도를 가진다. `MANUAL_V1`은 명세의 0.5%/2%/10%/5%/20%/5x/3개 값을 고정한다.

#### ExecutionAttestation

`build_hash`, `gate_adapter_contract_version`, `db_schema_revision`, `risk_policy_hash`, `environment`,
`hashed_subaccount`, `runtime_version`, `dependency_lock_hash`, `image_digest`의 canonical tuple과 SHA-256을
저장한다. tuple 변경은 `live_epoch` 증가와 relock을 요구한다.

#### StepUpChallenge

작업 종류, 대상 hash, 발급/만료 시각, consumed TOTP time-step hash, 실패 횟수, lockout 시각,
`incident_epoch`, audit head와 event watermark를 보존한다. challenge는 30초·한 작업·한 번만 사용한다.

### 2. Telegram 입력과 사용자 확인

#### TelegramUpdateReceipt

`update_id` unique, `callback_query_id` unique nullable, update kind, received/committed 시각,
business transition ID와 contiguous watermark를 저장한다. edited/channel/business update는 receipt만
남기고 거래 명령으로 승격하지 않는다.

#### RawSignalPayload

| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `payload_id` | UUID | TTL 저장소 식별자 |
| `source_hash` | bytes32 | 마스킹 전 메모리 bytes의 hash |
| `redacted_canonical_text` | text | 비가역 마스킹 후에만 영속화 |
| `redaction_version` | text | 규칙 버전 |
| `received_at`, `expires_at` | UTC datetime | 기본 1년 TTL |
| `tombstoned_at` | UTC datetime nullable | 삭제 후 audit tombstone 필요 |

마스킹 전 원문은 엔터티 필드가 아니며 저장소·로그·예외에 존재할 수 없다.

#### ParsedSignal

`raw_payload_ref`, parser version, symbol, direction, market candidates, leverage range/selected lower bound,
entry/target/stop 값과 각 source span, current-price condition, rejected KRW spans, validation errors,
canonical structure hash를 저장한다. `VALID` 또는 `REJECTED`이며 모호한 값은 `VALID`가 될 수 없다.

#### OrderPreview

environment, manual/automated, market type, masked subaccount, live lock/epoch, risk policy/version,
authoritative account snapshot hash, market metadata hash, quote 가격·시각, entry amount/quantity,
target quantity, stop, fee/slippage/funding estimate, planned loss, limit utilization, nonce hash,
created/expiry 시각을 저장한다. 60초, quote 2초, 불리한 가격 0.5%, metadata/risk/account 변화가 만료시킨다.

#### Confirmation

preview ID, nonce hash, confirmed at, consumed at, status(`PENDING`, `CONSUMED`, `EXPIRED`, `INVALIDATED`),
Telegram receipt ID를 가진다. `(preview_id, nonce_hash)` unique이며 한 번만 `CONSUMED`될 수 있다.

#### ExposureReservation

account/subaccount, symbol, market type, risk dimensions, reserved Decimal amounts, expires/consumed/released,
preview·intent 연결을 가진다. 같은 account/symbol의 하드 한도 계산은 row/advisory lock 아래 수행한다.

### 3. 주문 의도와 보호 상태

#### OrderIntent

| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `intent_id` | UUID | 전체 거래 의도 |
| `source_type` | enum | `MANUAL`, `AUTOMATED` |
| `environment` | enum | `TESTNET`, `LIVE` |
| `market_type` | enum | `SPOT`, `PERPETUAL` |
| `symbol` | text | Gate 정확한 market/contract ID |
| `direction` | enum | `LONG`, `SHORT` |
| `state` | enum | 아래 상태 머신 |
| `budget_usdt`, `planned_loss` | NUMERIC | 확인된 값 |
| `strategy_version_id` | UUID nullable | 자동 intent 필수 |
| `risk_policy_id` | UUID | 불변 버전 |
| `attestation_id` | UUID | 제출 전 current와 비교 |
| `live_epoch`, `risk_policy_epoch` | bigint | outbox와 동일해야 함 |
| `correlation_id`, `version` | UUID, bigint | 추적·optimistic locking |

상태 전이:

```text
RECEIVED -> PARSED -> VALIDATED -> PREVIEWED -> CONFIRMED -> PERSISTED
PERSISTED -> SUBMITTING -> WORKING -> PARTIALLY_FILLED -> COMPLETED
WORKING|PARTIALLY_FILLED -> CANCELLING -> CANCELLED
WORKING|PARTIALLY_FILLED|COMPLETED -> EXITING -> COMPLETED
any non-terminal -> PAUSED|FAILED|LATCHED_CRITICAL
PAUSED -> VALIDATED only after fresh authoritative reconciliation and approval
```

#### OrderLeg

`leg_id`, intent ID, type(`ENTRY`, `TARGET`, `STOP`, `EMERGENCY_EXIT`), zero-based leg index, planned price,
weight, requested/filled/exited/owned quantity, protection generation, state를 가진다. 실제 fill quantity가
target에 균등 배분되고 마지막 target이 quantization residue를 가진다.

#### ProtectionGeneration

intent별 generation 번호, owner kind(`VENUE_STOP`, `LOCAL_RECOVERY`), lease owner/token/expiry,
protected quantity, stop trigger, open close attempt ID와 상태를 가진다. `(intent_id, generation)` unique,
intent당 `OPEN` fenced close는 최대 하나다.

#### ExitAttempt

`(intent_id, protection_generation, sequence)` unique, authoritative owned quantity, requested quantity,
reason, Gate request fingerprint, outbox ID, result를 가진다. late fill로 잔량이 생기면 sequence만 증가한다.

#### ExchangeOrder

내부 order ID, intent/leg/attempt, deterministic client text, full logical-submission canonical tuple/hash,
Gate order ID string, parent trigger ID, child trade ID, side/action, Decimal price/quantity, `reduce_only`,
`close`, `tif`, state, `finish_as`, exchange update ID/시각, cumulative fill을 저장한다. client text mapping은
hash 충돌 검사를 포함하며 동일 logical tuple에만 재사용한다.

#### Fill

`(environment, hashed_account, gate_trade_id)` unique, exchange order, intent/leg, side, Decimal price/quantity,
fee amount/currency, rebate, funding attribution, event/received 시각을 가진다. 회계는 cumulative order field가
아니라 deduplicated fills 합계에서 계산한다.

#### PositionSnapshot / ExternalState

권위 REST 조회의 balance, free/locked, signed position size, entry/mark/liquidation price, leverage, margin mode,
ADL/liquidation flag, captured_at, source request hash를 저장한다. bot ownership과 맞지 않는 주문·포지션은
`EXTERNAL/ORPHANED`로 별도 기록하고 신규 위험을 차단한다.

### 4. Outbox와 복구

#### OutboxMessage

| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `outbox_id` | UUID | domain transaction에서 생성 |
| `idempotency_key` | text unique | logical submission 또는 Telegram delivery key |
| `kind` | enum | `GATE_ORDER`, `GATE_CANCEL`, `TELEGRAM_SEND`, `AUDIT_ANCHOR` |
| `payload_ref` | UUID/text | 비밀 없는 immutable payload |
| `state` | enum | `PENDING`, `CLAIMED`, `UNKNOWN_IN_FLIGHT`, `ACKED`, `POISON` |
| `claim_owner`, `fencing_token`, `claim_until` | text/bigint/time | stale owner 차단 |
| `attempt`, `next_retry_at`, `fixed_request_expiry` | int/time | bounded retry |
| `attestation_id`, `live_epoch`, `risk_policy_epoch` | UUID/bigint | 전송 직전 current 비교 |

`UNKNOWN_IN_FLIGHT`는 외부 call 전에 commit한다. Gate 주문 kind는 timeout 시 retry schedule이 아니라
reconciliation schedule을 만든다.

#### ReconciliationRun / EventWatermark

run reason, 시작·종료, REST snapshot hashes, overlapping time range, discovered/updated/mismatch counts,
blocking 상태와 resolution을 기록한다. WS channel별 마지막 관측 값은 힌트이며 권위 sequence로 간주하지 않는다.

### 5. 연구·점수·승격

#### DatasetSnapshot / EvaluationManifest

DatasetSnapshot은 source, market, time ranges, writer, schema, parent, ordered file manifest와 RFC 8785
root hash를 가진다. EvaluationManifest는 dataset/strategy/RiskPolicy/cost hashes, 모든 OOS와 최종
holdout `[start,end)`, purge/embargo, normalized capital과 flat-boundary 규칙을 동결한다.

#### StrategyVersion / TrialRegistry / TrialAttempt

StrategyVersion은 immutable rule/parameter/artifact hash다. TrialRegistry는 실행 전 family, search space,
selection rule, expected trial set과 sequence hash를 고정한다. TrialAttempt는 결과 열람 여부, 상태,
return-vector hash와 infrastructure failure를 append-only로 기록한다. SQL
`trial_registry_snapshot`은 registry key, 이전·현재 sequence hash, event count, canonical snapshot,
return matrix hash와 7년 retention 시각을 변경 없이 추가하며 재시작 때 전체 event와 return matrix를
다시 검증한다. 미완료 열람 trial은 승격을 차단한다.

#### HoldoutConsumption

최종 holdout 공개는 `HOLDOUT_CONSUMPTION_V2` receipt로 dataset, 정확한 `[start,end)`,
evaluation, strategy, RiskPolicy, 최소·완료 거래 수를 결속한다. `(dataset_id, holdout_start,
holdout_end)`는 전역 unique이므로 candidate·RiskPolicy·evaluation ID를 바꿔도 같은 구간을 다시
사용할 수 없다. 연구 DB role은 table INSERT 권한 없이 제한된 `consume_holdout_once` 함수만
실행한다.

#### BacktestRun / Scorecard

run은 engine/cost model version, input hashes, event/trade/daily-return hashes와 base/A/B/C/D 결과를 가진다.
Scorecard는 `SCORE_V1`, 구성요소, DSR, PBO, holdout metrics, undefined reason, hard-gate pass/fail을
Decimal로 보존한다. scorecard hash 입력에는 전체 `ScoreInputs`, DSR/PBO를 반영한 전체
`HardGateMetrics`, 검증된 holdout receipt hash가 포함된다.

#### PromotionDecision

단계(`REJECTED`, `TESTNET_CANDIDATE`, `TESTNET_ACTIVE`, `BOUNDED_LIVE_CANDIDATE`, `DEMOTED`),
score/evidence/attestation/RiskPolicy hashes, missing evidence, 결정 시각과 사용자 승인 event를 가진다.
자동·수동 live gate는 서로 다른 decision type을 사용한다.

### 6. 감사와 보존

#### AuditEvent / AuditAnchor / Tombstone

AuditEvent는 sequence, previous hash, event type, entity ref, redacted payload ref, causal parent refs,
occurred/recorded time, event hash를 가진다. AuditAnchor는 chain head와 tombstone catalog hash를 off-host
WORM confirmation에 결속한다. Tombstone은 TTL payload ID/hash, deletion reason/time과 anchor를 기록한다.

보존:

- redacted canonical payload: 1년 후 삭제 + tombstone
- 주문·체결·위험·승격·dataset/strategy/score/audit: 7년
- PITR: 35일, RPO 5분 이하, RTO 60분 이하 목표

### 핵심 데이터베이스 제약

- unique: Telegram update/callback, fill ID, client text mapping, outbox idempotency key,
  `(intent,generation,exit_sequence)`, `(dataset_id,holdout_start,holdout_end)`,
  `(trial_registry_key,event_count)`
- partial unique: intent당 열린 fenced close 1개, base asset/contract당 active owner 1개
- check: Decimal quantity/price non-negative where applicable, live order requires current attestation/epochs,
  `close`/`reduce_only` combinations, state enum validity
- index: unacked outbox `(state,next_retry_at)`, open orders by account/symbol, reconciliation time range,
  audit sequence/hash, trial registry sequence

---

## AI-Structured English Data Model

```yaml
numeric_policy:
  python: Decimal
  postgres: NUMERIC
  float_accounting: prohibited
time_policy:
  timezone: UTC
  naive_datetime: prohibited
identity:
  internal: sortable_uuid
  exchange_ids: string
  content_digest: sha256_bytes32
groups:
  authority:
    - AuthorizedUser
    - LiveLock
    - RiskPolicy
    - ExecutionAttestation
    - StepUpChallenge
  input:
    - TelegramUpdateReceipt
    - RawSignalPayload
    - ParsedSignal
    - OrderPreview
    - Confirmation
    - ExposureReservation
  execution:
    - OrderIntent
    - OrderLeg
    - ProtectionGeneration
    - ExitAttempt
    - ExchangeOrder
    - Fill
    - PositionSnapshot
    - ExternalState
  recovery:
    - OutboxMessage
    - ReconciliationRun
    - EventWatermark
  research:
    - DatasetSnapshot
    - EvaluationManifest
    - StrategyVersion
    - TrialRegistry
    - TrialAttempt
    - BacktestRun
    - Scorecard
    - PromotionDecision
  audit:
    - AuditEvent
    - AuditAnchor
    - Tombstone
critical_uniques:
  - telegram_update_id
  - callback_query_id
  - gate_fill_identity
  - logical_client_text_mapping
  - outbox_idempotency_key
  - intent_generation_exit_sequence
critical_partial_uniques:
  - one_open_fenced_close_per_intent
  - one_active_spot_owner_per_base_asset
  - one_active_perpetual_owner_per_contract
authority_rules:
  exchange_snapshot_and_fills: authoritative
  websocket: latency_hint_only
  research_process_promotion_write: prohibited
  live_without_evidence_and_new_user_approval: prohibited
retention:
  redacted_canonical_payload: 1_year_then_tombstone
  trading_and_promotion_evidence: 7_years
  pitr: 35_days
```
