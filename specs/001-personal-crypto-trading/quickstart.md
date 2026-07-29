# 검증 Quickstart: 개인용 Telegram Gate 자동거래 서비스

이 문서는 승인된 명세를 로컬·CI·테스트넷에서 검증하는 실행 안내다. 실거래 활성화 안내가 아니며
실제 키·토큰·사용자 ID를 명령행, 파일, 로그에 넣지 않는다.

## Hardening 이전에 기록된 검증 상태

아래 절차 중 실제로 실행된 범위는 2026-07-29 KST의 로컬 검증 기록을 기준으로 한다. 실행하지
않은 항목은 통과로 간주하지 않는다. 표의 통과 개수와 실행 결과는
`HISTORICAL_PRE_HARDENING`이며 commit `3ae46f9`에만 고정된다. 현재 작업 트리나 이후
commit의 회귀 통과 증거가 아니다.

| 구분 | 상태 | 기록된 결과 |
| --- | --- | --- |
| 환경 | `PASS` | Python 3.14.3, uv 0.11.26 |
| lock/check 및 sync | `PASS` | lock 확인과 43 packages 동기화 성공 |
| 오프라인 구성 | `PASS` | testnet 종료 0, 증거 없는 live 종료 2 |
| 시그널 | `PASS` | VVV 종료 0, ASTR `0.32` 이상치 종료 2, 지정 테스트 32 passed |
| 위험 | `PASS` | 177 passed; 첫 실행의 stale futures terms fixture 7건은 `20dcc38`에서 수정 후 재검증 |
| replay 지정 그룹 | `PASS` | 5 passed |
| Telegram contract | `PASS` | 28 passed |
| durable confirmation 단일 테스트 | `PASS` | 대체 경로에서 1 passed |
| backtest·연구·승격 fixture | `PASS` | backtest 34 passed, manifest/replay 종료 0, 불완전 승격 증거 종료 2 |
| protection target persistence | `PASS` | 17 passed |
| execution suite | `PASS` | 480 passed |
| Gate·Telegram contract 합동 suite | `PASS` | 275 passed |
| manual reconciliation | `PASS` | 1 passed in 0.55s |
| Markdown lint | `PASS` | 24 files, 0 issues |
| 실제 PostgreSQL 18·Gate·Telegram·PITR | `NOT_RUN` | 사용자 승인과 외부 자격 증명·환경 필요 |
| 전체 pytest/coverage, Ruff, mypy | `NOT_RUN` | 이번 기록 범위 밖이며 별도 승인 필요 |

상세 결과는 [로컬 검증 기록](../../docs/evidence/2026-07-12-local-verification.md)에 있다.

## 한국어 검증 절차

### 1. 전제 조건

- CPython 3.14
- uv 0.11 계열
- Git
- PostgreSQL 18 통합 테스트용 인스턴스(선택; 없으면 DB 통합 테스트는 실행하지 않고 미검증으로 표시)
- Docker/Compose는 배포 검증에만 필요하며 현재 개발 호스트에는 설치되어 있지 않다.

secret을 사용하는 테스트넷 검증은 저장소 밖의 secret provider/file mount로만 주입한다. 예시는 환경변수
이름만 보여 주며 값은 기록하지 않는다.

실제 상태(2026-07-29 KST): Python 3.14.3과 uv 0.11.26을 확인했다. PostgreSQL 18,
Docker/Compose 및 외부 secret은 준비·사용하지 않았으므로 해당 외부 검증은 `NOT_RUN`이다.

### 2. 의존성 고정과 기본 검사

```powershell
uv lock --check
uv sync --locked --all-groups
uv run ruff format --check .
uv run ruff check .
uv run mypy src
uv run pytest -q
```

예상 결과: lock drift 0, format/lint/type error 0, 테스트 실패 0. PostgreSQL·Docker·실제 테스트넷 자격
증명이 필요한 테스트는 조건이 없으면 명확한 skip reason을 남겨야 하며 통과로 계산하지 않는다.

실제 상태: `uv lock --check`와 locked sync는 성공했으며 sync 대상은 43 packages였다. Ruff,
mypy, 전체 pytest와 coverage는 이번 실행 범위에 승인되지 않아 `NOT_RUN`이다.

### 3. Fail-closed 구성 확인

```powershell
uv run money-pipe validate-config --environment testnet --offline
uv run money-pipe validate-config --environment live --offline
```

예상 결과:

- testnet offline 구성은 Gate 테스트넷 URL, `live_locked=true`, secret 미출력을 보고한다.
- live offline 구성은 promotion evidence와 별도 승인·TOTP가 없으므로 종료 코드 2로 거부된다.
- 운영 URL이 testnet 구성에 들어간 fixture는 시작 전에 거부된다.

실제 상태: testnet offline 명령은 종료 코드 0, live offline 명령은 종료 코드 2였다. 증거를
주입하지 않는 기본 app은 live에 대해 계속 `LOCKED`를 반환하며, `CANDIDATE`가 표시되더라도
활성 상태나 외부 주문 전송 권한을 뜻하지 않는다.

### 4. 자연어 시그널과 위험 preview

```powershell
uv run money-pipe parse-signal --fixture tests/fixtures/signals/vvv.txt --offline
uv run money-pipe parse-signal --fixture tests/fixtures/signals/astr_outlier.txt --offline
uv run pytest --no-cov tests/unit/signals tests/property/test_signal_invariants.py -q
uv run pytest --no-cov tests/unit/risk tests/property/test_risk_invariants.py -q
```

예상 결과:

- VVV fixture는 deterministic parsed structure와 preview 후보를 만든다.
- ASTR fixture는 마지막 `0.32` target의 `PRICE_OUTLIER_V1` 오류로 전체 intent를 거부한다.
- `/원화` block 변화는 주문 field hash에 영향을 주지 않는다.
- SPOT+SHORT, SPOT+leverage, stale quote, 0.5% 불리한 변화와 MANUAL_V1 초과가 모두 fail closed한다.

실제 상태: VVV fixture는 종료 코드 0, ASTR `0.32` 이상치 fixture는 종료 코드 2였다. 지정
signal 테스트는 32 passed였다. 지정 risk 테스트는 최종 177 passed였다. 첫 risk 실행에서는
stale futures terms fixture 때문에 7건이 실패했으며, commit `20dcc38`에서 fixture를 현재
futures metadata에 맞춘 뒤 재검증한 결과만 최종값으로 기록했다.

### 5. 주문 상태·outbox·재조정 재생

```powershell
uv run pytest --no-cov tests/unit/execution tests/property/test_execution_state_machine.py -q
uv run pytest --no-cov tests/unit/persistence/test_protection_target_schema.py tests/unit/persistence/test_protection_target_persistence.py -q
uv run pytest --no-cov tests/replay/test_duplicate_order_replay.py -q
uv run pytest --no-cov tests/replay/test_stop_to_zero_replay.py -q
uv run pytest --no-cov tests/chaos/test_outbox_crash_boundaries.py -q
```

예상 결과:

- 부분체결, cancel/fill 경합, late fill 뒤에도 owned exposure와 protection quantity가 일치한다.
- 10,000회 duplicate/timeout/restart 재생에서 logical submission당 외부 send가 최대 한 번이다.
- intent당 열린 fenced close가 한 개를 넘지 않고, venue 가능 시 손절 잔량은 0이다.
- venue 불가 시 `LATCHED_CRITICAL`과 reconcile/exit 재시도 계획이 유지된다.

실제 상태: execution suite는 480 passed, protection target persistence 지정 테스트는
17 passed, replay 지정 그룹은 5 passed였다.

구현된 protection 경계는 다음과 같다.

- 신규 SPOT 보호는 일반 TARGET을 영속화·전송하지 않고 STOP을 우선한다. 일반 sell limit이
  보유 수량을 예약해 STOP child를 방해할 수 있으므로 목표가는 preview·보고에만 남긴다.
- 기존 SPOT TARGET은 같은 venue ID의 정확한 취소가 권위적으로 확인된 뒤 `CLOSED`로 닫으며
  재생성하지 않는다.
- PERPETUAL TARGET은 revision별 `DRAINING` 전이, 같은 venue ID의 정확한 취소,
  `UNKNOWN` 결과 시 교체 차단, terminal fill 안정화, 현재 bot-owned 동일 방향 수량 재계산
  뒤 재생성 순서를 따른다.
- SPOT stop market payload의 `price="0"`은 mock 계약에 포함되지만 실제 Gate 테스트넷에서
  검증하지 않았다.

### 6. Gate·Telegram 계약 테스트

```powershell
uv run pytest --no-cov tests/contract/gate tests/contract/telegram -q
uv run pytest --no-cov tests/integration/test_manual_order_reconciliation_journey.py -q
uv run pytest --no-cov tests/unit/persistence/test_durable_confirmation.py::test_confirm_commits_confirmation_intent_outbox_audit_and_offset_atomically -q
```

예상 결과:

- Gate 서명 body bytes, client text 길이·문자, reduce-only close mapping이 golden fixture와 일치한다.
- timeout 뒤 같은 주문 POST가 재시도되지 않고 조회·재조정으로 전환된다.
- Telegram update commit 전 offset이 전진하지 않으며 callback은 중복 상태 변경 없이 ACK된다.
- 테스트는 HTTP mock/fake adapter를 사용하며 실제 API 호출을 하지 않는다.

실제 상태: 앞서 실행한 Telegram contract 지정 범위는 28 passed였다. 최신 Gate·Telegram
contract 합동 suite는 275 passed, manual order reconciliation journey는 1 passed in 0.55s,
commit-before-offset을 검증하는 durable confirmation 대체 단일 테스트는 1 passed였다.
모두 mock/fake 경계의 로컬 결과다. 실제 Gate·Telegram 호출은 사용자 승인, 저장소 밖의
자격 증명과 안전한 테스트넷 환경이 없어 `NOT_RUN`이다.

### 7. PostgreSQL 통합 테스트

저장소 밖에서 제공한 테스트 전용 DSN이 있을 때만 실행한다.

```powershell
$env:MONEY_PIPE_TEST_POSTGRES_DSN = '<secret-provider-reference-at-runtime>'
uv run alembic upgrade head
uv run pytest --no-cov -m postgres tests/integration/postgres -q
Remove-Item Env:MONEY_PIPE_TEST_POSTGRES_DSN
```

예상 결과: domain mutation+outbox atomicity, unique constraints, claim fencing, stale worker 거부와 rollback이
PostgreSQL 18에서 통과한다. 실제 DSN 값은 출력·로그·문서에 남기지 않는다.

실제 상태: 테스트 전용 PostgreSQL 18 DSN과 실행 승인이 없어 `NOT_RUN`이다. 저장소의 테스트와
CI service 정의는 실제 PostgreSQL 18 실행 성공 증거로 간주하지 않는다.

### 8. 연구 데이터와 승격 판정

```powershell
uv run pytest --no-cov tests/backtest -q
uv run money-pipe research verify-manifest --fixture tests/fixtures/datasets/golden_manifest.json
uv run money-pipe research replay --fixture tests/fixtures/backtests/golden_run.json
uv run money-pipe promotion evaluate --fixture tests/fixtures/promotion/incomplete_evidence.json
```

예상 결과:

- 같은 dataset/strategy/cost 입력은 같은 event, trade, daily-return, score hash를 만든다.
- 미래 available_at 사용, holdout 재사용, 누락 trial, DSR<0.95 또는 PBO>0.20은 승격을 거부한다.
- 불완전한 evidence fixture는 `live_locked=true`와 missing evidence 목록을 반환한다.

실제 상태: backtest suite는 34 passed였다. manifest와 replay 명령은 모두 종료 코드 0이었다.
기록된 dataset hash는
`sha256:d45458145fe8293c490e1049c1425d288f6598c72760c69df42392c6875eeed3`,
replay input hash는
`sha256:8f8f9f8dcb7cee96ef9f09967e1573a8a2b80c963fd487352131218d28045c35`,
event hash는
`sha256:4178ea79fdaf641185c8f78f6a41b05b272d66b5b7b59781730f38499845bcf3`이다.
불완전 promotion evidence 평가는 예상대로 종료 코드 2였으며 live 잠금을 유지했다.

### 9. 전체 검증 게이트

```powershell
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src
npx --yes markdownlint-cli2@0.23.2
```

CI 산출물에는 테스트 개수·실패/skip 사유, dependency lock hash, schema revision, Gate contract version,
RiskPolicy hash와 build hash를 남긴다. 수익률은 검증 fixture 결과로만 표시하고 성공·실거래 가능으로
과장하지 않는다.

실제 상태: 전체 pytest/coverage, Ruff와 mypy는 `NOT_RUN`이다. 전체 Markdown lint는 첫
실행에서 61건을 발견해 형식만 수정한 뒤 다시 실행했고, 최종 24 files, 0 issues로 통과했다.
따라서 Markdown 문서 게이트만 통과했으며 전체 검증 게이트 통과를 주장하지 않는다.

### 10. 테스트넷과 실거래 경계

실제 Gate/Telegram testnet 검증은 별도 자격 증명과 IP allowlist가 준비된 경우에만 수행한다.
최소 30일·30건 증거가 쌓이기 전까지 결과는 테스트넷 실행 증거가 아니다. 실거래는 이 quickstart의
어떤 명령으로도 열리지 않으며, 별도 promotion evidence·사용자 승인·TOTP가 필요하다.

실제 상태: 실제 Gate/Telegram 테스트넷과 PITR 복원은 `NOT_RUN`이다. testnet executor adapter는
`NOT_ASSEMBLED`이고 독립 compose의 비활성 profile 뒤에 있다. PITR 스크립트는 checksum·WAL
helper·목표 시각·`recovery.signal` 준비까지만 `SCAFFOLD`다. 기본 app에는 외부 send 권한이 없고
현재 live 상태는 `LOCKED`다. 특히 SPOT stop market의 `price="0"` payload는 실제 Gate
테스트넷에서 동작을 확인하지 않았다.

---

## AI-Structured English Validation Guide

```yaml
prerequisites:
  python_required: "3.14"
  python_observed: "3.14.3"
  uv_required: "0.11.x"
  uv_observed: "0.11.26"
  optional_postgresql: "18"
  local_docker_available: false
baseline_commands:
  - uv lock --check
  - uv sync --locked --all-groups
  - uv run ruff format --check .
  - uv run ruff check .
  - uv run mypy src
  - uv run pytest -q
validation_layers:
  offline_config:
    testnet: pass_with_live_lock
    live_without_evidence: reject_exit_2
  signal:
    golden: [VVV_accept, ASTR_outlier_reject, KRW_zero_influence]
  execution:
    required: [duplicate, partial_fill, cancel_fill_race, reconnect, restart, stop_to_zero, kill_switch]
    replay_count: 10000
  external_contracts:
    network: mocked
    real_api_calls: prohibited
  postgres:
    conditional: external_test_dsn_required
    skipped_is_not_passed: true
  research:
    deterministic_hashes: required
    leakage_and_missing_trial: reject
  promotion:
    live_default: locked
    quickstart_can_unlock_live: false
recorded_validation:
  status: HISTORICAL_PRE_HARDENING
  bound_commit: 3ae46f9
  applies_to_current_tree: false
  date: 2026-07-29 KST
  pass:
    dependency:
      lock_check: true
      sync: true
      packages: 43
    offline_config:
      testnet_exit: 0
      live_exit: 2
    signal:
      vvv_exit: 0
      astr_outlier_exit: 2
      tests_passed: 32
    risk:
      tests_passed: 177
      initial_failure_count: 7
      initial_failure_reason: stale_futures_terms_fixture
      correction_commit: 20dcc38
    replay:
      selected_tests_passed: 5
    protection_target_persistence:
      tests_passed: 17
    execution:
      tests_passed: 480
    telegram_contract:
      tests_passed: 28
    gate_and_telegram_contract:
      tests_passed: 275
    manual_order_reconciliation:
      tests_passed: 1
      duration: 0.55s
    durable_confirmation:
      tests_passed: 1
    backtest:
      tests_passed: 34
    research:
      manifest_exit: 0
      replay_exit: 0
      dataset_hash: sha256:d45458145fe8293c490e1049c1425d288f6598c72760c69df42392c6875eeed3
      replay_input_hash: sha256:8f8f9f8dcb7cee96ef9f09967e1573a8a2b80c963fd487352131218d28045c35
      event_hash: sha256:4178ea79fdaf641185c8f78f6a41b05b272d66b5b7b59781730f38499845bcf3
    promotion:
      incomplete_evidence_exit: 2
      live_locked: true
    markdown_lint:
      files: 24
      issues: 0
  corrected_paths:
    commit_before_offset:
      invalid: tests/integration/test_telegram_commit_before_offset.py
      replacement: tests/unit/persistence/test_durable_confirmation.py::test_confirm_commits_confirmation_intent_outbox_audit_and_offset_atomically
      replacement_result: 1_passed_in_0.55s
    timeout_reconciliation:
      invalid: tests/integration/test_gate_timeout_reconciliation.py
      replacement: tests/integration/test_manual_order_reconciliation_journey.py
      replacement_result: 1_passed_in_0.55s
  not_run:
    - real_postgresql_18
    - full_pytest_and_coverage
    - ruff
    - mypy
    - real_gate
    - real_telegram
    - real_pitr_restore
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
live_boundary:
  default_app_state: LOCKED
  candidate_is_active: false
  evidence_injected_by_default: false
  external_send_authority: false
secret_policy:
  repository: prohibited
  command_output: prohibited
  logs: prohibited
```
