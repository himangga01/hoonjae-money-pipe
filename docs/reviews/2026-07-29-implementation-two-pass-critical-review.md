# 구현 2회 병렬 비판 검토 및 수용 기록

**검토일**: 2026-07-29 KST

**대상**: 승인 명세 기준 커밋 `54f79c1` 이후의 거래·권한·연구·복구 구현

**상태**: `N=3` 병렬 검토를 정확히 2회 완료하고, 메인 세션이 재검증한 타당한 지적을 반영

## 한국어 검토 기록

### 범위와 방식

이 문서는 기존
[명세 2회 비판 검토](2026-07-12-two-pass-critical-review.md)와 별개인 구현 검토 기록이다.
각 회차마다 서로 다른 관점의 서브에이전트 세 명을 병렬로 사용했다.

1. 거래 실행의 crash consistency, 동시성, 부분체결과 재연결
2. 권한, 인증, 비밀·개인정보와 승격 증거의 신뢰 경계
3. 명세 정합성, 연구 재현성, 운영 복구와 증거 완전성

각 에이전트는 독립적으로 실패 경로와 반례를 제출했다. 메인 세션은 코드·명세·헌장을 다시
대조하고 재현 가능성과 위험 영향을 확인한 뒤 타당한 지적만 수용했다. 1차 수정 뒤 같은 방식으로
2차 검토를 다시 수행했다. 검토 완료는 실거래 잠금 해제나 외부 운영 검증 완료를 뜻하지 않는다.

### 1차 검토와 반영

| 영역 | 메인 세션이 수용한 핵심 지적 | 반영 커밋 |
| --- | --- | --- |
| 연구·복구 | 이벤트 replay, 비용·점수 경계, 연구 격리와 복구 스크립트의 fail-closed 조건 부족 | `a4b997b` |
| WAL 복구 | archive/restore helper가 실행 파일이 아니어서 실제 호출 경로가 깨짐 | `287185c` |
| 최종 holdout | 최종 검증 구간의 일회성 사용을 영속적으로 보장하지 못함 | `0028255` |
| 보호 주문 | 부분체결, STOP/TARGET 교체, 취소·불명 결과와 재시작 경쟁에서 안전 경계 부족 | `9cb285c` |
| 실거래 권한 | 승격, 사용자 승인, TOTP와 epoch 소비가 프로세스 메모리 또는 약한 경계에 의존 | `8427ea3` |

1차 수정은 연구와 운영 복구의 경계를 강화하고, 최종 holdout 소비와 보호 주문 수명주기,
실거래 권한 상태를 영속화하는 데 집중했다.

### 2차 검토와 반영

| 관점 | 메인 세션이 수용한 핵심 지적 | 반영 커밋 |
| --- | --- | --- |
| crash·경쟁 | TOTP 잠금과 노출 중지의 분리 transaction, fill 원장 rollback, STOP poison 뒤 TARGET 전송, 비상 종료 권한 선소비 | `93d7341`, `131d456`, `31ca0b8` |
| 보호 재구성 | 양수 잔량의 perpetual TARGET이 영구 `DRAINING`에 머물고, 신뢰할 수 있는 position/STOP/소유 수량 결속이 없음 | `cc0be90` |
| 권한·보안 | Telegram router 간 권한 seal 공유, 원문 보존, 비밀 없는 identity digest, 호출자가 만들 수 있는 보호·복구 증거 | `8c16e70` |
| 승격 출처 | promotion receipt가 dataset, strategy, risk, backtest, scorecard, registry, testnet audit 전체 출처 그래프를 신뢰 발급자에 결속하지 못함 | `6c6387f` |
| 연구·운영 | SPOT STOP-only와 헌장의 충돌, dataset/구간을 무시한 holdout 재사용, process-local trial registry, 임의 비용 벡터, 평문 backup staging | `60cff01` |
| 연구 불변식 | 직접 생성한 holdout receipt의 상태·거래 수 불일치와 호출자가 숨기거나 추가할 수 있는 scorecard 실패 사유 | `c6452a0`, `dbdf82e` |

### 메인 세션의 추가 재검증

메인 세션은 서브에이전트의 제안을 그대로 병합하지 않고 다음 문제를 다시 찾아 수정했다.

- Telegram 감사 identity는 일반 digest가 아니라 버전·도메인이 분리된 keyed HMAC으로 고정했다.
- holdout receipt는 최종 상태, 거래 수, hard-gate 입력과의 동일성을 생성자와 서비스에서 모두
  검증한다.
- scorecard 실패 사유는 호출자 입력을 신뢰하지 않고 측정값에서 결정론적으로 도출한다.
- perpetual TARGET 재생성 수량은 거래소 position 전량이 아니라
  `min(권위 position receipt, 잠근 intent-owned FILL-EXIT 원장)`으로 제한한다.
- TARGET drain 완료 시각 이후의 position receipt만 허용하고, 같은 수량의 활성 STOP을 그 receipt
  이후 `AUTHORITATIVE_READ(WORKING)`으로 다시 확인한 경우에만 다음 revision을 만든다.
- stale·future·다른 계정·심볼·방향 receipt, 불완전 취소, 원장 부재, 비권위 STOP은 receipt를
  소비하지 않고 `DRAINING`을 유지한다.

### 일부 수용하지 않은 지적과 남은 경계

- 같은 TOTP 비밀을 여러 계정에 공유할 때의 계정 간 replay 지적은 현재의 한 사용자·한 계정당
  별도 vault key 조립 범위에는 적용되지 않는다. 다중 계정 키 공유는 지원 범위가 아니며, 향후
  도입한다면 key 단위 전역 replay 저장소와 새 명세 승인이 필요하다.
- `EMERGENCY_FLATTEN`은 비상 종료 작업을 결정론적으로 영속화한 뒤 step-up을 소비하므로 작업
  손실 경로는 닫혔다. 다만 프로세스 완전 재시작 뒤 미리보기 UX를 그대로 복원하는 별도 durable
  preview store는 후속 운영 편의 경계다.
- research/testnet source issuer와 Gate position receipt issuer를 실제 외부 producer에 조립하는
  adapter는 아직 없다. verifier가 없으면 현재 factory는 fail-closed이며 raw hash 우회도 없다.
- 실제 Gate·Telegram testnet adapter와 executor는 계속 `NOT_ASSEMBLED`다.

### 지정 검증 증거

아래 결과는 각 수정에 직접 관련된 지정 테스트만 기록한다. 서로 겹치는 테스트가 있으므로 통과
개수를 합산하지 않는다.

| 커밋 | 지정 범위 | 결과 |
| --- | --- | ---: |
| `93d7341` | persistence/live authority 잠금 원자성 묶음 | 17 passed |
| `131d456` | outbox, 부분체결 보호, target/stop, protection persistence, manual UoW | 141 passed |
| `8c16e70` | Telegram 인증, 권한 행렬, 보호 증거, 복구 증거, live activation | 97 passed |
| `60cff01` | event replay, 연구 protocol/journey, holdout RPC/store, trial registry, worker | 32 passed |
| `31ca0b8` | control/report journey와 Telegram command | 23 passed |
| `c6452a0`, `dbdf82e` | 재현 연구 journey와 holdout store의 최종 묶음 | 13 passed |
| `6c6387f` | promotion authority/gates, testnet journey, durable promotion repository | 83 passed |
| `cc0be90` | position receipt authority/merge와 기존 DRAINING 회귀 1건 | 28 passed |

마지막 position receipt 지정 명령은 다음과 같았다.

```powershell
.\.venv\Scripts\python.exe -m pytest --no-cov -q `
  tests/unit/exchange/gate/test_position_receipt.py `
  tests/unit/persistence/test_position_receipt_merge.py `
  tests/unit/persistence/test_protection_target_persistence.py::test_terminal_stable_old_target_waits_for_position_reconciliation
```

결과는 `28 passed in 0.87s`였다.

### 실행하지 않은 검증

다음 항목은 이번 두 회차에서 실행하지 않았으며 통과로 표현하지 않는다.

- 전체 pytest와 coverage
- Ruff와 mypy
- 실제 PostgreSQL 18, migration 적용과 schema contract
- 새 정적 schema 테스트 `tests/unit/persistence/test_position_receipt_schema.py`
- 실제 compose 기반 research RPC와 worker 권한
- 실제 Gate, Telegram, testnet 주문과 실거래
- 실제 PITR/WAL 복원과 RPO/RTO 측정
- 전체 replay·chaos suite

지정 범위의 event replay와 PITR scaffold 테스트 일부는 실행됐지만, 이를 전체 replay·chaos 또는
실제 복구 검증으로 확대 해석하지 않는다.

### 작업공간과 실거래 상태

- 사용자 소유 수정 파일 `tests/integration/postgres/test_atomic_outbox.py`는 두 회차 내내 stage하거나
  commit하지 않고 그대로 보존했다.
- 비밀키, Telegram bot token과 개인 사용자 식별자를 문서·코드·로그에 추가하지 않았다.
- 실거래는 계속 기본 잠금이다. 검토나 로컬 지정 테스트를 근거로 live를 활성화하지 않았다.

---

## AI-Structured English Review Record

```yaml
review:
  kind: implementation_two_pass_critical_review
  date: 2026-07-29
  timezone: Asia/Seoul
  specification_baseline: 54f79c1
  terminal_code_commit: cc0be90
  rounds_completed: 2
  agents_per_round: 3
  perspectives:
    - crash_consistency_concurrency_reconnect
    - capability_authentication_privacy_evidence
    - specification_research_operations_evidence
  method:
    - independent_parallel_critique
    - main_session_revalidation
    - accept_only_valid_findings
    - implement_with_targeted_regression_evidence
round_1:
  accepted_commits:
    - a4b997b
    - 287185c
    - 0028255
    - 9cb285c
    - 8427ea3
round_2:
  accepted_commits:
    - 93d7341
    - 131d456
    - 8c16e70
    - 60cff01
    - 31ca0b8
    - c6452a0
    - dbdf82e
    - 6c6387f
    - cc0be90
  main_revalidation_additions:
    - domain_separated_versioned_hmac_identity
    - holdout_state_trade_count_and_gate_invariants
    - deterministic_scorecard_failure_derivation
    - min_venue_and_intent_owned_target_cap
    - drain_position_stop_time_order_fence
position_receipt_fence:
  order:
    - old_target_cancel_terminal_reconciliation_complete
    - trusted_position_receipt
    - exact_quantity_active_stop_authoritative_working_read
    - atomic_next_target_revision
  quantity_cap: min_venue_position_and_locked_intent_owned_ledger
  deferred_without_consumption:
    - missing_or_ambiguous_owned_ledger
    - stale_or_future_receipt
    - wrong_environment_account_symbol_side_or_unit
    - incomplete_cancel_or_reconciliation
    - missing_or_non_authoritative_stop
conditional_disposition:
  shared_totp_secret_across_accounts:
    status: not_applicable_to_current_composition
    current_scope: one_account_per_vault_key
    required_if_scope_changes: global_key_scoped_replay_store_and_new_approval
targeted_results:
  totp_atomic_lockout: 17_passed
  protection_replanning: 141_passed
  control_and_safety_authorities: 97_passed
  research_and_recovery: 32_passed
  emergency_flatten_ordering: 23_passed
  holdout_and_scorecard_final_bundle: 13_passed
  promotion_source_graph: 83_passed
  authoritative_position_merge: 28_passed_in_0.87s
not_run:
  - full_pytest_and_coverage
  - ruff
  - mypy
  - real_postgresql_18
  - migration_application_and_schema_contract
  - position_receipt_static_schema_test
  - real_compose_research_rpc
  - real_gate
  - real_telegram
  - real_testnet_orders
  - real_pitr_restore_and_rpo_rto
  - full_replay_and_chaos_suites
workspace_preservation:
  user_dirty_file: tests/integration/postgres/test_atomic_outbox.py
  staged_or_committed_by_review: false
runtime_boundary:
  testnet_adapters: NOT_ASSEMBLED
  external_producer_wiring: NOT_ASSEMBLED
  live_trading: LOCKED
  live_activation_performed: false
```
