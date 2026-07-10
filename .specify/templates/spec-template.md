# 기능 명세: [FEATURE NAME]

**상태**: Draft

**작성일**: [DATE]

**기능 브랜치**: `[###-feature-name]`
**입력**: 사용자 설명과 승인된 설계

## 한국어 사용자 시나리오와 테스트

### 사용자 스토리 1 — [제목] (Priority: P1)

[사용자 여정을 한국어로 작성한다.]

**우선순위 이유**: [가치와 순서의 근거]

**독립 테스트**: [이 스토리만으로 검증 가능한 결과]

**인수 시나리오**:

1. **Given** [초기 상태], **When** [동작], **Then** [관찰 가능한 결과]
2. **Given** [다른 초기 상태], **When** [동작], **Then** [관찰 가능한 결과]

### 사용자 스토리 2 — [제목] (Priority: P2)

[사용자 여정을 한국어로 작성한다.]

**우선순위 이유**: [가치와 순서의 근거]

**독립 테스트**: [이 스토리만으로 검증 가능한 결과]

**인수 시나리오**:

1. **Given** [초기 상태], **When** [동작], **Then** [관찰 가능한 결과]

### 사용자 스토리 3 — [제목] (Priority: P3)

[사용자 여정을 한국어로 작성한다.]

**우선순위 이유**: [가치와 순서의 근거]

**독립 테스트**: [이 스토리만으로 검증 가능한 결과]

**인수 시나리오**:

1. **Given** [초기 상태], **When** [동작], **Then** [관찰 가능한 결과]

[필요하면 우선순위가 있는 사용자 스토리를 추가한다.]

### 한국어 경계 상황

- [경계 조건에서 어떤 결과가 발생하는가?]
- [오류, 재시도, 부분 성공과 복구 상황을 어떻게 처리하는가?]

## 한국어 요구사항

### 기능 요구사항

- **FR-001**: 시스템은 [관찰 가능하고 테스트 가능한 동작]을 반드시 제공한다.
- **FR-002**: 시스템은 [입력 유효성 규칙]을 반드시 적용한다.
- **FR-003**: 사용자는 [핵심 상호작용]을 수행할 수 있어야 한다.
- **FR-004**: 시스템은 [데이터 보존 또는 상태 규칙]을 반드시 지킨다.
- **FR-005**: 시스템은 [보안 또는 운영 사건]을 반드시 기록한다.

### 안전과 위험 요구사항

- **SR-001**: 문서화된 승격 게이트가 통과되기 전까지 실거래를 잠근다.
- **SR-002**: AI 출력이 거래소 주문을 직접 제출하지 못하게 한다.
- **SR-003**: 손절, 노출 한도, 중복 방지와 Kill Switch 동작을 정의한다.
- **SR-004**: 자격 증명을 격리하고 출금 권한을 금지한다.

### 검증과 승격 요구사항

- **VR-001**: 비용을 모두 반영한 백테스트와 최종 완전 미사용 검증 구간의 결과를 정의한다.
- **VR-002**: 실거래 자격 전에 필요한 테스트넷 증거를 정의한다.
- **VR-003**: 측정 가능한 롤백과 전략 폐기 조건을 정의한다.

### 장애 복구 요구사항

- **RR-001**: 타임아웃, 중복, 재연결, 재시작, 부분체결과 제출 결과 미확정의 동작을 정의한다.
- **RR-002**: 재조정 완료 기준과 신규 위험 차단 조건을 정의한다.

### 감사와 보존 요구사항

- **AR-001**: 데이터셋, 전략, 승인, 주문 의도, 거래소 주문, 체결, 정책 변경과 사고의 재현 증거를 정의한다.
- **AR-002**: 비밀정보 마스킹과 감사 자료 보존 정책을 정의한다.

**불명확한 요구사항 표시 예시**:

- **FR-006**: 시스템은 [NEEDS CLARIFICATION: 인증 방식이 지정되지 않음]으로 사용자를 인증한다.
- **FR-007**: 시스템은 사용자 데이터를 [NEEDS CLARIFICATION: 보존 기간이 지정되지 않음] 동안 보존한다.

### 핵심 엔터티

- **[엔터티 1]**: [역할과 구현 세부사항을 제외한 핵심 속성]
- **[엔터티 2]**: [역할, 핵심 속성과 다른 엔터티와의 관계]

## 한국어 성공 기준

- **SC-001**: [구현 기술과 무관한 측정 가능한 사용자 결과]
- **SC-002**: [정확도, 처리 시간 또는 신뢰성 결과]
- **SC-003**: [사용자가 핵심 작업을 성공하는 비율]
- **SC-004**: [운영 또는 사업 관점에서 측정 가능한 결과]

## 한국어 가정과 범위 제외

- [대상 사용자와 사용 환경에 대한 합리적 기본값]
- [1차 범위에서 제외하는 플랫폼이나 기능]
- [데이터 또는 운영 환경에 대한 가정]
- [기존 시스템이나 외부 서비스에 대한 의존성]

---

## AI-Structured Feature Specification: [FEATURE NAME]

<!--
Project formatting rule: generated Markdown MUST present the complete Korean stakeholder version
first, followed by a separated AI-structured English restatement with stable requirement IDs.
Trading specifications MUST include safety, promotion, failure-recovery, and audit requirements.
-->

**Feature Branch**: `[###-feature-name]`

**Created**: [DATE]

**Status**: Draft

**Input**: User description: "$ARGUMENTS" plus the user-approved design

## User Scenarios & Testing *(mandatory)*

<!--
  IMPORTANT: User stories should be PRIORITIZED as user journeys ordered by importance.
  Each user story/journey must be INDEPENDENTLY TESTABLE - meaning if you implement just ONE of them,
  you should still have a viable MVP (Minimum Viable Product) that delivers value.

  Assign priorities (P1, P2, P3, etc.) to each story, where P1 is the most critical.
  Think of each story as a standalone slice of functionality that can be:
  - Developed independently
  - Tested independently
  - Deployed independently
  - Demonstrated to users independently
-->

### User Story 1 - [Brief Title] (Priority: P1)

[Describe this user journey in plain language]

**Why this priority**: [Explain the value and why it has this priority level]

**Independent Test**: [Describe how this can be tested independently - e.g., "Can be fully tested by [specific action] and delivers [specific value]"]

**Acceptance Scenarios**:

1. **Given** [initial state], **When** [action], **Then** [expected outcome]
2. **Given** [initial state], **When** [action], **Then** [expected outcome]

---

### User Story 2 - [Brief Title] (Priority: P2)

[Describe this user journey in plain language]

**Why this priority**: [Explain the value and why it has this priority level]

**Independent Test**: [Describe how this can be tested independently]

**Acceptance Scenarios**:

1. **Given** [initial state], **When** [action], **Then** [expected outcome]

---

### User Story 3 - [Brief Title] (Priority: P3)

[Describe this user journey in plain language]

**Why this priority**: [Explain the value and why it has this priority level]

**Independent Test**: [Describe how this can be tested independently]

**Acceptance Scenarios**:

1. **Given** [initial state], **When** [action], **Then** [expected outcome]

---

[Add more user stories as needed, each with an assigned priority]

### Edge Cases

<!--
  ACTION REQUIRED: The content in this section represents placeholders.
  Fill them out with the right edge cases.
-->

- What happens when [boundary condition]?
- How does system handle [error scenario]?

## Requirements *(mandatory)*

<!--
  ACTION REQUIRED: The content in this section represents placeholders.
  Fill them out with the right functional requirements.
-->

### Functional Requirements

- **FR-001**: System MUST [specific capability, e.g., "allow users to create accounts"]
- **FR-002**: System MUST [specific capability, e.g., "validate email addresses"]
- **FR-003**: Users MUST be able to [key interaction, e.g., "reset their password"]
- **FR-004**: System MUST [data requirement, e.g., "persist user preferences"]
- **FR-005**: System MUST [behavior, e.g., "log all security events"]

### Safety and Risk Requirements *(mandatory for trading features)*

- **SR-001**: System MUST keep live trading locked until documented promotion gates pass.
- **SR-002**: System MUST prevent AI output from directly submitting exchange orders.
- **SR-003**: System MUST define stop-loss, exposure, duplicate prevention, and Kill Switch behavior.
- **SR-004**: System MUST isolate credentials and prohibit withdrawal permission.

### Validation and Promotion Requirements *(mandatory for trading features)*

- **VR-001**: Specification MUST define cost-complete backtest and untouched final holdout outcomes.
- **VR-002**: Specification MUST define testnet evidence required before live eligibility.
- **VR-003**: Specification MUST define measurable rollback and strategy retirement conditions.

### Failure Recovery and Audit Requirements *(mandatory for trading features)*

- **RR-001**: Specification MUST define behavior for timeouts, duplicates, reconnects, restarts,
  partial fills, and unknown submission outcomes.
- **RR-002**: Specification MUST define reconciliation completion and new-risk blocking conditions.
- **AR-001**: Specification MUST define reproducible evidence for datasets, strategies, approvals,
  order intents, exchange orders, fills, policy changes, and incidents.
- **AR-002**: Specification MUST define secret redaction and audit-retention behavior.

*Example of marking unclear requirements:*

- **FR-006**: System MUST authenticate users via [NEEDS CLARIFICATION: auth method not specified - email/password, SSO, OAuth?]
- **FR-007**: System MUST retain user data for [NEEDS CLARIFICATION: retention period not specified]

### Key Entities *(include if feature involves data)*

- **[Entity 1]**: [What it represents, key attributes without implementation]
- **[Entity 2]**: [What it represents, relationships to other entities]

## Success Criteria *(mandatory)*

<!--
  ACTION REQUIRED: Define measurable success criteria.
  These must be technology-agnostic and measurable.
-->

### Measurable Outcomes

- **SC-001**: [Measurable metric, e.g., "Users can complete account creation in under 2 minutes"]
- **SC-002**: [Measurable metric, e.g., "System handles 1000 concurrent users without degradation"]
- **SC-003**: [User satisfaction metric, e.g., "90% of users successfully complete primary task on first attempt"]
- **SC-004**: [Business metric, e.g., "Reduce support tickets related to [X] by 50%"]

## Assumptions

<!--
  ACTION REQUIRED: The content in this section represents placeholders.
  Fill them out with the right assumptions based on reasonable defaults
  chosen when the feature description did not specify certain details.
-->

- [Assumption about target users, e.g., "Users have stable internet connectivity"]
- [Assumption about scope boundaries, e.g., "Mobile support is out of scope for v1"]
- [Assumption about data/environment, e.g., "Existing authentication system will be reused"]
- [Dependency on existing system/service, e.g., "Requires access to the existing user profile API"]
