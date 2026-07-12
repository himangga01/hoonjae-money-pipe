# 두 차례 병렬 비판 검토 및 수용 기록

**검토 기간**: 2026-07-10 ~ 2026-07-12

**대상**: 프로젝트 헌장, 기능 명세, 요구사항 체크리스트, 상세 설계

**상태**: 명세 보강 및 사용자 명시 승인 완료

## 한국어 검토 기록

### 목적과 방식

같은 설계를 서로 다른 관점에서 공격적으로 검토하기 위해 매 회차 세 명의 읽기 전용
서브에이전트(`N=3`)를 병렬로 사용했다. 각 에이전트는 독립적으로 반례와 실패 타임라인을
제시했고, 메인 세션은 문서와 공식 자료를 다시 확인한 뒤 타당한 내용만 직접 반영했다.
서브에이전트는 파일을 수정하지 않았다.

두 회차 사이에는 1차 지적을 반영했으며, 2차 검토는 수정된 문서에서 여전히 남은 모순과
장애 경로만 다시 찾도록 했다. 검토가 구현 승인이나 실거래 잠금 해제를 의미하지는 않는다.

### 1차 검토

| 관점 | 검토한 지적 묶음 | 메인 판단과 반영 |
| --- | ---: | --- |
| 퀀트·백테스트 | 5 | holdout, walk-forward, 비용 stress, trial registry, DSR·PBO 하드 게이트를 수용 |
| Gate 실행 안전 | 8 | perpetual 식별, 수량·가격 반올림, client ID, 소유권, 손절·재조정을 수용 |
| 보안·운영·거버넌스 | 9 | long polling, TOTP, 연구 격리, outbox, 복구·감사 강화를 수용 |

1차에서 보조 비-Telegram 제어 채널 제안은 제품의 Telegram-only 범위와 공격 표면 증가 때문에
거절했다. 대신 Telegram 장애 시 자동 노출 증가 중지, durable replay, 보호 주문 유지와 복구 후
명시적 재개 확인을 수용했다.

### 2차 검토

| 관점 | 결과 | 메인 판단과 반영 |
| --- | ---: | --- |
| 형식·정량 명세 | 10건 | 10건 모두 수용 |
| 장애 주입·실행 경쟁 | 7건 | 7건 모두 수용 |
| 사용자 주문·운영 UX | 7건 | 6건 전부 수용, break-glass 해결책 1건은 일부 수용 |

형식·정량 검토에서는 `clamp_range`, 수동 승격 실패 판정, logical submission tuple,
DSR·PBO 모집단과 tie 규칙, 실패 trial 처리, stress 벡터, 0.5% 재미리보기, 손실률 산식,
7년 연구 산출물 보존과 체크리스트의 오래된 PASS를 수정했다.

장애 주입 검토에서는 첫 부분체결 직후 DB 장애, attestation 변경 직전 제출, 잘린 감사 체인,
price-trigger 식별자 불명, stale worker의 TOCTOU, base 자산 수수료와 오래된 `/resume` 재생을
각각 재현 가능한 차단 규칙으로 바꿨다.

사용자·운영 검토에서는 `현재가` 치환 후 가격 사다리 재검증, `MANUAL_V1` 하드 한도,
상태 변경 미리보기·일회용 확인, LIVE/TESTNET 표식, 수동 테스트넷 최소 30일·30 intent,
`PRICE_OUTLIER_V1`을 수용했다.

### 메인 세션의 핵심 수용 결정

- 제한된 실거래의 모든 노출 증가 경로는 첫 부분체결부터 DB 장애 동안 유지되는
  venue-atomic 보호를 Gate 계약 테스트로 증명해야 한다. 증명하지 못한 경로는 testnet-only다.
- 모든 intent와 outbox는 execution attestation과 세 epoch를 보존하며, dispatcher는 외부 제출
  직전에 현재 값과 비교한다. 불명 호출은 `UNKNOWN_IN_FLIGHT`와 고정 expiry로 재시도를 막는다.
- WORM 감사 anchor와 tombstone catalog가 복원본보다 앞서면 `AUDIT_GAP`을 영구 고정하고
  실거래를 잠근다.
- 자연어의 `현재가`, 이상치, 레버리지 범위, 현물·선물 선택, 원화 무시는 결정론적으로 처리한다.
- historical L2가 없을 때는 `OHLCV_FALLBACK_V1`의 다음 bar 체결, 1% volume cap,
  one-tick maker trade-through와 보수적 spread proxy를 사용한다. 검증 불가능한 입력은 실패다.
- 수익률은 성공 주장이 아니다. DSR 95%, PBO 20%, 완전 미사용 holdout, 비용 stress와
  테스트넷 안전 증거를 모두 통과해야 다음 단계의 후보가 된다.

### 일부 수용 또는 거절한 제안

host-local 또는 두 번째 채널에서 주문·flatten을 허용하는 제안은 거절했다. 이는 “모든 제어는
Telegram”이라는 사용자 범위를 깨고 별도 거래 권한과 공격 표면을 만든다.

다만 거래 위험을 늘리지 않는 host-local 최초 TOTP 결속·재등록, 키 회전과 더 보수적인 재잠금은
수용했다. Telegram을 사용할 수 없는 실제 비상 상황에서 사용자가 Gate UI로 직접 종료하면 이를
정상 봇 명령으로 간주하지 않고 `EXTERNAL/ORPHANED` 사건으로 분류해 실거래 잠금과 권위 상태
재조정을 요구한다.

### 현재 게이트

- 사용자는 2026-07-12 한국어 명세·설계와 문서화된 기본값을 명시적으로 승인했다.
- 승인 범위는 [승인 기록](../approvals/2026-07-12-personal-crypto-trading-spec-approval.md)에 기준 커밋과 함께 고정했다.
- 제품 코드와 구현 계획은 아직 없으며 다음 허용 단계는 구현 계획 작성이다.
- 실거래는 백테스트 결과만으로 열리지 않으며 별도 테스트넷·attestation·사용자 승인이 필요하다.

### 메인 재검증에 사용한 1차 자료

- [Gate API v4 Futures 공식 문서](https://www.gate.com/docs/developers/apiv4/en/futures/)
- [Gate API v4 Spot 공식 문서](https://www.gate.com/docs/developers/apiv4/en/)
- [Telegram Bot API 공식 문서](https://core.telegram.org/bots/api)
- [Deflated Sharpe Ratio 원 논문](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)
- [Probability of Backtest Overfitting 원 논문](https://escholarship.org/uc/item/4w1110bb)

---

## AI-Structured English Review Record

```yaml
review:
  period: 2026-07-10/2026-07-12
  artifacts:
    - .specify/memory/constitution.md
    - specs/001-personal-crypto-trading/spec.md
    - specs/001-personal-crypto-trading/checklists/requirements.md
    - docs/superpowers/specs/2026-07-10-personal-crypto-trading-design.md
  rounds: 2
  agents_per_round: 3
  subagent_mode: read_only_independent_critique
  main_agent_rule: independently_revalidate_before_acceptance
round_1:
  perspectives:
    quantitative_backtest: 5
    gate_execution_safety: 8
    security_operations_governance: 9
  rejected_component:
    proposal: secondary_non_telegram_control_channel
    reason: violates_telegram_only_scope_and_expands_attack_surface
round_2:
  perspectives:
    formal_quantitative_specification: 10
    chaos_execution_races: 7
    user_order_and_operations: 7
  disposition:
    fully_accepted: 23
    partially_accepted: 1
    partial_item: local_break_glass
accepted_controls:
  - deterministic_current_price_and_outlier_rules
  - manual_v1_hard_limits
  - live_testnet_preview_binding
  - logical_submission_v1
  - execution_attestation_and_epoch_fencing
  - unknown_in_flight_request_fence
  - venue_atomic_first_fill_protection_or_testnet_only
  - off_host_worm_audit_anchor_and_permanent_audit_gap
  - incident_epoch_bound_resume
  - reproducible_dsr_pbo_and_trial_registry
  - ohlcv_fallback_v1
local_operator_boundary:
  allowed: [totp_provision, totp_rebind, key_rotation, stricter_relock]
  prohibited: [place_order, cancel_order, flatten_position, increase_risk]
  external_gate_ui_action: classify_external_or_orphaned_then_relock_and_reconcile
current_gate:
  specification: approved_2026-07-12
  approval_evidence: docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md
  approved_baseline_commit: 54f79c136fd6528458a41c53ca95c9e474fab006
  implementation_plan: permitted_not_created
  next_gate: implementation_planning
  product_code: absent
  live_trading: locked_and_not_implemented
```
