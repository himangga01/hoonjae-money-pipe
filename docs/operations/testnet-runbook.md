# 테스트넷 운영 Runbook

이 문서는 개인용 Telegram·Gate 테스트넷 서비스를 안전하게 시작하고 관찰하고 종료하는 절차다.
실거래 활성화 절차가 아니며, 이 문서의 어떤 명령도 live 잠금을 해제하지 않는다.

## 1. 적용 범위와 원칙

- 대상은 Gate USDT 현물·무기한 선물 테스트넷과 단일 private Telegram 사용자다.
- 서비스 시작 전과 종료 후 `live_state=LOCKED`를 확인한다.
- API 키, 비밀키, Telegram bot token, 숫자 사용자·채팅 ID 값은 저장소·명령행·로그에 쓰지 않는다.
- secret은 저장소 밖 provider 또는 읽기 전용 file mount로만 주입한다.
- 출금·지갑 권한이 있는 Gate 키, IP allowlist가 없는 키, 전용 subaccount가 아닌 키는 거부한다.
- 실제 테스트넷 검증은 최소 30일·30건을 충족하기 전까지 승격 증거로 표현하지 않는다.

## 2. 시작 전 체크리스트

1. 현재 branch와 build hash를 기록한다.
2. `uv.lock`, schema revision, RiskPolicy hash, Gate adapter hash를 기록한다.
3. 테스트넷 전용 Gate 자격 증명과 Telegram 자격 증명의 provider reference만 확인한다.
4. 전용 subaccount, sole-writer, IP allowlist, 출금·지갑 권한 없음이 증명됐는지 확인한다.
5. PostgreSQL 18 health와 디스크 여유 공간, WAL archive 상태를 확인한다.
6. WORM audit anchor와 tombstone catalog head가 로컬 head와 일치하는지 확인한다.
7. 미해결 `AUDIT_GAP`, orphan order/position, unknown-in-flight 주문이 0건인지 확인한다.
8. `live_state=LOCKED`, environment가 `TESTNET`인지 다시 확인한다.

하나라도 충족하지 않으면 시작하지 않고 stable reason code와 hash reference만 감사에 남긴다.

## 3. 로컬 사전 검증

아래 명령은 secret 없이 실행한다.

```powershell
uv lock --check
uv run money-pipe validate-config --environment testnet --offline
uv run money-pipe parse-signal --fixture tests/fixtures/signals/vvv.txt --offline
```

예상 결과는 testnet endpoint, `live_locked=true`, secret 미출력, VVV의 결정론적 parse·preview다.
ASTR `0.32` 이상치와 `/원화` 영향 입력도 quickstart 절차로 별도 확인한다.

## 4. 서비스 시작

현재 `deploy/compose.testnet.yaml`은 기본 오프라인 stack과 병합하지 않는 독립 경계 정의다.
PostgreSQL testnet 컨테이너만 조립되어 있으며, `testnet-executor`는 실제 Gate·Telegram adapter가
애플리케이션에 조립되지 않았으므로 `adapter-not-assembled` profile 뒤에서 기본 비활성화된다.
따라서 아래 명령은 compose 해석과 빈 testnet DB 시작까지만 허용하며 거래 서비스를 시작했다는
증거가 아니다. secret provider가 준비된 운영 셸에서만 실행하고 값을 `Set-Item Env:` 또는
history에 직접 쓰지 않는다.

```powershell
docker compose -p money-pipe-testnet -f deploy/compose.testnet.yaml config
docker compose -p money-pipe-testnet -f deploy/compose.testnet.yaml up -d postgres-testnet
```

현재 adapter 조립 상태는 `NOT_ASSEMBLED`이고 실제 Gate/Telegram 테스트넷 실행은 `NOT_RUN`이다.
향후 별도 구현·승인 후 executor를 조립할 때 다음 조건을 확인해야 한다.

- Telegram은 webhook 없이 outbound-only long polling을 사용한다.
- update watermark는 durable commit 뒤에만 전진한다.
- Gate 쓰기 dispatcher는 하나의 fenced owner만 가진다.
- unknown-in-flight 주문은 POST 재시도 대신 read reconciliation으로 들어간다.
- 계정·주문·포지션 authoritative snapshot이 일치하기 전 신규 위험 주문은 차단된다.
- 실제 live endpoint와 live credential scope가 선택되지 않았다.

## 5. 수동 시그널 검증 절차

1. 허용된 숫자 user ID와 private chat에서 시그널을 보낸다.
2. parser가 symbol, direction, market 후보, leverage, entries, targets, stop을 추출했는지 확인한다.
3. preview에서 시장, 총 USDT, 계획 손실, fee·slippage·funding, 한도 사용량과 잔여량을 확인한다.
4. confirmation nonce가 preview·authority epoch·account snapshot·RiskPolicy epoch에 결속됐는지 확인한다.
5. 확인 후 outbox commit이 먼저이고 Gate send가 나중인지 확인한다.
6. 첫 부분체결부터 target allocation과 protection quantity가 authoritative owned quantity와 일치하는지 확인한다.
7. timeout·restart 때 동일 logical submission의 추가 POST가 없고 read reconciliation만 수행되는지 확인한다.
8. 종료 보고에서 venue/economic quantity, fee currency, rebate, realized/unrealized PnL을 구분한다.

계획 손실과 테스트넷 수익은 보장된 결과로 표현하지 않는다.

## 6. 상태 관찰

운영 화면이나 로그 대신 secret-safe 상태·감사 보고만 사용한다.

- balance, bot-owned order, position, protection generation, exit attempt
- outbox pending/unknown/poison과 reconciliation watermark
- daily loss, drawdown, data age, clock skew, liquidation/ADL 상태
- Telegram delivery latency와 `DELAYED` 표시
- audit chain head, tombstone catalog head, 최근 WORM confirmation

사용자 ID, chat ID, 원문, token, API header/body, 서명 재료는 출력하지 않는다.

## 7. 장애별 즉시 조치

### Gate timeout 또는 연결 단절

1. 같은 logical submission의 POST를 다시 보내지 않는다.
2. outbox를 `UNKNOWN_IN_FLIGHT`로 유지한다.
3. client text와 Gate order ID로 read reconciliation을 반복한다.
4. 열린 주문·체결·잔고·포지션이 안정된 terminal snapshot이 될 때까지 신규 위험을 차단한다.

### PostgreSQL 장애 또는 저장공간 고갈

1. 신규 위험과 dispatcher 쓰기를 중지한다.
2. 이미 venue에 있는 보호 주문은 취소하지 않는다.
3. DB가 복구될 때까지 외부 상태를 추측해 ACK하거나 새 주문을 만들지 않는다.
4. 복구 후 audit 검증과 Gate authoritative reconciliation을 먼저 수행한다.

### Telegram 장애

1. 거래 엔진의 기존 보호·재조정은 유지한다.
2. 새 사용자 명령은 수락하지 않는다.
3. 알림은 durable 순서대로 재전송하고 poison 항목은 별도 보고한다.
4. 오래된 callback·TOTP는 복구 후에도 거부한다.

### Kill Switch

1. bot-owned이면서 exposure-increasing인 미체결 entry만 취소한다.
2. target, stop, reconciliation은 유지한다.
3. stop failure, reverse exposure, account compromise 또는 명시 사용자 명령일 때만 정책에 따라 flatten한다.
4. 원인이 해소되고 authoritative reconciliation과 새 사용자 승인이 끝날 때까지 latch를 유지한다.

## 8. 정상 종료

1. 신규 입력을 pause한다.
2. pending/unknown outbox와 열린 주문을 authoritative read로 재조정한다.
3. 보호 주문과 잔여 owned exposure를 보고한다.
4. audit head와 tombstone catalog를 WORM에 확정한다.
5. worker를 종료하고 PostgreSQL은 마지막에 종료한다.
6. 종료 후에도 `live_state=LOCKED`인지 확인한다.

## 9. 증거 기록

다음 reference만 보존한다.

- build, schema, adapter, RiskPolicy, dataset/strategy hash
- 테스트 명령, pass/fail/skip 개수와 skip 이유
- 주문 lifecycle·부분체결·중복 방지·restart·손절·Kill Switch 사건 hash
- 측정 latency, RPO/RTO, reconciliation 완료 hash
- 안전 사건과 사용자 closure audit hash

외부 테스트넷 실행을 하지 않았다면 `UNVERIFIED_REAL_GATE_TESTNET`으로 기록한다.

---

## AI-Structured English

```yaml
runbook: TESTNET_OPERATIONS_V1
scope:
  exchange: Gate_USDT_testnet
  control: Telegram_private_long_polling
  live_unlock: prohibited
compose_boundary:
  base_stack_merge: prohibited
  postgres_service: assembled
  executor_profile: adapter-not-assembled
  adapter_status: NOT_ASSEMBLED
  real_gate_telegram_execution: NOT_RUN
startup_gates:
  - immutable_build_and_policy_hashes
  - testnet_scoped_credentials_from_external_provider
  - dedicated_subaccount_sole_writer_ip_allowlist
  - postgresql_18_healthy
  - audit_and_tombstone_heads_match_worm
  - no_audit_gap_or_orphan_state
  - live_state_locked
execution_invariants:
  - durable_commit_before_external_send
  - one_fenced_dispatcher
  - unknown_write_reconciled_by_read_only
  - first_fill_protection
  - no_secret_or_private_identifier_output
incident_policy:
  gate_unknown: reconcile_without_repost
  database_failure: block_new_risk_preserve_venue_protection
  telegram_failure: preserve_engine_reject_new_commands_replay_alerts_in_order
  kill_switch: cancel_bot_owned_exposure_increasing_entries_only
shutdown:
  - pause_ingress
  - reconcile_unknown_and_open_orders
  - report_owned_residue_and_protection
  - confirm_worm_anchor
  - stop_workers_before_database
  - assert_live_locked
external_evidence_absent_label: UNVERIFIED_REAL_GATE_TESTNET
```
