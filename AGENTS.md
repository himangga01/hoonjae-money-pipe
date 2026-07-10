# 에이전트 작업 지침

## 한국어

- 새 Markdown 문서는 사용자가 이해할 수 있는 한국어 내용을 먼저 작성한다.
- 한국어 내용 뒤에 구분선을 두고 AI가 안정적으로 파싱할 수 있는 구조화 영문을 작성한다.
- 거래·위험·회계·승격 로직은 `.specify/memory/constitution.md`를 최우선으로 따른다.
- 기능 명세 승인 전에는 구현 계획이나 제품 코드를 작성하지 않는다.
- 실거래는 기본 잠금이며 테스트 결과나 수익률을 근거 없이 성공으로 표현하지 않는다.
- API 키, 비밀키, Telegram 봇 토큰과 사용자 식별자는 저장소·로그·문서에 기록하지 않는다.
- 주문 관련 변경은 중복 주문, 부분체결, 재연결, 손절과 Kill Switch 테스트를 포함해야 한다.

---

## AI-Structured Instructions

- `DOC_LANGUAGE_ORDER`: Korean stakeholder content first, structured English second.
- `GOVERNANCE_SOURCE`: `.specify/memory/constitution.md`.
- `WORKFLOW_GATE`: specification approval precedes planning; planning precedes implementation.
- `LIVE_DEFAULT`: locked.
- `SECRET_POLICY`: never commit or print exchange credentials, bot tokens, or private user identifiers.
- `TRADING_CHANGE_EVIDENCE`: duplicate-order, partial-fill, reconnect, stop-loss, and Kill Switch tests,
  plus reconciliation behavior, risk impact, and promotion evidence, are required.
