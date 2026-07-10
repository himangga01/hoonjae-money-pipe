# 구현 계획: [FEATURE]

**기능 명세 상태**: [Approved 상태와 사용자 승인 증거 링크]

**작성일**: [DATE]

**브랜치**: `[###-feature-name]`
**기능 명세**: [spec.md 링크]
**입력**: 승인된 기능 명세와 조사 결과

## 한국어 요약

[승인된 기능 명세의 목표와 선택한 기술 접근을 한국어로 요약한다.]

## 한국어 기술 컨텍스트

- **언어·버전**: [구체적인 고정 버전]
- **주요 의존성**: [선택과 이유]
- **저장소**: [운영·연구 데이터 저장 방식]
- **테스트**: [단위·계약·통합·재생·장애 주입]
- **대상 환경**: [개발·테스트넷·실거래 격리]
- **프로젝트 유형**: [서비스·라이브러리·CLI 등]
- **성능 목표**: [도메인 기준 수치]
- **성능·안전 제약**: [측정 가능한 목표]
- **규모·범위**: [사용자, 시장, 데이터와 모듈 범위]

## 한국어 헌장 확인

- [ ] 기능 명세 상태가 `Approved`이고 사용자 승인 증거가 기록되었다.
- [ ] 자본 보존, 손절, 비용, 위험 한도와 실거래 잠금이 명시되었다.
- [ ] AI 출력이 직접 주문을 제출할 수 없다.
- [ ] 백테스트·최종 완전 미사용 검증 구간(untouched final holdout)·테스트넷·제한된 실거래
  게이트가 측정 가능하다.
- [ ] 주문 재조정, 중복 방지, 재시작 복구와 십진수 회계가 설계되었다.
- [ ] Telegram 인증과 출금 권한 없는 격리 키가 설계되었다.
- [ ] 데이터·전략·승인·감사 증거가 재현 가능하다.
- [ ] 모든 Markdown 문서는 한국어 이해관계자 내용을 먼저 쓰고 구조화 영문을 뒤에 둔다.

## 한국어 프로젝트 구조

### 기능 문서 구조

```text
specs/[###-feature]/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
└── tasks.md
```

### 소스와 테스트 구조

```text
[실제 소스·테스트 디렉터리와 모듈 책임을 작성한다. 사용하지 않는 예시는 삭제한다.]
```

**구조 결정**: [선택한 구조와 책임 경계를 설명한다.]

## 한국어 복잡도 추적

| 헌장 위반 또는 추가 복잡도 | 필요한 이유 | 거부한 단순 대안과 이유 |
| --- | --- | --- |
| [해당할 때만 작성] | [구체적 근거] | [대안이 요구를 충족하지 못한 이유] |

---

## AI-Structured Implementation Plan: [FEATURE]

<!--
Project formatting rule: generated Markdown MUST present the Korean version first,
followed by a clearly separated AI-structured English section.
-->

**Specification Status**: [Approved status and link to explicit user-approval evidence]

**Branch**: `[###-feature-name]` | **Date**: [DATE] | **Spec**: [link]

**Input**: Approved feature specification from `/specs/[###-feature-name]/spec.md` plus research results

**Note**: This template is filled in by the `/speckit-plan` command. See `.specify/templates/plan-template.md` for the execution workflow.

## Summary

[Extract from feature spec: primary requirement + technical approach from research]

## Technical Context

<!--
  ACTION REQUIRED: Replace the content in this section with the technical details
  for the project. The structure here is presented in advisory capacity to guide
  the iteration process.
-->

**Language/Version**: [e.g., Python 3.11, Swift 5.9, Rust 1.75 or NEEDS CLARIFICATION]

**Primary Dependencies**: [e.g., FastAPI, UIKit, LLVM or NEEDS CLARIFICATION]

**Storage**: [if applicable, e.g., PostgreSQL, CoreData, files or N/A]

**Testing**: [unit, contract, integration, replay, and fault-injection tools and commands]

**Target Environments**: [development, testnet, and live isolation plus target platform]

**Project Type**: [e.g., library/cli/web-service/mobile-app/compiler/desktop-app or NEEDS CLARIFICATION]

**Performance Goals**: [domain-specific, e.g., 1000 req/s, 10k lines/sec, 60 fps or NEEDS CLARIFICATION]

**Constraints**: [domain-specific, e.g., <200ms p95, <100MB memory, offline-capable or NEEDS CLARIFICATION]

**Scale/Scope**: [domain-specific, e.g., 10k users, 1M LOC, 50 screens or NEEDS CLARIFICATION]

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

- [ ] Capital preservation: risk limits, stop-loss behavior, costs, and live lock are explicit.
- [ ] User approval: the feature specification status is `Approved` and approval evidence is linked.
- [ ] AI/order separation: no model output can directly submit an exchange order.
- [ ] Evidence promotion: backtest, untouched final holdout, testnet, and live gates are measurable and ordered.
- [ ] Reconciliation: order intents, duplicate prevention, recovery, and decimal accounting are designed.
- [ ] Least privilege: Telegram identity and isolated non-withdrawal exchange keys are enforced.
- [ ] Reproducibility: datasets, strategy versions, parameters, approvals, and audit evidence are traceable.
- [ ] Korean-first documentation: an AI-structured English section follows the Korean content.

## Project Structure

### Documentation (this feature)

```text
specs/[###-feature]/
├── spec.md              # Approved feature specification and approval evidence
├── plan.md              # This file (/speckit-plan command output)
├── research.md          # Phase 0 output (/speckit-plan command)
├── data-model.md        # Phase 1 output (/speckit-plan command)
├── quickstart.md        # Phase 1 output (/speckit-plan command)
├── contracts/           # Phase 1 output (/speckit-plan command)
└── tasks.md             # Phase 2 output (/speckit-tasks command - NOT created by /speckit-plan)
```

### Source Code (repository root)
<!--
  ACTION REQUIRED: Replace the placeholder tree below with the concrete layout
  for this feature. Delete unused options and expand the chosen structure with
  real paths (e.g., apps/admin, packages/something). The delivered plan must
  not include Option labels.
-->

```text
# [REMOVE IF UNUSED] Option 1: Single project (DEFAULT)
src/
├── models/
├── services/
├── cli/
└── lib/

tests/
├── contract/
├── integration/
└── unit/

# [REMOVE IF UNUSED] Option 2: Web application (when "frontend" + "backend" detected)
backend/
├── src/
│   ├── models/
│   ├── services/
│   └── api/
└── tests/

frontend/
├── src/
│   ├── components/
│   ├── pages/
│   └── services/
└── tests/

# [REMOVE IF UNUSED] Option 3: Mobile + API (when "iOS/Android" detected)
api/
└── [same as backend above]

ios/ or android/
└── [platform-specific structure: feature modules, UI flows, platform tests]
```

**Structure Decision**: [Document the selected structure and reference the real
directories captured above]

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

| Violation | Why Needed | Simpler Alternative Rejected Because |
| --------- | ---------- | ----------------------------------- |
| [e.g., 4th project] | [current need] | [why 3 projects insufficient] |
| [e.g., Repository pattern] | [specific problem] | [why direct DB access insufficient] |
