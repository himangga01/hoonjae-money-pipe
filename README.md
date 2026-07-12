# Hoonjae Money Pipe

## 한국어

Gate의 USDT 현물과 무기한 선물을 Telegram에서 제어하는 개인용 Python 자동거래 서비스의
설계 저장소다. 현재는 **명세·설계 승인 완료, 구현 계획 착수 전**이며 제품 코드와 실거래 기능은
아직 없다.

### 현재 문서

- [프로젝트 헌장](.specify/memory/constitution.md)
- [기능 명세](specs/001-personal-crypto-trading/spec.md)
- [요구사항 품질 체크리스트](specs/001-personal-crypto-trading/checklists/requirements.md)
- [상세 설계](docs/superpowers/specs/2026-07-10-personal-crypto-trading-design.md)
- [2회 비판 검토 및 수용 기록](docs/reviews/2026-07-12-two-pass-critical-review.md)
- [사용자 명시 승인 기록](docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md)

### 워크플로

`헌장 → 기능 명세 → 사용자 검토 → 구현 계획 → 작업 목록 → 구현·검증`

실거래는 백테스트, 완전 미사용 검증 구간, 테스트넷과 사용자 승인을 모두 통과하기 전까지 잠긴다.

---

## AI-Structured English

```yaml
project: hoonjae-money-pipe
status: specification_and_design_approved
approval_date: 2026-07-12
approval_evidence: docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md
next_gate: implementation_planning
runtime: not_implemented
live_trading: locked_and_not_implemented
workflow: [constitution, specification, user_review, plan, tasks, implementation, verification]
primary_docs:
  constitution: .specify/memory/constitution.md
  specification: specs/001-personal-crypto-trading/spec.md
  requirements_checklist: specs/001-personal-crypto-trading/checklists/requirements.md
  design: docs/superpowers/specs/2026-07-10-personal-crypto-trading-design.md
  critical_review: docs/reviews/2026-07-12-two-pass-critical-review.md
  approval_record: docs/approvals/2026-07-12-personal-crypto-trading-spec-approval.md
```
