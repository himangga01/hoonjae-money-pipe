# 프로젝트 작업 내역 및 남은 작업 정리

**정리 기준일**: 2026-08-21 KST

**상태 스냅샷 작성 브랜치**: `001-personal-crypto-trading`

**다른 PC 재개 브랜치**: `main`

**제품 코드 기준점**: `aa693a8` (`docs: record two-pass implementation review`)

**이번 갱신 직전 Git 기준점**: `ef90753799fbd49f6d1b8f751db4835b6a41561f`

**상태 원칙**: 구현, 로컬 지정 검증, 외부 운영 검증과 실거래 승격을 서로 다른 상태로 기록한다.

## 한국어

### 한눈에 보는 현재 상태

| 항목 | 현재 상태 |
| --- | --- |
| 기록 기준 | 제품 코드 `aa693a8`; 이번 갱신 직전 문서 배포 `ef90753` |
| 공유 브랜치 | 로컬·원격 `main`과 `001-personal-crypto-trading`이 재검토 시 `ef90753`로 일치 |
| 원격 기본 브랜치 | `001-personal-crypto-trading`; 다른 PC에서는 `main`으로 명시적 전환 필요 |
| 작업 목록 | 99개 중 94개 완료, 5개 미완료 |
| Python 파일 | 제품 코드 117개, 테스트 코드 90개 |
| DB 마이그레이션 | Alembic 6개 (`0001`~`0006`) |
| 기본 애플리케이션 | offline TESTNET 전용, network/DB/Gate send/Telegram 비활성 |
| 실제 testnet adapter | `NOT_ASSEMBLED` |
| PITR | helper와 차단 경계만 있는 `SCAFFOLD` |
| 현재 트리 전체 회귀 | `NOT_RUN` |
| 실거래 | `LOCKED`, 활성화 수행 없음 |

작업 목록 기준 미완료 항목은 정확히 `T075`, `T078`, `T084`, `T090`, `T099`다. 실거래
`LOCKED`는 미완료 결함이 아니라 증거와 사용자 승인이 없을 때 유지해야 하는 정상 안전 상태다.

현재 작업트리에는 사용자 소유 변경
`tests/integration/postgres/test_atomic_outbox.py`가 있다. 이 파일의 변경은 아직 커밋되지 않았으며,
이번 상태 문서의 완료 판정이나 커밋 범위에 포함하지 않는다. 재검토 시 diff는 376 additions,
21 deletions이며 테스트를 실행하지 않았다. 이 미커밋 변경은 clone·fetch·pull로 다른 PC에 전달되지
않는다.

### 다른 PC 인계 상태

- 재개 기준은 최신 `origin/main`이며, [다른 PC 작업 재개 인수인계](../handoff/2026-08-21-other-pc-continuation.md)에
  복제·환경·문서 순서와 안전 경계를 정리했다.
- 원격 기본 브랜치는 현재 `001-personal-crypto-trading`이다. 일반 clone 뒤 `git switch main`과
  `git pull --ff-only origin main`을 명시적으로 수행한다.
- 이 문서의 75개 커밋 이력은 제품 코드 기준점 `aa693a8`까지의 역사적 목록이다. 새 PC의 실제
  시작 커밋은 `git rev-parse origin/main`으로 확인한다.
- 현재 PC의 PostgreSQL 테스트 WIP는 별도 승인된 commit 또는 patch 전달 없이는 새 PC에 없다.
- 이번 인수인계 문서화에서는 테스트·lint·외부 서비스를 실행하지 않았다.

### 지금까지 완료한 작업

| 영역 | 완료한 내용 | 작업/주요 커밋 |
| --- | --- | --- |
| 명세·거버넌스 | Spec Kit 기반 헌장·기능 명세·체크리스트·설계 작성, N=3 병렬 명세 비판 검토 2회, 사용자 승인, 계획·계약·data model·task 분해 | `d26c979`, `54f79c1`, `a1803bb` |
| 프로젝트 기반 | CPython 3.14·uv lock, package/test 구조, Alembic, Compose 격리 경계, Windows/Linux CI·PostgreSQL 18 service·SBOM workflow 정의 | T001~T006, `094ae4a`~`7fbb2e9` |
| 공통 안전 기반 | fail-closed 설정, 비밀키 참조·마스킹, Decimal/UTC 값 객체, logical submission ID, append-only 감사 chain, fenced transactional outbox | T007~T021, `099cffe`, `59cf646`, `931a1dc`, `b4637e4` |
| 수동 시그널·위험 | USDT/KRW block 분리, `/원화` 무영향, `현재가`·가격 사다리·ASTR 이상치 결정론 검증, `MANUAL_V1` 예약·한도·preview·일회용 확인 | T022~T032, `aa2ed05`, `057b784`, `1f59787` |
| 주문 실행·재조정 | intent/leg/order/fill 상태, Gate signing/market/client, timeout 후 blind retry 금지, `UNKNOWN_IN_FLIGHT`, 계정 fence, terminal 안정화, durable confirmation | T033~T038, `f9fd309`~`b45f7a9` |
| 부분체결·보호 주문 | 첫 부분체결 원자적 보호, SPOT STOP-only, legacy SPOT TARGET exact cancel, perpetual TARGET drain/revision, 소유 원장 상한, STOP·TARGET 경쟁·재시작 복구 | `cf14112`, `7e65b7d`, `f175492`, `bd7c584`, `2b4351e`, `9cb285c`, `131d456`, `cc0be90` |
| Telegram·운영 통제 | private user/chat 인증, update/callback dedupe, durable poll offset, 명령 preview/TOTP, cancel/exit/stop/resume, Kill Switch, reconnect/orphan 처리, 상태·성과 보고 | T039~T050, `aaf198f`, `d3859ff`, `054dc46` |
| 재현 가능한 연구 | 불변 manifest, point-in-time dataset, walk-forward·purge/embargo·최종 holdout, event/OHLCV replay, 비용 stress, SCORE_V1·DSR/PBO, append-only trial registry | T051~T064, `d6047b5`, `a4b997b`, `0028255`, `60cff01`, `c6452a0`, `dbdf82e` |
| 승격·자동화·live 권한 | 자동/수동 승격 gate, testnet scheduler, demotion, attestation/epoch, bounded-live candidate, durable approval/TOTP 소비, trusted source graph, `/unlock_live` fail-closed workflow | T065~T074, T093~T098, `d9086c4`, `e445466`, `edac6c9`, `8427ea3`, `6c6387f` |
| 감사·격리·복구·관측 | 10,000회 duplicate/stop replay, 연구 DB/egress 격리, causal audit/WORM port/TTL·archive/export, AUDIT_GAP latch, backup/WAL helper, 장애 경계, 서비스 지연 metric, testnet·복구 runbook | T076~T077, T079~T083, T085~T089, T091~T092, `03d446c`, `5d30049`, `ff831d5`, `eb05834`, `2bccb99`, `600de6b` |
| 교차 검토·보강 | 구현을 crash/race, capability/security, spec/ops/evidence 관점에서 N=3 병렬 검토 2회 수행하고 메인 세션이 타당한 지적을 재검증·반영 | `a4b997b`~`aa693a8` |

### 핵심 안전 보강 결과

- 주문 상태 변경과 outbox 생성은 같은 DB transaction에 묶고, dispatcher는 외부 호출 직전에
  attestation·live·risk epoch와 fencing 권한을 다시 확인한다.
- 불명 주문 결과는 재전송하지 않고 Gate의 주문·체결·parent/child 상태를 먼저 권위적으로
  재조정한다.
- 첫 부분체결부터 STOP 보호를 설치하고, 보호가 불명확하거나 poison된 경우 TARGET 전송을
  허용하지 않는다.
- SPOT 목표가는 preview/report 전용이며 신규 일반 TARGET 매도 주문을 만들지 않는다.
- perpetual TARGET 교체는 old revision 취소·terminal reconciliation 뒤 새 position receipt와
  그 이후의 동일 수량 STOP `AUTHORITATIVE_READ(WORKING)`을 확인해야 한다.
- perpetual TARGET 수량은 `min(권위 venue position, 잠근 intent-owned FILL-EXIT 원장)`으로 제한한다.
- TOTP lockout과 신규 노출 중지는 원자적으로 처리하고, 비상 청산은 durable action을 기록한 뒤
  step-up 권한을 소비한다.
- Telegram 감사 identity는 버전·도메인이 분리된 keyed HMAC을 사용하며 원문·비밀·개인 식별자를
  감사 데이터에 남기지 않는다.
- holdout은 dataset과 정확한 시간 구간에 결속해 일회만 소비하고, scorecard 실패 이유는 입력에서
  결정론적으로 도출한다.
- promotion은 dataset·strategy·RiskPolicy·backtest·scorecard·registry·testnet audit 전체 출처
  graph를 trusted issuer/verifier receipt로 결속한다.

### 검증 증거의 정확한 상태

#### 과거 기준선

`docs/evidence/2026-07-12-local-verification.md`의 실행 결과는 이름과 달리 2026-07-29 KST에
기록됐지만, 상태가 `HISTORICAL_PRE_HARDENING`이고 commit `3ae46f9`에만 귀속된다. 이후 hardening이
적용된 현재 코드의 전체 통과 증거로 재사용할 수 없다.

당시 기록에는 signal 32, risk 177, replay 5, Telegram contract 28, durable confirmation 1,
backtest 34, protection persistence 17, execution 480, Gate·Telegram contract 275,
manual reconciliation 1건의 지정 통과 결과가 있다.

#### hardening별 지정 회귀 기록

| 커밋 | 지정 범위 결과 | 해석 |
| --- | ---: | --- |
| `93d7341` | 17 passed | TOTP lockout·노출 중지 원자성 관련 범위 |
| `131d456` | 141 passed | outbox·부분체결·STOP/TARGET 재계획 관련 범위 |
| `8c16e70` | 97 passed | Telegram 권한·보호/복구 증거·live activation 관련 범위 |
| `60cff01` | 32 passed | 연구 protocol·holdout·trial registry·worker 관련 범위 |
| `31ca0b8` | 23 passed | control/report와 비상 청산 ordering 관련 범위 |
| `c6452a0`, `dbdf82e` | 13 passed | holdout·scorecard 불변식 관련 최종 묶음 |
| `6c6387f` | 83 passed | promotion source graph 관련 범위 |
| `cc0be90` | 28 passed | Gate position receipt와 TARGET DRAINING 관련 범위 |

위 결과도 각 커밋의 지정 테스트 기록이며, 현재 HEAD 전체 회귀 결과를 뜻하지 않는다. 이번 문서
작성 작업에서는 프로젝트 지침에 따라 pytest, coverage, Ruff, mypy, replay, chaos, 외부 서비스와
Markdown lint를 새로 실행하지 않았다.

### 남은 작업

| 우선순위 | 작업 | 현재 상태 | 완료 조건 |
| --- | --- | --- | --- |
| P0 | T075 실제 testnet runtime 조립 | `NOT_ASSEMBLED` | PostgreSQL session/repository, dispatcher, Gate sender/client, Telegram poller/delivery, manual service와 testnet-only secret/IP/subaccount 경계를 실제 process graph로 조립 |
| P0 | 외부 evidence producer 조립 | `NOT_ASSEMBLED` | research/testnet source issuer와 Gate position receipt issuer를 실제 권위 producer에만 두고 promotion/persistence verifier에 주입; raw hash 우회 없이 fail-closed 확인 |
| P1 | T078 PostgreSQL 18 atomic outbox 실증 | `NOT_RUN`, 사용자 작업 파일 존재 | PostgreSQL 18에서 rollback, DB partition·connection loss·claim takeover·unknown recovery를 실행하고 재현 가능한 결과를 기록 |
| P1 | T090 PITR 자동화·복구 훈련 | `SCAFFOLD` + `NOT_RUN` | 실제 WAL replay, tombstone-first, WORM/audit 대조, TTL payload 비복원, Gate read-only 재조정, RPO 5분 이하·RTO 60분 이하 측정 |
| P2 | T084 현재 코드 전체 회귀 기준선 | `NOT_RUN` | `uv lock --check`, Ruff, mypy strict, 전체 pytest/coverage와 replay를 현재 commit에서 실행하고 실패를 해소·기록 |
| P3 | T099 최종 검증·독립 리뷰·문서 동기화 | `NOT_RUN` | 앞 작업 완료 후 full replay/chaos/security/contract, 독립 코드 리뷰를 수행하고 README·quickstart·evidence·tasks를 최종 상태로 갱신 |

권장 실행 순서는 다음과 같다.

```text
T075 runtime/producer 조립 ─┐
                            ├─> T084 현재 트리 전체 회귀 ─> T099 최종 검증·문서화
T078 PostgreSQL 18 실증 ────┤
                            └─> T090 실제 PITR 복구 훈련 ──┘
```

T075와 T078은 환경이 분리되면 병렬 진행할 수 있다. T099는 선행 미완료를 모두 닫은 뒤 마지막으로
수행해야 한다.

### 코드 완료 뒤에도 필요한 외부 승격 증거

아래 항목은 저장소 코드와 mock/contract 테스트만으로 완료할 수 없다.

- 실제 Gate·Telegram testnet 환경에서 최소 30일과 완료 거래 30회 중 더 늦은 시점까지의 자동
  testnet 증거
- 최소 30일과 완료 수동 intent 30건, 현물 매수·매도, 선물 LONG·SHORT, 부분체결,
  cancel/fill 경합, 전량 손절, 재연결·재시작, Kill Switch를 포함한 수동 testnet 증거
- 같은 build·Gate adapter/API contract·DB schema·RiskPolicy·environment·hashed account tuple에
  결속된 execution attestation
- 실제 Gate에서 venue-atomic/position-bound 첫 부분체결 보호와 SPOT stop-market `price="0"`
  동작 증명
- off-host WORM anchor와 실제 PITR 복구 훈련 증거
- 중복 주문, 미해결 불일치, 비밀 노출, 강제청산과 ADL 0건
- bounded exposure에 결속된 별도 사용자 승인과 일회용 TOTP

이 증거가 모두 없으므로 현재 `CANDIDATE`가 표현되더라도 active live가 아니며, live는 계속
`LOCKED`여야 한다.

### 전체 커밋 이력

아래는 이 문서 작성 직전 `HEAD=aa693a8`까지의 75개 커밋을 시간순으로 기록한 것이다.

```text
d26c979  2026-07-10  docs: establish spec-kit trading service design
54f79c1  2026-07-12  docs: harden trading design after two-pass review
a1803bb  2026-07-12  docs: approve and plan trading service
094ae4a  2026-07-12  build: scaffold reproducible trading service
679ed55  2026-07-12  fix: harden research compose startup
d30c8eb  2026-07-12  fix: define research worker command
7fbb2e9  2026-07-12  docs: mark setup bundle complete
099cffe  2026-07-12  feat: add fail-closed promotion security core
e9cc496  2026-07-17  fix: make promotion state transitions atomic
59cf646  2026-07-17  feat: add deterministic domain values and order identity
931a1dc  2026-07-17  feat: add secret-safe audit foundations
b4637e4  2026-07-17  feat: add fenced transactional outbox foundation
aa2ed05  2026-07-17  feat: add deterministic signal grammar
057b784  2026-07-17  feat: enforce manual risk reservations
1f59787  2026-07-17  feat: harden manual trading execution contracts
f0fa8d6  2026-07-28  docs: design trading safety reinforcement
bf2635c  2026-07-29  docs: plan trading safety reinforcement
f9fd309  2026-07-29  feat: add manual execution safety schema
8bfd785  2026-07-29  fix: bind gate contracts to economic quantities
2552ffb  2026-07-29  fix: preserve ambiguous gate submission outcomes
2cd3eaa  2026-07-29  fix: preserve gate fill accounting semantics
b656686  2026-07-29  feat: hold account fence through gate submission
35c14d8  2026-07-29  feat: reconcile acknowledged orders until stable terminal
cf14112  2026-07-29  feat: atomically protect first partial fills
7184bb2  2026-07-29  feat: persist manual confirmation and causal audit
aaf198f  2026-07-29  feat: make manual telegram execution restart safe
8e6776d  2026-07-29  fix: close targeted execution contract gaps
b45f7a9  2026-07-29  test: complete manual execution safety journey
5d30049  2026-07-29  feat: enforce research runtime isolation
ff831d5  2026-07-29  feat: add fail-closed PITR recovery workflow
1a7327f  2026-07-29  feat: measure service-level latency targets
0935d06  2026-07-29  feat: gate live paths on atomic protection evidence
eb05834  2026-07-29  feat: complete causal audit retention lifecycle
03d446c  2026-07-29  test: replay stop-to-zero fencing ten thousand times
2bccb99  2026-07-29  feat: fail closed at database recovery boundaries
600de6b  2026-07-29  docs: add testnet and recovery runbooks
d9086c4  2026-07-29  feat: implement evidence-gated testnet promotion
d6047b5  2026-07-29  feat: implement reproducible research pipeline
d3859ff  2026-07-29  feat: implement durable control and recovery operations
e445466  2026-07-29  feat: bind bounded live candidates to evidence
3e6722e  2026-07-29  test: harden duplicate replay and authorization matrix
67d9fa3  2026-07-29  feat: assemble live-locked offline application
20dcc38  2026-07-29  test: bind risk properties to futures metadata
7af13e3  2026-07-29  test: add deterministic offline quickstart fixtures
ae9692a  2026-07-29  feat: bind telegram live unlock to evidence
054dc46  2026-07-29  test: package telegram contract suite
7e65b7d  2026-07-29  feat: dispatch persisted protection orders safely
908cf18  2026-07-29  feat: harden automated promotion lifecycle
f175492  2026-07-29  feat: dispatch spot stop price orders safely
bd7c584  2026-07-29  feat: cancel persisted target orders exactly
2b4351e  2026-07-29  feat: replace perpetual targets through durable drain
a9db336  2026-07-29  test: enforce stop-only spot protection resize
3ae46f9  2026-07-29  docs: record targeted validation and remaining gates
a541bde  2026-07-29  fix: persist audit gap across monitor restarts
671f026  2026-07-29  fix: replay durable automation lifecycle state
edac6c9  2026-07-29  feat: persist authoritative promotion lifecycle
0354a5b  2026-07-29  fix: require trusted promotion evidence receipts
2a974ae  2026-07-29  fix: latch audit gaps with execution control
9aa0254  2026-07-29  fix: synchronize promotion epochs with send fence
8a10e69  2026-07-29  fix: harden live authority receipt boundaries
a4b997b  2026-07-29  fix: harden research and recovery boundaries
287185c  2026-07-29  fix: make WAL helpers executable
0028255  2026-07-29  feat: consume final holdout durably once
9cb285c  2026-07-29  fix: harden protective execution lifecycle
8427ea3  2026-07-29  feat: persist durable live authority boundaries
93d7341  2026-07-29  fix: atomically pause exposure on step-up lockout
131d456  2026-07-29  fix: harden protection replanning races
8c16e70  2026-07-29  fix: bind control and safety evidence authorities
60cff01  2026-07-29  fix: harden research evidence and recovery boundaries
31ca0b8  2026-07-29  fix: persist emergency flatten before step-up consume
c6452a0  2026-07-29  fix: validate holdout receipt invariants
dbdf82e  2026-07-29  fix: bind research scorecard failures
6c6387f  2026-07-29  fix: seal complete promotion source graph
cc0be90  2026-07-29  fix: rebuild drained targets from position receipts
aa693a8  2026-07-29  docs: record two-pass implementation review
```

### 기준 문서

- `.specify/memory/constitution.md`: 거래·위험·회계·승격의 최우선 규칙
- `specs/001-personal-crypto-trading/spec.md`: 승인된 기능·안전·검증 요구사항
- `specs/001-personal-crypto-trading/plan.md`: 구현 구조와 순차 gate
- `specs/001-personal-crypto-trading/tasks.md`: 99개 작업의 완료·미완료 authoritative index
- `docs/evidence/2026-07-12-local-verification.md`: `3ae46f9` 한정 과거 검증 기록
- `docs/reviews/2026-07-29-implementation-two-pass-critical-review.md`: 구현 2회 비판 검토와 지정 회귀 기록
- `docs/operations/testnet-runbook.md`, `docs/operations/recovery-runbook.md`: 외부 testnet·복구 절차와 미실행 경계

---

## AI-Structured English

```yaml
snapshot:
  as_of: 2026-08-21
  timezone: Asia/Seoul
  branch: 001-personal-crypto-trading
  code_head_before_summary: aa693a8
  commits_before_summary: 75
  commits_after_approved_spec_baseline: 73
  approved_spec_baseline: 54f79c1
  snapshot_only: true
  does_not_assert_destination_worktree_state: true
  tasks:
    total: 99
    completed: 94
    incomplete: 5
  repository_shape:
    source_python_files: 117
    test_python_files: 90
    alembic_migrations: 6
runtime:
  default_application: offline_testnet_only
  network_enabled: false
  database_enabled: false
  gate_send_enabled: false
  telegram_enabled: false
  testnet_runtime_adapters: NOT_ASSEMBLED
  external_evidence_producers: NOT_ASSEMBLED
  pitr: SCAFFOLD
  live: LOCKED
  live_activation_performed: false
completed_domains:
  - specification_governance_approval_and_planning
  - deterministic_values_signal_parser_and_manual_risk
  - secret_safe_audit_and_transactional_outbox
  - gate_contracts_timeout_reconciliation_and_fill_accounting
  - partial_fill_stop_only_spot_and_perpetual_target_drain
  - telegram_auth_control_kill_switch_and_reporting
  - reproducible_research_holdout_score_dsr_pbo_and_trial_registry
  - evidence_gated_promotion_demotion_and_bounded_live_workflow
  - durable_live_authority_and_trusted_source_receipts
  - audit_retention_research_isolation_recovery_scaffold_and_metrics
  - two_rounds_of_three_agent_critical_implementation_review
remaining_tasks:
  T075:
    priority: P0
    status: NOT_ASSEMBLED
    objective: assemble_real_testnet_runtime_and_authoritative_producers
  T078:
    priority: P1
    status: NOT_RUN
    objective: prove_atomic_outbox_on_real_postgresql_18_with_failure_cases
  T084:
    priority: P2
    status: NOT_RUN
    objective: establish_current_tree_full_quality_and_regression_baseline
  T090:
    priority: P1
    status: SCAFFOLD_AND_NOT_RUN
    objective: complete_and_drill_real_pitr_wal_worm_audit_and_reconciliation
  T099:
    priority: P3
    status: NOT_RUN
    objective: final_full_verification_independent_review_and_doc_sync
external_promotion_evidence_required:
  - automated_testnet_at_least_30_days_and_30_completed_trades
  - manual_testnet_at_least_30_days_and_30_completed_intents
  - stable_execution_attestation_tuple
  - venue_atomic_first_fill_protection
  - real_gate_spot_stop_market_price_zero_contract
  - off_host_worm_and_real_restore_drill
  - zero_duplicate_unresolved_secret_liquidation_or_adl_incidents
  - bounded_exposure_user_approval_and_one_time_totp
verification:
  historical_baseline:
    commit: 3ae46f9
    status: HISTORICAL_PRE_HARDENING
    applies_to_current_tree: false
  hardening_targeted_results:
    93d7341: 17_passed
    131d456: 141_passed
    8c16e70: 97_passed
    60cff01: 32_passed
    31ca0b8: 23_passed
    c6452a0_dbdf82e: 13_passed
    6c6387f: 83_passed
    cc0be90: 28_passed
  current_summary_turn:
    pytest: NOT_RUN
    coverage: NOT_RUN
    ruff: NOT_RUN
    mypy: NOT_RUN
    replay_and_chaos: NOT_RUN
    markdown_lint: NOT_RUN
workspace:
  preserved_user_change: tests/integration/postgres/test_atomic_outbox.py
  diff_insertions: 376
  diff_deletions: 21
  included_in_summary_commit: false
  available_after_clone: false
  tests_run_for_change: false
handoff:
  continuation_branch: main
  documentation_parent: ef90753799fbd49f6d1b8f751db4835b6a41561f
  refs_synchronized_at_review:
    - main
    - 001-personal-crypto-trading
    - origin/main
    - origin/001-personal-crypto-trading
  remote_default_branch: 001-personal-crypto-trading
  explicit_switch_to_main_required: true
  authoritative_tip_query: git_rev_parse_origin_main
  document: docs/handoff/2026-08-21-other-pc-continuation.md
governance:
  source_of_truth: .specify/memory/constitution.md
  secrets_or_private_ids_added: false
  live_must_remain_locked: true
```
