---

description: "한국어 우선 및 AI 영문 후행 기능 구현 작업 목록 템플릿"
---

# 작업 목록: [FEATURE NAME]

**입력**: `/specs/[###-feature-name]/`의 설계 문서

**선행 조건**: 사용자 승인 상태와 승인 증거가 있는 spec.md, 헌장 확인을 통과한 plan.md,
research.md, data-model.md와 contracts/

**테스트 원칙**: 파싱, 주문, 포지션, 잔고, 위험, 회계, 재조정, 전략 점수, 승격과 비밀 경계는
테스트가 필수다. 테스트를 먼저 작성하고 예상 실패를 확인한 뒤 구현한다.

**구성 원칙**: 각 사용자 스토리를 독립적으로 구현하고 테스트할 수 있도록 작업을 스토리별로 묶는다.

## 한국어 작업 형식: `[ID] [P?] [Story] 설명`

- **[P]**: 다른 파일을 수정하고 선행 의존성이 없어 병렬 실행할 수 있는 작업
- **[Story]**: 작업이 속한 사용자 스토리(예: US1, US2, US3)
- 모든 작업 설명에 정확한 파일 경로를 포함한다.

## 한국어 경로 규칙

- **단일 프로젝트**: 저장소 루트의 `src/`, `tests/`
- **웹 애플리케이션**: `backend/src/`, `frontend/src/`
- **모바일과 API**: `api/src/`, `ios/src/` 또는 `android/src/`
- 아래 예시는 단일 프로젝트를 가정하며 실제 plan.md 구조에 맞게 변경한다.

<!--
  아래 작업은 형식을 보여 주는 예시일 뿐이다.
  /speckit-tasks 명령은 spec.md의 우선순위별 사용자 스토리, plan.md의 요구사항,
  data-model.md의 엔터티와 contracts/의 계약을 사용해 실제 작업으로 교체해야 한다.
  각 스토리는 독립 구현, 독립 테스트와 점진 배포가 가능해야 한다.
  생성한 tasks.md에는 예시 작업을 남기지 않는다.
-->

## 1단계: 설정과 공통 인프라

**목적**: 프로젝트 초기화와 기본 구조를 만든다.

- [ ] T001 구현 계획에 따라 프로젝트 구조를 생성한다.
- [ ] T002 [언어] 프로젝트와 [프레임워크] 의존성을 초기화하고 고정한다.
- [ ] T003 [P] lint, format과 test 도구를 설정한다.

## 2단계: 공통 안전 기반과 차단 선행조건

**목적**: 어떤 사용자 스토리보다 먼저 끝나야 하는 핵심 기반을 만든다.

**중요**: 이 단계가 끝나기 전에는 사용자 스토리 구현을 시작할 수 없다.

- [ ] T004 데이터베이스 스키마와 마이그레이션 기반을 설정한다.
- [ ] T005 [P] 인증과 권한 부여 기반을 구현한다.
- [ ] T006 [P] API 라우팅과 미들웨어 구조를 설정한다.
- [ ] T007 모든 스토리가 공유하는 기본 모델과 엔터티를 구현한다.
- [ ] T008 오류 처리와 구조화 로그 기반을 설정한다.
- [ ] T009 환경 설정과 비밀정보 관리를 설정한다.
- [ ] TXXX 영속 주문 의도 상태 전이와 중복 방지를 구현하고 테스트한다.
- [ ] TXXX 타임아웃, 재시작과 스트림 재연결 뒤 재조정을 구현하고 테스트한다.
- [ ] TXXX Kill Switch, 실거래 잠금과 위험 한도 강제를 구현하고 테스트한다.
- [ ] TXXX 출금 권한이 금지된 격리 자격 증명을 설정한다.

**검문점**: 공통 기반이 준비되어 사용자 스토리를 병렬로 시작할 수 있다.

## 3단계: 사용자 스토리 1 — [제목] (Priority: P1) MVP

**목표**: [이 스토리가 제공하는 결과]

**독립 테스트**: [다른 스토리 없이 이 결과를 검증하는 방법]

### 사용자 스토리 1 테스트 — 거래 핵심 동작은 필수

> 테스트를 먼저 작성하고 구현 전 예상 실패를 확인한다.

- [ ] T010 [P] [US1] `tests/contract/test_[name].py`에 [계약] 테스트를 작성한다.
- [ ] T011 [P] [US1] `tests/integration/test_[name].py`에 [사용자 여정] 통합 테스트를 작성한다.

### 사용자 스토리 1 구현

- [ ] T012 [P] [US1] `src/models/[entity1].py`에 [Entity1] 모델을 구현한다.
- [ ] T013 [P] [US1] `src/models/[entity2].py`에 [Entity2] 모델을 구현한다.
- [ ] T014 [US1] T012와 T013 뒤 `src/services/[service].py`에 [Service]를 구현한다.
- [ ] T015 [US1] `src/[location]/[file].py`에 [기능 또는 엔드포인트]를 구현한다.
- [ ] T016 [US1] 입력 검증과 오류 처리를 추가한다.
- [ ] T017 [US1] 사용자 스토리 1의 감사·운영 로그를 추가한다.

**검문점**: 사용자 스토리 1을 독립적으로 실행하고 검증할 수 있다.

## 4단계: 사용자 스토리 2 — [제목] (Priority: P2)

**목표**: [이 스토리가 제공하는 결과]

**독립 테스트**: [다른 스토리 없이 이 결과를 검증하는 방법]

### 사용자 스토리 2 테스트 — 거래 핵심 동작은 필수

- [ ] T018 [P] [US2] `tests/contract/test_[name].py`에 [계약] 테스트를 작성한다.
- [ ] T019 [P] [US2] `tests/integration/test_[name].py`에 [사용자 여정] 통합 테스트를 작성한다.

### 사용자 스토리 2 구현

- [ ] T020 [P] [US2] `src/models/[entity].py`에 [Entity] 모델을 구현한다.
- [ ] T021 [US2] `src/services/[service].py`에 [Service]를 구현한다.
- [ ] T022 [US2] `src/[location]/[file].py`에 [기능 또는 엔드포인트]를 구현한다.
- [ ] T023 [US2] 필요한 경우 사용자 스토리 1 구성요소와 통합한다.

**검문점**: 사용자 스토리 1과 2가 각각 독립적으로 동작한다.

## 5단계: 사용자 스토리 3 — [제목] (Priority: P3)

**목표**: [이 스토리가 제공하는 결과]

**독립 테스트**: [다른 스토리 없이 이 결과를 검증하는 방법]

### 사용자 스토리 3 테스트 — 거래 핵심 동작은 필수

- [ ] T024 [P] [US3] `tests/contract/test_[name].py`에 [계약] 테스트를 작성한다.
- [ ] T025 [P] [US3] `tests/integration/test_[name].py`에 [사용자 여정] 통합 테스트를 작성한다.

### 사용자 스토리 3 구현

- [ ] T026 [P] [US3] `src/models/[entity].py`에 [Entity] 모델을 구현한다.
- [ ] T027 [US3] `src/services/[service].py`에 [Service]를 구현한다.
- [ ] T028 [US3] `src/[location]/[file].py`에 [기능 또는 엔드포인트]를 구현한다.

**검문점**: 모든 사용자 스토리를 각각 독립적으로 실행하고 검증할 수 있다.

[같은 형식으로 필요한 사용자 스토리 단계를 추가한다.]

## 마지막 단계: 품질 개선과 교차 검증

**목적**: 여러 사용자 스토리에 걸친 품질과 승격 증거를 완성한다.

- [ ] TXXX [P] `docs/`의 문서를 갱신한다.
- [ ] TXXX 코드 정리와 리팩터링을 수행한다.
- [ ] TXXX 전체 스토리의 성능을 검증하고 최적화한다.
- [ ] TXXX [P] 거래 비핵심 동작에만 선택적인 추가 단위 테스트를 `tests/unit/`에 작성한다.
- [ ] TXXX 보안을 강화하고 비밀정보 유출 검사를 수행한다.
- [ ] TXXX quickstart.md 절차와 승격 게이트를 검증한다.

## 한국어 의존성과 실행 순서

### 단계 의존성

- **설정(1단계)**: 선행 의존성 없이 즉시 시작할 수 있다.
- **공통 기반(2단계)**: 설정 완료 뒤 시작하며 모든 사용자 스토리를 차단한다.
- **사용자 스토리(3단계 이후)**: 공통 기반 완료 뒤 병렬 또는 P1 → P2 → P3 순서로 진행한다.
- **품질 개선(마지막 단계)**: 목표로 선택한 사용자 스토리가 모두 완료된 뒤 진행한다.

### 사용자 스토리 의존성

- **사용자 스토리 1(P1)**: 공통 기반 뒤 시작하며 다른 스토리에 의존하지 않는다.
- **사용자 스토리 2(P2)**: 공통 기반 뒤 시작하고 US1과 통합해도 독립 테스트가 가능해야 한다.
- **사용자 스토리 3(P3)**: 공통 기반 뒤 시작하고 US1/US2와 통합해도 독립 테스트가 가능해야 한다.

### 각 사용자 스토리 내부 순서

- 거래 핵심 동작의 테스트는 반드시 구현 전에 작성하고 예상 실패를 확인한다.
- 거래 비핵심 동작의 선택 테스트도 포함하는 경우 구현 전에 작성하고 예상 실패를 확인한다.
- 모델 뒤 서비스, 서비스 뒤 인터페이스 순서로 구현한다.
- 핵심 구현 뒤 통합하고 스토리 완료를 검증한 후 다음 우선순위로 이동한다.

### 병렬 실행 기회

- [P]가 붙은 설정·공통 기반·테스트·모델 작업은 의존성 범위 안에서 병렬 실행할 수 있다.
- 공통 기반이 끝나면 서로 다른 사용자 스토리를 병렬로 진행할 수 있다.
- 같은 파일을 수정하거나 미완료 선행 작업에 의존하는 작업에는 [P]를 붙이지 않는다.

## 한국어 병렬 실행 예시: 사용자 스토리 1

```text
Task: "tests/contract/test_[name].py의 [계약] 테스트"
Task: "tests/integration/test_[name].py의 [사용자 여정] 통합 테스트"

Task: "src/models/[entity1].py의 [Entity1] 모델"
Task: "src/models/[entity2].py의 [Entity2] 모델"
```

## 한국어 구현 전략

### MVP 우선

1. 설정을 완료한다.
2. 모든 스토리를 차단하는 공통 기반을 완료한다.
3. 사용자 스토리 1을 완료한다.
4. 멈추고 사용자 스토리 1을 독립 검증한다.
5. 승인된 환경과 승격 게이트 범위에서만 데모 또는 배포한다.

### 점진 제공

1. 설정과 공통 기반을 완료한다.
2. 사용자 스토리 1을 추가하고 독립 테스트한다.
3. 사용자 스토리 2를 추가하고 독립 테스트한다.
4. 사용자 스토리 3을 추가하고 독립 테스트한다.
5. 각 증분이 앞선 스토리를 깨뜨리지 않는지 회귀 검증한다.

### 병렬 팀 전략

1. 팀이 설정과 공통 기반을 함께 완료한다.
2. 공통 기반 뒤 담당자가 서로 다른 사용자 스토리를 병렬로 구현한다.
3. 각 스토리를 독립 검증한 뒤 통합한다.

## 한국어 메모

- [P]는 다른 파일을 수정하고 선행 의존성이 없는 작업만 뜻한다.
- [Story] 레이블은 요구사항과 사용자 스토리 추적에 사용한다.
- 테스트 실패를 확인하고 구현한 뒤 전체 테스트를 다시 실행한다.
- 작업 또는 논리적 작업 묶음마다 변경 증거를 남긴다.
- 모호한 작업, 같은 파일 충돌과 독립성을 깨는 교차 스토리 의존성을 피한다.

---

## AI-Structured Tasks: [FEATURE NAME]

**Input**: Design documents from `/specs/[###-feature-name]/`

**Prerequisites**: approved spec.md with user-approval evidence, constitution-compliant plan.md,
research.md, data-model.md, and contracts/

**Tests**: Tests are REQUIRED for parsing, orders, positions, balances, risk, accounting,
reconciliation, strategy scoring, promotion gates, and secret/authorization boundaries.
Write tests first, observe the expected failure, then implement and re-run.

<!--
Project formatting rule: generated Markdown MUST present Korean guidance first,
followed by a separated AI-structured English section.
-->

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies)
- **[Story]**: Which user story this task belongs to (e.g., US1, US2, US3)
- Include exact file paths in descriptions

## Path Conventions

- **Single project**: `src/`, `tests/` at repository root
- **Web app**: `backend/src/`, `frontend/src/`
- **Mobile**: `api/src/`, `ios/src/` or `android/src/`
- Paths shown below assume single project - adjust based on plan.md structure

<!--
  ============================================================================
  IMPORTANT: The tasks below are SAMPLE TASKS for illustration purposes only.

  The /speckit-tasks command MUST replace these with actual tasks based on:
  - User stories from spec.md (with their priorities P1, P2, P3...)
  - Feature requirements from plan.md
  - Entities from data-model.md
  - Endpoints from contracts/

  Tasks MUST be organized by user story so each story can be:
  - Implemented independently
  - Tested independently
  - Delivered as an MVP increment

  DO NOT keep these sample tasks in the generated tasks.md file.
  ============================================================================
-->

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: Project initialization and basic structure

- [ ] T001 Create project structure per implementation plan
- [ ] T002 Initialize [language] project with [framework] dependencies
- [ ] T003 [P] Configure linting, formatting, and test tools

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: Core infrastructure that MUST be complete before ANY user story can be implemented

**⚠️ CRITICAL**: No user story work can begin until this phase is complete

Examples of foundational tasks (adjust based on your project):

- [ ] T004 Setup database schema and migrations framework
- [ ] T005 [P] Implement authentication/authorization framework
- [ ] T006 [P] Setup API routing and middleware structure
- [ ] T007 Create base models/entities that all stories depend on
- [ ] T008 Configure error handling and logging infrastructure
- [ ] T009 Setup environment configuration management
- [ ] TXXX Implement and test persistent order-intent state transitions and duplicate prevention
- [ ] TXXX Implement and test reconciliation after timeouts, restarts, and stream reconnects
- [ ] TXXX Implement and test Kill Switch, live lock, and risk-limit enforcement
- [ ] TXXX Configure isolated secrets with withdrawal permission prohibited

**Checkpoint**: Foundation ready - user story implementation can now begin in parallel

---

## Phase 3: User Story 1 - [Title] (Priority: P1) 🎯 MVP

**Goal**: [Brief description of what this story delivers]

**Independent Test**: [How to verify this story works on its own]

### Tests for User Story 1 (REQUIRED for trading-critical behavior) ⚠️

> **NOTE: Write these tests FIRST, ensure they FAIL before implementation**

- [ ] T010 [P] [US1] Contract test for [endpoint] in tests/contract/test_[name].py
- [ ] T011 [P] [US1] Integration test for [user journey] in tests/integration/test_[name].py

### Implementation for User Story 1

- [ ] T012 [P] [US1] Create [Entity1] model in src/models/[entity1].py
- [ ] T013 [P] [US1] Create [Entity2] model in src/models/[entity2].py
- [ ] T014 [US1] Implement [Service] in src/services/[service].py (depends on T012, T013)
- [ ] T015 [US1] Implement [endpoint/feature] in src/[location]/[file].py
- [ ] T016 [US1] Add validation and error handling
- [ ] T017 [US1] Add audit and operational logging for user story 1

**Checkpoint**: At this point, User Story 1 should be fully functional and testable independently

---

## Phase 4: User Story 2 - [Title] (Priority: P2)

**Goal**: [Brief description of what this story delivers]

**Independent Test**: [How to verify this story works on its own]

### Tests for User Story 2 (REQUIRED for trading-critical behavior) ⚠️

- [ ] T018 [P] [US2] Contract test for [endpoint] in tests/contract/test_[name].py
- [ ] T019 [P] [US2] Integration test for [user journey] in tests/integration/test_[name].py

### Implementation for User Story 2

- [ ] T020 [P] [US2] Create [Entity] model in src/models/[entity].py
- [ ] T021 [US2] Implement [Service] in src/services/[service].py
- [ ] T022 [US2] Implement [endpoint/feature] in src/[location]/[file].py
- [ ] T023 [US2] Integrate with User Story 1 components (if needed)

**Checkpoint**: At this point, User Stories 1 AND 2 should both work independently

---

## Phase 5: User Story 3 - [Title] (Priority: P3)

**Goal**: [Brief description of what this story delivers]

**Independent Test**: [How to verify this story works on its own]

### Tests for User Story 3 (REQUIRED for trading-critical behavior) ⚠️

- [ ] T024 [P] [US3] Contract test for [endpoint] in tests/contract/test_[name].py
- [ ] T025 [P] [US3] Integration test for [user journey] in tests/integration/test_[name].py

### Implementation for User Story 3

- [ ] T026 [P] [US3] Create [Entity] model in src/models/[entity].py
- [ ] T027 [US3] Implement [Service] in src/services/[service].py
- [ ] T028 [US3] Implement [endpoint/feature] in src/[location]/[file].py

**Checkpoint**: All user stories should now be independently functional

---

[Add more user story phases as needed, following the same pattern]

---

## Phase N: Polish & Cross-Cutting Concerns

**Purpose**: Improvements that affect multiple user stories

- [ ] TXXX [P] Documentation updates in docs/
- [ ] TXXX Code cleanup and refactoring
- [ ] TXXX Performance optimization across all stories
- [ ] TXXX [P] Optional additional unit tests for non-trading-critical behavior in tests/unit/
- [ ] TXXX Security hardening including credential-leak scanning
- [ ] TXXX Validate quickstart.md and every applicable promotion gate with linked evidence

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: No dependencies - can start immediately
- **Foundational (Phase 2)**: Depends on Setup completion - BLOCKS all user stories
- **User Stories (Phase 3+)**: All depend on Foundational phase completion
  - User stories can then proceed in parallel (if staffed)
  - Or sequentially in priority order (P1 → P2 → P3)
- **Polish (Final Phase)**: Depends on all desired user stories being complete

### User Story Dependencies

- **User Story 1 (P1)**: Can start after Foundational (Phase 2) - No dependencies on other stories
- **User Story 2 (P2)**: Can start after Foundational (Phase 2) - May integrate with US1 but should be independently testable
- **User Story 3 (P3)**: Can start after Foundational (Phase 2) - May integrate with US1/US2 but should be independently testable

### Within Each User Story

- Trading-critical tests MUST be written and observed failing before implementation
- Optional non-trading-critical tests, when included, MUST also be written and observed failing first
- Models before services
- Services before endpoints
- Core implementation before integration
- Story complete before moving to next priority

### Parallel Opportunities

- All Setup tasks marked [P] can run in parallel
- All Foundational tasks marked [P] can run in parallel (within Phase 2)
- Once Foundational phase completes, all user stories can start in parallel (if team capacity allows)
- All tests for a user story marked [P] can run in parallel
- Models within a story marked [P] can run in parallel
- Different user stories can be worked on in parallel by different team members

---

## Parallel Example: User Story 1

```bash
# Launch all required trading-critical tests for User Story 1 together:
Task: "Contract test for [endpoint] in tests/contract/test_[name].py"
Task: "Integration test for [user journey] in tests/integration/test_[name].py"

# Launch all models for User Story 1 together:
Task: "Create [Entity1] model in src/models/[entity1].py"
Task: "Create [Entity2] model in src/models/[entity2].py"
```

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. Complete Phase 1: Setup
2. Complete Phase 2: Foundational (CRITICAL - blocks all stories)
3. Complete Phase 3: User Story 1
4. **STOP and VALIDATE**: Test User Story 1 independently
5. Deploy or demonstrate only in an approved environment and within passed promotion gates

### Incremental Delivery

1. Complete Setup + Foundational → Foundation ready
2. Add User Story 1 → Test independently → Deploy/Demo only within approved gates (MVP)
3. Add User Story 2 → Test independently → Deploy/Demo only within approved gates
4. Add User Story 3 → Test independently → Deploy/Demo only within approved gates
5. Each story adds value without breaking previous stories

### Parallel Team Strategy

With multiple developers:

1. Team completes Setup + Foundational together
2. Once Foundational is done:
   - Developer A: User Story 1
   - Developer B: User Story 2
   - Developer C: User Story 3
3. Stories complete and integrate independently

---

## Notes

- [P] tasks = different files, no dependencies
- [Story] label maps task to specific user story for traceability
- Each user story should be independently completable and testable
- Verify tests fail before implementing
- Commit after each task or logical group
- Stop at any checkpoint to validate story independently
- Avoid: vague tasks, same file conflicts, cross-story dependencies that break independence
