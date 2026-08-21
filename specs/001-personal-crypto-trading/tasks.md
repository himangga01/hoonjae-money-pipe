# 작업 목록: 개인용 Telegram Gate 자동거래 서비스

**입력**: `specs/001-personal-crypto-trading/`의 승인 명세와 설계 산출물  
**브랜치**: `001-personal-crypto-trading`  
**테스트 원칙**: 거래 핵심 테스트를 먼저 작성하고 예상 실패를 확인한 뒤 최소 구현과 전체 회귀 검증을 수행한다.  
**실거래 원칙**: 구현 완료와 무관하게 live는 잠금 상태이며 별도 증거·사용자 승인 없이는 활성화하지 않는다.

## 한국어 작업 목록

## 1단계: 설정과 공통 인프라

**목적**: 재현 가능한 Python 프로젝트, 디렉터리, 마이그레이션과 검증 명령을 만든다.

- [x] T001 `pyproject.toml`, `.python-version`, `uv.lock`에 CPython 3.14와 runtime/dev 의존성을 고정한다.
- [x] T002 [P] `src/money_pipe/`와 `tests/{unit,property,contract,integration,replay,chaos,security,backtest}/` 패키지 구조를 생성한다.
- [x] T003 `pyproject.toml`에 Ruff, mypy strict, pytest/pytest-asyncio/Hypothesis 설정과 core coverage 90% 기준을 추가한다.
- [x] T004 [P] `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`에 async PostgreSQL migration 기반을 만든다.
- [x] T005 [P] `compose.yaml`, `deploy/compose.testnet.yaml`, `deploy/compose.research.yaml`에 분리 OS/container/DB role·network·secret·healthcheck, Gate write egress/Docker socket/promotion write 차단과 live-lock 기본값을 정의한다. [SR-014]
- [x] T006 [P] `.github/workflows/ci.yml`에 Windows/Linux CPython 3.14 lock·lint·type·unit/property/contract/replay matrix, Linux PostgreSQL 18 service, digest/SBOM 산출과 실제 secret/API 호출 금지를 구성한다. [SR-014]

## 2단계: 공통 안전 기반과 차단 선행조건

**목적**: 모든 사용자 스토리가 공유하는 fail-closed 설정, Decimal 도메인, 감사, DB와 outbox를 완성한다.

- [x] T007 [P] `tests/unit/test_config.py`에 testnet URL 허용, live URL 혼입 거부, secret repr 마스킹, withdrawal/wallet 권한 금지·IP allowlist attestation·dedicated subaccount/sole-writer와 evidence 없는 live 거부 테스트를 먼저 작성한다. [SR-001, SR-003, SR-004, SR-012]
- [x] T008 `src/money_pipe/config.py`, `src/money_pipe/security/credentials.py`에 Pydantic settings, secret-file 참조, Gate permission/IP/subaccount preflight와 fail-closed live lock을 구현해 T007을 통과시킨다. [SR-004, SR-012]
- [x] T009 [P] `tests/unit/domain/test_values.py`에 문자열 기반 Decimal, UTC datetime, 가격·수량 방향별 quantization 속성 테스트를 먼저 작성한다. [FR-029, SR-009]
- [x] T010 `src/money_pipe/domain/values.py`, `src/money_pipe/domain/enums.py`, `src/money_pipe/domain/errors.py`에 공통 값·enum·안전 오류를 구현한다.
- [x] T011 [P] `tests/security/test_redaction.py`와 `tests/unit/audit/test_chain.py`에 secret 마스킹, 원문 비영속, hash-chain/tombstone 변조 탐지 테스트를 먼저 작성한다. [FR-024, AR-001..AR-004, SC-010]
- [x] T012 `src/money_pipe/audit/redaction.py`, `src/money_pipe/audit/chain.py`, `src/money_pipe/audit/models.py`에 redaction과 append-only hash chain을 구현한다.
- [x] T013 [P] `tests/unit/execution/test_logical_submission.py`에 RFC 8785 tuple, explicit null, retry-number 제외, `t-h1` 26자 base32와 충돌 거부 테스트를 먼저 작성한다. [FR-030]
- [x] T014 `src/money_pipe/execution/identity.py`에 canonical logical submission과 deterministic Gate client text mapping을 구현한다.
- [x] T015 [P] `tests/contract/persistence/test_schema_contract.py`, `tests/integration/postgres/test_atomic_outbox.py`에 NUMERIC, unique fill/update/outbox/client ID, active spot/contract owner·partial fenced-close index, strategy/data provenance, audit/TTL/anchor, attestation epoch와 실제 PostgreSQL transaction rollback/stale-owner 계약 테스트를 먼저 작성한다. [FR-018, FR-021, FR-022, FR-025, SR-012, RR-007, AR-001..AR-004]
- [x] T016 `src/money_pipe/persistence/models.py`, `src/money_pipe/persistence/base.py`, `alembic/versions/0001_core_schema.py`에 핵심 SQLAlchemy schema와 active-owner/owned-ledger 제약을 구현한다. [SR-012]
- [x] T017 [P] `tests/unit/execution/test_outbox.py`와 `tests/chaos/test_outbox_crash_boundaries.py`에 claim lease, fencing, UNKNOWN_IN_FLIGHT, commit/send/ack 장애와 모든 intent/outbox의 attestation/live/risk epoch 보존·노출 증가 직전 current 재검사 테스트를 먼저 작성한다. [FR-026, VR-007, RR-007, RR-008, SC-012]
- [x] T018 `src/money_pipe/execution/outbox.py`, `src/money_pipe/execution/dispatcher.py`, `src/money_pipe/persistence/repository.py`에 transactional outbox, 단일 fenced dispatcher와 attestation/live/risk epoch pre-send 비교를 구현한다. [VR-007]
- [x] T019 [P] `tests/unit/promotion/test_attestation.py`, `tests/security/test_step_up_core.py`에 build/adapter/schema/policy/environment/account tuple 변경 시 epoch 증가·relock과 30초·one-operation·time-step replay·lockout 테스트를 먼저 작성한다. [SR-008, VR-007]
- [x] T020 `src/money_pipe/promotion/attestation.py`, `src/money_pipe/promotion/live_lock.py`, `src/money_pipe/promotion/step_up.py`에 execution attestation, TOTP provider port와 evidence 없는 unlock 거부를 구현한다. [SR-008]
- [x] T021 [P] `src/money_pipe/observability/logging.py`와 `tests/security/test_logging_secrets.py`에 allowlisted ID만 포함하는 structlog JSON processor와 비밀 누출 검사를 구현한다. [SC-010]

**검문점**: `uv run pytest tests/unit tests/property tests/security -q`가 통과하고 live unlock은 항상 거부된다.

## 3단계: 사용자 스토리 1 — 자연어 시그널로 안전하게 주문한다 (P1 코어)

**목표**: USDT block만 결정론적으로 파싱하고 preview·일회용 확인·testnet 주문 의도·부분체결 보호를 제공한다.

**독립 테스트**: VVV는 preview 후보가 되고 ASTR outlier는 거부되며, fake Gate에서 부분체결 후
무기한 선물 target 배분, 현물 STOP-only 보호와 손절 잔량 0을 검증한다.

### US1 테스트 우선

- [x] T022 [P] [US1] `tests/fixtures/signals/{vvv,astr_outlier,krw_mutation}.txt`와 `tests/unit/signals/test_golden_signals.py`에 golden parser 테스트를 먼저 작성한다. [FR-002..FR-005, SC-002]
- [x] T023 [P] [US1] `tests/property/test_signal_invariants.py`에 KRW zero influence, price ladder, leverage, market cardinality와 PRICE_OUTLIER_V1 속성 테스트를 먼저 작성한다. [FR-003, FR-005..FR-008]
- [x] T024 [P] [US1] `tests/unit/risk/test_manual_policy.py`, `tests/property/test_risk_invariants.py`에 MANUAL_V1 한도·예약·계정 상태 재검사, futures 유지증거금·청산 거리·gap stress·mark-price stop과 보수적 buffer 테스트를 먼저 작성한다. [FR-008..FR-013, SR-011, SR-013]
- [x] T025 [P] [US1] `tests/unit/execution/test_intent_state.py`, `tests/property/test_execution_state_machine.py`에 허용/금지 intent 전이와 fill dedupe 테스트를 먼저 작성한다. [FR-018, FR-025]
- [x] T026 [P] [US1] `tests/unit/execution/test_targets_and_stop.py`, `tests/unit/persistence/test_protection_target_persistence.py`, `tests/unit/execution/test_protection_gate_sender.py`에 무기한 선물 실제 fill 균등 target·residue, 현물 일반 TARGET 금지·STOP-only, legacy 현물 TARGET exact cancel, cancel/fill race, late fill, 비반전 reduce/stop과 venue 무응답 latched-critical·반복 잔량 보고 테스트를 먼저 작성한다. [FR-014, FR-015, SR-007, RR-003, RR-005, SC-009]
- [x] T027 [P] [US1] `tests/contract/gate/test_rest_signing.py`, `tests/contract/gate/test_market_contract.py`, `tests/contract/gate/test_trigger_recovery.py`에 exact body 서명, testnet host, market/leverage/isolated readback, rounding·reduce-only, trigger parent/child timeout fingerprint와 모호 replacement 금지 테스트를 먼저 작성한다. [FR-008, FR-026..FR-030, SR-007, SR-011]
- [x] T028 [US1] `tests/integration/test_manual_signal_journey.py`, `tests/security/test_order_authority_boundary.py`에 parse→preview→confirm→persist→fake Gate→reconcile→report 여정과 AI/parser/임의 producer의 dispatcher·outbox 직접 호출 거부 테스트를 먼저 작성한다. [US1, SR-002]

### US1 구현

- [x] T029 [P] [US1] `src/money_pipe/signals/models.py`, `src/money_pipe/signals/blocks.py`에 source span과 USDT/KRW block 분리를 구현한다. [FR-002, FR-003]
- [x] T030 [US1] `src/money_pipe/signals/parser.py`, `src/money_pipe/signals/validation.py`에 symbol/direction/leverage/entry/target/stop 파싱과 PRICE_OUTLIER_V1을 구현한다. [FR-004..FR-008]
- [x] T031 [P] [US1] `src/money_pipe/risk/policy.py`, `src/money_pipe/risk/reservation.py`에 MANUAL_V1, account-wide open/triggered/fill 예약과 base asset/contract 단일 owner를 구현한다. [SR-012, SR-013]
- [x] T032 [US1] `src/money_pipe/risk/preview.py`, `src/money_pipe/control/confirmation.py`에 fee/slippage/planned-loss preview, 60초 nonce와 0.5%·state invalidation을 구현한다. [FR-009..FR-013]
- [x] T033 [P] [US1] `src/money_pipe/execution/models.py`, `src/money_pipe/execution/state_machine.py`에 intent/leg/order/fill 상태와 dedupe를 구현한다. [FR-018, FR-025]
- [x] T034 [US1] `src/money_pipe/execution/protection.py`, `src/money_pipe/execution/accounting.py`, `src/money_pipe/persistence/repository.py`, `src/money_pipe/execution/gate_sender.py`에 무기한 선물 target allocation, 현물 신규 STOP-only 보호, legacy 현물 TARGET exact cancel 후 미재생성, base fee/rebate ledger, `min(ledger,authoritative free+locked)` 종료 상한, non-reversing protection generation과 exit sequence를 구현한다. [FR-014, FR-015, SR-007, SR-012]
- [x] T035 [P] [US1] `src/money_pipe/exchange/gate/signing.py`, `src/money_pipe/exchange/gate/models.py`에 Gate REST 서명과 DTO 변환을 구현한다.
- [x] T036 [US1] `src/money_pipe/exchange/gate/client.py`, `src/money_pipe/exchange/gate/market.py`에 testnet-only REST port, leverage/risk-tier·isolated/auto-add-margin readback, trigger parent/child 조회와 모호 결과 재조정을 구현한다. [FR-008, FR-026..FR-030, SR-011]
- [x] T037 [US1] `src/money_pipe/execution/manual_service.py`, `src/money_pipe/control/telegram/manual_router.py`에 최소 Telegram auth ingress, confirmation 소비, AI/임의 producer의 dispatcher 직접 접근 차단, intent+outbox atomic persistence와 fake/testnet dispatch를 조립한다. [FR-010..FR-019, SR-002]
- [x] T038 [US1] `src/money_pipe/reporting/preview.py`, `src/money_pipe/reporting/trade.py`에 환경·모드·market·live-lock·risk 잔여량을 포함한 secret-safe 보고를 구현한다. [FR-010, FR-017]

**검문점**: US1 테스트와 Gate mock 계약이 통과하며 네트워크 timeout은 재전송이 아니라 재조정으로 전환된다.

## 4단계: 사용자 스토리 2 — Telegram에서 모든 거래 상태를 통제한다 (P1)

**목표**: 인증된 long polling, 조회/취소/종료/정지/재개, 권위 재조정과 상태 보고를 제공한다.

**독립 테스트**: forged·edited·channel·중복 callback은 상태를 바꾸지 않고, reconnect/restart 후 mismatch를 찾아 신규 위험을 차단한다.

### US2 테스트 우선

- [x] T039 [P] [US2] `tests/contract/telegram/test_auth_and_updates.py`에 숫자 ID/private chat, update/callback dedupe, webhook 금지와 commit-before-offset 테스트를 먼저 작성한다. [FR-001, SC-001, SC-011]
- [x] T040 [P] [US2] `tests/contract/telegram/test_commands.py`에 조회·cancel·exit·stop·resume preview/TOTP, challenge 이전 callback 거부와 audit-head/watermark/incident-epoch 결속 테스트를 먼저 작성한다. [FR-016, SR-008, RR-009]
- [x] T041 [P] [US2] `tests/integration/test_reconnect_reconciliation.py`에 WS disconnect, overlapping REST fills, watermark와 orphan state 테스트를 먼저 작성한다. [FR-019, RR-001, RR-002, RR-004, RR-006]
- [x] T042 [P] [US2] `tests/unit/risk/test_kill_switch.py`와 `tests/chaos/test_telegram_outage.py`에 정확한 E0/net-cashflow/fee/funding 경계, duplicate/secret/stop-failure를 포함한 모든 trigger, bot-owned exposure-increasing 주문만 취소, 보호 유지, 60초 latch와 ordered alert replay 테스트를 먼저 작성한다. [SR-005, SR-006, RR-009]
- [x] T043 [US2] `tests/integration/test_control_and_report_journey.py`에 부분체결→cancel/fill→stop→reconnect→report 여정 테스트를 먼저 작성한다. [US2]

### US2 구현

- [x] T044 [P] [US2] `src/money_pipe/control/telegram/auth.py`, `src/money_pipe/control/telegram/models.py`에 immutable user/chat 인증과 update DTO를 구현한다. [FR-001]
- [x] T045 [US2] `src/money_pipe/control/telegram/client.py`, `src/money_pipe/control/telegram/poller.py`, `src/money_pipe/control/telegram/delivery.py`에 webhook assertion, getUpdates, callback ACK, durable watermark와 Telegram outbox ACK/poison/ordered replay를 구현한다. [FR-001, RR-009]
- [x] T046 [P] [US2] `src/money_pipe/control/telegram/commands.py`, `src/money_pipe/control/telegram/router.py`에 명령 분류와 고위험 preview/TOTP 경계를 구현한다. [FR-016]
- [x] T047 [US2] `src/money_pipe/execution/reconciliation.py`, `src/money_pipe/exchange/gate/events.py`에 REST 권위 merge, fill dedupe, orphan detection과 reconnect 차단을 구현한다. [FR-019, RR-001..RR-006]
- [x] T048 [P] [US2] `src/money_pipe/risk/kill_switch.py`에 E0·external cashflow·실현/미실현 PnL·fee·funding 기반 일일 손실, drawdown, data age, clock skew, mismatch, duplicate/secret/stop-failure, liquidation/ADL latch를 구현한다. [SR-005, SR-006, SR-010]
- [x] T049 [US2] `src/money_pipe/execution/control_service.py`에 cancel/exit/stop/resume, 사건 원인 해결+권위 재조정 확인, monotonic incident epoch와 fenced emergency close 정책을 구현한다. [FR-016, SR-006, RR-003, RR-005, RR-009]
- [x] T050 [P] [US2] `src/money_pipe/reporting/status.py`, `src/money_pipe/reporting/performance.py`에 balance/order/position/PnL/health, liquidation/ADL critical 구분과 일·주·월 보고를 구현한다. [FR-017, FR-023, SR-010]

**검문점**: US2 테스트가 독립 통과하고 forged/replayed 입력의 승인 상태 변경은 0건이다.

## 5단계: 사용자 스토리 3 — 7년 데이터로 전략을 비교하고 점수화한다 (P2)

**목표**: point-in-time dataset, walk-forward/holdout, 비용·체결 stress, SCORE_V1, DSR/PBO를 재현한다.

**독립 테스트**: 고정 manifest와 전략을 두 번 실행해 trade/daily-return/score hash가 동일하고 leakage·누락 trial을 거부한다.

### US3 테스트 우선

- [x] T051 [P] [US3] `tests/backtest/test_dataset_manifest.py`에 BTC/ETH 최신 7년, perpetual 실제 상장일 cutoff·합성 이력 금지, ordered manifest, RFC 8785 SHA-256, available_at leakage와 point-in-time metadata 테스트를 먼저 작성한다. [VR-001..VR-003]
- [x] T052 [P] [US3] `tests/backtest/test_research_protocol.py`에 730/90/90 최소 8 folds, purge/embargo, 365일·30거래 untouched holdout과 열람 후 재사용 금지 테스트를 먼저 작성한다. [VR-004]
- [x] T053 [P] [US3] `tests/backtest/test_event_replay.py`에 next-bar, 1% volume cap, trade-through, adverse stop-first, fee/slippage/funding/partial fill 테스트를 먼저 작성한다. [VR-003]
- [x] T054 [P] [US3] `tests/backtest/test_score_v1.py`에 Decimal 구성요소·ROUND_HALF_EVEN·undefined gate와 golden score 테스트를 먼저 작성한다. [VR-005]
- [x] T055 [P] [US3] `tests/backtest/test_dsr_pbo.py`에 DSR 원 논문 예제, 10-partition CSCV 252 split, tie rank와 invalid matrix 테스트를 먼저 작성한다. [VR-005, VR-006]
- [x] T056 [P] [US3] `tests/backtest/test_trial_registry.py`에 사전 등록, 열람 실패 attempt, no-trade 열, sequence/matrix hash 테스트를 먼저 작성한다. [VR-013]
- [x] T057 [US3] `tests/integration/test_reproducible_research_journey.py`에 dataset→trials→folds→holdout→scorecard 여정 테스트를 먼저 작성한다. [US3, SC-007]

### US3 구현

- [x] T058 [P] [US3] `src/money_pipe/research/manifest.py`, `src/money_pipe/research/dataset.py`에 immutable dataset/evaluation manifest와 hash 검증을 구현한다.
- [x] T059 [P] [US3] `src/money_pipe/research/splits.py`에 expanding walk-forward, purge/embargo, 영속 one-time holdout 저장소 port와 명시적 offline/test-only in-memory adapter를 구현한다.
- [x] T060 [US3] `src/money_pipe/research/replay.py`, `src/money_pipe/research/costs.py`에 base 비용 전체 hash 결속, named BASE/A/B/C/D, funding·cancel delay·stop gap 결과 반영을 포함한 결정론적 이벤트·OHLCV_FALLBACK_V1·COST_STRESS_V1 재생을 구현한다.
- [x] T061 [P] [US3] `src/money_pipe/research/metrics.py`, `src/money_pipe/research/score.py`에 CAGR/MDD/Calmar/PF/Sharpe와 SCORE_V1을 Decimal로 구현한다.
- [x] T062 [P] [US3] `src/money_pipe/research/statistics.py`에 DSR_V1과 PBO_CSCV_V1을 구현한다.
- [x] T063 [P] [US3] `src/money_pipe/research/trials.py`에 append-only registry, attempt completion과 matrix hash를 구현한다.
- [x] T064 [US3] `src/money_pipe/research/service.py`, `src/money_pipe/reporting/scorecard.py`에 승인 OOS UTC 일별 합집합과 return matrix 날짜의 정확 일치, 공개 실행의 durable holdout port 강제, 재현 실행 조립과 safe scorecard 출력을 구현한다.

**검문점**: US3 golden 연구 실행을 두 번 수행한 hash가 동일하며 holdout/registry 위반은 모두 승격 실패다.

## 6단계: 사용자 스토리 4 — 합격 전략만 자동매매로 승격한다 (P3)

**목표**: 증거가 완전한 immutable 전략만 테스트넷 자동 실행 후보로 만들고 live는 별도 승인 없이는 잠근다.

**독립 테스트**: 각 gate 하나씩 누락한 fixture는 거부되고, 완전한 testnet fixture만 bounded-live 후보가 되며 unlock은 추가 승인 없이는 거부된다.

### US4 테스트 우선

- [x] T065 [P] [US4] `tests/unit/promotion/test_automated_gate.py`에 positive folds 70%, DSR 0.95, PBO 0.20, holdout PF/Sharpe/MDD·모든 stress, SCORE 70/80, testnet 30일·30회, bounded exposure, safety 사건과 VR-013 registry/attestation/승인 증거 100% 보존 및 dataset/strategy/RiskPolicy/backtest/score formula/scorecard/promotion hash 변경 시 기존 후보 무효화 테스트를 먼저 작성한다. [FR-021, FR-022, VR-006..VR-011, VR-013, SC-008]
- [x] T066 [P] [US4] `tests/unit/promotion/test_manual_gate.py`에 30일·30 intent, 필수 실행 시나리오와 별도 수동 live gate 테스트를 먼저 작성한다. [VR-012]
- [x] T067 [P] [US4] `tests/unit/promotion/test_demotion.py`에 SR-005 즉시 halt, rolling score, 90일 증거 부족 강등 테스트를 먼저 작성한다. [VR-011]
- [x] T068 [P] [US4] `tests/security/test_totp_step_up.py`에 live promotion/risk increase의 attestation·bounded exposure·approval event 결속과 TOTP replay/lockout 테스트를 먼저 작성한다. [SR-008, VR-010, SC-011]
- [x] T069 [US4] `tests/integration/test_automated_testnet_journey.py`에 approved artifact→testnet intents→halt/demotion→locked live 여정 테스트를 먼저 작성한다. [US4]

### US4 구현

- [x] T070 [P] [US4] `src/money_pipe/promotion/evidence.py`, `src/money_pipe/promotion/gates.py`에 자동·수동 evidence evaluator와 missing-evidence 설명을 구현한다.
- [x] T071 [P] [US4] `src/money_pipe/promotion/step_up.py`에 live promotion/risk increase용 vault-backed provider 결속, replay 방지와 lockout을 확장한다.
- [x] T072 [P] [US4] `src/money_pipe/promotion/demotion.py`에 ROLLING_SCORE_V1·사건 기반 halt/demotion을 구현한다.
- [x] T073 [US4] `src/money_pipe/execution/automation.py`에 immutable strategy artifact와 RiskPolicy 안에서 testnet intent만 생성하는 scheduler를 구현한다.
- [x] T074 [US4] `src/money_pipe/promotion/service.py`에 strategy/RiskPolicy/mode/data provenance를 영속화하고 변경 시 재승격하는 testnet activation/stop/rollback과 fail-closed bounded-live candidate 흐름을 구현한다. [FR-020..FR-022]

**검문점**: US4 전체 테스트가 통과해도 `LiveLock.state`는 `LOCKED` 또는 `CANDIDATE`이며 실제 live 주문 send는 0건이다.

## 7단계: 애플리케이션 조립, 복구와 교차 검증

- [ ] T075 `src/money_pipe/app.py`, `src/money_pipe/cli.py`, `src/money_pipe/__main__.py`에 offline 검증·파서·연구·promotion CLI와 testnet 서비스를 조립한다. **미완료 경계**: offline app만 조립되어 있고 실제 Gate·Telegram testnet adapter는 `NOT_ASSEMBLED`이며 executor는 `adapter-not-assembled` profile로 기본 비활성화된다.
- [x] T076 [P] `tests/replay/test_duplicate_order_replay.py`에 10,000회 update/callback/timeout/restart/DB partition/stale-owner 재생과 duplicate send 0 불변식을 구현한다. [SC-004, SC-012]
- [x] T077 [P] `tests/replay/test_stop_to_zero_replay.py`에 partial/cancel/late-fill/stop/DB partition 10,000회 재생과 excess spot sale·reverse futures exposure·복수 fenced close 0 불변식을 구현한다. [SR-007, SC-009, SC-012]
- [ ] T078 [P] `tests/integration/postgres/test_atomic_outbox.py`를 PostgreSQL 18 CI service에서 재실행하고 DB partition·connection loss·claim takeover case를 추가한다. **미완료 경계**: 실제 PostgreSQL 18 실행은 `NOT_RUN`이다.
- [x] T079 [P] `tests/chaos/test_database_and_backup_boundaries.py`에 DB outage, disk-full abstraction, stale replica, live-locked restore와 audit-gap 상태 테스트를 구현한다. [RR-008, RR-010, SC-013]
- [x] T080 [P] `tests/security/test_authorization_matrix.py`에 forged update, edited/channel/business, callback replay, stale TOTP와 secret scan 전체 행렬을 구현한다. [SC-001, SC-010, SC-011]
- [x] T081 `docs/operations/testnet-runbook.md`와 `docs/operations/recovery-runbook.md`에 한국어 우선 testnet·장애·백업·재조정 절차와 영문 구조를 작성한다.
- [x] T082 `specs/001-personal-crypto-trading/quickstart.md`에 대해 실행된 로컬 범위와 `NOT_RUN` 외부 범위·skip 이유를 구분해 `docs/evidence/2026-07-12-local-verification.md`에 중간 기록한다.
- [x] T083 `README.md`에 설치·offline 검증·testnet-only 실행·live 잠금 상태를 갱신하고 `3ae46f9` 기준 historical Markdown lint를 통과시킨다. 현재 트리의 재실행은 T099에 남긴다.
- [ ] T084 T001-T083 범위의 `uv lock --check`, Ruff, mypy, pytest와 replay를 실행해 Phase 8 전 회귀 기준선을 기록한다. **미완료 경계**: 전체 pytest/coverage, Ruff와 mypy는 `NOT_RUN`이다.

## 8단계: 헌장 필수 운영 증거와 live activation workflow

**목적**: 연구 격리, 감사·보존, 복구 자동화, venue-atomic 보호와 실제 live 전이의 fail-closed 조건을 구현한다.

- [x] T085 [P] `tests/security/test_research_isolation.py`에 별도 DB role, live secret/Gate write/Docker socket/outbox/promotion write 접근 거부, digest-pinned image와 signed read-only artifact 테스트를 먼저 작성한다. [SR-014]
- [x] T086 `src/money_pipe/security/isolation.py`, `deploy/policies/research-egress.json`, `deploy/policies/research-role.sql`에 연구 격리 정책과 시작 전 검증을 구현한다. [SR-014]
- [x] T087 [P] `tests/integration/test_audit_lifecycle.py`에 source hash→parse→validation→confirmation→RiskPolicy→strategy/data/score→order/fill→reconciliation→promotion/incident의 causal replay, live 변경·TTL 삭제 전 WORM 확정, 1년 tombstone, 7년 archive, 기간 export·무결성과 audit read/export/retention-change 자기감사 테스트를 먼저 작성한다. [AR-001..AR-006]
- [x] T088 `src/money_pipe/audit/emitter.py`, `src/money_pipe/audit/anchor.py`, `src/money_pipe/audit/retention.py`, `src/money_pipe/audit/export.py`, `src/money_pipe/reporting/audit.py`에 서비스 공통 causal audit emitter, WORM port, TTL worker, archive/export와 Telegram 요약을 구현한다. [AR-001..AR-006]
- [x] T089 [P] `tests/chaos/test_pitr_restore.py`에 encrypted base backup, continuous WAL, 35일 retention, tombstone-first, anchor mismatch AUDIT_GAP, live-lock·audit verify·Gate reconcile와 측정 RPO/RTO 테스트를 먼저 작성한다. [RR-010, SC-013]
- [ ] T090 `deploy/postgres/backup.sh`, `deploy/postgres/archive-wal.sh`, `deploy/postgres/restore-wal.sh`, `deploy/postgres/restore.sh`, `deploy/postgres/verify-restore.sh`, `deploy/postgres/postgresql.conf`에 PITR·복원 자동화와 fail-closed 검증을 구현한다. **현재 경계**: checksum·WAL helper·목표 시각·`recovery.signal` 준비까지만 `SCAFFOLD`; 실제 PostgreSQL 18 WAL 재생, tombstone-first, audit/WORM 검증, Gate read-only 재조정과 RPO/RTO 측정은 `NOT_RUN`이다. [RR-010, SC-013]
- [x] T091 [P] `tests/integration/test_service_level_metrics.py`에 입력→확인 중앙값 60초, 복구 mismatch 2분, Telegram 95%/5초와 지연 표시를 결정론적 clock·표본으로 검증한다. [SC-003, SC-005, SC-006]
- [x] T092 `src/money_pipe/observability/metrics.py`, `src/money_pipe/reporting/latency.py`에 낮은-cardinality latency/recovery metric과 delayed 상태를 구현한다. [SC-003, SC-005, SC-006]
- [x] T093 [P] `tests/contract/gate/test_atomic_first_fill_protection.py`, `tests/unit/promotion/test_protection_evidence.py`에 spot/perpetual 첫 부분체결, DB 단절, venue attached/position-bound 보호, mark-price stop·비반전 종료와 미검증 capability의 testnet-only 고정 테스트를 먼저 작성한다. [SR-011, SR-015]
- [x] T094 `src/money_pipe/exchange/gate/capabilities.py`, `src/money_pipe/promotion/protection_evidence.py`에 검증된 atomic protection capability만 live-eligible로 만들고 미검증 경로는 testnet-only로 고정한다. [SR-015]
- [x] T095 `tests/integration/test_bounded_live_activation.py`에 전체 자동/수동 증거, WORM·restore·atomic protection, bounded exposure, 새 사용자 approval/TOTP가 모두 있을 때만 activation되고 하나라도 없으면 거부되는 테스트를 먼저 작성한다. [FR-016, FR-020, VR-010, SC-008]
- [x] T096 `src/money_pipe/promotion/live_activation.py`에 bounded live activation과 한도 상향 재승격 workflow를 구현하되 현재 저장소에는 approval/evidence 값을 주입하지 않아 live를 잠근다. [FR-016, FR-020, VR-010]
- [x] T097 `tests/integration/test_telegram_live_unlock_journey.py`에 `/unlock_live`→권위 preview→TOTP→activation→dispatcher epoch 재검사와 stale/replayed callback 거부 종단 테스트를 먼저 작성한다. [FR-016, SR-008, VR-007]
- [x] T098 `src/money_pipe/control/telegram/router.py`, `src/money_pipe/app.py`에 `/unlock_live` route와 live activation service를 조립하고 현재 증거 부재 상태에서는 `LOCKED` 응답만 반환하게 한다. [FR-016, FR-020]
- [ ] T099 `specs/001-personal-crypto-trading/quickstart.md`, `README.md`, `docs/evidence/2026-07-12-local-verification.md`를 최종 상태로 갱신하고 전체 uv lock/Ruff/mypy/pytest/replay/chaos/security/contract/Markdown lint와 독립 코드 리뷰를 다시 실행한다.

## 한국어 의존성과 실행 순서

```text
설정 T001-T006
  -> 공통 안전 기반 T007-T021
    -> US1 T022-T038
      -> US2 T039-T050
        -> US3 T051-T064
          -> US4 T065-T074
            -> 조립·교차 검증 T075-T084
              -> 헌장 운영 증거 T085-T094
                -> bounded live workflow T095-T098
                  -> 최종 검증 T099
```

US1과 US2는 같은 실행 상태를 공유하므로 순차 통합한다. 공통 기반 뒤 US3의 순수 연구 test/model은
US1/US2와 병렬 가능하지만, 사용자 요청에 따라 현재 세션에서는 검문점별 회귀를 통과하며 계속 진행한다.

## 한국어 병렬 실행 예시

```text
US1 tests: T022 golden parser || T024 risk || T025 state machine || T026 protection || T027 Gate contract
US3 tests: T051 manifest || T052 splits || T054 score || T055 DSR/PBO || T056 registry
US4 tests: T065 automated gate || T066 manual gate || T067 demotion || T068 TOTP security
```

## 한국어 구현 전략

1. T001-T021로 fail-closed 기반을 완성한다.
2. US1을 첫 독립 MVP로 만들되 멈추지 않고 검증 결과를 기록한 뒤 US2로 진행한다.
3. US2 운영 통제가 통과한 뒤 US3 연구와 US4 testnet 승격을 연결한다.
4. 모든 구현 뒤에도 live는 잠그고, 실제 testnet 30일·30건과 별도 승격 승인은 후속 외부 증거로 남긴다.

---

## AI-Structured Task Index

```yaml
feature: 001-personal-crypto-trading
total_tasks: 99
phases:
  setup: {tasks: T001-T006, count: 6}
  foundation: {tasks: T007-T021, count: 15}
  US1_manual_signal: {tasks: T022-T038, count: 17, priority: P1}
  US2_control_report: {tasks: T039-T050, count: 12, priority: P1}
  US3_strategy_research: {tasks: T051-T064, count: 14, priority: P2}
  US4_automated_promotion: {tasks: T065-T074, count: 10, priority: P3}
  cross_cutting: {tasks: T075-T084, count: 10}
  constitution_hardening: {tasks: T085-T094, count: 10}
  bounded_live_workflow: {tasks: T095-T098, count: 4}
  final_verification: {tasks: T099-T099, count: 1}
tdd: mandatory_for_trading_critical_paths
mvp: US1_plus_US2_after_foundation
live:
  workflow_implementation: partial
  activation_performed_in_current_repository: false
  external_evidence_still_required: [real_testnet_30_days, 30_trades_or_intents, attestation,
                                     WORM_and_restore_drill, venue_atomic_protection, user_promotion_approval]
incomplete_tasks:
  - T075_testnet_adapter_assembly
  - T078_real_postgresql_18_integration
  - T084_full_regression
  - T090_real_pitr_restore_automation_and_drill
  - T099_final_verification_and_review
historical_evidence_scope:
  bound_commit: 3ae46f9
  markdown_lint_files: 24
  markdown_lint_issues: 0
  applies_to_current_tree: false
parallel_groups:
  - [T022, T024, T025, T026, T027]
  - [T051, T052, T054, T055, T056]
  - [T065, T066, T067, T068]
```
