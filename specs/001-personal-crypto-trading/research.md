# 기술 조사: 개인용 Telegram Gate 자동거래 서비스

**기준일**: 2026-07-12  
**승인 명세**: [spec.md](spec.md)  
**원칙**: 공식 문서·공식 저장소·표준·원 논문만 사용하며 실제 거래 API 호출이나 비밀값을 사용하지 않음

## 한국어 조사 결과

### 1. Python 런타임과 재현 가능한 패키징

**결정**: 표준 GIL CPython `>=3.14,<3.15`와 uv 프로젝트를 사용하고 `uv.lock`을 커밋한다.

**근거**:

- Python 3.14는 안정 지원 중이며 프로젝트 의존성이 3.14 배포물을 제공한다.
- uv는 `pyproject.toml`과 cross-platform lockfile을 함께 관리하고 `uv sync --locked`로 배포 상태를
  재현할 수 있다.
- runtime patch, lock hash와 빌드 digest를 execution attestation에 포함한다.

**대안**: 호스팅 호환성 문제가 확인될 때만 Python 3.13을 별도 qualification한다. pip + hash-pinned
requirements는 대안이지만 단일 lock workflow보다 drift 관리가 어렵다.

**공식 근거**: [Python 지원 버전](https://devguide.python.org/versions/),
[uv lock/sync](https://docs.astral.sh/uv/concepts/projects/sync/),
[PyPA pyproject](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/)

### 2. 설정, 운영 DB와 트랜잭션

**결정**: Pydantic 2 + pydantic-settings 2, SQLAlchemy 2 async + asyncpg 0.31, Alembic 1,
PostgreSQL 18을 사용한다.

**근거**:

- 시작 시 환경·모드·secret path를 검증하고 live host 또는 live credential이 testnet 구성에 섞이면
  fail closed한다.
- asyncio task마다 별도 `AsyncSession`을 사용하고 도메인 상태 변경과 outbox insert를 같은
  `session.begin()`에서 commit한다.
- 가격·수량·수수료·손익은 Python `Decimal` ↔ PostgreSQL `NUMERIC`으로 왕복한다.
- Alembic autogenerate는 초안으로만 사용하고 precision, CHECK/UNIQUE, outbox index를 수동 검토한다.

**대안**: Psycopg 3 async는 libpq 생태계가 필요할 때 적합하지만 이 계획은 asyncpg 한 가지로
드라이버 표면을 줄인다. SQLite는 운영 outbox·locking 계약을 증명하지 못하므로 단위 테스트 전용
대체 저장소로도 권위 DB를 흉내 내지 않는다.

**공식 근거**: [Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/),
[SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html),
[asyncpg 타입 변환](https://magicstack.github.io/asyncpg/current/usage.html#type-conversion),
[Alembic asyncio](https://alembic.sqlalchemy.org/en/latest/cookbook.html#using-asyncio-with-alembic),
[PostgreSQL 지원 정책](https://www.postgresql.org/support/versioning/)

### 3. Gate API 경계

**결정**: 얇은 직접 REST 어댑터가 주문 쓰기를 담당하고 WebSocket은 주문·체결 이벤트 힌트로만
사용한다. 테스트넷 URL을 명시적으로 주입하며 운영 URL은 별도 build/profile에서조차 증거 없이
활성화하지 않는다.

**계약**:

- REST testnet: `https://api-testnet.gateapi.io/api/v4`
- spot WS testnet: `wss://ws-testnet.gate.com/v4/ws/spot`
- USDT perpetual WS testnet: `wss://ws-testnet.gate.com/v4/ws/futures/usdt`
- REST 서명: `METHOD\nPATH\nQUERY\nSHA512(BODY_BYTES)\nTIMESTAMP`의 HMAC-SHA512
- 서명한 JSON bytes를 재직렬화하지 않는다.
- Gate `text`는 `t-` 접두사 뒤 최대 28바이트의 조회 상관키다. 공식 API가 전역 멱등성을 보장하지
  않으므로 unique mapping, outbox, fencing과 reconcile-before-retry가 실제 중복 방지를 담당한다.
- WS는 권위 원장이 아니다. 재연결 후 REST open/finished orders, fills, balance, position을 겹치는
  시간창으로 조회하고 fill ID로 중복 제거한다.
- futures 종료는 position mode와 권위 snapshot을 확인하고 부분 종료는 signed size +
  `reduce_only=true`를 기본으로 한다.

**대안**: Gate 공식 SDK는 OpenAPI drift 검산용으로 고정 버전 계약 테스트에 사용할 수 있다.
CCXT는 sandbox 초기화 순서, clientOrderId 변환과 소수 계약 정밀도 위험 때문에 주문 쓰기 권위에서
제외하고 시장 조회 보조로만 허용한다.

**공식 근거**: [Gate REST v4](https://www.gate.com/docs/developers/apiv4/en/),
[Gate spot WS](https://www.gate.com/docs/developers/apiv4/ws/en/),
[Gate futures WS](https://www.gate.com/docs/developers/futures/ws/en/),
[Gate Python SDK](https://github.com/gate/gateapi-python),
[CCXT manual](https://github.com/ccxt/ccxt/wiki/manual)

### 4. Telegram 제어면

**결정**: Bot API `getUpdates` long polling만 사용하고 webhook code path를 만들지 않는다.

**계약**:

- 시작 시 `deleteWebhook(drop_pending_updates=false)`와 `getWebhookInfo.url == ""`를 확인한다.
- 필요한 `allowed_updates`만 요청하고 `timeout > 0`을 사용한다.
- 도메인 변경·outbox·update dedupe/watermark를 commit한 뒤에만 다음 `offset`을 요청한다.
- `update_id`와 `callback_query.id`를 각각 unique 처리한다.
- 모든 callback은 `answerCallbackQuery`로 UX ACK하되, 거래 성공 알림은 Gate 재조정 뒤에만 보낸다.
- Telegram 보관 한도 24시간을 넘는 장애는 입력 유실 사건으로 latch하고 자동 재개하지 않는다.

**대안**: webhook은 승인된 Telegram-only outbound 경계와 공격 표면 제약을 위반하므로 채택하지 않는다.

**공식 근거**: [Telegram getUpdates](https://core.telegram.org/bots/api#getting-updates),
[CallbackQuery](https://core.telegram.org/bots/api#callbackquery),
[answerCallbackQuery](https://core.telegram.org/bots/api#answercallbackquery)

### 5. 연구 데이터와 재현성

**결정**: immutable Parquet(Data Page V2, ZSTD) + manifest, DuckDB `>=1.5.4,<2`를 사용한다.
Polars는 lazy transformation이 실제로 필요할 때만 optional extra로 추가한다.

**manifest 계약**:

- 파일별 path, byte length, SHA-256, row count, schema fingerprint, event/knowledge time min/max
- source request, ingestion commit, image digest, writer/version/options, timezone, parent hash
- point-in-time fee, funding, contract metadata, risk tier, tick/quantity rules
- fold, purge/embargo와 untouched holdout의 UTC `[start,end)`
- RFC 8785 canonical manifest bytes의 SHA-256을 dataset ID로 사용

DuckDB `hash()`는 버전 간 안정 계약이 아니므로 장기 dataset ID에 사용하지 않는다.
공개 holdout 소비는 evaluation ID·holdout·strategy hash·RiskPolicy hash에 결속된 원자적 영속
저장소 포트를 사용한다. 프로세스 메모리 guard는 재시작으로 초기화되므로 명시적 offline/test 전용이다.

**공식 근거**: [DuckDB Parquet](https://duckdb.org/docs/stable/data/parquet/overview),
[파일 형식 지침](https://duckdb.org/docs/current/guides/performance/file_formats),
[RFC 8785](https://www.rfc-editor.org/rfc/rfc8785.html),
[FIPS 180-4](https://csrc.nist.gov/pubs/fips/180-4/upd1/final)

### 6. 백테스트와 통계 판정

**결정**: 프로젝트 고유 결정론적 이벤트 재생 엔진을 승격 판정 권위로 구현한다. vectorbt는 초기
의존성에서 제외하고 향후 후보 탐색 보조로만 qualification할 수 있다.

**근거**:

- `OHLCV_FALLBACK_V1`, 다음 bar, 1% volume cap, trade-through, 비용·funding·지연, 부분체결,
  cancel/fill 경합과 adverse stop-first를 동일 엔진에서 재생해야 한다.
- 입력 hash는 base fee·slippage·funding 전체와 완전한 A/B/C/D 벡터를 결속하고 funding,
  cancel delay, stop gap이 이벤트 결과를 실제로 바꿔야 한다.
- DSR/PBO는 명세 공식을 직접 구현하고 고정 행렬·원 논문 예제로 골든 테스트한다.
- DSR/PBO 행렬 날짜는 승인된 pre-holdout OOS UTC 일별 합집합과 정확히 같아야 하며 누락·추가·
  중복·holdout 날짜는 통계 계산 전에 거부한다.
- vectorized 결과나 float 회계는 운영 Decimal 및 주문 수명주기 증거를 대체할 수 없다.

**대안**: vectorbt 1.1은 대량 후보 탐색만, NautilusTrader와 LEAN은 독립 검산 후보만 허용한다.

**원 자료**: [Deflated Sharpe Ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf),
[Probability of Backtest Overfitting](https://escholarship.org/uc/item/4hn4t174)

### 7. 테스트, 재시도, 로그와 관측

**결정**: pytest + pytest-asyncio + Hypothesis + respx, mypy strict, Ruff lint/format,
structlog JSON, 제한된 Tenacity retry를 사용한다.

- 주문 제출은 Tenacity로 반복하지 않는다. 조회·재조정 자체의 transient read만 bounded retry한다.
- 로그는 correlation/intent/client/outbox ID만 허용하고 credential, bot token, 원문 사용자 식별자를
  구조화 필드에서도 금지한다.
- Prometheus label은 environment/market/mode/reason처럼 낮은 cardinality만 사용한다.
- 관측 자료는 운영 보조이며 주문 권위 또는 7년 감사 증거가 아니다.

**공식 근거**: [pytest practices](https://docs.pytest.org/en/stable/explanation/goodpractices.html),
[Hypothesis stateful](https://hypothesis.readthedocs.io/en/latest/stateful.html),
[Ruff 설정](https://docs.astral.sh/ruff/configuration/),
[structlog contextvars](https://www.structlog.org/en/stable/contextvars.html),
[Tenacity](https://tenacity.readthedocs.io/en/stable/),
[Prometheus naming](https://prometheus.io/docs/practices/naming/)

### 8. 배포 결정

**결정**: Linux 단일 호스트의 Docker Compose를 목표로 하되 testnet/research/live는 별도 project,
network, credential set으로 분리한다. 현재 개발 호스트에는 Docker가 없으므로 컨테이너·PostgreSQL
통합 시나리오는 파일과 테스트 harness를 작성하되 로컬 검증 결과로 성공을 주장하지 않는다.

- `compose.yaml`에는 obsolete `version` 키를 쓰지 않는다.
- image digest, service-scoped secret file, DB healthcheck와 one-shot migration을 사용한다.
- 연구 DB bootstrap superuser와 `LOGIN` 가능한 제한 runtime role을 분리하고 worker 시작 전에
  `current_user`를 검증한다. runtime role은 연구 table에 SELECT만 가지며 holdout 소비는
  `SECURITY DEFINER consume_holdout_once` 함수 실행으로 제한한다.
- `money_pipe.research.worker`의 최소 실행 entrypoint는 live lock, exchange egress 금지,
  promotion write 금지와 secret file·mount 존재만 검증하며 secret 값은 읽거나 출력하지 않는다.
  실제 Compose 기동과 PostgreSQL 함수 실행은 이번 로컬 범위에서 `NOT_RUN`이다.
- testnet compose는 기본 offline stack과 병합하지 않는다. 미조립 executor profile은 기본
  시작에서 제외되지만 명시적 service 지정은 profile을 활성화하므로 보안 경계로 간주하지 않는다.
- restore는 항상 live locked로 시작한다. 현재 스크립트는 checksum, target time,
  `recovery.signal` 준비 후 멈추는 `SCAFFOLD`이며 실제 WAL 재생·audit verification·Gate
  reconciliation은 `NOT_RUN`이다.

**공식 근거**: [Compose services](https://docs.docker.com/reference/compose-file/services/),
[Compose secrets](https://docs.docker.com/compose/how-tos/use-secrets/),
[Compose profiles](https://docs.docker.com/compose/how-tos/profiles/),
[PostgreSQL CREATE ROLE](https://www.postgresql.org/docs/18/sql-createrole.html),
[PostgreSQL PITR](https://www.postgresql.org/docs/18/continuous-archiving.html)

---

## AI-Structured English Research Decisions

```yaml
as_of: 2026-07-29
runtime:
  python: ">=3.14,<3.15"
  build: standard_gil
  package_manager: uv_0_11
  lockfile: committed_uv_lock
operations:
  settings: pydantic_v2_and_pydantic_settings_v2
  database: postgresql_18
  orm: sqlalchemy_2_async
  driver: asyncpg_0_31
  migrations: alembic_1
  decimal_contract: python_decimal_to_postgresql_numeric
gate:
  write_transport: rest
  event_transport: websocket_hint
  testnet_rest: https://api-testnet.gateapi.io/api/v4
  spot_testnet_ws: wss://ws-testnet.gate.com/v4/ws/spot
  futures_testnet_ws: wss://ws-testnet.gate.com/v4/ws/futures/usdt
  client_text_is_idempotency_guarantee: false
  duplicate_prevention: [unique_mapping, atomic_outbox, sole_dispatcher, fencing, reconciliation]
  ccxt_role: optional_read_only_after_contract_qualification
telegram:
  transport: getUpdates_long_polling_only
  webhook: prohibited
  dedupe: [update_id, callback_query_id, callback_nonce]
  commit_before_offset_advance: true
research:
  storage: immutable_parquet
  query: "duckdb>=1.5.4,<2"
  dataframe: optional_polars
  dataset_id: sha256_of_rfc8785_manifest
  authoritative_backtest: custom_deterministic_event_replay
  vectorbt_role: optional_candidate_screening_only
  holdout_consumption:
    public_store: atomic_durable_port
    source_receipt_type: HOLDOUT_CONSUMPTION_V2
    bindings: [dataset_id, exact_holdout_start_end, evaluation_id, strategy_hash, risk_policy_hash]
    global_one_use_key: [dataset_id, holdout_start, holdout_end]
    receipt_hash_recomputed_before_scorecard: true
    in_memory: explicit_offline_test_only
    research_role_write_boundary: SECURITY_DEFINER_consume_holdout_once
    research_role_table_insert: prohibited
  trial_registry:
    persistence: sql_append_only_snapshots
    restart_replay: exact_event_and_return_matrix_verification
    retention_years: 7
  oos_matrix_dates: exact_manifest_pre_holdout_utc_daily_union
  cost_input_hash: [base_fee, base_slippage, funding_debit, funding_credit, complete_named_scenario]
  cost_named_vector_boundary: exact_frozen_vector_required
  scorecard_binding: [full_score_inputs, full_hard_gate_metrics, holdout_receipt_hash]
  required_scenarios:
    score: [A, B, C, D]
    hard_gate: [BASE, A, B, C, D]
testing:
  tools: [pytest, pytest_asyncio, hypothesis, respx, mypy_strict, ruff]
  mandatory: [unit, property, contract, integration, replay, chaos, security, backtest]
deployment:
  target: linux_single_host_compose
  local_docker_available: false
  isolation: [research, testnet, live]
  live_default: locked
  research_database:
    bootstrap_role_separate: true
    limited_runtime_login: true
    current_user_preflight: required
    table_write: prohibited
    holdout_consume_function_execute_only: true
    actual_compose_and_postgresql_rpc: NOT_RUN
  research_worker:
    executable_entrypoint: money_pipe.research.worker_validate-boundary
    promotion_write: false
    actual_compose_run: NOT_RUN
  testnet_compose:
    merge_with_offline_base: prohibited
    executor_status: NOT_ASSEMBLED
  pitr:
    script_status: SCAFFOLD
    real_postgresql_18_restore: NOT_RUN
rejected:
  - webhook
  - blind_order_retry
  - ccxt_as_order_authority
  - vectorbt_as_promotion_authority
  - duckdb_hash_as_dataset_id
  - observability_as_audit_evidence
```
