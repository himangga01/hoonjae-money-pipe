# 다른 PC 작업 재개 인수인계

**재검토 기준일**: 2026-08-21 KST

**재개 기준 브랜치**: `main`

**원격 저장소**: `https://github.com/himangga01/hoonjae-money-pipe.git`

**문서 갱신 직전 기준점**: `ef90753799fbd49f6d1b8f751db4835b6a41561f`

**최신 기준점 확인 방법**: 새 PC에서 `git rev-parse origin/main` 실행

## 한국어

### 핵심 인계 상태

- 이 문서 재검토 시점에는 로컬·원격의 `main`과 `001-personal-crypto-trading`이 모두
  `ef90753799fbd49f6d1b8f751db4835b6a41561f`를 가리켰다.
- 이번 인수인계 문서 커밋도 두 브랜치에 푸시한다. 다른 PC에서는 `origin/main`의 최신 tip을
  재개 기준으로 사용한다.
- GitHub 원격 기본 브랜치는 현재 `001-personal-crypto-trading`이다. 일반 `git clone` 직후에는
  이 브랜치가 선택될 수 있으므로 반드시 `main`으로 명시적으로 전환한다.
- 제품 기본 애플리케이션은 외부 네트워크·DB·Gate 주문 전송·Telegram이 비활성화된 offline
  TESTNET 전용 조립이다. 실제 testnet adapter는 `NOT_ASSEMBLED`이고 live는 `LOCKED`다.
- 이번 문서 재검토에서는 pytest, coverage, Ruff, mypy, replay, chaos, Markdown lint와 외부
  서비스를 실행하지 않았다.

### 새 PC에서 처음 복제할 때

PowerShell 기준이다.

```powershell
git clone https://github.com/himangga01/hoonjae-money-pipe.git
Set-Location hoonjae-money-pipe
git fetch origin --prune
git switch main
git pull --ff-only origin main
git status --short --branch
git rev-parse HEAD
git rev-parse origin/main
```

마지막 두 SHA가 같아야 원격 `main`의 최신 커밋에서 시작한 것이다. 원격 기본 브랜치가 작업
브랜치이므로 `git switch main`을 생략하지 않는다. 기존 clone을 재사용한다면 먼저
`git status --short --branch`를 확인한다. 로컬 변경이 있으면 덮어쓰거나 강제 초기화하지 말고
작업 소유자와 반영 방법을 먼저 결정한다.

### 문서 읽기 순서

1. `AGENTS.md`: 이 저장소에서 허용된 작업·승인·문서 언어 규칙
2. `.specify/memory/constitution.md`: 거래·위험·회계·승격의 최우선 규칙
3. `specs/001-personal-crypto-trading/spec.md`: 사용자 승인 기능·안전 명세
4. `specs/001-personal-crypto-trading/plan.md`: 구현 구조와 단계별 gate
5. `specs/001-personal-crypto-trading/tasks.md`: 완료·미완료 작업의 권위 목록
6. `docs/status/2026-08-21-project-work-summary-and-remaining-tasks.md`: 전체 구현 이력과 현재 경계
7. `docs/reviews/2026-07-29-implementation-two-pass-critical-review.md`: 구현 비판 검토·수용 기록
8. `specs/001-personal-crypto-trading/quickstart.md`: 검증 명령과 실행/미실행 범위
9. `docs/operations/testnet-runbook.md`, `docs/operations/recovery-runbook.md`: 외부 testnet·복구 절차
10. `docs/evidence/2026-07-12-local-verification.md`: `3ae46f9`에만 귀속되는 과거 검증 기록

### 개발 환경 기준

| 항목 | 기준 |
| --- | --- |
| Python | `.python-version`의 CPython `3.14.3`; 프로젝트 허용 범위 `>=3.14,<3.15` |
| uv | 기록 버전 `0.11.26`; 프로젝트 허용 범위 `>=0.11,<0.12` |
| 의존성 | 커밋된 `uv.lock`; 문서화된 동기화 명령은 `uv sync --locked --all-groups` |
| 운영 DB | PostgreSQL 18; 실제 통합 검증은 아직 `NOT_RUN` |
| Docker/Compose | 배포·격리 검증용이며 기본 로컬 문서 작업에는 불필요 |
| 기본 실행 | offline, TESTNET 표기, 외부 API 비활성, live `LOCKED` |

환경 설치나 검증 명령은 새 PC에서 자동 실행하지 않는다. `AGENTS.md`에 따라 사용자가 명시한 작업과
승인 범위 안에서만 실행하고, 결과가 없는 항목을 통과로 기록하지 않는다.

### 현재 완료·미완료 경계

`tasks.md`의 99개 작업 중 94개가 완료 표시이고, 다음 5개만 미완료다.

| 우선순위 | 작업 | 상태 | 다음 완료 조건 |
| --- | --- | --- | --- |
| P0 | T075 실제 testnet runtime과 외부 evidence producer 조립 | `NOT_ASSEMBLED` | PostgreSQL repository, dispatcher, Gate·Telegram adapter, 수동 서비스와 권위 issuer를 testnet-only process graph로 조립 |
| P1 | T078 PostgreSQL 18 atomic outbox 실증 | `NOT_RUN` | rollback, connection loss, claim takeover, unknown recovery를 실제 PostgreSQL 18에서 실행·기록 |
| P1 | T090 PITR 자동화·복구 훈련 | `SCAFFOLD` + `NOT_RUN` | 실제 WAL replay, WORM/audit 대조, Gate read-only 재조정과 RPO/RTO 측정 |
| P2 | T084 현재 트리 전체 회귀 기준선 | `NOT_RUN` | lock, Ruff, mypy, 전체 pytest/coverage와 replay를 같은 커밋에서 실행·기록 |
| P3 | T099 최종 검증·독립 리뷰·문서 동기화 | `NOT_RUN` | 모든 선행 작업을 닫은 뒤 전체 검증·리뷰·최종 문서 갱신 |

권장 의존 순서는 다음과 같다.

```text
T075 runtime/producer 조립 ─┐
                            ├─> T084 현재 트리 전체 회귀 ─> T099 최종 검증·문서화
T078 PostgreSQL 18 실증 ────┤
                            └─> T090 실제 PITR 복구 훈련 ──┘
```

T075와 T078은 환경을 분리하면 병렬 진행할 수 있다. 실거래 승격에는 이 코드 작업 외에도 실제
Gate·Telegram testnet 30일·30건, execution attestation, 실제 첫 부분체결 보호와 SPOT
stop-market `price="0"`, off-host WORM·PITR, 별도 사용자 승인·일회용 TOTP 증거가 필요하다.

### 현재 PC에만 있는 미커밋 작업

현재 PC에는 다음 사용자 소유 변경이 남아 있으며 이번 문서 커밋에 포함하지 않는다.

```text
tests/integration/postgres/test_atomic_outbox.py
376 insertions, 21 deletions
```

이 변경은 durable pre-send payload/reservation 및 다중-leg Gate outbox 모델에 맞춘 기존 테스트와
다음 PostgreSQL 계약 사례를 포함한다.

- `UNKNOWN_IN_FLIGHT` 만료 뒤 recovery claim fencing과 stale ACK 거부
- adapter 재구성 뒤 persisted payload·reservation 유지
- account lock 아래 초과 reservation의 원자적 거부
- poison 처리 뒤 owner reservation 해제와 재확인
- canonical `payload_ref` 충돌 시 새 행 전체 rollback

이 파일은 테스트를 실행하지 않았으므로 통과·완료 상태가 아니다. 미커밋 작업은 clone, fetch,
pull로 다른 PC에 전달되지 않는다. 정확히 이어가려면 사용자가 별도로 검토·커밋 또는 안전한 patch
전달을 승인해야 한다. 승인 없이 이 파일을 자동 커밋하거나 현재 작업을 완료로 표시하지 않는다.

### 검증 기록 해석

- `docs/evidence/2026-07-12-local-verification.md`의 통과 기록은
  `HISTORICAL_PRE_HARDENING`이며 commit `3ae46f9`에만 적용된다.
- 이후 hardening 커밋의 지정 회귀 결과는 각 커밋과 지정 범위에만 적용된다.
- 현재 원격 `main` 전체에 대한 pytest/coverage, Ruff, mypy, 실제 PostgreSQL 18, 실제
  Gate·Telegram, 실제 PITR 증거는 없다.
- `NOT_RUN`, `NOT_ASSEMBLED`, `SCAFFOLD`, `LOCKED`를 성공·운영 준비 완료로 바꾸어 표현하지 않는다.

### 비밀과 실거래 안전 규칙

- Gate API key/secret, Telegram bot token, 숫자 사용자·chat ID를 저장소, 문서, 명령행, 로그에
  기록하지 않는다.
- 비밀은 저장소 밖의 provider 또는 read-only secret file mount로만 주입한다.
- 출금·wallet 권한을 부여하지 않고 전용 subaccount, sole-writer, IP allowlist 경계를 유지한다.
- 새 PC 복제나 환경 설치는 외부 API 호출, Compose 기동, testnet 주문, 복구 훈련 또는 live unlock
  승인이 아니다.
- 별도 증거·사용자 승인·TOTP가 없으면 live는 계속 `LOCKED`다.

### 새 PC 첫 작업 체크

1. `AGENTS.md`와 헌장을 먼저 읽는다.
2. `HEAD`와 `origin/main` SHA가 같은지 확인한다.
3. `git status --short --branch`로 새 clone이 깨끗한지 확인한다.
4. 상태 문서와 `tasks.md`에서 미완료 5개를 확인한다.
5. 사용자가 지정한 작업만 수행하고, 테스트·외부 서비스가 필요하면 먼저 승인 범위를 확인한다.
6. 현재 PC의 PostgreSQL 테스트 WIP가 필요한 경우 별도 전달 승인을 받는다.

---

## AI-Structured English

```yaml
handoff:
  reviewed_at: 2026-08-21_KST
  continuation_branch: main
  remote_url: https://github.com/himangga01/hoonjae-money-pipe.git
  documentation_parent: ef90753799fbd49f6d1b8f751db4835b6a41561f
  authoritative_tip_query: git_rev_parse_origin_main
git_snapshot_at_review:
  local_main: ef90753799fbd49f6d1b8f751db4835b6a41561f
  local_feature: ef90753799fbd49f6d1b8f751db4835b6a41561f
  origin_main: ef90753799fbd49f6d1b8f751db4835b6a41561f
  origin_feature: ef90753799fbd49f6d1b8f751db4835b6a41561f
  remote_default_branch: 001-personal-crypto-trading
  explicit_switch_to_main_required: true
fresh_clone:
  commands:
    - git_clone_origin
    - git_fetch_origin_prune
    - git_switch_main
    - git_pull_ff_only_origin_main
    - git_status_short_branch
    - compare_HEAD_with_origin_main
runtime:
  python: 3.14.3
  python_range: ">=3.14,<3.15"
  uv_observed: 0.11.26
  uv_range: ">=0.11,<0.12"
  lockfile: uv.lock
  default_application: offline_testnet_only
  external_network: disabled
  testnet_adapter: NOT_ASSEMBLED
  pitr: SCAFFOLD_AND_NOT_RUN
  live: LOCKED
tasks:
  total: 99
  completed: 94
  incomplete:
    - T075_NOT_ASSEMBLED
    - T078_NOT_RUN
    - T084_NOT_RUN
    - T090_SCAFFOLD_AND_NOT_RUN
    - T099_NOT_RUN
workspace_delta:
  path: tests/integration/postgres/test_atomic_outbox.py
  owner: user
  insertions: 376
  deletions: 21
  committed: false
  pushed: false
  tests_run: false
  available_after_clone: false
  transfer_requires_explicit_user_authorization: true
verification:
  historical_baseline:
    commit: 3ae46f9
    status: HISTORICAL_PRE_HARDENING
    applies_to_current_main: false
  current_handoff_turn:
    pytest: NOT_RUN
    coverage: NOT_RUN
    ruff: NOT_RUN
    mypy: NOT_RUN
    replay_and_chaos: NOT_RUN
    markdown_lint: NOT_RUN
    external_services: NOT_RUN
governance:
  instructions: AGENTS.md
  source_of_truth: .specify/memory/constitution.md
  execute_only_user_requested_scope: true
  tests_require_user_approval: true
  secrets_or_private_ids_in_repository: prohibited
  clone_is_not_external_execution_authority: true
  live_must_remain_locked_without_complete_evidence: true
```
