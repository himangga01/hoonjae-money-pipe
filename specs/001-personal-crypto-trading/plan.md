# 구현 계획: 개인용 Telegram Gate 자동거래 서비스

**기능 명세 상태**: `Approved` — [사용자 명시 승인 기록](../../docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md)

**작성일**: 2026-07-12

**브랜치**: `001-personal-crypto-trading`  
**기능 명세**: [spec.md](spec.md)  
**입력**: 승인된 기능 명세, [기술 조사](research.md), 헌장 1.1.0

## 한국어 요약

단일 사용자가 Telegram으로 Gate USDT 현물과 무기한 선물을 안전하게 제어하고, 동일한 실행 코어로
자연어 수동 주문·계좌 재조정·전략 연구·테스트넷 자동매매를 수행하는 Python 서비스를 구축한다.
운영 경로는 영속 주문 의도, PostgreSQL transactional outbox, 단일 fenced dispatcher, 거래소 권위
재조정으로 구성한다. 연구 경로는 별도 권한에서 immutable Parquet와 결정론적 이벤트 재생 엔진을
사용한다. 실거래는 구현 후에도 잠겨 있으며 명세의 테스트넷·attestation·사용자 승격 증거 없이는
어떤 설정으로도 활성화되지 않는다.

## 한국어 기술 컨텍스트

- **언어·버전**: 표준 GIL CPython `>=3.14,<3.15`; 로컬·CI·이미지의 patch는 lock 및 attestation에 기록
- **패키지 관리**: uv 0.11 계열과 커밋된 `uv.lock`; CI는 `uv lock --check`, `uv sync --locked`
- **주요 의존성**: Pydantic 2, pydantic-settings 2, SQLAlchemy 2 async, asyncpg 0.31,
  Alembic 1, HTTPX, websockets, structlog, Tenacity, DuckDB 1.5.4
- **저장소**: PostgreSQL 18의 `NUMERIC`·`timestamptz`로 운영 상태와 outbox를 저장하고,
  immutable Parquet + manifest SHA-256으로 연구 데이터를 저장
- **테스트**: pytest, pytest-asyncio, Hypothesis, respx; 단위·속성·계약·통합·재생·장애 주입 계층
- **대상 환경**: Windows 개발, Linux 컨테이너 배포; research/testnet/live는 별도 프로세스·DB 역할·
  네트워크·비밀 집합을 사용하며 live는 기본 잠금
- **프로젝트 유형**: 장기 실행 비동기 서비스 + 연구 CLI; 웹 UI와 공개 API 없음
- **성능 목표**: 거래 이벤트 95%를 5초 이내 반영, 복구 불일치 2분 이내 식별, 10,000회 재생에서
  중복 주문·초과 매도·복수 fenced close 0건
- **성능·안전 제약**: Decimal 28자리 이상, quote 2초 이하, Telegram heartbeat 60초,
  active market/account data 10초 이하, unresolved mismatch 30초 이하
- **규모·범위**: 사용자 1명, private chat 1개, Gate USDT spot/perpetual, BTC·ETH 7년 연구 데이터,
  단일 bot subaccount와 sole-writer

## 한국어 아키텍처 결정

1. **의존성 없는 도메인 코어**: Decimal, 상태 전이, 위험 계산, 식별자, 감사 해시는 외부 I/O 없이
   결정론적으로 테스트한다.
2. **포트와 어댑터**: Telegram, Gate, PostgreSQL, clock과 secret provider를 Protocol 경계로 두고
   테스트에서는 fake/HTTP mock을 사용한다.
3. **원자적 제출**: 도메인 상태 변경과 outbox insert를 한 transaction으로 commit한 뒤 단일
   dispatcher만 외부 주문을 전송한다. timeout은 재전송이 아니라 조회·재조정으로 전환한다.
4. **REST write + WebSocket hint**: Gate 쓰기는 REST로 제한하고 WS는 주문·체결 알림 힌트로만 쓴다.
   재연결 시 REST snapshot과 fill이 권위 원본이다.
5. **분리된 연구 경로**: vectorbt는 초기 핵심 의존성에서 제외한다. 자체 이벤트 재생 엔진이
   `OHLCV_FALLBACK_V1`, 비용 stress, DSR/PBO와 최종 승격 판정을 담당한다.
6. **다섯 순차 게이트**: 안전한 수동 테스트넷 → 실시간 재조정·운영 통제 → 연구실 → 테스트넷
   자동매매 → 제한 실거래 순으로 검증한다. 마지막 단계의 activation workflow도 구현하지만, 실제
   전이는 venue-atomic 보호·WORM·복구 훈련·테스트넷 증거와 별도 사용자 승인/TOTP가 없으면 거부한다.

## 한국어 헌장 확인

- [x] 기능 명세 상태가 `Approved`이고 사용자 승인 증거가 기록되었다.
- [x] 자본 보존, 손절, 비용, 위험 한도와 실거래 잠금이 명시되었다.
- [x] AI 출력이 직접 주문을 제출할 수 없다.
- [x] 백테스트·최종 완전 미사용 검증 구간·테스트넷·제한 실거래 게이트가 측정 가능하다.
- [x] 주문 재조정, 중복 방지, 재시작 복구와 Decimal 회계가 설계되었다.
- [x] Telegram 숫자 ID 인증과 출금 권한 없는 격리 키가 설계되었다.
- [x] 데이터·전략·승인·감사 증거가 버전·해시로 재현 가능하다.
- [x] 모든 새 Markdown 문서는 한국어 뒤에 구조화 영문을 둔다.

**Phase 1 이후 재확인**: [data-model.md](data-model.md), [contracts](contracts/),
[quickstart.md](quickstart.md)에 동일한 통제와 검증 시나리오가 반영되어 모두 통과한다.

## 한국어 프로젝트 구조

### 기능 문서 구조

```text
specs/001-personal-crypto-trading/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   ├── signal-grammar.md
│   ├── telegram-control.md
│   ├── gate-adapter.md
│   ├── outbox-reconciliation.md
│   └── promotion-evidence.md
└── tasks.md
```

### 소스와 테스트 구조

```text
pyproject.toml
alembic.ini
src/money_pipe/
├── config.py                 # fail-closed 환경·비밀 설정
├── domain/                   # Decimal 값, ID, 상태, 불변식
├── signals/                  # 블록 분리, provenance, 파싱, 검증
├── risk/                     # MANUAL_V1, 예약, preview, Kill Switch
├── execution/                # intent, protection, outbox, dispatcher, reconcile
├── exchange/gate/            # 서명, testnet REST, WS event 변환
├── control/telegram/         # auth, getUpdates, callback, 명령 라우팅
├── persistence/              # SQLAlchemy model/repository와 migration 경계
├── security/                 # credential 권한·연구 격리·sole-writer 검증
├── audit/                    # redaction, hash chain, tombstone
├── research/                 # dataset manifest, split, replay, score, DSR/PBO
├── promotion/                # attestation, evidence gate, live lock
├── reporting/                # Telegram-safe 상태·성과 요약
└── app.py                    # 구성 조립; 정책 판단은 위 모듈에 위임
alembic/versions/
tests/
├── unit/
├── property/
├── contract/
├── integration/
├── replay/
├── chaos/
├── security/
└── backtest/
```

**구조 결정**: 단일 배포 저장소 안에서 운영·연구 패키지를 명시적으로 분리한다. 운영 코어는
연구 의존성을 import하지 않으며 연구 worker는 거래 adapter와 promotion write 포트를 받지 않는다.

## 한국어 복잡도 추적

헌장 위반은 없다. PostgreSQL outbox, 별도 연구 프로세스와 다층 테스트는 단순화를 위한 선택이 아니라
승인된 명세의 중복 방지·권한 분리·증거 승격 요구를 직접 충족하는 필수 구조다.

---

## AI-Structured Implementation Plan: Personal Telegram Gate Trading Service

**Specification Status**: `Approved` — [explicit approval evidence](../../docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md)

**Branch**: `001-personal-crypto-trading` | **Date**: 2026-07-12 | **Spec**: [spec.md](spec.md)

**Input**: Approved specification, [research decisions](research.md), Constitution 1.1.0

## Summary

Build a single-user, Telegram-only Python service for Gate USDT spot/perpetual manual intents and
evidence-gated automated strategies. A deterministic domain core feeds PostgreSQL transactional outbox,
one fenced dispatcher, and authoritative Gate reconciliation. Research runs separately over immutable
Parquet. Live remains locked until independent promotion evidence and a new user approval exist.

## Technical Context

- **Language/Version**: standard-GIL CPython `>=3.14,<3.15`
- **Dependency Management**: uv 0.11 family, committed `uv.lock`, locked CI sync
- **Primary Dependencies**: Pydantic 2, pydantic-settings 2, SQLAlchemy 2 async, asyncpg 0.31,
  Alembic 1, HTTPX, websockets, structlog, Tenacity, DuckDB 1.5.4
- **Storage**: PostgreSQL 18 for operational transactions; immutable Parquet + SHA-256 manifests for research
- **Testing**: pytest, pytest-asyncio, Hypothesis, respx; unit/property/contract/integration/replay/chaos/security/backtest
- **Target Environments**: Windows development and Linux containers; isolated research/testnet/live identities
- **Project Type**: long-running async service plus research CLI; no web surface
- **Performance Goals**: 95% Telegram event visibility <=5s; recovery mismatch detection <=2m;
  10,000 replays with zero duplicate orders, excess spot sales, or concurrent fenced closes
- **Constraints**: Decimal precision >=28; quote age <=2s; Telegram heartbeat <=60s; active data <=10s;
  unresolved mismatch <=30s; live locked by default
- **Scale/Scope**: one numeric Telegram user/private chat, one Gate bot subaccount, USDT spot/perpetual,
  seven years of BTC/ETH research data

## Constitution Check

- [x] Capital preservation, stop-loss, costs, risk limits, and live lock are explicit.
- [x] Approved specification and immutable approval evidence are linked.
- [x] AI output cannot submit an exchange order.
- [x] Backtest, untouched holdout, testnet, and bounded-live gates are ordered and measurable.
- [x] Persisted intents, duplicate prevention, recovery, and Decimal accounting are designed.
- [x] Numeric Telegram identity and isolated no-withdrawal credentials are enforced.
- [x] Dataset, strategy, policy, approval, and audit evidence is content-addressed.
- [x] Korean stakeholder content precedes this structured English section.

Post-design check: all items remain satisfied by `data-model.md`, `contracts/`, and `quickstart.md`.

## Project Structure

```yaml
documentation:
  root: specs/001-personal-crypto-trading
  artifacts: [spec.md, plan.md, research.md, data-model.md, quickstart.md, contracts, tasks.md]
source:
  package: src/money_pipe
  boundaries: [domain, signals, risk, execution, exchange, control, persistence, audit,
               research, promotion, reporting]
tests:
  roots: [unit, property, contract, integration, replay, chaos, security, backtest]
authority:
  venue_write_path: execution.dispatcher -> exchange.gate
  research_trade_egress: prohibited
  live_unlock_default: denied_without_complete_evidence_and_new_approval
```

## Complexity Tracking

No constitution exception is requested. Transactional outbox, process separation, and layered evidence
tests are mandatory consequences of the approved safety and recovery requirements.
