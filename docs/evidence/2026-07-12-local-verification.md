# Hardening 이전 로컬 검증 기록

## 한국어

이 문서는 개인용 Telegram Gate 자동거래 서비스에서 실제로 실행된 로컬 검증과 실행하지 않은
검증을 분리해 기록한다. 파일명은 작업 명세의 지정 경로를 유지하지만, 아래 실행일은
**2026-07-29 KST**다.

이 기록의 상태는 `HISTORICAL_PRE_HARDENING`이며 commit `3ae46f9`에만 고정된다. 이후
hardening이 반영된 현재 작업 트리나 새 commit의 회귀 통과 증거로 재사용할 수 없다.

이 기록은 실거래 승인, 운영 준비 완료, 실제 거래소 연결 성공 또는 수익성 증거가 아니다.

## 실행 환경

| 항목 | 확인값 |
| --- | --- |
| 실행일 | 2026-07-29 KST |
| Python | 3.14.3 |
| uv | 0.11.26 |
| 기본 live 상태 | `LOCKED` |
| 기본 app의 promotion evidence | 주입되지 않음 |
| 기본 app의 외부 send 권한 | 없음 |

## 실행 결과

| 범위 | 상태 | 실제 결과 |
| --- | --- | --- |
| `uv lock --check` | `PASS` | lock drift 없이 성공 |
| `uv sync --locked --all-groups` | `PASS` | 43 packages 동기화 성공 |
| testnet offline config | `PASS` | 종료 코드 0 |
| live offline config | `PASS_FAIL_CLOSED` | evidence·승인·TOTP가 없어 종료 코드 2 |
| VVV signal fixture | `PASS` | 종료 코드 0 |
| ASTR outlier fixture | `PASS_FAIL_CLOSED` | 마지막 `0.32` target을 거부하고 종료 코드 2 |
| signal 지정 테스트 | `PASS` | 32 passed |
| risk 지정 테스트 | `PASS` | 최종 177 passed |
| replay 지정 그룹 | `PASS` | 5 passed |
| Telegram contract suite | `PASS` | 28 passed |
| durable confirmation 단일 테스트 | `PASS` | 1 passed |
| backtest suite | `PASS` | 34 passed |
| research manifest | `PASS` | 종료 코드 0 |
| research replay | `PASS` | 종료 코드 0 |
| incomplete promotion evidence | `PASS_FAIL_CLOSED` | 종료 코드 2, live 잠금 유지 |
| protection target persistence 지정 테스트 | `PASS` | 17 passed |
| execution suite | `PASS` | 480 passed |
| Gate·Telegram contract 합동 suite | `PASS` | 275 passed |
| manual order reconciliation journey | `PASS` | 1 passed in 0.55s |

지정 범위의 부분 pytest는 `pyproject.toml`의 전역 coverage 90% addopts가 부분 실행 결과를
실패로 바꾸지 않도록 실제 실행과 동일하게 `--no-cov`를 사용했다. 전체 검증 단계의
`uv run pytest -q`는 coverage gate를 유지하며 이번 기록에서는 `NOT_RUN`이다.

### Risk 재검증 이력

첫 risk 실행에서는 stale futures terms fixture 때문에 7건이 실패했다. commit `20dcc38`에서 해당
fixture를 현재 futures metadata에 맞게 수정한 후 지정 risk 범위를 다시 실행했고 177 passed를
기록했다. 최초 실패를 숨기거나 수정 전 실행을 성공으로 바꾸지 않는다.

### 연구 재현 출력

manifest/replay 실행에서 기록된 hash는 다음과 같다.

- dataset:
  `sha256:d45458145fe8293c490e1049c1425d288f6598c72760c69df42392c6875eeed3`
- replay input:
  `sha256:8f8f9f8dcb7cee96ef9f09967e1573a8a2b80c963fd487352131218d28045c35`
- replay event:
  `sha256:4178ea79fdaf641185c8f78f6a41b05b272d66b5b7b59781730f38499845bcf3`

### 존재하지 않는 검증 경로 발견과 수정

Quickstart에 기록되어 있던 다음 두 경로는 실제 파일이 없어 명령이 실패했다. 최초 실패를
성공으로 바꾸거나 숨기지 않는다.

| 존재하지 않았던 경로 | 수정한 실제 경로 | 대체 실행 결과 |
| --- | --- | --- |
| `tests/integration/test_telegram_commit_before_offset.py` | `tests/unit/persistence/test_durable_confirmation.py::test_confirm_commits_confirmation_intent_outbox_audit_and_offset_atomically` | 1 passed |
| `tests/integration/test_gate_timeout_reconciliation.py` | `tests/integration/test_manual_order_reconciliation_journey.py` | 1 passed in 0.55s |

두 경로는 Quickstart에서 실제 파일로 교체했고 각 대체 경로의 결과만 위와 같이 기록했다.

## Protection dispatch 검증 경계

로컬 mock/fake 경계에서 검증한 구현 정책은 다음과 같다.

- 신규 SPOT protection generation은 일반 TARGET 주문을 영속화·전송하지 않고 STOP을
  우선한다. 목표가는 preview·보고에만 유지한다.
- 기존 SPOT TARGET은 같은 venue ID를 정확히 취소한 권위 결과를 받은 뒤 `CLOSED`로 닫고
  재생성하지 않는다.
- PERPETUAL TARGET 교체는 revision별 drain, 같은 venue ID의 정확한 취소, `UNKNOWN` 결과
  차단, terminal fill 안정화, 현재 bot-owned 동일 방향 수량 재계산 뒤 재생성 순서다.
- SPOT stop market payload의 `price="0"`은 mock 계약에서만 확인했다. 실제 Gate 테스트넷
  동작은 검증하지 않았다.

## Markdown lint 재검증

- 첫 실행: 24개 파일에서 61 issues를 발견했다.
- 수정: 표 공백 36건을 자동 수정하고, 남은 표 정렬과 강조문 제목 25건을 형식만 수정했다.
- 최종 실행: `markdownlint-cli2` 0.23.2로 24 files, 0 issues를 확인했다.
- 상태: `PASS`

Markdown lint 통과는 전체 pytest, Ruff, mypy 또는 외부 시스템 검증 통과를 뜻하지 않는다.

## 실행하지 않은 검증

| 범위 | 상태 | skip 이유와 승인 경계 |
| --- | --- | --- |
| 실제 PostgreSQL 18 통합 테스트 | `NOT_RUN` | 외부 테스트 DSN과 사용자 실행 승인 없음 |
| 전체 pytest 및 coverage | `NOT_RUN` | 이번 승인 범위에 포함되지 않음 |
| Ruff format/lint | `NOT_RUN` | 이번 승인 범위에 포함되지 않음 |
| mypy | `NOT_RUN` | 이번 승인 범위에 포함되지 않음 |
| 실제 Gate API/testnet | `NOT_RUN` | 외부 자격 증명·IP allowlist·사용자 승인 없음 |
| 실제 Telegram API | `NOT_RUN` | 외부 bot 자격 증명·사용자 승인 없음 |
| 실제 PostgreSQL PITR 복원 | `NOT_RUN` | 승인된 격리 복원 환경과 사용자 승인 없음 |

저장소에 테스트, mock, CI service 정의 또는 복원 스크립트가 존재한다는 사실은 위 외부 검증의
실행 성공 증거가 아니다. 사용자 승인 전에는 이 항목들을 추가 실행하지 않는다.

## 결론

오프라인 CLI의 지정 구성·시그널·위험·replay·연구 경로는 위 표의 범위에서만 검증되었다.
증거가 없는 live 구성과 불완전 승격은 종료 코드 2로 거부되었다. 기본 app은 evidence를
주입하지 않으며 `LOCKED`를 유지하고 외부 주문 send 권한을 갖지 않는다.

protection persistence 17건, execution 480건, Gate·Telegram contract 275건, manual
reconciliation 1건과 replay 5건의 지정 범위 및 Markdown lint 24 files는 통과했다.
실제 PostgreSQL 18, 전체 품질 게이트와 외부 Gate/Telegram/PITR 검증은 `NOT_RUN`이다.
따라서 전체 검증 완료, 실거래 가능 또는 운영 준비 완료를 주장할 수 없다.

---

## AI-Structured English

```yaml
evidence_record:
  status: HISTORICAL_PRE_HARDENING
  bound_commit: 3ae46f9
  applies_to_current_tree: false
  path_date: 2026-07-12
  execution_date: 2026-07-29 KST
  purpose: distinguish_executed_pending_and_not_run_validation
  claims_excluded:
    - live_trading_approval
    - production_readiness
    - real_exchange_connectivity
    - profitability

environment:
  python: 3.14.3
  uv: 0.11.26
  default_live_state: LOCKED
  promotion_evidence_injected_by_default: false
  external_send_authority_in_default_app: false
  partial_pytest_flag: --no-cov
  full_pytest_uses_global_coverage_gate: true

executed:
  dependency:
    uv_lock_check:
      status: PASS
      result: no_lock_drift
    uv_sync_locked_all_groups:
      status: PASS
      packages: 43
  configuration:
    testnet_offline:
      status: PASS
      exit_code: 0
    live_offline_without_evidence:
      status: PASS_FAIL_CLOSED
      exit_code: 2
  signal:
    vvv_fixture:
      status: PASS
      exit_code: 0
    astr_0_32_outlier:
      status: PASS_FAIL_CLOSED
      exit_code: 2
    selected_tests:
      status: PASS
      passed: 32
  risk:
    selected_tests:
      status: PASS
      passed: 177
    first_run:
      failed: 7
      reason: stale_futures_terms_fixture
    correction_commit: 20dcc38
  replay:
    selected_group:
      status: PASS
      passed: 5
  telegram_contract:
    status: PASS
    passed: 28
  durable_confirmation:
    status: PASS
    passed: 1
  backtest:
    status: PASS
    passed: 34
  research:
    verify_manifest:
      status: PASS
      exit_code: 0
    replay:
      status: PASS
      exit_code: 0
    dataset_hash: sha256:d45458145fe8293c490e1049c1425d288f6598c72760c69df42392c6875eeed3
    replay_input_hash: sha256:8f8f9f8dcb7cee96ef9f09967e1573a8a2b80c963fd487352131218d28045c35
    event_hash: sha256:4178ea79fdaf641185c8f78f6a41b05b272d66b5b7b59781730f38499845bcf3
  promotion:
    incomplete_evidence:
      status: PASS_FAIL_CLOSED
      exit_code: 2
      live_locked: true
  protection_target_persistence:
    status: PASS
    passed: 17
  execution_suite:
    status: PASS
    passed: 480
  gate_and_telegram_contract_suite:
    status: PASS
    passed: 275
  manual_order_reconciliation_journey:
    status: PASS
    passed: 1
    duration: 0.55s
  markdown_lint:
    status: PASS
    first_run_issues: 61
    final_files: 24
    final_issues: 0

path_corrections:
  commit_before_offset:
    initial_command_status: FAILED_PATH_NOT_FOUND
    invalid_path: tests/integration/test_telegram_commit_before_offset.py
    replacement: tests/unit/persistence/test_durable_confirmation.py::test_confirm_commits_confirmation_intent_outbox_audit_and_offset_atomically
    replacement_status: PASS
    replacement_result: 1_passed
  timeout_reconciliation:
    initial_command_status: FAILED_PATH_NOT_FOUND
    invalid_path: tests/integration/test_gate_timeout_reconciliation.py
    replacement: tests/integration/test_manual_order_reconciliation_journey.py
    replacement_status: PASS
    replacement_result: 1_passed_in_0.55s

not_run:
  real_postgresql_18:
    reason: no_external_test_dsn_or_user_execution_approval
  full_pytest_and_coverage:
    reason: outside_current_approved_scope
  ruff:
    reason: outside_current_approved_scope
  mypy:
    reason: outside_current_approved_scope
  real_gate:
    reason: no_external_credentials_allowlist_or_user_approval
  real_telegram:
    reason: no_external_bot_credentials_or_user_approval
  real_pitr_restore:
    reason: no_approved_isolated_restore_environment

protection_boundary:
  spot:
    new_target_orders: disabled
    stop_priority: true
    target_prices: preview_and_reporting_only
    legacy_target: exact_cancel_then_closed_without_recreate
    real_testnet_market_stop_price_zero_verified: false
  perpetual_target_replacement:
    sequence:
      - revision_drain
      - exact_venue_id_cancel
      - unknown_result_barrier
      - terminal_fill_stability
      - current_bot_owned_same_direction_quantity_recompute
      - recreate

completion_boundary:
  pending_is_pass: false
  not_run_is_pass: false
  repository_artifact_is_external_execution_evidence: false
  full_validation_complete: false
  live_ready: false
```
