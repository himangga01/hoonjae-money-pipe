<!--
동기화 영향 보고서
- 버전 변경: 1.1.0 -> 2.0.0
- 원칙 변경: 승인된 현물 STOP-only 보호 모델에 맞춰 목표 주문 의미를 시장별로 분리
- 추가 섹션: 2.0.0 개정 기록과 기존 현물 TARGET 이관·보완 통제
- 제거 섹션: 없음
- 갱신 템플릿: constitution-template.md, checklist-template.md, plan-template.md,
  spec-template.md, tasks-template.md
- 후속 항목: 실제 PostgreSQL migration, compose, PITR 검증은 별도 실행 증거가 필요
-->

# Hoonjae Money Pipe 프로젝트 헌장

## 한국어 헌장

### I. 자본 보존이 수익보다 우선한다

서비스는 수익을 보장하거나 손실 가능성을 숨겨서는 안 된다. 모든 주문은 잔고, 최소 주문
단위, 최대 노출, 손절, 예상 수수료, 슬리피지, 선물 펀딩비, 강제청산과 ADL 위험을 검사해야 한다.
실거래는 기본적으로 잠겨 있어야 하며, 문서화된 검증 기준과 사용자의 명시적 승인을 모두
통과하기 전에는 활성화할 수 없다. 수익 기회를 놓치는 것보다 잘못된 주문을 차단하는 것을
우선한다. Kill Switch는 봇이 소유한 노출 증가 미체결 진입 주문만 취소하고 유효한 보호 주문과 재조정은
유지해야 하며, 사건 정책이 요구할 때만 기존 노출을 긴급 종료한다.

### II. AI와 주문 권한을 분리한다

LLM과 기타 AI는 자연어 해석, 전략 후보 연구, 리포트 생성에 사용할 수 있지만 거래소 주문을
직접 제출해서는 안 된다. 수동 자연어 시그널은 결정론적 구조화와 검증, 주문 미리보기,
일회용 사용자 확인을 차례로 거쳐야 한다. 자동 전략은 승인된 불변 버전만 실행할 수 있으며,
별도의 전역 활성화 스위치와 Kill Switch를 반드시 가져야 한다.

### III. 증거가 있어야 다음 거래 단계로 승격한다

전략은 동일한 규칙과 비용 모델로 백테스트, 최종 완전 미사용 검증 구간
(untouched final holdout), 테스트넷, 제한된 실거래
순서를 거쳐야 한다. 백테스트는 가능한 최근 7년의 BTC와 ETH 데이터를 기본 기준으로 사용하고,
수수료, 슬리피지, 펀딩비, 부분체결과 선물 위험을 포함해야 한다. 모든 탐색 trial을 결과 확인 전에
등록하고 누락 없이 append-only로 보존한다. 워크포워드, 독립 최종 검증 구간, 비용·체결 스트레스,
Deflated Sharpe 확률 95% 이상과 PBO 20% 이하를 통과하지 못한 전략은 수익률이 높아도 승격할 수
없다. 구체적인 합격 수치는 현재 기능 명세에 기록하고 수동으로 우회할 수 없게 한다.

### IV. 주문 상태와 계좌 상태를 정확히 재조정한다

주문은 영속적인 주문 의도와 상태 머신을 통해 생성, 확인, 제출, 접수, 부분체결, 완료, 취소,
실패를 추적해야 한다. 네트워크 타임아웃 뒤에 주문을 맹목적으로 재시도해서는 안 되며,
거래소 주문·체결·잔고·포지션을 조회해 먼저 재조정해야 한다. 금액과 수량은 십진수 정밀도로
계산하고, 모든 재시작과 WebSocket 재연결 뒤에도 중복 실행 없이 복구할 수 있어야 한다.
주문 의도, 주문 구간, 거래소 주문과 체결은 각각 고유 식별자와 상태를 가진다. 거래 상태 변경과
outbox 생성은 한 데이터베이스 트랜잭션이어야 하며 단일 durable dispatcher가 외부 부작용 직전
fencing token을 다시 검사한다. 보호 주문 제출은 세대 번호, 종료 시도 순번과 intent 전체 단일
fenced close로 중복을 방지해야 한다.

### V. 최소 권한과 비밀 분리를 강제한다

Telegram은 outbound-only long polling만 사용하며 허용된 숫자 사용자 ID와 private chat만 제어
권한을 가진다. 사용자명은 인증에 사용하지 않는다. 실거래 잠금 해제와 위험 한도 상향은 Telegram
세션과 독립된 TOTP step-up을 추가로 요구한다. Gate 실거래 현물, 실거래 선물, 테스트넷 자격 증명은 서로 분리하고,
출금과 지갑 권한은 부여하지 않는다. API 키, 비밀키, 봇 토큰은 저장소·로그·Telegram 메시지에
기록해서는 안 되며, 운영 키는 IP 허용 목록과 비밀 저장소를 사용해야 한다. v1 거래 계정은
봇 전용 subaccount와 sole-writer 정책을 사용하고 외부·고아 주문을 자동으로 취소해서는 안 된다.
연구 프로세스는 별도 OS·DB 역할과 네트워크를 사용하고 실거래 비밀, 거래 엔드포인트, Docker
socket과 승격 쓰기 권한에 접근할 수 없어야 한다.

### VI. 모든 거래 판단은 재현 가능하고 감사 가능해야 한다

데이터 버전과 해시, 전략 버전, 파라미터, 비용 가정, 실행 모드, 메모리에서만 처리한 주문
원문의 해시와 비밀 마스킹 canonical text, 파싱 결과, 사용자 승인, 거래소 응답과 체결 결과를
추적할 수 있어야 한다. canonical text를 보존하는 첫 1년은 입력부터 전체 재생할 수 있어야 하고,
그 이후 7년 보존 기간에는 해시·구조화 결정·거래 증거의 무결성과 인과관계를 재현할 수 있어야 한다.
라이브 전략이 스스로 코드를
수정하거나 검증되지 않은 파라미터를 배포해서는 안 된다. 오류와 손실 한도 초과는 구조화된
알림, Kill Switch, 재현 가능한 사건 기록으로 이어져야 한다.

### 거래 범위와 문서 제약

- v1은 한 명이 사용하는 개인 서비스이며 UX 포털을 만들지 않는다.
- 모든 제어와 리포트는 Telegram에서 제공한다.
- 거래소는 Gate이며, USDT 현물과 USDT 무기한 선물을 지원한다.
- 한 주문 의도는 현물 또는 선물 중 하나만 선택할 수 있다.
- 자연어 시그널의 `/원화` 블록은 주문 계산에서 완전히 제외한다.
- 사용자는 각 수동 시그널의 총 USDT 금액을 입력한다.
- 레버리지 범위는 양수 오름차순일 때만 낮은 값을 사용한다. `4-5배`는 `4배`이며 Gate·risk tier·
  RiskPolicy 범위를 벗어나면 보정하지 않고 거부한다.
- 선물 목표가는 실제 체결 수량을 균등 배분하고 마지막 목표에서 반올림 잔량을 익절 처리한다.
- 현물 목표가는 미리보기와 리포트에만 사용하며 일반 TARGET 매도 주문을 제출하지 않는다.
  현물 익절은 최신 authoritative 잔고 snapshot에 묶인 명시적 `/exit` 또는 매도 확인으로만 실행한다.
- 손절가는 미체결 진입과 선물 목표 주문을 취소한 뒤 남은 보유 수량을 전부 손절한다. 기존 현물
  TARGET이 발견되면 정확한 주문 식별자로 취소·재조정하고 CLOSED 처리한 뒤 다시 만들지 않는다.
- 선물은 isolated margin과 auto-add-margin off를 고정하고 계약별 활성 소유자를 하나만 허용한다.
- 현물은 base asset별 활성 intent 소유자를 하나만 허용하고 외부 잔고가 불명확하면 신규 종료도 차단한다.
- 수동 실거래와 자동 전략 실거래는 서로 다른 승격 게이트와 사용자 승인을 가진다.
- 새 Markdown 문서는 한국어 내용을 먼저 쓰고, 분리된 AI용 구조화 영문을 뒤에 둔다.

### 개발 및 승격 워크플로

1. Constitution과 기능 명세를 먼저 작성하고 사용자가 검토한다.
2. 구현 계획은 명세 승인 뒤에만 작성한다.
3. 주문, 위험, 파싱, 회계 로직은 테스트를 먼저 작성해 실패를 확인한 뒤 구현한다.
4. 외부 API 경계는 계약 테스트와 재연결·타임아웃 통합 테스트를 포함한다.
5. 모든 버그 수정은 재현 테스트를 추가하고 red-green 검증을 수행한다.
6. 전략 변경은 데이터 누출, 비용 누락, 과최적화와 구간별 안정성을 다시 검증한다.
7. 테스트넷에서 주문·체결·시장별 익절·손절·재시작 복구를 검증한 뒤에만 실거래 후보가 된다.
8. 실거래 활성화와 위험 한도 상향은 사용자만 승인할 수 있다.
9. 데이터베이스·Telegram 장애, outbox 경계와 오래된 보호 owner를 장애 주입으로 검증한다.
10. 복구 백업은 실거래 잠금 상태에서만 복원하고 감사 무결성 검증과 거래소 재조정 뒤에만 재개한다.

### 2.0.0 개정 기록

- 이유: Gate 현물은 동일 수량에 STOP과 일반 TARGET 매도 주문을 동시에 예약할 때 잔고 잠금과
  부분체결 재조정이 충돌할 수 있다. 승인된 기능 명세의 현물 STOP-only 모델과 기존 헌장의
  시장 공통 TARGET 의무가 모순됐으므로 시장별 의미를 분리한다.
- 영향: `specs/001-personal-crypto-trading/spec.md`의 FR-014, FR-016, VR-013 및 관련 주문 보호
  테스트·운영 문서가 이 헌장과 함께 적용된다. 선물 TARGET 동작은 변경하지 않는다.
- 명세: 현물 TARGET 가격은 preview/report 전용이다. 현물의 상시 보호 주문은 STOP 하나이며,
  익절은 최신 authoritative snapshot과 일회용 사용자 확인에 묶인 명시적 종료만 허용한다.
- 이관: 배포 전 기존 봇 소유 현물 TARGET을 정확한 exchange order ID로 조회·취소하고 terminal
  snapshot을 반복 확인해 CLOSED로 재조정한다. 모호하거나 외부 소유인 주문은 자동 취소하지 않고
  신규 종료를 차단한다. 이관 후 현물 TARGET은 재생성하지 않는다.
- 보완 통제: 실거래는 기본 잠금을 유지한다. 현물 STOP 영속화·재연결 복구, 중복 종료 방지,
  최신 잔고 snapshot, 일회용 수동 확인, Kill Switch의 보호 주문 보존을 테스트넷 증거로 확인하기
  전에는 실거래 잠금을 해제하지 않는다.
- 철회 조건: 승인 명세가 다시 변경되고 STOP·TARGET 잔고 예약, 부분체결, 재연결, 중복 주문과
  Kill Switch를 포함한 새 테스트넷 증거가 사용자 승인을 받기 전에는 시장 공통 TARGET 의무로
  되돌릴 수 없다.

### 거버넌스

이 헌장은 다른 개발 관행과 임시 지시보다 우선한다. 원칙 변경은 이유, 영향을 받는 명세와
마이그레이션 방법을 문서화하고 사용자의 승인을 받아야 한다. 버전은 SemVer를 사용한다.
원칙 제거 또는 의미 변경은 MAJOR, 새 원칙이나 실질적 확장은 MINOR, 의미를 바꾸지 않는
명확화는 PATCH로 올린다. 모든 계획과 코드 리뷰는 헌장 준수 여부를 확인해야 하며, 예외는
기간, 위험, 보완 통제와 철회 조건을 기록하지 않으면 허용되지 않는다.

**버전**: 2.0.0 | **비준일**: 2026-07-10 | **최종 개정일**: 2026-07-29

---

## AI-Structured English

### Principles

- **P1 CAPITAL_PRESERVATION**: Live trading MUST default to locked. Every intent MUST pass
  balance, exposure, stop-loss, fee, slippage, funding, liquidation, and ADL-risk checks. Kill Switch
  cancellation MUST be limited to bot-owned pending entries that increase exposure.
- **P2 AI_ORDER_SEPARATION**: AI MAY extract and analyze information but MUST NOT submit an
  exchange order directly. Deterministic validation and explicit authority are mandatory.
- **P3 EVIDENCE_GATED_PROMOTION**: A strategy MUST progress through cost-complete backtesting,
  an untouched final holdout, testnet, and bounded live stages. Every explored trial MUST be registered
  append-only. DSR probability MUST be >=0.95 and PBO MUST be <=0.20. Gates cannot be bypassed.
- **P4 RECONCILABLE_EXECUTION**: Every order MUST have a persisted intent and state machine.
  Intent, leg, exchange order, fill, protection generation, and exit-attempt sequence MUST have
  distinct idempotent identity. State changes and outbox insertions MUST be atomic; one durable
  dispatcher MUST revalidate fencing immediately before external submission. Ambiguous requests MUST
  be reconciled before retry; numeric accounting MUST use decimal precision.
- **P5 LEAST_PRIVILEGE**: Telegram authorization MUST use immutable numeric IDs. Spot, futures,
  live, and testnet credentials MUST be isolated. Wallet and withdrawal permissions are prohibited.
  Telegram MUST use outbound-only long polling and high-risk changes require independent TOTP step-up.
  A dedicated bot subaccount, sole-writer policy, IP allowlist, and orphan-state halt are mandatory.
  Research MUST have separate identities, no live secrets or exchange egress, and no promotion write path.
- **P6 REPRODUCIBLE_AUDIT**: Every strategy decision and order MUST be reproducible from versioned
  data, parameters, costs, execution mode, the pre-redaction source-text hash, redacted canonical text,
  parse results, approvals, exchange events, and immutable audit records. Full input replay lasts one
  year; seven-year retention guarantees decision-integrity and causal-evidence replay after payload expiry.

### Scope Constraints

- Actor count: one authorized private user.
- Interaction surface: Telegram only; no web portal.
- Exchange scope: Gate USDT spot and Gate USDT perpetual futures.
- Market selection: exactly one of spot or futures per manual signal.
- Unsupported input: KRW blocks are ignored and MUST NOT influence any order field.
- Manual sizing: user supplies total USDT for each confirmed signal.
- Leverage ranges: require a positive ascending range, choose the lower bound, and reject values outside
  Gate metadata, current risk tier, or RiskPolicy without clamping.
- Perpetual take profit: equal allocation over actually filled quantity; the final target absorbs
  rounding residue.
- Spot take profit: target prices are preview/report-only. Ordinary TARGET sell orders are forbidden;
  profit-taking requires an explicit `/exit` or sell confirmation bound to a fresh authoritative
  balance snapshot.
- Stop loss: cancel outstanding entries and perpetual targets, then exit all remaining exposure.
  Any legacy bot-owned spot TARGET MUST be cancelled by exact exchange-order identity, reconciled
  CLOSED, and never recreated.
- Perpetual mode: isolated margin, auto-add-margin off, and one active owner per contract.
- Spot mode: one active intent owner per base asset.
- Kill Switch: cancel only bot-owned pending entries that increase exposure, preserve protective exits
  and reconciliation, and flatten only when the incident policy requires it.

### Required Evidence

- Unit, property, contract, integration, replay, and failure-recovery tests for trading-critical logic.
- Dataset provenance and hashes; point-in-time inputs; walk-forward and untouched final holdout results.
- Cost sensitivity including fees, slippage, funding, partial fills, and latency assumptions.
- Immutable trial registry, standalone final-holdout gates, and worst-case execution stress evidence.
- Testnet evidence for order lifecycle, reconnection, duplicate prevention, stop loss, and Kill Switch.
- Execution evidence bound to build, adapter, schema, policy, environment, and hashed subaccount identity.
- A manual-live engine gate separate from automated-strategy profitability promotion.
- User approval record for any live unlock or risk-limit increase.

### Development and Promotion Workflow

1. The constitution and feature specification MUST be written and reviewed by the user first.
2. An implementation plan MUST NOT be created before the specification is explicitly approved.
3. Trading-critical parsing, order, risk, and accounting tests MUST be written and observed failing
   before implementation.
4. External boundaries MUST have contract, reconnect, and timeout integration tests.
5. Every bug fix MUST add a reproducing test and complete the red-green cycle.
6. Every strategy change MUST re-check leakage, omitted costs, overfitting, and segment stability.
7. Order, fill, market-specific take-profit, stop-loss, and restart recovery evidence MUST pass on
   testnet before live eligibility.
8. Only the authorized user MAY approve live unlocks or higher risk limits.
9. Database, Telegram, outbox-boundary, and stale-owner failures MUST be exercised by fault injection.
10. Restore MUST start live-locked and pass audit verification plus authoritative venue reconciliation.

### Amendment 2.0.0 Record

- **Rationale**: Gate spot balance reservation can conflict when STOP and ordinary TARGET sells reserve
  the same filled quantity. The approved SPOT STOP-only specification conflicted with the former
  market-agnostic TARGET mandate, so the semantic rule is now market-specific.
- **Affected artifacts**: `specs/001-personal-crypto-trading/spec.md` FR-014, FR-016, VR-013, their
  protection tests, and operations documentation. Perpetual TARGET behavior is unchanged.
- **Normative specification**: spot TARGET prices are preview/report-only. Persistent spot protection
  is one STOP; take profit requires an explicit, one-time-confirmed exit bound to a fresh authoritative
  balance snapshot.
- **Migration**: enumerate legacy bot-owned spot TARGETs by exact exchange-order ID, cancel, repeatedly
  observe a terminal snapshot, reconcile CLOSED, and do not recreate them. Ambiguous or externally
  owned orders halt new exits instead of being auto-cancelled.
- **Compensating controls**: live remains locked until testnet evidence covers durable STOP recovery,
  reconnect, duplicate-exit prevention, fresh balance snapshots, one-time confirmation, and Kill Switch
  preservation of protective orders.
- **Withdrawal condition**: a shared spot STOP+TARGET mandate remains prohibited until a newly approved
  specification and testnet evidence cover balance reservation, partial fills, reconnects, duplicate
  orders, and Kill Switch behavior.

### Governance

This constitution supersedes local convenience. Amendments require documented rationale, affected
artifacts, migration steps, and user approval. Every plan and review MUST record a constitution
check. Live-trading authority remains exclusively with the authorized user. Semantic versions use
MAJOR for removed or meaningfully changed principles, MINOR for new principles or material expansion,
and PATCH for non-semantic clarification. Any exception MUST record an expiry, risk, compensating
controls, and withdrawal conditions; otherwise it is prohibited.

**Version**: 2.0.0 | **Ratified**: 2026-07-10 | **Last Amended**: 2026-07-29
