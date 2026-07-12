# 개인용 Telegram Gate 자동거래 서비스 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 승인된 명세의 자연어 수동 거래, Telegram 통제, 결정론적 전략 연구와 증거 기반 승격을 testnet-first Python 서비스로 구현한다.

**Architecture:** 외부 I/O 없는 Decimal 도메인 코어가 PostgreSQL transactional outbox와 단일 fenced dispatcher에 명령을 전달한다. Gate REST는 쓰기, WebSocket은 힌트이며 REST snapshot/fill이 권위 원본이다. 연구 worker는 immutable Parquet에서 별도로 실행하고 live activation은 모든 증거와 새 사용자 승인/TOTP가 없으면 거부한다.

**Tech Stack:** CPython 3.14, uv, Pydantic 2, SQLAlchemy 2 async, asyncpg, Alembic, HTTPX, websockets, DuckDB 1.5, pytest, Hypothesis, Ruff, mypy

## Global Constraints

- 모든 금액·가격·수량·손익은 문자열에서 만든 `Decimal`을 사용한다.
- live는 기본 잠금이며 로컬 fixture나 테스트 통과만으로 활성화하지 않는다.
- AI·parser·Telegram handler는 exchange adapter나 dispatcher를 직접 호출할 수 없다.
- 주문 상태 변경과 outbox insert는 같은 PostgreSQL transaction이다.
- timeout 주문은 맹목적으로 재시도하지 않고 client text/fingerprint로 재조정한다.
- 거래 핵심 테스트를 먼저 작성해 실패를 관찰한 뒤 구현한다.
- 비밀과 평문 사용자 식별자는 저장소·로그·문서·예외에 기록하지 않는다.
- 상세 실행·추적 기준은 [tasks.md](../../../specs/001-personal-crypto-trading/tasks.md)의 T001-T096이다.

---

## 한국어 실행 계획

### Task 1: 재현 가능한 프로젝트 기반

**Files:**

- Create: `pyproject.toml`, `.python-version`, `uv.lock`
- Create: `src/money_pipe/__init__.py`, `tests/conftest.py`
- Modify: `.gitignore`, `.github/workflows/ci.yml`

**Interfaces:** `uv run pytest`, `uv run ruff check .`, `uv run mypy src`가 모든 후속 task의 공통 게이트다.

- [ ] **Step 1: pyproject와 test configuration 작성**

```toml
[project]
name = "hoonjae-money-pipe"
requires-python = ">=3.14,<3.15"
dependencies = ["pydantic>=2.13,<3", "pydantic-settings>=2.14,<3", "sqlalchemy[asyncio]>=2.0.51,<2.1", "asyncpg>=0.31,<0.32", "httpx>=0.28,<1", "duckdb>=1.5.4,<2"]

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
```

- [ ] **Step 2: lock 생성과 import baseline 확인**

Run: `uv lock && uv sync --all-groups && uv run python -c "import money_pipe"`  
Expected: exit 0 and committed `uv.lock`.

### Task 2: Fail-closed 설정·권한·live lock

**Files:**

- Test: `tests/unit/test_config.py`, `tests/security/test_step_up_core.py`
- Create: `src/money_pipe/config.py`, `src/money_pipe/security/credentials.py`
- Create: `src/money_pipe/promotion/live_lock.py`, `src/money_pipe/promotion/step_up.py`

**Interfaces:** `Settings.validate_runtime() -> None`, `LiveLock.require_submission_authority(evidence) -> None`.

- [ ] **Step 1: evidence 없는 live 거부 테스트 작성·실패 확인**

```python
def test_live_without_evidence_is_rejected() -> None:
    lock = LiveLock.locked()
    with pytest.raises(LiveAuthorityError):
        lock.require_submission_authority(None)
```

Run: `uv run pytest tests/unit/test_config.py tests/security/test_step_up_core.py -q`  
Expected: FAIL because settings/live authority types do not exist.

- [ ] **Step 2: testnet/live typed configuration과 authority 구현 후 통과**

```python
class Environment(StrEnum):
    TESTNET = "testnet"
    LIVE = "live"

def require_testnet_host(environment: Environment, base_url: str) -> None:
    if environment is Environment.TESTNET and "testnet" not in base_url:
        raise ConfigurationError("testnet configuration requires a testnet host")
```

### Task 3: Decimal 값·canonical identity

**Files:**

- Test: `tests/unit/domain/test_values.py`, `tests/unit/execution/test_logical_submission.py`
- Create: `src/money_pipe/domain/values.py`, `src/money_pipe/domain/enums.py`
- Create: `src/money_pipe/execution/identity.py`

**Interfaces:** `D(value: str|int) -> Decimal`, `logical_client_text(submission) -> str`.

- [ ] **Step 1: float 거부·방향별 quantization·golden ID 테스트 작성 및 실패 확인**
- [ ] **Step 2: 최소 구현**

```python
def decimal_from(value: str | int) -> Decimal:
    if isinstance(value, float):
        raise TypeError("float accounting is prohibited")
    return Decimal(value)

def logical_client_text(canonical_bytes: bytes) -> str:
    digest = hashlib.sha256(canonical_bytes).digest()
    token = base64.b32encode(digest).decode().rstrip("=").lower()[:26]
    return f"t-h1{token}"
```

Run: `uv run pytest tests/unit/domain tests/unit/execution/test_logical_submission.py -q`  
Expected: PASS.

### Task 4: 비밀 마스킹과 append-only 감사

**Files:**

- Test: `tests/security/test_redaction.py`, `tests/unit/audit/test_chain.py`, `tests/integration/test_audit_lifecycle.py`
- Create: `src/money_pipe/audit/redaction.py`, `chain.py`, `anchor.py`, `retention.py`, `export.py`

**Interfaces:** `redact_and_hash(raw: str) -> RedactedPayload`, `AuditChain.append(event) -> AuditEvent`.

- [ ] **Step 1: token/key fixture가 output·repr·exception에 없는 테스트와 chain tamper test 작성**
- [ ] **Step 2: previous-hash chain과 WORM confirmation port 구현**

```python
event_hash = sha256(previous_hash + canonical_event_bytes).digest()
if operation.requires_zero_loss_anchor and not anchor.confirm(event_hash):
    raise AuditAnchorUnavailable("external state change remains blocked")
```

- [ ] **Step 3: 1년 TTL tombstone, 7년 export와 read/export 자기감사 구현·검증**

### Task 5: PostgreSQL schema와 transactional outbox

**Files:**

- Test: `tests/contract/persistence/test_schema_contract.py`, `tests/integration/postgres/test_atomic_outbox.py`
- Create: `src/money_pipe/persistence/{base,models,repository}.py`
- Create: `src/money_pipe/execution/{outbox,dispatcher}.py`
- Create: `alembic/versions/0001_core_schema.py`

**Interfaces:** `UnitOfWork.save_intent_with_outbox(intent, message)`, `Dispatcher.dispatch_once()`.

- [ ] **Step 1: transaction rollback·unique·stale fence 테스트 작성 및 PostgreSQL 18에서 실패 확인**
- [ ] **Step 2: schema/migration과 UnitOfWork 구현**
- [ ] **Step 3: dispatcher가 외부 call 전 `UNKNOWN_IN_FLIGHT`를 commit하도록 구현**

```python
async with session.begin():
    intent.apply(transition)
    session.add(intent_row)
    session.add(outbox_row)
```

Run: `uv run pytest tests/contract/persistence tests/integration/postgres/test_atomic_outbox.py -q`  
Expected: PASS when PostgreSQL 18 service is present; missing DSN is reported as unverified, not passed.

### Task 6: 자연어 signal grammar

**Files:**

- Test: `tests/unit/signals/test_golden_signals.py`, `tests/property/test_signal_invariants.py`
- Create: `src/money_pipe/signals/{models,blocks,parser,validation}.py`

**Interfaces:** `parse_signal(text: str) -> ParsedSignal`, `validate_signal(signal, context) -> ValidatedSignal`.

- [ ] **Step 1: VVV accept, ASTR outlier reject, KRW zero-influence 테스트 작성·실패 확인**
- [ ] **Step 2: block splitter와 provenance parser 구현**
- [ ] **Step 3: PRICE_OUTLIER_V1, leverage, market cardinality와 ladder 검증 구현**

```python
gap = abs(next_price - price) / min(price, next_price)
if gap > Decimal("0.50") or is_median_outlier(gap, other_gaps):
    raise SignalValidationError("PRICE_OUTLIER_V1")
```

### Task 7: MANUAL_V1 위험·preview·confirmation

**Files:**

- Test: `tests/unit/risk/test_manual_policy.py`, `tests/property/test_risk_invariants.py`
- Create: `src/money_pipe/risk/{policy,reservation,preview}.py`
- Create: `src/money_pipe/control/confirmation.py`

**Interfaces:** `ManualRiskPolicy.evaluate(request, snapshot) -> RiskDecision`, `Confirmation.consume(now, context_hash)`.

- [ ] **Step 1: 모든 hard limit·quote age·0.5% 변화·청산 거리 테스트 작성·실패 확인**
- [ ] **Step 2: exposure reservation과 limit utilization 구현**
- [ ] **Step 3: 60초 single-use nonce와 state invalidation 구현**

### Task 8: Intent·fill·target·stop state machine

**Files:**

- Test: `tests/property/test_execution_state_machine.py`, `tests/unit/execution/test_targets_and_stop.py`
- Create: `src/money_pipe/execution/{models,state_machine,accounting,protection}.py`

**Interfaces:** `Intent.apply(event)`, `allocate_targets(filled, count, quantum)`, `Protection.next_exit(owned)`.

- [ ] **Step 1: 금지 전이, duplicate fill, cancel/fill/late-fill, stop-to-zero·latched-critical 테스트 작성**
- [ ] **Step 2: intent/leg/order/fill 상태와 owned ledger 구현**
- [ ] **Step 3: 한 intent 한 fenced close와 monotonic exit sequence 구현**

```python
owned = min(base_fills - base_fees + rebates - exits, authoritative_free_locked)
if protection.open_close is not None:
    raise ConcurrentCloseError(intent.id)
```

### Task 9: Gate testnet REST/WS 경계

**Files:**

- Test: `tests/contract/gate/`
- Create: `src/money_pipe/exchange/gate/{signing,models,market,client,events,capabilities}.py`

**Interfaces:** `GateSigner.sign(request)`, `GateClient.reconcile(client_text)`, `GateCapabilities.live_eligible(path)`.

- [ ] **Step 1: exact body signing, market filter, readback, reduce-only, trigger parent/child timeout 테스트 작성**
- [ ] **Step 2: REST writes + WS event conversion 구현**
- [ ] **Step 3: unknown outcome을 query/reconcile로 전환하고 replacement를 금지**
- [ ] **Step 4: 실제 venue-atomic 증거가 없는 경로를 testnet-only로 고정**

### Task 10: Telegram long polling·통제·보고

**Files:**

- Test: `tests/contract/telegram/`, `tests/integration/test_control_and_report_journey.py`
- Create: `src/money_pipe/control/telegram/`
- Create: `src/money_pipe/reporting/`

**Interfaces:** `TelegramPoller.poll_once()`, `CommandRouter.handle(update)`, `TelegramDelivery.dispatch()`.

- [ ] **Step 1: auth, webhook 금지, commit-before-offset, callback replay 테스트 작성**
- [ ] **Step 2: getUpdates poller, durable receipt/watermark와 callback ACK 구현**
- [ ] **Step 3: Telegram outbox ordered replay와 safe status/performance output 구현**

### Task 11: 권위 재조정과 Kill Switch

**Files:**

- Test: `tests/integration/test_reconnect_reconciliation.py`, `tests/unit/risk/test_kill_switch.py`
- Create: `src/money_pipe/execution/{reconciliation,control_service}.py`
- Create: `src/money_pipe/risk/kill_switch.py`

**Interfaces:** `Reconciler.run(reason) -> ReconciliationResult`, `KillSwitch.evaluate(snapshot) -> LatchDecision`.

- [ ] **Step 1: timeout/reconnect/orphan/2분 deadline과 모든 SR-005 경계 테스트 작성**
- [ ] **Step 2: REST snapshot/fill merge와 new-risk block 구현**
- [ ] **Step 3: bot-owned exposure-increasing cancel만 수행하고 보호·재조정 유지**

### Task 12: Dataset·event replay·SCORE_V1·DSR/PBO

**Files:**

- Test: `tests/backtest/`
- Create: `src/money_pipe/research/{manifest,dataset,splits,replay,costs,metrics,score,statistics,trials,service}.py`

**Interfaces:** `DatasetManifest.digest()`, `ResearchProtocol.split()`, `ReplayEngine.run()`, `score_v1()`, `dsr_v1()`, `pbo_cscv_v1()`.

- [ ] **Step 1: point-in-time/leakage, 730/90/90/365, next-bar/volume-cap golden 테스트 작성**
- [ ] **Step 2: immutable manifest, split과 deterministic event replay 구현**
- [ ] **Step 3: Decimal SCORE_V1과 golden DSR/PBO 구현**
- [ ] **Step 4: append-only trial registry와 incomplete-viewed-trial 승격 차단 구현**

### Task 13: 증거 gate·자동 testnet·bounded live workflow

**Files:**

- Test: `tests/unit/promotion/`, `tests/integration/test_bounded_live_activation.py`
- Create: `src/money_pipe/promotion/{evidence,gates,demotion,service,protection_evidence,live_activation}.py`
- Create: `src/money_pipe/execution/automation.py`

**Interfaces:** `PromotionGate.evaluate(evidence)`, `LiveActivationService.activate(request)`.

- [ ] **Step 1: 각 hard gate 하나씩 누락한 fixture가 거부되는 테스트 작성**
- [ ] **Step 2: testnet activation/stop/rollback과 demotion 구현**
- [ ] **Step 3: WORM/restore/atomic-protection/attestation/approval/TOTP 전체가 없으면 live 거부**

```python
missing = required_evidence - evidence.keys()
if missing or approval is None or not step_up.consume(challenge):
    return PromotionDecision.rejected(sorted(missing))
```

### Task 14: 연구 격리와 PostgreSQL PITR

**Files:**

- Test: `tests/security/test_research_isolation.py`, `tests/chaos/test_pitr_restore.py`
- Create: `src/money_pipe/security/isolation.py`
- Create: `deploy/policies/`, `deploy/postgres/{backup,restore,verify-restore}.sh`

- [ ] **Step 1: live secret/write/socket/promotion 접근 부정 테스트 작성**
- [ ] **Step 2: research startup policy와 compose/network/DB role 검증 구현**
- [ ] **Step 3: encrypted base+WAL, tombstone-first, WORM 비교, live-locked restore 구현**
- [ ] **Step 4: Docker/PostgreSQL 없는 로컬에서는 미검증으로 기록하고 live gate를 차단**

### Task 15: CLI 조립과 전체 검증

**Files:**

- Create: `src/money_pipe/{app,cli,__main__}.py`
- Test: `tests/replay/`, `tests/chaos/`, `tests/security/`, `tests/integration/test_service_level_metrics.py`
- Create: `docs/evidence/2026-07-12-local-verification.md`

- [ ] **Step 1: offline config, parse, research, promotion CLI 구현**
- [ ] **Step 2: 10,000 duplicate/stop/DB-partition/stale-owner replay 실행**
- [ ] **Step 3: Ruff, mypy, 전체 pytest와 Markdown lint 실행**
- [ ] **Step 4: 실제 PostgreSQL/Docker/testnet/30일 증거의 pass/skip을 정확히 기록**

Run:

```powershell
uv lock --check
uv run ruff format --check .
uv run ruff check .
uv run mypy src
uv run pytest -q
npx --no-install markdownlint-cli2 README.md AGENTS.md '.specify/memory/constitution.md' 'specs/**/*.md' 'docs/**/*.md'
```

Expected: 로컬 실행 가능한 검사 실패 0. 외부 환경이 없는 검사는 명시적 미검증이며 live는 `LOCKED`.

---

## AI-Structured Execution Map

```yaml
canonical_task_ledger: specs/001-personal-crypto-trading/tasks.md
execution_mode: inline_continuous_with_parallel_subagents
bundles:
  - {name: scaffold, tasks: T001-T006}
  - {name: safety_foundation, tasks: T007-T021}
  - {name: manual_signal, tasks: T022-T038}
  - {name: telegram_control, tasks: T039-T050}
  - {name: research, tasks: T051-T064}
  - {name: promotion, tasks: T065-T074}
  - {name: integration, tasks: T075-T084}
  - {name: constitution_hardening, tasks: T085-T094}
  - {name: bounded_live_workflow, tasks: T095-T098}
  - {name: final_verification, tasks: T099-T099}
red_green_rule:
  tests_first: true
  observe_expected_failure: true
  implement_minimum: true
  run_local_and_full_regression: true
authority:
  live_activation_workflow_implemented: true
  current_live_state: LOCKED
  actual_unlock_without_external_evidence_and_new_approval: prohibited
```
