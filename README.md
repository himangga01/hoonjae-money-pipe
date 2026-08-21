# Hoonjae Money Pipe

## 한국어

Gate의 USDT 현물과 무기한 선물을 Telegram에서 통제하기 위한 개인용 Python 자동거래
서비스다. 현재 명세·설계·주요 구현 산출물과 오프라인 검증 CLI를 제공한다. 실제 Gate·Telegram
testnet adapter는 아직 조립되지 않았고 executor는 `adapter-not-assembled` profile로 기본
비활성화되어 있다.

실거래는 기본 잠금이다. 현재 조립된 기본 애플리케이션은 promotion evidence, 사용자 승인과
TOTP를 주입하지 않으며 `LOCKED` 또는 비활성 `CANDIDATE` 상태까지만 표현한다. `CANDIDATE`는
실거래 활성 상태가 아니다. 기본 애플리케이션에는 Gate로 주문을 보내는 외부 send 권한이나
실거래 자격 증명이 없다.

### 설치

요구 환경은 CPython 3.14와 uv 0.11 계열이다.

```powershell
uv lock --check
uv sync --locked --all-groups
```

API 키, 비밀키, Telegram 봇 토큰과 사용자 식별자를 저장소·명령행·로그에 기록하지 않는다.

### 오프라인 명령

```powershell
uv run money-pipe validate-config --environment testnet --offline
uv run money-pipe validate-config --environment live --offline
uv run money-pipe parse-signal --fixture tests/fixtures/signals/vvv.txt --offline
uv run money-pipe parse-signal --fixture tests/fixtures/signals/astr_outlier.txt --offline
uv run money-pipe research verify-manifest --fixture tests/fixtures/datasets/golden_manifest.json
uv run money-pipe research replay --fixture tests/fixtures/backtests/golden_run.json
uv run money-pipe promotion evaluate --fixture tests/fixtures/promotion/incomplete_evidence.json
```

정상적인 fail-closed 결과에서 TESTNET 오프라인 구성과 VVV fixture는 종료 코드 0, 증거 없는
live 구성과 ASTR `0.32` 이상치 및 불완전한 승격 증거는 종료 코드 2를 반환한다. 이 명령들은
실제 Gate 주문을 전송하거나 실거래 잠금을 해제하지 않는다.

### 과거 검증 기록과 현재 경계

아래 통과 개수와 실행 결과의 상태는 `HISTORICAL_PRE_HARDENING`이며 commit `3ae46f9`에
고정된다. 이후 hardening이 반영된 현재 작업 트리나 새 commit의 회귀 통과 증거로 재사용하지
않는다. `NOT_RUN` 외부 경계는 계속 `NOT_RUN`이다.

- 2026-07-29 KST 로컬 검증에서 lock/sync, 구성·시그널·위험·replay·연구의 지정 범위가
  실행되었다.
- protection target persistence 17건, execution 480건, Gate·Telegram contract 275건,
  manual reconciliation 1건과 replay 지정 그룹 5건이 통과했다. 앞서 실행한 Telegram contract
  지정 범위 28건과 durable confirmation 단일 테스트도 통과했다.
- 신규 SPOT 보호는 일반 TARGET 주문으로 보유 수량을 예약하지 않고 STOP을 우선한다. 목표가는
  preview·보고용으로 유지하며, 기존 SPOT TARGET은 같은 venue ID를 정확히 취소한 뒤
  `CLOSED`로 닫는다.
- PERPETUAL TARGET 교체는 revision별 drain, 같은 venue ID의 정확한 취소, `UNKNOWN` 차단,
  terminal fill 안정화와 현재 bot-owned 수량 재계산 뒤 재생성 순서를 따른다.
- 실제 PostgreSQL 18, 전체 pytest/coverage, Ruff, mypy, 실제 Gate/Telegram, 실제 PITR 복원은
  `NOT_RUN`이다. PITR 스크립트는 준비 `SCAFFOLD`일 뿐이며 실제 Gate 테스트넷에서 SPOT stop
  market payload의 `price="0"` 동작도 검증하지 않았다.
- 과거 기준선 `3ae46f9`에서 전체 Markdown lint를 재실행해 24개 파일, 0 issues로 통과했다.
  이후 문서와 현재 원격 `main`의 Markdown lint는 다시 실행하지 않았으므로 T099 범위의
  `NOT_RUN` 상태다.
- 실행되지 않은 항목을 통과나 운영 준비 완료로 표현하지 않는다.

### 다른 PC에서 이어가기

[다른 PC 작업 재개 인수인계](docs/handoff/2026-08-21-other-pc-continuation.md)에 복제·브랜치 전환,
도구 버전, 문서 읽기 순서, 미완료 작업과 로컬 전용 WIP 경계를 정리했다. 원격 기본 브랜치는 현재
`001-personal-crypto-trading`이므로, 새 PC에서는 최신 원격 상태를 받은 뒤 `main`으로 명시적으로
전환한다. 실거래 잠금과 비밀 정책은 PC가 바뀌어도 그대로 적용된다.

### 현재 문서

- [다른 PC 작업 재개 인수인계](docs/handoff/2026-08-21-other-pc-continuation.md)
- [프로젝트 작업 내역 및 남은 작업](docs/status/2026-08-21-project-work-summary-and-remaining-tasks.md)
- [프로젝트 헌장](.specify/memory/constitution.md)
- [기능 명세](specs/001-personal-crypto-trading/spec.md)
- [구현 계획](specs/001-personal-crypto-trading/plan.md)
- [작업 목록](specs/001-personal-crypto-trading/tasks.md)
- [검증 Quickstart](specs/001-personal-crypto-trading/quickstart.md)
- [로컬 검증 기록](docs/evidence/2026-07-12-local-verification.md)
- [요구사항 품질 체크리스트](specs/001-personal-crypto-trading/checklists/requirements.md)
- [상세 설계](docs/superpowers/specs/2026-07-10-personal-crypto-trading-design.md)
- [명세 2회 비판 검토 및 수용 기록](docs/reviews/2026-07-12-two-pass-critical-review.md)
- [구현 2회 병렬 비판 검토 및 수용 기록](docs/reviews/2026-07-29-implementation-two-pass-critical-review.md)
- [사용자 명시 승인 기록](docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md)

자세한 실행·skip 기준과 검증 결과는 Quickstart와 로컬 검증 기록을 함께 확인한다.

---

## AI-Structured English

```yaml
project: hoonjae-money-pipe
status: implementation_present_targeted_validation_recorded
runtime:
  offline_cli: implemented
  service_assembly: offline_only
  testnet_adapter: NOT_ASSEMBLED
  testnet_executor_profile: adapter-not-assembled
  external_send_authority_in_default_app: false
live_trading:
  default: LOCKED
  representable_non_active_state: CANDIDATE
  candidate_is_active: false
  unlock_without_evidence_approval_totp: prohibited
  credentials_in_repository: prohibited
validation:
  record_status: HISTORICAL_PRE_HARDENING
  bound_commit: 3ae46f9
  applies_to_current_tree: false
  executed_at: 2026-07-29 KST
  completed_scopes:
    - dependency_lock_and_sync
    - offline_config
    - signal
    - risk
    - selected_replay
    - deterministic_research
    - telegram_contract
    - durable_confirmation_atomicity
    - backtest
    - protection_target_persistence
    - execution_suite
    - gate_and_telegram_contract_suite
    - manual_order_reconciliation
    - markdown_lint_at_bound_commit
  recorded_results:
    protection_target_persistence_passed: 17
    execution_passed: 480
    gate_and_telegram_contract_passed: 275
    manual_order_reconciliation_passed: 1
    manual_order_reconciliation_duration: 0.55s
    selected_replay_passed: 5
  not_run:
    - real_postgresql_18
    - full_pytest_and_coverage
    - ruff
    - mypy
    - real_gate
    - real_telegram
    - real_pitr_restore
pitr:
  script_status: SCAFFOLD
  real_restore_status: NOT_RUN
protection_dispatch:
  spot_new_target_orders: disabled
  spot_priority: STOP
  spot_target_prices: preview_and_reporting_only
  legacy_spot_target: exact_cancel_then_closed
  perpetual_replacement:
    - revision_drain
    - exact_venue_id_cancel
    - unknown_result_barrier
    - terminal_fill_stability
    - current_bot_owned_quantity_recompute
    - recreate
  real_testnet_spot_stop_price_zero_verified: false
workflow: [constitution, specification, approval, plan, tasks, implementation, verification]
primary_docs:
  other_pc_handoff: docs/handoff/2026-08-21-other-pc-continuation.md
  project_status: docs/status/2026-08-21-project-work-summary-and-remaining-tasks.md
  constitution: .specify/memory/constitution.md
  specification: specs/001-personal-crypto-trading/spec.md
  plan: specs/001-personal-crypto-trading/plan.md
  tasks: specs/001-personal-crypto-trading/tasks.md
  quickstart: specs/001-personal-crypto-trading/quickstart.md
  local_evidence: docs/evidence/2026-07-12-local-verification.md
  requirements_checklist: specs/001-personal-crypto-trading/checklists/requirements.md
  design: docs/superpowers/specs/2026-07-10-personal-crypto-trading-design.md
  specification_critical_review: docs/reviews/2026-07-12-two-pass-critical-review.md
  implementation_critical_review: docs/reviews/2026-07-29-implementation-two-pass-critical-review.md
  approval_record: docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md
```
