# 검증 Quickstart: 개인용 Telegram Gate 자동거래 서비스

이 문서는 승인된 명세를 로컬·CI·테스트넷에서 검증하는 실행 안내다. 실거래 활성화 안내가 아니며
실제 키·토큰·사용자 ID를 명령행, 파일, 로그에 넣지 않는다.

## 한국어 검증 절차

### 1. 전제 조건

- CPython 3.14
- uv 0.11 계열
- Git
- PostgreSQL 18 통합 테스트용 인스턴스(선택; 없으면 DB 통합 테스트는 실행하지 않고 미검증으로 표시)
- Docker/Compose는 배포 검증에만 필요하며 현재 개발 호스트에는 설치되어 있지 않다.

secret을 사용하는 테스트넷 검증은 저장소 밖의 secret provider/file mount로만 주입한다. 예시는 환경변수
이름만 보여 주며 값은 기록하지 않는다.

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

### 3. Fail-closed 구성 확인

```powershell
uv run money-pipe validate-config --environment testnet --offline
uv run money-pipe validate-config --environment live --offline
```

예상 결과:

- testnet offline 구성은 Gate 테스트넷 URL, `live_locked=true`, secret 미출력을 보고한다.
- live offline 구성은 promotion evidence와 별도 승인·TOTP가 없으므로 종료 코드 2로 거부된다.
- 운영 URL이 testnet 구성에 들어간 fixture는 시작 전에 거부된다.

### 4. 자연어 시그널과 위험 preview

```powershell
uv run money-pipe parse-signal --fixture tests/fixtures/signals/vvv.txt --offline
uv run money-pipe parse-signal --fixture tests/fixtures/signals/astr_outlier.txt --offline
uv run pytest tests/unit/signals tests/property/test_signal_invariants.py -q
uv run pytest tests/unit/risk tests/property/test_risk_invariants.py -q
```

예상 결과:

- VVV fixture는 deterministic parsed structure와 preview 후보를 만든다.
- ASTR fixture는 마지막 `0.32` target의 `PRICE_OUTLIER_V1` 오류로 전체 intent를 거부한다.
- `/원화` block 변화는 주문 field hash에 영향을 주지 않는다.
- SPOT+SHORT, SPOT+leverage, stale quote, 0.5% 불리한 변화와 MANUAL_V1 초과가 모두 fail closed한다.

### 5. 주문 상태·outbox·재조정 재생

```powershell
uv run pytest tests/unit/execution tests/property/test_execution_state_machine.py -q
uv run pytest tests/replay/test_duplicate_order_replay.py -q
uv run pytest tests/replay/test_stop_to_zero_replay.py -q
uv run pytest tests/chaos/test_outbox_crash_boundaries.py -q
```

예상 결과:

- 부분체결, cancel/fill 경합, late fill 뒤에도 owned exposure와 protection quantity가 일치한다.
- 10,000회 duplicate/timeout/restart 재생에서 logical submission당 외부 send가 최대 한 번이다.
- intent당 열린 fenced close가 한 개를 넘지 않고, venue 가능 시 손절 잔량은 0이다.
- venue 불가 시 `LATCHED_CRITICAL`과 reconcile/exit 재시도 계획이 유지된다.

### 6. Gate·Telegram 계약 테스트

```powershell
uv run pytest tests/contract/gate tests/contract/telegram -q
uv run pytest tests/integration/test_gate_timeout_reconciliation.py -q
uv run pytest tests/integration/test_telegram_commit_before_offset.py -q
```

예상 결과:

- Gate 서명 body bytes, client text 길이·문자, reduce-only close mapping이 golden fixture와 일치한다.
- timeout 뒤 같은 주문 POST가 재시도되지 않고 조회·재조정으로 전환된다.
- Telegram update commit 전 offset이 전진하지 않으며 callback은 중복 상태 변경 없이 ACK된다.
- 테스트는 HTTP mock/fake adapter를 사용하며 실제 API 호출을 하지 않는다.

### 7. PostgreSQL 통합 테스트

저장소 밖에서 제공한 테스트 전용 DSN이 있을 때만 실행한다.

```powershell
$env:MONEY_PIPE_TEST_POSTGRES_DSN = '<secret-provider-reference-at-runtime>'
uv run alembic upgrade head
uv run pytest -m postgres tests/integration/postgres -q
Remove-Item Env:MONEY_PIPE_TEST_POSTGRES_DSN
```

예상 결과: domain mutation+outbox atomicity, unique constraints, claim fencing, stale worker 거부와 rollback이
PostgreSQL 18에서 통과한다. 실제 DSN 값은 출력·로그·문서에 남기지 않는다.

### 8. 연구 데이터와 승격 판정

```powershell
uv run pytest tests/backtest -q
uv run money-pipe research verify-manifest --fixture tests/fixtures/datasets/golden_manifest.json
uv run money-pipe research replay --fixture tests/fixtures/backtests/golden_run.json
uv run money-pipe promotion evaluate --fixture tests/fixtures/promotion/incomplete_evidence.json
```

예상 결과:

- 같은 dataset/strategy/cost 입력은 같은 event, trade, daily-return, score hash를 만든다.
- 미래 available_at 사용, holdout 재사용, 누락 trial, DSR<0.95 또는 PBO>0.20은 승격을 거부한다.
- 불완전한 evidence fixture는 `live_locked=true`와 missing evidence 목록을 반환한다.

### 9. 전체 검증 게이트

```powershell
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src
npx --no-install markdownlint-cli2 README.md AGENTS.md .specify/memory/constitution.md 'specs/**/*.md' 'docs/**/*.md'
```

CI 산출물에는 테스트 개수·실패/skip 사유, dependency lock hash, schema revision, Gate contract version,
RiskPolicy hash와 build hash를 남긴다. 수익률은 검증 fixture 결과로만 표시하고 성공·실거래 가능으로
과장하지 않는다.

### 10. 테스트넷과 실거래 경계

실제 Gate/Telegram testnet 검증은 별도 자격 증명과 IP allowlist가 준비된 경우에만 수행한다.
최소 30일·30건 증거가 쌓이기 전까지 결과는 테스트넷 실행 증거가 아니다. 실거래는 이 quickstart의
어떤 명령으로도 열리지 않으며, 별도 promotion evidence·사용자 승인·TOTP가 필요하다.

---

## AI-Structured English Validation Guide

```yaml
prerequisites:
  python: "3.14"
  uv: "0.11.x"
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
secret_policy:
  repository: prohibited
  command_output: prohibited
  logs: prohibited
```
