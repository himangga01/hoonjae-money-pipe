# 기능 명세: 개인용 Telegram Gate 자동거래 서비스

**Feature Branch**: `N/A (명세 승인 후 생성)`

**Created**: 2026-07-10

**Status**: Draft — 사용자 검토 대기

**Input**: Gate의 USDT 현물·무기한 선물을 Telegram만으로 제어하고, 자연어 시그널과
검증된 자동 전략을 백테스트·테스트넷·제한된 실거래 단계로 운영하는 개인용 서비스

## 한국어 이해관계자 명세

### 목표

한 명의 사용자가 Telegram에서 자연어 시그널을 검토·실행하고, 계좌와 주문의 모든 중요
변화를 실시간으로 확인하며, 검증된 전략만 자동매매로 승격할 수 있게 한다. 서비스는 수익을
보장하지 않으며, 수익률보다 오주문·중복 주문·과도한 손실과 강제청산 방지를 우선한다.

### 사용자 시나리오와 테스트

#### 사용자 스토리 1 — 자연어 시그널로 안전하게 주문한다 (Priority: P1)

사용자는 Telegram에 한국어 설명과 여러 가격 구간이 섞인 시그널을 붙여 넣는다. 서비스는
USDT 블록만 구조화하고, 현물 또는 선물 하나와 총 USDT 금액을 선택하게 한 뒤 검증된
미리보기를 제공한다. 사용자가 일회용 확인을 눌렀을 때만 주문을 실행한다.

**우선순위 이유**: 사용자가 요구한 핵심 거래 UX이며, 잘못된 해석이 직접 손실로 이어진다.

**독립 테스트**: Gate 테스트넷 또는 거래소를 모사한 환경에서 ASTR·VVV 예시를 입력하고,
파싱 결과·차단 사유·주문 의도·사용자 확인을 검증할 수 있다.

**인수 시나리오**:

1. **Given** 허용된 사용자가 `/USDT`와 `/원화` 블록을 함께 보냈을 때,
   **When** 메시지를 구조화하면, **Then** `/원화` 블록의 모든 가격과 비중은 결과에서 제외된다.
2. **Given** `현물/선물 LONGx4-5`가 입력되었을 때, **When** 미리보기를 만들면,
   **Then** 현물과 선물 중 하나만 선택할 수 있고 선물 기본 레버리지는 4배다.
3. **Given** 사용자가 현물을 선택했을 때, **When** USDT 금액을 입력하면,
   **Then** 그 금액은 현물 매수 예산이며 레버리지는 적용되지 않는다.
4. **Given** 사용자가 선물을 선택했을 때, **When** USDT 금액을 입력하면,
   **Then** 그 금액은 증거금 예산이고 주문 규모와 최대 손실 위험이 함께 표시된다.
5. **Given** 목표가에 별도 비중이 없을 때, **When** 진입 수량이 체결되면,
   **Then** 실제 체결 수량을 유효 목표가 수로 균등 배분하고 마지막 목표가가 반올림 잔량을 가진다.
6. **Given** 손절가가 발동했을 때, **When** 보유 잔량이 있으면,
   **Then** 미체결 진입과 남은 목표 주문의 취소·동시 체결을 재조정하고 의도 소유 잔여 수량을
   전부 손절해 0으로 만들며, 거래소 장애 시에는 latched critical 상태로 재시도를 계속한다.
7. **Given** 목표가가 `0.0073` 다음 `0.32`처럼 이상하거나 LONG 손절가가 진입가보다 높을 때,
   **When** 검증하면, **Then** 주문 실행을 차단하고 수정할 필드를 알려준다.

---

#### 사용자 스토리 2 — 모든 거래 상태를 Telegram에서 통제한다 (Priority: P1)

사용자는 Telegram에서 잔고, 가용 금액, 미체결 주문, 체결, 현물 보유, 선물 포지션, 레버리지,
평균 진입가, 미실현·실현 손익, 수수료, 펀딩비, 목표·손절 상태와 시스템 건강 상태를 확인한다.
사용자는 주문 취소, 잔여 전량 매도·손절, 전략 중지와 긴급 정지를 실행할 수 있다.

**우선순위 이유**: 포털이 없으므로 Telegram이 유일한 제어·복구 화면이다.

**독립 테스트**: 주문 생성부터 부분체결, 익절, 손절, 취소, 재시작 복구까지의 이벤트를 주입하고
Telegram 리포트와 사용 가능한 제어 동작을 검증한다.

**인수 시나리오**:

1. **Given** 주문 또는 포지션 상태가 바뀌었을 때, **When** 거래소 이벤트를 확인하면,
   **Then** 사용자는 상태·수량·가격·비용·손익·다음 동작을 포함한 리포트를 받는다.
2. **Given** 연결이 끊겼다가 복구되었을 때, **When** 계좌 상태를 재확인하면,
   **Then** 누락 이벤트를 보완하고 실제 거래소 상태와 내부 상태의 차이를 보고한다.
3. **Given** 긴급 정지가 활성화되었을 때, **When** 새 주문 신호가 발생하면,
   **Then** 새 위험 노출은 생성되지 않고 사용자는 차단 이유와 기존 노출을 확인한다.

---

#### 사용자 스토리 3 — 전략을 7년 데이터로 비교하고 점수화한다 (Priority: P2)

사용자는 BTC와 ETH의 최근 7년 또는 해당 시장이 실제 존재한 최대 기간을 대상으로 여러 전략을
동일한 비용·위험 가정에서 비교한다. 각 결과는 수익률뿐 아니라 최대 낙폭, 위험조정 성과,
구간별 안정성, 거래 횟수, 비용 민감도와 과최적화 위험을 포함한 점수표로 제공된다.

**우선순위 이유**: 검증되지 않은 공개 전략이나 AI 아이디어를 실거래에 연결하지 않기 위해 필요하다.

**독립 테스트**: 고정된 데이터 스냅샷과 전략 버전으로 검증을 반복하고 동일 결과·점수·승격 판정을
얻는지 확인한다.

**인수 시나리오**:

1. **Given** 전략 후보가 등록되었을 때, **When** 백테스트를 실행하면,
   **Then** 수수료·슬리피지·펀딩비·부분체결 가정이 포함된 순성과를 계산한다.
2. **Given** 여러 파라미터 조합이 있을 때, **When** 전략을 평가하면,
   **Then** 최고 수익 한 점이 아니라 인접 범위의 안정성과 최종 완전 미사용 검증 구간
   (untouched final holdout)을 함께 평가한다.
3. **Given** 시장이 7년보다 늦게 시작했을 때, **When** 데이터를 구성하면,
   **Then** 존재하지 않은 기간을 합성하지 않고 실제 사용 기간과 결측 사유를 표시한다.

---

#### 사용자 스토리 4 — 합격한 전략만 자동매매로 승격한다 (Priority: P3)

사용자는 합격한 특정 전략 버전을 Telegram에서 테스트넷 자동매매로 켜고 끌 수 있다. 백테스트,
미사용 검증 구간과 테스트넷 기준을 모두 통과한 뒤 사용자가 별도로 승인해야 제한된 실거래를
활성화할 수 있다. 라이브 전략은 실행 중에 스스로 코드를 바꾸지 않는다.

**우선순위 이유**: 자동 수익화 목표를 제공하지만 안전한 수동 주문과 검증 기반이 먼저 필요하다.

**독립 테스트**: 합격·불합격 점수표와 테스트넷 이력을 준비하고, 승격·거부·중지·롤백 상태 전이를
검증한다.

**인수 시나리오**:

1. **Given** 한 가지 합격 기준이라도 충족하지 못한 전략일 때, **When** 실거래 활성화를 요청하면,
   **Then** 활성화가 거부되고 부족한 증거가 표시된다.
2. **Given** 모든 기준을 통과한 전략일 때, **When** 사용자가 위험 한도와 버전을 확인하면,
   **Then** 제한된 실거래 후보로만 승격되고 전역 Kill Switch가 유지된다.
3. **Given** 손실·오류·상태 불일치 한도를 넘었을 때, **When** 자동 전략이 실행 중이면,
   **Then** 신규 주문을 중지하고 사용자에게 즉시 알리며 안전한 복구 절차로 전환한다.

### 경계 상황

- 허용되지 않은 Telegram 사용자, 그룹 채팅, 변경 가능한 사용자명에서 명령이 도착한다.
- 동일 Telegram 업데이트 또는 확인 버튼이 재전송·중복 클릭된다.
- 확인 후 제출 직전에 가격이 0.5% 넘게 변하거나 잔고·포지션 모드가 달라진다.
- 심볼이 Gate 현물에는 있지만 선물에는 없거나 그 반대다.
- SHORT 시그널에서 현물이 선택되거나 현물 시그널에 레버리지가 포함된다.
- 진입 비중 합계가 100%가 아니고 목표·손절 가격 방향이 LONG/SHORT과 맞지 않는다.
- 최소 주문 수량, 가격 단위, 계약 승수 또는 가용 증거금 때문에 일부 구간을 주문할 수 없다.
- 일부 진입만 체결된 상태에서 목표 또는 손절이 발동한다.
- 주문 제출 타임아웃 뒤 실제 거래소에는 주문이 존재하지만 응답만 누락된다.
- WebSocket 이벤트가 끊기거나 순서가 뒤바뀌고, 재시작 중 체결이 발생한다.
- 손절 주문 자체가 부분체결되거나 거절된다.
- 거래소 점검, 시계 오차, API 제한, 데이터 지연 또는 비정상 가격 급변이 발생한다.
- 선물 포지션이 강제청산 또는 자동 디레버리징을 겪는다.
- 데이터셋에 결측·중복·시간대 오류·미래 데이터 누출·생존편향이 존재한다.
- 한 전략의 성과가 한 해, 한 거래 또는 한 파라미터에 지나치게 의존한다.

### 기능 요구사항

- **FR-001**: 서비스는 정확히 한 명의 허용된 Telegram 숫자 사용자 ID와 private chat만 인증해야 한다.
- **FR-002**: 서비스는 수신 원문과 `/USDT`, `/원화`, 설명 블록을 구분해야 한다.
- **FR-003**: 서비스는 `/원화` 블록을 주문 필드와 계산에서 완전히 제외해야 한다.
- **FR-004**: 서비스는 심볼, 방향, 시장 후보, 레버리지, 진입 구간·비중, 목표가, 손절가와
  `현재가` 조건을 구조화해야 한다.
- **FR-005**: 서비스는 모호하거나 이상한 필드를 추측 실행하지 않고 수정 가능한 오류로 반환해야 한다.
- **FR-006**: 사용자는 한 주문 의도에 현물 또는 선물 중 하나만 선택할 수 있어야 한다.
- **FR-007**: SHORT은 선물에서만 허용하고 현물은 long-only로 제한해야 한다.
- **FR-008**: 레버리지 범위는 낮은 값을 선택하고 미리보기에 표시해야 한다.
- **FR-009**: 사용자는 각 수동 시그널마다 총 USDT 예산을 입력해야 한다.
- **FR-010**: 미리보기는 진입별 금액·수량, 목표별 익절 수량, 손절, 수수료·슬리피지 추정,
  선물 증거금·명목 노출과 최악의 계획 손실을 표시해야 한다.
- **FR-011**: 사용자 확인은 일회용이어야 하고 60초 뒤 또는 관련 상태 변경 시 만료되어야 한다.
- **FR-012**: 확인 후 가격이 미리보기보다 0.5% 넘게 불리해지면 새 미리보기를 요구해야 한다.
- **FR-013**: `제시가 혹은 현재가`에서 LONG은 제시가보다 비싼 추격 진입을, SHORT은 제시가보다
  낮은 추격 진입을 기본적으로 금지해야 한다.
- **FR-014**: 목표 비중이 없으면 실제 체결 수량을 목표 수로 균등 배분해야 한다.
- **FR-015**: 손절이 발동하면 Intent를 EXITING으로 고정하고, 미체결 진입과 남은 목표 주문의
  취소·동시 체결을 재조정한 뒤 권위 계좌에서 의도 소유 잔량을 다시 계산해야 한다. 각 잔량
  손절은 `(intent, protection generation, exit attempt sequence)` 고유 ID를 사용하고 한 번에 하나의
  fenced close만 열어야 한다. 늦은 체결에는 다음 attempt sequence를 발급해 잔량 0 또는 latched
  critical에 도달할 때까지 반복해야 한다.
- **FR-016**: 서비스는 매수, 매도, SHORT 진입, 익절 종료, 손절, 주문 취소, 잔여 전량 종료와
  긴급 정지를 지원해야 한다.
- **FR-017**: 서비스는 주문, 체결, 잔고, 포지션, 비용, 펀딩, 손익, 위험 한도와 건강 상태를
  Telegram에서 조회·보고해야 한다.
- **FR-018**: 모든 주문은 제출 전에 영속적인 주문 의도와 고유 상관 식별자를 가져야 한다.
- **FR-019**: 타임아웃 또는 재연결 뒤에는 실제 계좌 상태를 먼저 재조정하고 주문을 맹목적으로
  재시도해서는 안 된다.
- **FR-020**: 서비스는 사용자가 요청한 자동 전략 버전을 활성화·중지·롤백할 수 있어야 한다.
- **FR-021**: 자동 전략 주문은 승인된 전략 버전, RiskPolicy 버전, 거래 모드와 데이터 상태를
  기록해야 한다.
- **FR-022**: 서비스는 데이터셋·전략·RiskPolicy·백테스트·점수 공식·점수표·승격 결정을 버전
  관리해야 하며 하나라도 바뀌면 새 승격 판정을 요구해야 한다.
- **FR-023**: 서비스는 각 거래와 전략의 일간·주간·월간 성과 리포트를 제공해야 한다.
- **FR-024**: 서비스는 수신 원문을 메모리에서 비밀 탐지·비가역 마스킹한 뒤에만 영속화해야 한다.
  마스킹 전 원문은 디스크·로그·감사 기록에 쓰지 않고, Telegram 응답과 오류에도 비밀값을
  노출하지 않아야 한다.
- **FR-025**: 주문 의도, 주문 구간, 거래소 주문, 체결, 보호 세대와 exit attempt sequence는 각각
  고유 식별자와 상태를 가져야 하며, 체결은 체결 ID로 중복 제거하고 주문 업데이트는 상태 버전까지
  구분해야 한다.
- **FR-026**: 보호 손절 제출 권한은 한 시점에 하나의 fenced owner만 가져야 한다. 거래소 조건
  손절을 기본 소유자로 사용하고, 로컬 감시는 재조정으로 보호 주문 부재를 확인하고 lease를
  인수한 경우에만 대체 손절을 제출해야 한다.
- **FR-027**: 시장 선택은 `quote=USDT` 현물 또는 `settle=USDT` 무기한 선물만 허용하고,
  USDC·인버스·만기형 계약을 같은 티커라는 이유로 선택해서는 안 된다.

### 안전과 위험 요구사항

- **SR-001**: 실거래는 기본 잠금이며 모든 승격 기준과 사용자의 별도 승인을 통과하기 전에는
  활성화할 수 없다.
- **SR-002**: AI 출력은 거래소 주문을 직접 생성할 수 없고 결정론적 검증·정책 계층을 통과해야 한다.
- **SR-003**: 실거래 현물, 실거래 선물과 테스트넷 자격 증명을 분리해야 한다.
- **SR-004**: 거래 자격 증명에는 출금·지갑 권한을 부여해서는 안 되며 IP 허용 목록을 강제해야 한다.
- **SR-005**: Kill Switch는 일일 실현+미실현 손실 2% 이상, 라이브 고점 대비 낙폭 5% 이상,
  열린 포지션 중 시장 또는 계좌 상태 데이터가 10초 넘게 오래됨, 시계 오차 5초 초과,
  주문 결과 불명 또는 계좌 상태 불일치가 30초 넘게 미해결됨, 중복 주문·비밀 유출 의심,
  손절 실패, 강제청산 또는 자동 디레버리징(ADL) 중 하나가 발생하면 즉시 신규 위험 주문을 차단해야 한다.
- **SR-006**: Kill Switch는 신규 노출을 차단하고 봇 소유 미체결 노출 증가 주문만 취소·재조정하며,
  유효한 보호 목표·손절과 계좌 재조정은 유지해야 한다. 손절 실패, 예상 밖 반대 포지션,
  계정 침해 또는 사용자 명시 명령에서만 fenced 긴급 종료를 수행하고, 원인 해결·계좌 확인 전까지
  latched 상태를 유지해야 한다.
- **SR-007**: 선물의 노출 감소와 손절은 반대 방향 신규 포지션을 만들지 않도록 보장해야 한다.
- **SR-008**: 사용자의 위험 한도 상향과 실거래 잠금 해제는 Telegram에서 재인증·재확인해야 한다.
- **SR-009**: 수량, 금액, 수수료와 손익은 거래소 정밀도를 보존해야 한다.
- **SR-010**: 강제청산과 자동 디레버리징(ADL)은 정상 손절과 구분된 최상위 위험 사건으로 즉시
  보고하고 전략을 중지·강등해야 한다.
- **SR-011**: v1 선물은 isolated margin, auto-add-margin off, 계약별 단일 활성 소유자를 강제해야
  한다. 미리보기는 유지증거금·강제청산 거리·gap 스트레스 손실을 표시하고 계획 손실이 보장값이
  아님을 알려야 한다.
- **SR-012**: v1은 봇 전용 subaccount와 sole-writer 정책을 사용해야 한다. 외부·고아 주문이나
  포지션은 자동 취소하지 않고 `EXTERNAL/ORPHANED`로 표시해 신규 위험을 차단하고 사용자 확인을
  요구해야 한다.
- **SR-013**: 주문 확인만으로 하드 위험 한도를 우회할 수 없다. 확인 시 계좌·심볼별 노출을
  예약하고 제출 직전에 실제 거래소 상태와 하드 한도를 다시 검사해야 한다.

### 검증과 승격 요구사항

- **VR-001**: BTC와 ETH 현물은 최근 7년을 기본 평가 기간으로 사용해야 한다.
- **VR-002**: 선물은 실제 계약 상장 이후의 최대 가용 기간만 사용하고 존재하지 않은 기간을
  합성해서는 안 된다.
- **VR-003**: 모든 전략 평가는 수수료, 슬리피지, 펀딩비, 부분체결과 주문 지연의 보수적 가정을
  포함해야 한다.
- **VR-004**: 시간 순서를 지킨 워크포워드 구간과 최종 완전 미사용 검증 구간
  (untouched final holdout)을 분리해야 한다. 전략·파라미터·RiskPolicy는 이 구간을 열기 전에
  동결하며 결과를 본 뒤 변경하면 해당 구간을 다시 승격 판정에 사용해서는 안 된다.
- **VR-005**: 전략 점수는 버전 `SCORE_V1`의 100점 공식을 사용해야 한다. 수익성 25점,
  위험 25점, 안정성 20점, 비용 내성 15점, 실행 현실성 10점, 단순성 5점으로 구성하고 아래
  정규화 공식을 적용해 소수 둘째 자리로 반올림해야 한다. RiskPolicy 버전은 점수 입력의 일부다.

```text
clamp(x) = min(1, max(0, x))
profitability = 12.5*clamp(CAGR/0.50) + 12.5*clamp((ProfitFactor-1.0)/1.0)
risk = 12.5*clamp(1-MDD/0.20) + 12.5*clamp(Calmar/3.0)
stability = 10*positive_walk_forward_ratio + 10*clamp(1-largest_positive_segment_share)
cost_resilience = 15*clamp(stressed_net_return/base_net_return)
execution_realism = 5*clamp(completed_trades/100) + 5*clamp(1-unfillable_order_ratio)
simplicity = 5*clamp(1-free_parameter_count/10)
SCORE_V1 = round(sum(all_components), 2)
```

**`SCORE_V1` 계산 계약**:

- `evaluation_manifest`는 겹치지 않는 각 워크포워드 OOS 구간과 한 번만 공개한 최종 완전 미사용
  검증 구간의 UTC `[start, end)`, 데이터셋·전략·RiskPolicy·비용 모델 버전과 해시를 고정한다.
  준비 구간은 지표 계산에만 사용하고 점수에서 제외한다. 각 점수 구간은 동일한 정규화 자본으로
  시작·종료 노출 0을 강제하고 경계 종료 비용을 포함한다.
- 점수 모집단은 manifest의 모든 OOS 구간과 최종 검증 구간을 시간순으로 연결한 순비용 일별 수익률,
  실행 이벤트와 intent 단위 완료 거래다. 모든 비율은 0.01이 1%인 무차원 값이다.
- `scored_calendar_days`는 manifest의 점수 구간별 초 수 합계를 86,400으로 나눈 값이며,
  `CAGR = product(1 + daily_net_return)^(365.2425 / scored_calendar_days) - 1`이다. `MDD`는
  연결된 mark-to-market 자산 곡선의 모든 입력 봉 종가와 실행 이벤트에서 계산한 최대 peak-to-trough
  비율이다. `Calmar = CAGR/MDD`이며 `MDD=0, CAGR>0`일 때 점수 입력만 3.0으로 고정한다.
- `ProfitFactor`는 완료 intent의 양의 순손익 합계를 음의 순손익 절댓값 합계로 나눈 값이다. 손실이
  없고 이익이 있으면 보고값은 무한대, 점수 입력은 2.0이며, 완료 거래가 없으면 0이다. 하드 게이트
  `Sharpe`는 UTC 일별 순수익률, 무위험 수익률 0, 표본 표준편차와 `sqrt(365)`로 계산한다.
- `positive_walk_forward_ratio`는 최종 검증 구간을 제외한 OOS 구간 중 순수익이 0보다 큰 구간 비율이다.
  `largest_positive_segment_share`는 동일 시작 자본 기준 양의 OOS 구간 순이익 합계에서 가장 큰
  양의 구간 순이익이 차지하는 비율이며 양의 구간이 없으면 1이다.
- `base_net_return`은 점수 모집단의 기하 누적 순수익이다. `stressed_net_return`은 같은 manifest와
  후보를 다시 실행하되 수수료율과 슬리피지 값만 각각 1.5배로 하고 펀딩비 등 다른 입력을 그대로 둔
  기하 누적 순수익이다. `SCORE_V1`은 이 비율을 포함한 단 하나의 동결 점수이며 별도 스트레스 점수는 없다.
- `completed_trades`는 intent 소유 노출이 0에서 시작해 다시 0이 된 round trip 수다. 다중 진입·목표와
  부분체결도 한 intent면 한 거래다. `unfillable_order_ratio`는 결정론적 유효 기간 안에 체결량 0으로
  종료된 주문 구간 수를 제출 주문 구간 수로 나눈 값이며 제출이 없으면 1이다.
- `free_parameter_count`는 기록된 전체 trial에서 둘 이상의 값을 시험한 전략·RiskPolicy 독립 차원의
  수다. 숫자·범주·불리언과 조건부 차원을 포함하고, 조정 불가능한 거래소 메타데이터는 제외한다.
- 계산은 최소 28자리 Decimal 정밀도로 중간 반올림 없이 수행하고 최종 합계만 decimal
  `ROUND_HALF_EVEN`으로 소수 둘째 자리까지 반올림한다. 계산 불가능한 구성요소는 0점이며,
  계산 불가능한 하드 게이트 지표는 승격 실패다.
- multiple-testing은 모든 trial 수를 포함한 논문 방식의 버전 고정 `DSR_V1`과 `PBO_CSCV_V1`을
  사용한다. PBO는 시간순 OOS trial 행렬을 10개 연속 구간으로 나누되 크기는 최대 1만 차이 나고
  앞 구간부터 나머지 행을 하나씩 배정한 뒤 가능한 5/5 조합 252개를 평가한다. 알고리즘 버전과
  입력 행렬 해시는 scorecard에 보존한다.
- `ROLLING_SCORE_V1`은 승격에 사용하지 않는 강등 전용 지표다. 평가 시각 기준 최근 30일과 최근
  완료 거래 30회를 모두 포함하도록 더 이른 시작점을 택하고 5개 동일 UTC 기간으로 나눠 같은 공식을
  적용한다. 실제 체결을 base로, 수수료·슬리피지 1.5배 재생을 stressed로 사용하며 동결된
  RiskPolicy와 `free_parameter_count`를 유지한다.

- **VR-006**: 실거래 후보는 비용 반영 후 최종 완전 미사용 검증 구간 순수익이 양수이고,
  워크포워드 구간의 70% 이상이 양수이며, 이익계수 1.20 이상, Sharpe 1.0 이상, 최대 낙폭
  20% 이하, Deflated Sharpe Ratio 0 초과, backtest-overfitting 확률 20% 이하,
  강제청산과 자동 디레버리징(ADL) 0회를 만족해야 한다.
- **VR-007**: 테스트넷은 최소 30일과 완료 거래 30회 중 더 늦은 시점까지 수행해야 한다.
- **VR-008**: 테스트넷 기간에는 순성과가 양수이고 중복 주문, 미해결 상태 불일치, 비밀 유출,
  강제청산과 자동 디레버리징(ADL)이 0건이어야 한다.
- **VR-009**: 1.5배 비용 입력을 포함한 단일 동결 `SCORE_V1`이 70점 이상이고
  `stressed_net_return`이 0보다 커야 테스트넷 후보가 된다.
- **VR-010**: 실거래 첫 승격은 사용자가 지정한 제한된 노출로 시작하며 한도 증가는 별도 승격으로 본다.
- **VR-011**: 제한된 자동 실거래 후보는 테스트넷 진입 전에 동결한 동일 `SCORE_V1`이 80점 이상이어야
  한다. 테스트넷 성과로 이 점수를 다시 계산하지 않는다. 실거래 중 SR-005 사건은
  즉시 중지하며, 최근 30일과 완료 거래 30회 중 더 늦은 관찰창에서 순성과가 0 이하이면서
  이익계수가 1.0 미만이거나 `ROLLING_SCORE_V1`이 70점 미만이면 테스트넷 단계로 자동 강등해야 한다.
- **VR-012**: 수동 실거래는 전략 수익성 게이트와 분리된 실행 안전 게이트를 사용해야 한다.
  현물 매수·매도, 선물 LONG·SHORT, 부분체결, cancel/fill 경합, 손절 전량 종료, 재연결, 재시작과
  Kill Switch를 포함한 테스트넷 수동 주문 의도 30건을 완료하고, 중복 주문·미해결 불일치·비밀
  노출·강제청산·자동 디레버리징(ADL)이 0건이며 사용자가 별도로 승인한 경우에만 활성화할 수 있다.

### 장애 복구와 감사 요구사항

- **RR-001**: 주문 제출 결과가 불명확하면 열린 주문·최근 주문·체결·잔고·포지션을 재조정하기
  전에는 같은 주문을 다시 제출해서는 안 된다.
- **RR-002**: 프로세스 재시작 또는 스트림 재연결 뒤 2분 이내에 스냅샷과 event watermark를
  재구성하고, 완료 전에는 신규 위험 노출을 차단해야 한다.
- **RR-003**: 부분체결, cancel/fill 경합과 late fill은 현재 protection generation에 반영하고
  exit attempt sequence만 증가시켜야 하며, intent 전체에서 한 번에 한 fenced close만 열어야 한다.
- **RR-004**: 외부·고아 주문과 포지션은 자동 취소·귀속하지 않고 신규 위험을 차단한 채 사용자
  결정을 기다려야 한다.
- **RR-005**: 손절이 0 잔량에 도달하지 못하면 latched critical 상태, 보호 owner와 재조정·종료
  재시도를 거래소가 복구되거나 사용자가 사건을 종결할 때까지 유지해야 한다.
- **RR-006**: 거래소 스냅샷과 체결 기록을 계좌 상태의 권위 원본으로 사용하고, 내부 상태가 이를
  덮어써서는 안 된다.
- **AR-001**: 감사 이벤트는 append-only이고 순서·내용 무결성을 검증할 수 있어야 한다. 이벤트에는
  불변 해시와 참조만 두며 TTL 대상 payload를 이벤트 행 안에 저장해서는 안 된다.
- **AR-002**: 감사 기록은 별도 TTL 저장소의 마스킹 canonical text 참조와 원문 해시, 파싱, 검증, 확인, RiskPolicy,
  전략·데이터·점수 버전, 주문, 체결, 재조정, 승격과 사건을 인과관계로 연결해야 한다.
- **AR-003**: 마스킹 전 Telegram 원문과 비밀값은 감사 저장소에 기록해서는 안 된다.
- **AR-004**: 주문·체결·잔고·위험·승격 감사 기록은 7년 보존해야 한다. 별도 TTL 저장소의 마스킹
  canonical text payload는 1년 뒤 삭제하고, 감사 이벤트는 수정하지 않은 채 삭제 사건과 tombstone을
  append해야 한다. 원문 해시·구조화 결정·거래 증거는 7년 동안 유지해야 한다.
- **AR-005**: 사용자는 기간별 감사 내역과 무결성 검증 결과를 내보내고 Telegram에서 요약을
  확인할 수 있어야 한다.
- **AR-006**: 감사 데이터 조회·내보내기·보존 정책 변경 자체도 감사 이벤트로 기록해야 한다.

### 핵심 엔터티

- **Authorized User**: 유일한 Telegram 사용자와 private chat, 권한 변경 이력.
- **Raw Signal**: 메모리에서 비밀 마스킹한 canonical text를 보관하는 별도 TTL payload와 그 참조,
  마스킹 전 원문의 해시, 수신 시각, 발신자와 중복 식별자. 마스킹 전 원문 자체는 영속 속성이 아니다.
- **Parsed Signal**: 심볼, 방향, 시장 후보, 레버리지, 진입·목표·손절과 검증 결과.
- **Exposure Reservation**: 확인 시점에 예약한 계좌·심볼별 노출과 만료·소비 상태.
- **Order Intent**: 사용자가 확인한 시장, USDT 예산, 위험 계산, 확인 만료와 실행 상태.
- **Entry/Target/Stop Leg**: 가격, 비중, 실제 수량, 소유 수량, 보호 세대와 연결 주문 상태.
- **Protection Generation**: 목표·손절 세대, fenced owner, lease와 보호 수량 불변식.
- **Exchange Order and Fill**: 거래소 주문·체결 식별자, 수량, 가격, 비용과 시간.
- **Position Snapshot**: 현물 보유 또는 선물 포지션의 실제 계좌 상태.
- **External State**: 봇이 소유하지 않은 주문·포지션과 사용자 판정 상태.
- **Risk Policy**: 모드별 노출·손실·낙폭·데이터 상태·Kill Switch 한도.
- **Strategy Version**: 변경 불가능한 전략 규칙, 파라미터와 허용 시장.
- **Dataset Snapshot**: 출처, 기간, 심볼, 시간대, 정제 규칙과 무결성 식별자.
- **Backtest Run and Scorecard**: 입력 버전, 비용 가정, 구간별 결과, 점수와 합격 판정.
- **Promotion Decision**: 백테스트·테스트넷·실거래 단계, 증거와 사용자 승인.
- **Audit Event**: 원문 해시, TTL payload의 불변 참조와 체결·설정 변경까지의 append-only 시간순 사건.
  TTL payload 삭제 뒤에도 이벤트는 tombstone과 삭제 사건으로 무결성을 유지한다.

### 측정 가능한 성공 기준

- **SC-001**: 허용되지 않은 사용자·채팅의 거래 및 계좌 명령 승인 건수는 0건이다.
- **SC-002**: 검증 샘플의 100%는 올바른 미리보기 또는 구체적 거부 사유 중 하나를 받으며,
  모호한 입력이 조용히 실행되는 경우는 0건이다.
- **SC-003**: 거래소 체결 대기 시간을 제외하고 사용자는 자연어 입력부터 최종 확인까지 중앙값
  60초 이내에 완료할 수 있다.
- **SC-004**: 중복 Telegram 업데이트, 확인 재클릭, 타임아웃과 재시작을 포함한 10,000개 재생
  시나리오에서 의도하지 않은 중복 주문은 0건이다.
- **SC-005**: 연결 또는 프로세스 복구 뒤 2분 이내에 열린 주문·잔고·포지션 불일치가 식별되고,
  해결 전 신규 위험 주문이 차단된다.
- **SC-006**: 거래 이벤트의 95%는 확인 후 5초 이내 Telegram 상태에 반영되며, 지연 이벤트는
  지연 상태로 표시된다.
- **SC-007**: 모든 백테스트 결과는 동일 데이터·전략·비용 입력으로 반복 실행했을 때 동일한
  거래 목록과 판정을 생성한다.
- **SC-008**: 자동 실거래 전략은 VR-006부터 VR-011까지, 수동 실거래 엔진은 VR-012의 증거와
  사용자 승인 기록을 100% 보유한다.
- **SC-009**: 손절 테스트의 100%에서 거래소가 응답 가능한 경우 미체결 진입·목표 주문이
  정리되고 의도 소유 잔여 노출이 0이 된다. 거래소가 응답하지 않으면 latched critical 상태를
  유지하고 재조정·손절 재시도를 계속하며 잔량을 매번 보고한다.
- **SC-010**: 어떤 리포트·오류·감사 이벤트에도 API 비밀키 또는 Telegram 봇 토큰이 나타나지 않는다.

### 가정과 범위 제외

- 사용자는 Gate 계정과 API 사용 자격을 보유하며, 거주 지역의 서비스 약관과 법규를 직접 확인한다.
- 선물 주문에 입력한 USDT는 증거금 예산으로 해석하고 명목 노출은 레버리지와 함께 표시한다.
- v1 선물은 isolated margin과 auto-add-margin off를 사용하며 같은 계약에는 하나의 수동 또는
  자동 주문 의도만 활성화할 수 있다.
- 봇 전용 subaccount를 사용하고 사용자는 Gate 앱이나 다른 봇으로 같은 subaccount를 거래하지 않는다.
- 미리보기의 계획 손실은 정상적인 손절 체결 가정값이며 gap·유동성·거래소 장애 시 초과할 수 있다.
- `제시가 혹은 현재가`는 불리한 가격 추격을 허용한다는 뜻이 아니다.
- v1은 개인용 단일 계정이며 공개 회원가입, 결제, 다중 사용자와 수익 보장을 포함하지 않는다.
- v1은 Gate 외 거래소, 원화 거래, 마진 대출, 옵션, 출금과 자금 이동을 포함하지 않는다.
- 첫 자동 전략군은 유동성이 충분한 BTC·ETH 중심으로 검증하며 알트코인은 별도 승격을 요구한다.
- Telegram 장애 시 거래 엔진은 기존 위험 정책을 유지하지만 새 사용자 명령은 처리하지 않는다.

---

## AI-Structured English Specification

### Objective

Provide a single-user, Telegram-only control plane for Gate USDT spot and perpetual trading.
Support confirmed natural-language manual intents and evidence-gated automated strategy versions.
Capital preservation, deterministic execution, reconciliation, and auditability take precedence over
opportunity capture. No profitability guarantee is permitted.

### Actors and Boundaries

- **Primary actor**: one authorized numeric Telegram user ID in one private chat.
- **External venue**: Gate USDT spot and USDT perpetual markets.
- **Manual intent market cardinality**: exactly one of `SPOT` or `PERPETUAL`.
- **Excluded**: KRW blocks, withdrawals, wallet transfers, public users, web portal, options, margin loans.

### Primary Journeys

- **US1 MANUAL_SIGNAL**: ingest -> discard KRW -> structure -> validate -> select one market ->
  enter USDT budget -> preview -> one-time confirm -> persist intent -> execute -> reconcile -> report.
- **US2 CONTROL_AND_REPORT**: query and receive balances, orders, fills, positions, PnL, fees, funding,
  targets, stop loss, risk limits, health, pause, cancel, exit, and Kill Switch status.
- **US3 STRATEGY_VALIDATION**: version data and strategy -> cost-complete chronological evaluation ->
  walk-forward -> untouched final holdout -> scorecard -> promotion decision.
- **US4 AUTOMATED_PROMOTION**: approved testnet version -> evidence gate -> explicit user approval ->
  bounded live version -> continuous monitoring -> demotion or rollback.

### Stable Business Rules

- `BR-001`: `/KRW` and `/원화` sections MUST have zero influence on order fields.
- `BR-002`: `LONGx4-5` resolves to leverage `4`; spot leverage is forbidden.
- `BR-003`: SHORT is perpetual-only.
- `BR-004`: manual USDT input is spot purchase budget or perpetual margin budget.
- `BR-005`: unspecified take-profit allocation is equal over filled quantity; final target absorbs residue.
- `BR-006`: stop loss cancels outstanding entries and targets, then exits all remaining exposure.
- `BR-007`: ambiguous or anomalous values MUST be rejected, never silently repaired and executed.
- `BR-008`: confirmation expires after 60 seconds or any material account/price/policy change.
- `BR-009`: price deterioration beyond 0.5% requires a refreshed preview.
- `BR-010`: forced liquidation and auto-deleveraging are critical incidents, distinct from planned stop loss.

### Normative Requirements

#### Functional Requirements

- **FR-001**: The service MUST authorize exactly one numeric Telegram user ID in one private chat.
- **FR-002**: The service MUST segment raw text into USDT, KRW, and explanatory blocks.
- **FR-003**: KRW blocks MUST have zero influence on every order field and calculation.
- **FR-004**: The service MUST extract symbol, side, market candidates, leverage, entries, targets,
  stop loss, and current-price conditions with source provenance.
- **FR-005**: Ambiguous or anomalous fields MUST be returned as correctable errors, never guessed and executed.
- **FR-006**: A manual intent MUST select exactly one of spot or perpetual.
- **FR-007**: SHORT MUST be perpetual-only; spot MUST remain long-only.
- **FR-008**: A leverage range MUST resolve to its lower bound and appear in the preview.
- **FR-009**: The user MUST enter a total USDT budget for every manual signal.
- **FR-010**: The preview MUST show entry amounts, target quantities, stop loss, estimated costs,
  perpetual margin/notional exposure, and worst planned loss.
- **FR-011**: Confirmation MUST be single-use and expire after 60 seconds or material state change.
- **FR-012**: Adverse price movement beyond 0.5% after preview MUST require a refreshed preview.
- **FR-013**: “Quoted price or current price” MUST NOT permit adverse chasing beyond the quoted price.
- **FR-014**: Missing target allocation MUST resolve to equal allocation over actually filled quantity.
- **FR-015**: Stop loss MUST latch the intent in EXITING, cancel and reconcile entries/targets and
  concurrent fills, and recompute intent-owned remaining quantity. Each residual close MUST use a
  unique `(intent, protection generation, exit attempt sequence)` identity with at most one fenced
  close open at once; late fills MUST receive the next sequence until zero or latched critical state.
- **FR-016**: The user MUST be able to buy, sell, enter SHORT, take profit, stop loss, cancel,
  exit remaining exposure, and trigger emergency stop.
- **FR-017**: Telegram MUST expose orders, fills, balances, positions, costs, funding, PnL, risk, and health.
- **FR-018**: Every submission MUST originate from a persisted order intent with a unique correlation ID.
- **FR-019**: Unknown outcomes MUST be reconciled against the venue before any resubmission.
- **FR-020**: The user MUST be able to activate, stop, and roll back an approved strategy version.
- **FR-021**: Automated intents MUST record strategy version, RiskPolicy version, mode, and data state.
- **FR-022**: Dataset, strategy, RiskPolicy, backtest, score formula, scorecard, and promotion decision
  MUST be versioned; any change requires a new promotion decision.
- **FR-023**: Daily, weekly, and monthly performance and cost reports MUST be available.
- **FR-024**: Raw input MUST be secret-scanned and irreversibly redacted in memory before persistence.
  Unredacted text MUST NOT reach disk, logs, audit events, Telegram output, or error messages.
- **FR-025**: Intent, leg, exchange order, fill, protection generation, and exit attempt sequence MUST have distinct IDs
  and version-aware deduplication; order ID alone MUST NOT discard legitimate later updates.
- **FR-026**: Exactly one fenced owner MAY submit a protective stop. The venue stop is primary;
  local recovery MAY submit only after reconciliation proves protection missing and acquires the lease.
- **FR-027**: Allowed venues are USDT-quoted spot and USDT-settled perpetual only; USDC, inverse,
  and dated futures MUST be rejected even when the base ticker matches.

#### Safety and Risk Requirements

- **SR-001**: Live trading MUST remain locked until every promotion gate and explicit user approval pass.
- **SR-002**: AI output MUST NOT submit an order without deterministic validation and policy checks.
- **SR-003**: Live spot, live perpetual, and testnet credentials MUST be isolated.
- **SR-004**: Trading credentials MUST NOT have withdrawal or wallet permission and MUST use an IP allowlist.
- **SR-005**: New risk MUST halt at daily loss >=2%, live drawdown >=5%, active-state data age >10s,
  clock skew >5s, unknown order/account mismatch >30s, suspected duplicate or secret exposure,
  stop-loss failure, forced liquidation, or auto-deleveraging.
- **SR-006**: Kill Switch MUST block new exposure, cancel and reconcile bot-owned pending exposure-increasing
  orders, and preserve valid protective exits and account reconciliation. Emergency flatten is allowed
  only for stop failure, unexpected reverse exposure, account compromise, or explicit user command;
  the switch MUST remain latched until cause and authoritative account state are verified.
- **SR-007**: Perpetual reductions and stop losses MUST NOT create reverse exposure.
- **SR-008**: Live unlock and risk-limit increases MUST require renewed user authentication and confirmation.
- **SR-009**: All quantity, price, fee, and PnL calculations MUST preserve venue precision.
- **SR-010**: Forced liquidation and auto-deleveraging MUST be reported as critical incidents distinct
  from planned stop loss and MUST stop and demote the strategy.
- **SR-011**: Perpetual v1 MUST enforce isolated margin, auto-add-margin off, and one active owner per
  contract. Preview MUST show maintenance margin, liquidation distance, gap-stressed loss, and state
  that planned loss is not guaranteed.
- **SR-012**: A dedicated bot subaccount and sole-writer policy are mandatory. External or orphaned
  state MUST block new risk and require user review; it MUST NOT be auto-cancelled.
- **SR-013**: Order confirmation MUST NOT bypass hard risk limits. Exposure MUST be reserved at
  confirmation and rechecked against authoritative venue state immediately before submission.

#### Validation and Promotion Requirements

- **VR-001**: BTC and ETH spot evaluation MUST use the latest seven years.
- **VR-002**: Perpetual evaluation MUST use only real history since contract listing and never synthesize history.
- **VR-003**: Evaluation MUST include conservative fees, slippage, funding, partial fills, and latency.
- **VR-004**: Chronological walk-forward segments and an untouched final holdout MUST be separated.
  Strategy, parameters, and RiskPolicy MUST freeze before reveal; post-reveal changes consume the holdout.
- **VR-005**: Score formula `SCORE_V1` MUST be versioned, include RiskPolicy version, use the exact
  25/25/20/15/10/5 component formula defined in the Korean normative section, and round to two decimals.

```text
clamp(x) = min(1, max(0, x))
P = 12.5*clamp(CAGR/0.50) + 12.5*clamp((ProfitFactor-1.0)/1.0)
R = 12.5*clamp(1-MDD/0.20) + 12.5*clamp(Calmar/3.0)
S = 10*positive_walk_forward_ratio + 10*clamp(1-largest_positive_segment_share)
C = 15*clamp(stressed_net_return/base_net_return)
E = 5*clamp(completed_trades/100) + 5*clamp(1-unfillable_order_ratio)
Y = 5*clamp(1-free_parameter_count/10)
SCORE_V1 = round(P+R+S+C+E+Y, 2)
```

**`SCORE_V1` computation contract**:

- `evaluation_manifest` freezes non-overlapping UTC `[start, end)` boundaries for every walk-forward
  OOS segment and the once-revealed final holdout, plus dataset, strategy, RiskPolicy, and cost-model
  versions and hashes. Warm-up is indicator-only. Each scored segment uses equal normalized starting
  capital, starts and ends flat, and includes boundary-close costs.
- The scoring population is the time-ordered concatenation of net daily returns, execution events,
  and intent-level completed trades from every OOS segment and final holdout. Ratios use 0.01 for 1%.
- `scored_calendar_days` is the sum of scored `[start,end)` seconds divided by 86,400.
  `CAGR = product(1 + daily_net_return)^(365.2425 / scored_calendar_days) - 1`. `MDD` is the maximum
  peak-to-trough ratio on the chained mark-to-market curve at every input-bar close and execution event.
  `Calmar = CAGR/MDD`; when `MDD=0` and `CAGR>0`, only its score input is capped at 3.0.
- `ProfitFactor` is positive net PnL divided by absolute negative net PnL across completed intents.
  With profit and no loss, the reported value is infinity and its score input is 2.0; with no completed
  trades it is 0. Hard-gate `Sharpe` uses UTC daily net returns, zero risk-free rate, sample standard
  deviation, and `sqrt(365)` annualization.
- `positive_walk_forward_ratio` is the fraction of OOS segments, excluding final holdout, with net
  return above zero. `largest_positive_segment_share` is the largest positive OOS segment net profit
  divided by total positive OOS segment net profit using equal starting capital; it is 1 with no positive segment.
- `base_net_return` is geometric net return over the scoring population. `stressed_net_return` reruns
  the identical manifest and candidate with fee rates and slippage values each multiplied by 1.5 while
  funding and every other input remain fixed. `SCORE_V1` is the one frozen score containing this ratio;
  there is no separate stressed score.
- `completed_trades` counts intent-owned round trips from zero exposure back to zero; multiple entries,
  targets, and partial fills within one intent still count once. `unfillable_order_ratio` is submitted
  order legs ending with zero fill within deterministic lifetime divided by all submitted legs; it is 1
  when no legs were submitted.
- `free_parameter_count` counts independent strategy and RiskPolicy dimensions assigned more than one
  value across all recorded trials, including numeric, categorical, boolean, and conditional dimensions;
  non-tunable venue metadata is excluded.
- Intermediate computation uses Decimal precision of at least 28 digits without rounding. Only the final
  sum is quantized to two decimals with decimal `ROUND_HALF_EVEN`. An undefined component scores zero;
  an undefined hard-gate metric fails promotion.
- Multiple-testing uses paper-defined, version-pinned `DSR_V1` over all recorded trials and
  `PBO_CSCV_V1` over the chronological OOS trial matrix. Ten consecutive partitions differ in size by
  at most one; earliest partitions receive remainder rows, then all 252 possible 5/5 combinations run.
  Algorithm versions and the input-matrix hash are retained in the scorecard.
- `ROLLING_SCORE_V1` is demotion-only and cannot promote a strategy. Its window starts at the earlier of
  30 days before evaluation and the start needed to include the 30 most recent completed trades, then
  splits into five equal UTC-duration segments. Observed fills are base, a 1.5x fee/slippage replay is
  stressed, and frozen RiskPolicy plus `free_parameter_count` remain unchanged.

- **VR-006**: A research candidate MUST have positive untouched-final-holdout net return, >=70%
  positive walk-forward segments, profit factor >=1.20, Sharpe >=1.00, max drawdown <=20%,
  Deflated Sharpe Ratio >0, backtest-overfitting probability <=20%, and zero forced-liquidation or
  auto-deleveraging events.
- **VR-007**: Testnet validation MUST last at least 30 days and 30 completed trades, whichever is later.
- **VR-008**: Testnet net result MUST be positive and have zero duplicates, unresolved reconciliation
  mismatches, secret exposures, forced liquidations, and auto-deleveraging events.
- **VR-009**: The single frozen `SCORE_V1`, whose cost-resilience input uses the 1.5x fee/slippage run,
  MUST be >=70 and `stressed_net_return` MUST be >0 before testnet.
- **VR-010**: First live promotion MUST use a user-defined bounded exposure; increases are new promotions.
- **VR-011**: Bounded automated live requires the same pre-testnet frozen `SCORE_V1` to be >=80;
  testnet results MUST NOT recompute it. Any SR-005 event halts immediately. The strategy MUST
  demote when the later of 30 days or 30 closed trades has net result <=0 with profit factor <1.0,
  or when `ROLLING_SCORE_V1` falls below 70.
- **VR-012**: Manual live MUST use a separate execution-safety gate: 30 completed testnet manual
  intents covering spot buy/sell, perpetual LONG/SHORT, partial fill, cancel/fill race, full stop loss,
  reconnect, restart, and Kill Switch; zero duplicate, unresolved mismatch, secret exposure, forced
  liquidation, or auto-deleveraging event; and explicit user approval.

#### Failure Recovery Requirements

- **RR-001**: An unknown submission outcome MUST reconcile open/recent orders, fills, balances, and
  positions before resubmission.
- **RR-002**: Restart or stream reconnect MUST rebuild snapshot and event watermark within two minutes
  and block new risk until complete.
- **RR-003**: Partial fills, cancel/fill races, and late fills MUST be reflected in the current protection
  generation and advance its exit-attempt sequence, with at most one fenced close open per intent.
- **RR-004**: External or orphaned orders/positions MUST NOT be auto-cancelled or adopted; they MUST
  block new risk pending user decision.
- **RR-005**: A stop that does not reach zero MUST remain latched critical with protection ownership
  and reconcile/exit retries until venue recovery or explicit incident closure.
- **RR-006**: Venue snapshots and fills are authoritative account state and MUST NOT be overwritten by
  conflicting internal state.

#### Audit Requirements

- **AR-001**: Audit events MUST be append-only with verifiable ordering and content integrity. Events
  MUST contain immutable hashes/references and MUST NOT embed payloads governed by a shorter TTL.
- **AR-002**: Audit causality MUST link the separate TTL redacted-canonical payload reference and source hash, parse, validation,
  confirmation, RiskPolicy, strategy/data/score versions, orders, fills, reconciliation, promotion, and incidents.
- **AR-003**: Unredacted Telegram text and secrets MUST NOT enter audit persistence.
- **AR-004**: Order, fill, balance, risk, and promotion evidence MUST be retained seven years. The
  separate redacted-canonical payload MUST be deleted after one year; deletion MUST append an event and
  tombstone without mutating prior audit events. Source hash, structured decision, and trade evidence remain.
- **AR-005**: The user MUST be able to export period audit evidence and verify its integrity, with a
  Telegram summary.
- **AR-006**: Audit reads, exports, and retention-policy changes MUST themselves create audit events.

#### Success Criteria

- **SC-001**: Unauthorized trading or account-command approvals equal zero.
- **SC-002**: 100% of validation samples produce either a correct preview or a specific rejection;
  silent ambiguous execution equals zero.
- **SC-003**: Median time from signal input to confirmation is <=60 seconds excluding venue fill time.
- **SC-004**: 10,000 replay scenarios produce zero unintended duplicate orders.
- **SC-005**: Post-recovery mismatches are identified within two minutes and block new risk until resolved.
- **SC-006**: 95% of confirmed trading events appear in Telegram within five seconds; delays are labeled.
- **SC-007**: Identical dataset, strategy, and cost inputs reproduce identical trades and decisions.
- **SC-008**: 100% of automated live strategies retain VR-006..VR-011 evidence; 100% of manual live
  engines retain VR-012 evidence; both retain explicit user approval.
- **SC-009**: 100% of stop-loss tests reach zero intent-owned exposure when the venue is available.
  Venue unavailability MUST leave a latched critical state with continuous reconcile/exit retries and reports.
- **SC-010**: API secrets and bot tokens appear in zero reports, errors, and audit records.

### Requirement Index

- **Input and UX**: FR-001..FR-017
- **Execution and recovery**: FR-018..FR-019, FR-025..FR-027
- **Automation and evidence**: FR-020..FR-023
- **Secret handling**: FR-024, SR-003, SR-004
- **Risk and authority**: SR-001..SR-013
- **Validation and promotion**: VR-001..VR-012
- **Failure recovery**: RR-001..RR-006
- **Audit and retention**: AR-001..AR-006
- **Measurable outcomes**: SC-001..SC-010

### Promotion Gate Summary

```yaml
backtest:
  spot_history: "latest 7 years for BTC and ETH"
  perpetual_history: "maximum real history since listing; never synthesize"
  positive_walk_forward_segments_min: 0.70
  untouched_final_holdout_net_return: "> 0"
  profit_factor_min: 1.20
  sharpe_min: 1.00
  max_drawdown_max: 0.20
  deflated_sharpe_min_exclusive: 0
  backtest_overfitting_probability_max: 0.20
  forced_liquidations_max: 0
  auto_deleveraging_events_max: 0
  score_formula_version: SCORE_V1
  risk_policy_version_required: true
  candidate_freeze_before_holdout: true
  multiple_testing_adjustment_required: true
  stressed_cost_multiplier: 1.50
  stressed_net_return: "> 0"
  score_v1_semantics: "single frozen score containing cost-resilience ratio; no stressed score"
  testnet_candidate_score_v1_min: 70
testnet:
  duration_min_days: 30
  completed_trades_min: 30
  duplicate_orders_max: 0
  unresolved_reconciliation_mismatches_max: 0
  secret_exposures_max: 0
  forced_liquidations_max: 0
  auto_deleveraging_events_max: 0
  required_scenarios: [partial_fill, cancel_fill_race, stop_to_zero, reconnect, restart, kill_switch]
  net_result: "> 0"
live:
  default_state: locked
  frozen_pre_testnet_score_v1_min: 80
  rolling_score_v1_use: demotion_only
  user_approval_required: true
  bounded_exposure_required: true
  automatic_demotion_required: true
manual_live:
  strategy_profitability_gate_required: false
  testnet_manual_intents_min: 30
  execution_safety_gate_required: true
  per_intent_preview_and_confirmation_required: true
  forced_liquidations_max: 0
  auto_deleveraging_events_max: 0
perpetual_v1:
  margin_mode: isolated
  auto_add_margin: false
  active_owner_per_contract_max: 1
  dedicated_bot_subaccount: true
kill_switch:
  daily_loss_max: 0.02
  live_drawdown_max: 0.05
  active_data_age_max_seconds: 10
  clock_skew_max_seconds: 5
  unresolved_mismatch_max_seconds: 30
```

### Acceptance Definition

The specification is ready for technical planning only after the user approves the Korean design and
the requirement checklist confirms there are no unresolved placeholders, contradictions, or ambiguous
trading behaviors.
