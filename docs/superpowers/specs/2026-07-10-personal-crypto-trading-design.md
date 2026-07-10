# 개인용 Telegram Gate AI 보조 자동거래 서비스 설계

**작성일**: 2026-07-10
**상태**: Draft — 사용자 검토 대기
**기능 명세**: [spec.md](../../../specs/001-personal-crypto-trading/spec.md)
**헌장**: [constitution.md](../../../.specify/memory/constitution.md)

## 한국어 설계

### 1. 설계 목표와 안전 경계

이 프로젝트는 한 명이 사용하는 개인용 Python 자동거래 서비스다. 화면은 만들지 않고 Telegram을
유일한 명령·보고 채널로 사용한다. Gate의 USDT 현물과 USDT 무기한 선물을 지원하지만 수동
시그널 한 건에서는 두 시장을 동시에 선택할 수 없다.

AI는 다음 역할만 맡는다.

- 한국어 자연어 시그널을 후보 구조로 바꾼다.
- 전략 아이디어와 파라미터 후보를 생성한다.
- 백테스트·계좌·거래 결과를 설명한다.

AI는 거래소 주문을 직접 제출하지 않는다. 숫자 필드는 반드시 원문의 정확한 위치와 연결하고,
결정론적 검증기·위험 정책·주문 상태 머신을 통과한 주문 의도만 실행기가 받는다. 수동 시그널은
항상 사용자의 일회용 확인이 필요하다. 자동 전략은 승인된 버전과 위험 한도 안에서만 확인 없이
실행하며 전역 Kill Switch로 즉시 중지할 수 있다.

수동 실거래는 전략 수익성 승격과 분리한다. 주문 엔진의 테스트넷 실행 안전 게이트를 통과하고
사용자가 수동 실거래를 별도로 잠금 해제한 뒤에도 매 주문 미리보기·확인이 필요하다. 자동 실거래는
전략 수익성·안정성 게이트와 실행 안전 게이트를 모두 통과해야 한다.

서비스는 수익을 보장하지 않는다. 목표는 검증되지 않은 수익률을 극대화하는 것이 아니라,
재현 가능한 양의 기대값을 찾고 치명적인 손실과 실행 오류를 제한하는 것이다.

### 2. 범위 분해와 구축 순서

전체 요구는 한 번에 구현하지 않고 다음 다섯 하위 프로젝트로 분리한다.

1. **안전한 수동 테스트넷 거래**
   - Telegram 인증, 자연어 파서, 미리보기·확인, Gate 테스트넷 주문, 감사 로그
2. **실시간 계좌 조정과 운영 통제**
   - 주문·체결·잔고·포지션 스트림, 재연결·재시작 복구, 취소·손절·Kill Switch
3. **데이터와 전략 연구실**
   - 7년 BTC/ETH 데이터, 비용 모델, 워크포워드 검증, 점수표와 전략 레지스트리
4. **승격된 전략의 테스트넷 자동매매**
   - 승인된 버전 실행, 위험 예산, 지속 평가, 자동 강등
5. **제한된 실거래**
   - 별도 실거래 키, 노출 상한, 사용자 잠금 해제, 롤백과 사건 대응

각 단계는 독립 명세·계획·테스트를 가진다. 다음 단계는 이전 단계의 증거가 없으면 시작하지 않는다.

### 3. 논리 아키텍처

```text
Telegram private chat
        |
        v
Authorization + Update Deduplication
        |
        v
Command Router -------------------------------> Query/Report Service
        |
        +--> Deterministic Signal Parser
        |          |
        |          +--> AI Extraction Fallback (candidate only)
        |          v
        |      Field Provenance + Validation
        |          v
        |      Preview + One-Time Confirmation
        |
        +--> Approved Automated Strategy Version
                   |
                   v
             Risk & Policy Engine
                   |
                   v
             Persistent Order Intent
                   |
          +--------+---------+
          |                  |
          v                  v
   Gate Spot Adapter   Gate Futures Adapter
          |                  |
          +--------+---------+
                   v
       WebSocket Event Collector
                   |
                   v
        REST Snapshot Reconciler
                   |
                   v
       Orders / Fills / Positions / Audit

Research process (execution process와 격리)
Raw Market Data -> Normalization -> Dataset Snapshot -> Backtest/Walk-forward
                -> Scorecard -> Strategy Registry -> Promotion Decision
```

### 4. 실행 프로세스와 연구 프로세스 분리

단일 저장소를 사용하되 런타임은 둘로 격리한다.

- **Trading Runtime**: Telegram, 위험 검사, 주문, 조정, 알림만 수행한다.
- **Research Worker**: 데이터 수집, 파라미터 탐색, 백테스트와 리포트만 수행한다.

Research Worker는 실거래 키를 읽을 수 없어야 한다. Strategy Registry에는 코드 해시와 승인된
파라미터만 등록한다. Trading Runtime은 등록된 불변 버전만 불러온다. 이 분리는 과도한 연구 작업이
주문 처리를 지연시키거나 AI 실험이 실거래 권한을 얻는 것을 방지한다.

Strategy Version은 코드·파라미터뿐 아니라 데이터 정제, 비용 모델과 RiskPolicy 버전을 함께
가리킨다. 실거래 위험 오버레이가 백테스트에 사용한 버전과 다르면 새 전략 버전과 승격 검증이
필요하다.

### 5. 권장 기술 구성

| 영역 | 선택 | 이유 |
| --- | --- | --- |
| 언어 | Python 3.12 고정, `uv` 관리 | 거래·데이터 생태계 호환성과 재현 가능한 환경 |
| 동시성 | `asyncio` 기반 장기 실행 서비스 | Telegram과 시장·계좌 스트림을 비동기로 처리 |
| 거래 REST | CCXT 우선, Gate 공식 SDK 보조 | 공통 모델과 Gate 고유 기능을 함께 확보 |
| 개인 스트림 | Gate WebSocket 직접 어댑터 | 주문·체결·포지션 이벤트와 순서·복구를 세밀하게 통제 |
| 운영 데이터 | PostgreSQL | 주문 상태, 체결, 승인, 전략 버전과 감사 이벤트의 트랜잭션 보장 |
| 연구 데이터 | Parquet + DuckDB | 7년 시계열의 압축·버전·분석 재현성 |
| 연구 엔진 | vectorbt + 자체 이벤트 검증기 | 빠른 후보 탐색 뒤 부분체결·비용·선물 위험을 정밀 검증 |
| 배포 | Docker Compose, testnet/live 구성 분리 | 키와 모드를 물리적으로 구분하고 재시작 가능 |
| 포털 | 없음 | 모든 사용자 동작은 Telegram에서 수행 |

Redis는 v1에 넣지 않는다. 한 명이 사용하는 서비스에서 PostgreSQL outbox와 프로세스 내부 큐로
충분하며, 불필요한 운영 복잡도를 만들지 않는다.

### 6. Telegram 제어면

#### 6.1 인증

- 정확한 숫자 `User ID`와 `Chat ID`를 모두 검사한다.
- `private` 채팅만 허용하고 사용자명은 인증에 사용하지 않는다.
- 중복 `update_id`는 처리 결과와 함께 기록해 다시 실행하지 않는다.
- 버튼에는 주문 내용 대신 서버가 보관한 일회용 난수 식별자만 넣는다.
- 확인 식별자는 60초 만료, 단일 사용, 소비 시각과 요청 버전을 가진다.

#### 6.2 명령 표면

```text
/status        시스템, 연결, 거래 모드, 실거래 잠금
/balance       현물·선물 가용 잔고
/orders        열린 주문과 최근 완료 주문
/positions     현물 보유와 선물 포지션·손익·강제청산 거리·ADL 상태
/cancel        선택 주문 취소
/exit          선택 포지션 또는 현물 잔여 수량 종료
/stop          봇 소유 노출 증가 주문 취소·차단 및 Kill Switch
/resume        원인 해결 확인 뒤 재개 후보 생성
/strategy      전략 버전·점수·모드·활성 상태
/backtest      승인된 연구 작업 요청과 결과 조회
/report        일간·주간·월간 성과와 비용
/unlock_live   승격 증거·위험 한도 재확인 후 잠금 해제 후보
자유 텍스트     자연어 수동 시그널
```

각 상태 변화는 메시지를 계속 추가하기보다 하나의 상태 메시지를 갱신하고, 체결·손절·장애처럼
중요한 사건은 별도 알림으로 보낸다. 비밀값과 전체 API 응답은 절대 전송하지 않는다.

### 7. 자연어 시그널 파이프라인

#### 7.1 블록과 숫자 추출

1. 메모리에서 비밀 패턴을 먼저 탐지·비가역 마스킹하고, 정제 원문과 원문 해시만 저장한다.
2. `/USDT`, `/원화`, 설명 문단의 경계를 찾는다.
3. `/원화`부터 다음 종목 또는 메시지 끝까지를 주문 입력에서 제외한다.
4. 종목명·티커, LONG/SHORT, 시장 후보, 레버리지, 진입, 목표, 손절을 추출한다.
5. 각 숫자에 원문 위치와 주변 문구를 붙인다.
6. 규칙 파서가 실패한 경우에만 AI가 구조 후보를 제시한다.
7. AI가 만든 숫자가 원문에 정확히 존재하지 않으면 즉시 거부한다.

#### 7.2 정적 검증

- Gate에 해당 심볼과 선택 시장이 실제 존재하는지 확인한다.
- 진입 비중 합계는 정확히 100%여야 한다.
- LONG은 진입가가 아래로, 목표가는 위로, 손절은 진입보다 아래여야 한다.
- SHORT은 위 조건을 반대로 검사한다.
- SHORT에서 현물을 선택할 수 없다.
- 현물에는 레버리지를 적용하지 않는다.
- `4-5배` 같은 범위는 낮은 값인 4배로 고정한다.
- 인접 가격과 지나치게 다른 `0.32` 같은 이상치는 차단한다.
- `제시가 혹은 현재가`는 LONG에서 더 비싼 추격, SHORT에서 더 낮은 추격을 허용하지 않는다.
- 거래소 가격 단위, 최소 수량, 최소 금액과 선물 계약 승수를 검사한다.

#### 7.3 미리보기

미리보기는 원문 해석, 무시한 블록, 경고, 시장 하나, 입력 USDT, 진입별 주문량, 목표별 익절량,
손절 가격과 수량, 수수료·슬리피지 추정, 선물 증거금·명목 노출, 정상 손절 체결을 가정한 계획
손실과 gap 스트레스 손실을 표시하며 손실 상한 보장이 아님을 명시한다.
확인 전 가격이 0.5% 넘게 불리하게 변하거나 잔고·포지션 모드·위험 정책이 바뀌면 미리보기를
폐기하고 새 계산을 요구한다.

### 8. 주문 의도와 상태 머신

```text
RECEIVED
  -> PARSED
  -> REJECTED | AWAITING_MARKET
  -> AWAITING_BUDGET
  -> PREVIEWED
  -> EXPIRED | CONFIRMED
  -> PRECHECKED
  -> BLOCKED | SUBMITTING
  -> ACCEPTED | RECONCILING
  -> OPEN | PARTIALLY_FILLED
  -> EXITING
  -> COMPLETED | CANCELLED | FAILED | HALTED
```

상위 Intent 상태만으로 여러 진입·목표·손절을 표현하지 않는다. 다음 식별자와 상태를 분리한다.

- **Order Intent**: 사용자 또는 전략의 한 거래 의사결정과 전체 수명주기
- **Order Leg**: 진입·목표·손절별 계획, 예약 수량, 누적 체결과 종료 수량
- **Exchange Order**: 한 번의 실제 제출, 클라이언트 ID, 거래소 ID와 상태 버전
- **Fill**: 거래소 체결 ID, 가격, 수량, 비용과 원인이 된 주문 구간
- **Protection Generation**: 현재 유효한 목표·손절 세대와 단일 fenced owner

각 주문 의도는 한 번만 제출할 수 있다. 일반 구간은 `(intent, leg type, leg index, generation)`,
잔량 손절 구간은 `(intent, protection generation, exit attempt sequence)`과 클라이언트 주문 ID에
고유 제약을 두고 제출 전에 영속화한다. late fill은 현재 protection generation에 반영하고
exit attempt sequence만 증가시킨다. generation 전환 중에도 intent 전체에서 fenced close는 한 번에
하나만 열 수 있다. 체결은 거래소 fill ID로 중복 제거한다. 주문
이벤트는 주문 ID만으로 제거하지 않고 상태·업데이트 시각·누적 체결량을 함께 비교해 정상 후속
변경을 보존한다.

응답이 없으면 재제출하지 않고 열린 주문, 최근 주문과 체결을 먼저 조회한다. 목표·손절 보호 총량은
항상 `의도 소유 누적 체결량 - 이미 종료된 수량`과 같아야 한다. 재연결 때 REST 스냅샷과 이벤트
watermark를 권위 기준으로 차이를 복구한다.

금액과 수량은 이진 부동소수점이 아닌 십진수로 계산한다. 거래소가 가격·수량을 반올림한 결과도
원래 주문 의도와 함께 보존한다.

### 9. 분할 진입, 익절과 손절

- 사용자가 입력한 USDT를 진입 비중으로 나눈다.
- 선물의 입력 USDT는 증거금 예산이고 명목 주문량은 적용 레버리지로 계산한다.
- 목표 주문은 계획 수량이 아니라 실제 체결 수량만 대상으로 만든다.
- 목표가 N개면 실제 체결 수량을 N등분하고 마지막 목표가가 반올림 잔량을 가진다.
- 현물 목표는 `익절 매도`, 선물 목표는 반대 포지션을 만들지 않는 `익절 종료`다.
- 첫 체결이 발생하는 즉시 거래소 조건 손절을 기본 보호 소유자로 설치한다. 로컬 감시는 같은 손절을
  동시에 제출하지 않으며, 재조정으로 거래소 보호 주문 부재를 확인하고 더 높은 fencing token의
  lease를 획득한 장애 복구 상황에서만 대체 손절을 제출한다.
- 손절 발동 시 Intent를 `EXITING`으로 고정하고 protection generation을 증가시킨다. 그다음 미체결
  진입과 목표에 취소 요청을 보내고, 취소·동시 체결을 재조정한 뒤 거래소 실잔량을 다시 읽는다.
  해당 세대의 새 exit attempt sequence와 고유 close ID로 의도 소유 잔량을 손절한다. 늦은 체결로
  잔량이 다시 생기면 기존 close 종료를 확인한 뒤 다음 sequence를 발급하고, 잔량이 0이 될 때까지
  같은 protection generation 안에서 반복한다.
- 현물 손절은 지갑 전체가 아니라 해당 Intent가 소유한 `누적 체결 - 누적 종료` 수량만 매도한다.
- 손절이 부분체결·거절되면 신규 주문을 차단하고 잔량을 반복 재조정하며 최상위 경고를 보낸다.
- 증거금 부족에 의한 거래소 종료는 `강제청산`으로 분류하고 정상 손절과 구분한다.

### 10. Gate 어댑터 설계

주문 제출·취소·스냅샷 복구는 REST를 기본으로 하고, 시장·주문·체결·잔고·포지션 업데이트는
WebSocket을 사용한다.

#### 현물

- 별도 read/write 키를 사용하고 wallet·출금 권한을 모두 금지하며 IP 허용 목록을 강제한다.
- `quote=USDT`인 현물만 허용한다.
- 시장가 매수의 금액 단위와 시장가 매도의 수량 단위가 다른 점을 어댑터에서 통일한다.
- 주문, 사용자 체결과 잔고 스트림을 구독한다.

#### USDT 무기한 선물

- 현물과 다른 read/write 키를 사용하고 wallet·출금 권한을 금지하며 IP 허용 목록을 강제한다.
- 계약 수량과 기초자산 수량을 혼동하지 않고 계약 승수를 매번 확인한다.
- 포지션 감소·익절·손절은 reduce-only 의미를 강제한다.
- `settle=USDT`, `contract_type=perpetual`만 허용하고 USDC·인버스·만기형 계약을 거부한다.
- v1은 isolated margin, auto-add-margin off, one-way mode를 고정한다. 같은 계약에는 수동·자동을
  합쳐 하나의 활성 Intent owner만 허용하며 모드 전환은 열린 주문·포지션이 없을 때만 허용한다.
- 미리보기는 입력 USDT가 증거금 예산임을 표시하고, 명목 노출·유지증거금·강제청산 거리·gap
  스트레스 손실을 보여준다. 계획 손실은 정상 손절 체결 가정값이지 손실 상한 보장이 아니다.
- 주문, 체결, 잔고, 포지션과 조건 주문 스트림을 구독한다.

#### 공통 복구

- 요청 만료 시각을 포함해 오래된 주문이 늦게 실행되지 않게 한다.
- 타임아웃은 `결과 불명` 상태이지 실패로 단정하지 않는다.
- 재연결은 지수 백오프와 무작위 지연을 적용한다.
- 연결 뒤 스냅샷을 읽고 그동안 받은 이벤트를 버퍼링한 뒤 주문·체결 ID로 합친다.
- 거래소 제한 헤더를 읽어 클라이언트 측 속도 제한을 적용한다.
- v1은 봇 전용 subaccount와 sole-writer 정책을 사용한다. 봇 client ID가 없는 외부 주문·포지션은
  `EXTERNAL/ORPHANED`로 표시하고 신규 위험을 차단하며, 사용자 확인 전 자동 취소하거나 봇의
  수량으로 귀속하지 않는다.

### 11. 데이터 설계

#### 데이터 우선순위

1. Gate의 공식 거래·캔들·마크·지수·펀딩 데이터
2. Gate에서 부족한 장기 현물 기준 가격은 공식 공개 저장소의 BTCUSDT·ETHUSDT 데이터로 교차검증
3. 외부 가격은 Gate 체결 가격으로 위장하지 않고 `reference` 출처로 명시

현물은 최근 7년을 수집한다. 선물은 실제 계약 상장 이후만 사용하며 이전 기간을 합성하지 않는다.
각 Dataset Snapshot은 출처 URL, 요청 파라미터, 수집 시각, 시간대, 원본 해시, 정제 버전, 결측과
중복 통계를 가진다. 원본은 덮어쓰지 않고 정제 데이터는 새 버전으로 만든다.

검사 항목은 시간 단조성, 중복, 결측, 음수·0 가격, 비정상 거래량, 시간대, 상장·중단 기간,
펀딩 주기와 마크·지수 정렬이다.

### 12. 전략 연구와 공개 소스 활용

#### v1 전략군

1. **BTC/ETH 4시간·일봉 추세/돌파**
   - 현물은 long-only, 선물은 같은 신호 계열의 long 또는 short를 각각 검증한다.
   - 변동성 목표와 급변 시 디레버리징을 공통 위험 오버레이로 둔다.
2. **평균회귀 후보**
   - 첫 전략과 독립성이 있고 비용 반영 워크포워드에서 안정적일 때만 추가한다.

현물 매수와 선물 SHORT을 동시에 여는 펀딩·베이시스 전략은 수동 주문의 `둘 다 선택 불가` 규칙과
운영 복잡도가 다르므로 v1에서 제외한다. 별도 다중 레그 명세와 사용자 승인을 받아야 추가할 수 있다.

#### 오픈소스 채택

| 프로젝트 | 사용 방식 | 결정 |
| --- | --- | --- |
| CCXT (MIT) | 공통 REST 시장·주문 어댑터 | 채택 |
| Gate 공식 Python SDK (Apache-2.0) | Gate 고유 기능과 REST 모델 보조 | 채택 |
| vectorbt (Apache-2.0) | 후보 탐색과 파라미터 민감도 분석 | 채택 |
| Freqtrade (GPL-3.0) | dry-run·백테스트 결과 비교 기준 | 코드 결합 없이 검증 오라클로 사용 |
| Hummingbot (Apache-2.0) | 주문·마켓메이킹 설계 참고 | v1 핵심 의존성에서 제외 |
| backtrader (GPL-3.0) | 유지보수·Gate 선물 적합성 부족 | 제외 |

공개 전략 코드를 복사해 바로 사용하지 않는다. 전략 정의, 데이터 기간, 비용, 라이선스, 변경 이력과
독립 재현 결과를 기록한 뒤 자체 검증을 통과해야 한다.

### 13. 백테스트와 점수화

#### 시간 분할

- 시간 순서를 유지한다.
- 반복 워크포워드 구간에서 파라미터를 선택하고 다음 구간에서 평가한다.
- 마지막 구간은 전략·파라미터 선택에 전혀 사용하지 않는 최종 완전 미사용 검증 구간
  (untouched final holdout)으로 고정한다.
- 최종 완전 미사용 검증 구간을 열기 전에 전략 코드, 파라미터, 데이터 정제와 운영 RiskPolicy
  버전을 함께 동결한다. 결과를 본 뒤 하나라도 바꾸면 그 구간은 소진된 것으로 보고 다시
  holdout으로 사용하지 않는다. 다음 판정은 새로 쌓인 forward data 또는 사전에 정의한 nested
  walk-forward 외부 구간에서만 수행한다.
- 서로 겹치는 라벨이나 보유 기간이 있으면 학습·검증 경계에서 제거·격리한다.
- 여러 전략과 파라미터를 시험한 횟수를 기록하고 버전 고정 `DSR_V1`과 `PBO_CSCV_V1`을 계산한다.
  Deflated Sharpe Ratio > 0과 backtest-overfitting 확률 <= 20%는 대체 불가능한 하드 게이트다.

#### 비용·실행 모델

- 실제 Gate 수수료 등급과 maker/taker 비중
- 스프레드·변동성·주문 크기에 따른 슬리피지
- 선물 펀딩비와 마크 가격
- 최소 주문·가격 단위와 계약 승수
- 부분체결, 취소 지연, 신호 계산 지연과 다음 봉 체결
- 손절 gap과 시장 충격
- 강제청산·자동 디레버리징 가능성

#### 백테스트 → 테스트넷 게이트

- 최종 완전 미사용 검증 구간 순수익 > 0
- 양의 워크포워드 구간 비율 >= 70%
- Profit Factor >= 1.20
- Sharpe >= 1.00
- 최대 낙폭 <= 20%
- Deflated Sharpe Ratio > 0
- backtest-overfitting 확률 <= 20%
- 강제청산·ADL = 0
- 수수료율·슬리피지 값을 각각 1.5배로 재실행한 `stressed_net_return` > 0
- 해당 비용 내성 비율을 포함한 단일 동결 `SCORE_V1` >= 70점

#### 테스트넷 → 제한된 자동 실거래 게이트

- 최소 30일과 완료 거래 30회 중 더 늦은 시점까지 실행
- 테스트넷 순성과 > 0, 테스트넷 진입 전에 동결한 동일 `SCORE_V1` >= 80점
- 부분체결, cancel/fill 경합, 재연결, 재시작, 손절 후 잔여 노출 0과 Kill Switch 증거 보유
- 중복 주문, 미해결 상태 불일치, 비밀 노출, 강제청산·ADL = 0
- 사용자가 고정 전략 버전과 제한 노출을 별도로 승인

#### 수동 실거래 엔진 게이트

- 전략 수익성 게이트를 적용하지 않고 실행 안전성만 판정한다.
- 현물 매수·매도, 선물 LONG·SHORT, 부분체결, cancel/fill 경합, 전량 손절, 재연결, 재시작과
  Kill Switch를 포함한 테스트넷 수동 주문 의도 30건 완료
- 중복 주문, 미해결 상태 불일치, 비밀 노출, 강제청산·ADL = 0
- 사용자가 수동 시그널 수익성이 검증된다는 뜻이 아님을 확인하고 수동 실거래를 별도로 잠금 해제

#### 100점 점수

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

`evaluation_manifest`는 각 워크포워드 OOS 구간과 한 번만 공개한 최종 검증 구간의 UTC 경계,
데이터셋·전략·RiskPolicy·비용 모델 버전과 해시를 동결한다. 각 구간은 동일한 정규화 자본과
노출 0으로 시작·종료하고 경계 종료 비용을 포함하며, 준비 구간은 점수에서 제외한다. 점수 모집단은
모든 점수 구간의 순비용 일별 수익률, 실행 이벤트와 intent 단위 완료 거래를 시간순으로 연결한다.

- `scored_calendar_days`는 점수 구간 초 수 합계/86,400이며, `CAGR`은
  `product(1+daily_net_return)^(365.2425/scored_calendar_days)-1`이다.
- `MDD`는 연결 mark-to-market 곡선의 모든 입력 봉 종가와 실행 이벤트에서 계산한다.
- `ProfitFactor`는 완료 intent의 양의 순손익 합계/음의 순손익 절댓값 합계다. 이익만 있으면 점수
  입력은 2.0, 완료 거래가 없으면 0이다. `Calmar=CAGR/MDD`이며 MDD 0·CAGR 양수면 입력은 3.0이다.
- `positive_walk_forward_ratio`와 `largest_positive_segment_share`는 최종 검증 구간을 제외한
  동일 시작 자본 OOS 구간으로 계산하며, 양의 구간이 없으면 후자는 1이다.
- `base_net_return`은 전체 점수 모집단의 기하 누적 순수익이다. `stressed_net_return`은 같은 후보와
  manifest에서 수수료율·슬리피지 값만 각각 1.5배로 재실행한 기하 누적 순수익이다.
- `completed_trades`는 intent 소유 노출 0→0 round trip 수다. `unfillable_order_ratio`는 유효 기간
  안에 체결 0으로 종료된 주문 구간/전체 제출 구간이며 제출이 없으면 1이다.
- `free_parameter_count`는 전체 trial에서 둘 이상의 값을 시험한 전략·RiskPolicy 독립 차원 수다.
- 최소 28자리 Decimal로 중간 반올림 없이 계산하고 최종 합계만 `ROUND_HALF_EVEN` 소수 둘째 자리로
  반올림한다. 계산 불가능한 구성요소는 0점, 계산 불가능한 하드 게이트는 승격 실패다.

`SCORE_V1`은 1.5배 비용 내성 입력을 포함하는 하나의 동결 점수이며 별도 스트레스 점수는 없다.
70점은 테스트넷 후보, 같은 테스트넷 진입 전 동결 점수 80점은 제한된 자동 실거래 후보 기준이다.
테스트넷 성과로 이 점수를 다시 계산하지 않는다. `ROLLING_SCORE_V1`은 승격이 아닌 강등 전용으로,
최근 30일과 최근 완료 거래 30회를 모두 포함하는 관찰창을 5개 동일 UTC 기간으로 나누고 같은 공식,
동결 RiskPolicy와 1.5배 비용 재생을 사용한다. 세부 정의와 hard gate 입력은 기능 명세 VR-005..VR-011을
규범 원본으로 사용한다.

백테스트 게이트를 하나라도 실패하면 총점과 관계없이 탈락한다. 백테스트 게이트와 70점을
통과하면 테스트넷 후보가 된다. 테스트넷 증거와 80점을 모두 만족한 자동 전략만 제한된 실거래
후보가 된다. 수동 실거래는 별도의 실행 안전 게이트를 사용한다.

### 14. 위험 정책과 Kill Switch

자동 전략의 초기 실거래 기본값은 다음과 같다.

- 거래당 계획 손실: 계좌 자산의 0.5% 이하
- 일일 실현+미실현 손실: 2%에서 Kill Switch 고정
- 라이브 고점 대비 낙폭: 5%에서 Kill Switch와 테스트넷 강등
- 선물 최대 레버리지: 5배 이하
- 동시 자동 전략 포지션: 최대 3개

수동 주문은 사용자가 USDT를 직접 입력하지만 하드 한도를 초과하면 반드시 차단한다. 주문 확인만으로
우회할 수 없다. 확인할 때 계좌·심볼별 노출을 트랜잭션으로 예약하고, 제출 직전 거래소의 권위 상태로
잔고·노출·모드를 다시 검사한다. 한도를 낮추는 변경은 즉시 적용하고, 높이는 변경은 주문 흐름과
분리된 위험 정책 변경, 영향 미리보기와 별도 재인증·확인이 필요하다.

Kill Switch는 네 동작을 구분한다.

1. `PAUSE_NEW_EXPOSURE`: 신규 노출 의도를 받지 않는다.
2. `CANCEL_PENDING_ENTRIES`: 아직 체결되지 않은 봇 소유 노출 증가 주문만 취소하고 체결 경합을
   재조정한다. 외부·고아 주문은 차단·경고만 하고 사용자 결정 전 자동 취소하지 않는다.
3. `MAINTAIN_PROTECTIVE_EXITS`: 유효한 reduce-only·현물 보호 목표와 손절, 계좌 재조정은 유지한다.
4. `EMERGENCY_FLATTEN`: 손절 실패, 예상 밖 반대 포지션, 계정 침해 또는 사용자 명시 명령 때만
   fenced exit 절차로 의도 소유 노출을 0으로 만든다.

데이터 단절이나 주문 결과 불명만으로 기존 포지션을 무조건 시장가 종료하지 않는다. 먼저 1~3을
수행하고 권위 상태를 복구한다. Kill Switch는 사용자가 원인 해결과 실제 계좌 상태를 확인할 때까지
latched 상태로 유지한다. 다음 조건은 즉시 Kill Switch를 고정한다.

- 거래소 시간 오차 5초 초과 또는 인증 실패
- 열린 포지션 중 시장·계좌 데이터가 10초 넘게 오래됨
- 주문 결과 불명 또는 계좌 상태 불일치가 30초 넘게 미해결됨
- 중복 주문 의심
- 손절 실패 또는 예상 밖 반대 포지션
- 일일 손실·낙폭·노출 한도 초과
- 비밀 유출 의심
- 강제청산·ADL 또는 거래소 위험 공지

### 15. 저장과 감사

주요 테이블은 authorized_user, redacted_signal_payload, raw_signal, parsed_signal, confirmation, exposure_reservation,
order_intent, order_leg, protection_generation, exchange_order, fill, position_snapshot, external_state,
risk_policy, strategy_version, dataset_snapshot, backtest_run, scorecard, promotion_decision, audit_event다.

감사 이벤트는 append-only로 기록하고 불변 해시와 참조만 가진다. 비밀 탐지·마스킹을 거친 canonical
원문 payload는 별도 TTL 저장소에 두고 감사 이벤트가 이를 참조한다. 원문 해시, 해석, 검증, 승인,
제출, 거래소 응답, 체결, 취소, 재조정, 위험 정책 변경, 전략 승격과 Kill Switch를 인과관계로 연결한다.
마스킹 전 원문은 암호화 여부와 관계없이 디스크에 쓰지 않으며 예외 모드를 두지 않는다.
주문·체결·잔고·위험·승격 증거는 7년 보존한다. 마스킹 canonical text payload는 1년 뒤 삭제하지만
기존 감사 이벤트는 수정하지 않고 삭제 사건과 tombstone을 append한다. 원문 해시, 구조화 결정과
거래 증거는 7년 유지한다. 감사 조회·내보내기·보존 정책 변경도 감사 이벤트로 남긴다.

### 16. 오류 처리와 운영 복구

| 오류 | 동작 |
| --- | --- |
| 잘못된 자연어 | 실행 차단, 필드별 오류와 수정 예시 제공 |
| 가격·잔고 변경 | 기존 확인 만료, 새 미리보기 생성 |
| 주문 타임아웃 | 결과 불명 처리, 조회·체결 재조정 후 결정 |
| WebSocket 단절 | 봇 소유 노출 증가 주문 취소·차단, 보호 주문 유지, 재접속·스냅샷 복구 |
| 부분체결 | 체결 수량만 목표·손절 보호, 잔량 상태 보고 |
| 손절 실패 | latched critical, 봇 소유 노출 증가 주문 취소, fenced 긴급 종료와 잔량 재조정 반복 |
| 프로세스 재시작 | 미완료 의도 검색, 실제 계좌와 조정 후 재개 |
| Telegram 장애 | 자동 전략은 기존 정책 유지, 새 수동 명령 거절 |
| 데이터 무결성 실패 | 해당 데이터·전략 점수 무효화, 승격 차단 |
| 강제청산·ADL | Critical 사건, 전략 즉시 중지·강등, 사용자 재승인 전 잠금 |

### 17. 테스트 전략

- **단위 테스트**: 파서, 숫자 출처, 비중·가격 방향, 십진수 반올림, 점수식
- **속성 테스트**: 임의 가격·비중·LONG/SHORT에서 불변식과 중복 방지
- **상태 머신 테스트**: 가능한 전이만 허용하고 재생 결과가 동일함을 검증
- **계약 테스트**: Gate 요청·응답·오류·정밀도와 Telegram callback 계약
- **통합 테스트**: 테스트넷 주문, 부분체결, cancel/fill 경합, 목표, 손절 잔량 0과 잔고 반영
- **장애 주입**: 타임아웃, 중복 업데이트, 순서 뒤바뀜, 재연결, 재시작, 시계 오차,
  보호 owner lease 인수와 늦은 체결
- **재조정 테스트**: Intent·Leg·ExchangeOrder 상태, fill ID 중복 제거, protection generation,
  외부·고아 주문과 snapshot/event watermark
- **Golden backtest**: 고정 데이터·전략·비용의 거래 목록과 점수 해시
- **보안 테스트**: 다른 사용자·그룹 채팅·오래된 버튼·비밀 마스킹·wallet/출금 권한·IP 허용 목록 검사
- **운영 리허설**: Kill Switch, 키 폐기·교체, 백업 복구와 실거래 재잠금

거래 핵심 로직은 테스트를 먼저 작성하고 예상 실패를 확인한 뒤 구현한다. 버그 수정은 원래 실패를
재현하는 테스트가 없으면 완료로 보지 않는다.

### 18. 배포와 환경 분리

```text
local/dev      가짜 거래소 또는 기록된 이벤트, 개발 Telegram bot
testnet        Gate 테스트넷 키, 별도 Telegram bot, 실거래 키 접근 불가
live           Gate 실거래 키, 별도 Telegram bot, 기본 잠금, 자동 전략/수동 엔진 게이트별 허용
research       거래 키 없음, 데이터·백테스트 전용
```

각 환경은 별도 설정과 자격 증명을 가진다. 운영 데이터는 자동 백업하며 복원 리허설을 수행한다.
프로세스는 비정상 종료 뒤 자동 시작하되, 재조정 완료 전에는 신규 주문을 받지 않는다.

### 19. 채택하지 않은 설계

- **Freqtrade를 전체 런타임으로 사용**: 빠르지만 현재 자연어 다단계 주문·Telegram 전용 UX와
  Gate 고유 복구 규칙을 정확히 통제하기 어렵다.
- **Hummingbot을 전체 런타임으로 사용**: 주문·마켓메이킹에는 강하지만 7년 연구·점수화와 수동
  시그널 UX에 추가 복잡도가 크다.
- **LLM이 주문 JSON을 직접 생성·실행**: 숫자 환각과 문맥 오해를 거래 손실로 연결하므로 금지한다.
- **백테스트 최고 수익 전략 자동 선택**: 데이터 스누핑과 과최적화를 증폭하므로 금지한다.
- **현물과 선물을 수동으로 동시에 실행**: 사용자가 명시적으로 제외했으며 v1에서 금지한다.

### 20. 현재 설계에서 사용자 검토가 필요한 기본값

다음 값은 보수적인 초기 기본값으로 문서화했으며 사용자가 설계 검토에서 변경할 수 있다.

- 미리보기 확인 만료 60초
- 확인 뒤 불리한 가격 변화 0.5%에서 재확인
- 전략 실거래 게이트: Sharpe 1.0, Profit Factor 1.20, MDD 20%
- 테스트넷 최소 30일·완료 거래 30회
- 수동 실거래 엔진 게이트: 테스트넷 수동 주문 의도 30건과 안전 사건 0건
- 자동 전략 거래당 위험 0.5%, 일일 손실 2%, 라이브 낙폭 5%
- 자동 전략 실거래 후보: 테스트넷 진입 전 동결한 동일 `SCORE_V1` 80점
- 선물 isolated margin, auto-add-margin off, 계약별 활성 Intent 하나

이 값들은 승인 전까지 실거래 권한을 만들지 않는다.

### 21. 주요 근거 자료

- [GitHub Spec Kit](https://github.com/github/spec-kit)
- [Gate API v4](https://www.gate.com/docs/developers/apiv4/en/)
- [Gate Spot WebSocket](https://www.gate.com/docs/developers/apiv4/ws/en/)
- [Gate Futures WebSocket](https://www.gate.com/docs/developers/futures/ws/en/)
- [Telegram Bot API](https://core.telegram.org/bots/api)
- [CCXT](https://github.com/ccxt/ccxt)
- [Gate official Python SDK](https://github.com/gateio/gateapi-python)
- [vectorbt](https://github.com/polakowo/vectorbt)
- [Freqtrade Gate support](https://www.freqtrade.io/en/stable/exchanges/#gateio)
- [Hummingbot exchanges](https://hummingbot.org/exchanges/)
- [Time Series Momentum](https://doi.org/10.1016/j.jfineco.2011.11.003)
- [Risks and Returns of Cryptocurrency](https://academic.oup.com/rfs/article/34/6/2689/5912024)
- [Volatility Managed Portfolios](https://doi.org/10.1111/jofi.12513)
- [The Deflated Sharpe Ratio](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551)
- [The Probability of Backtest Overfitting](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253)

---

## AI-Structured English Design

### System Intent

```yaml
system: hoonjae-money-pipe
owner_model: single_user_private
interaction_surface: telegram_only
exchange:
  name: Gate
  markets: [USDT_SPOT, USDT_PERPETUAL]
  manual_market_selection: exactly_one
live_trading:
  default: locked
  unlock_authority: authorized_user_only
  automated_path: [BACKTEST_GATE, UNTOUCHED_FINAL_HOLDOUT, TESTNET_GATE, BOUNDED_LIVE]
  manual_path: [EXECUTION_TESTS, MANUAL_TESTNET_GATE, PER_INTENT_CONFIRMATION, BOUNDED_LIVE]
ai_authority:
  allowed: [text_extraction, research_candidates, explanation, reporting]
  forbidden: [direct_order_submission, live_code_mutation, gate_bypass]
```

### Bounded Contexts

- `telegram_control`: identity, commands, callbacks, reports, update deduplication.
- `signal_intake`: block segmentation, deterministic parsing, AI fallback, field provenance.
- `risk_policy`: preflight checks, exposure, stop policy, live lock, Kill Switch.
- `execution`: persisted intents, spot/futures adapters, orders, fills, protective exits.
- `reconciliation`: WebSocket collection, REST snapshots, replay, mismatch resolution.
- `research`: datasets, backtests, walk-forward, sensitivity, scorecards.
- `promotion`: immutable strategy versions, evidence gates, testnet/live state.
- `audit`: append-only causal event trail with secret redaction.

### Process Isolation

```yaml
trading_runtime:
  may_read_live_secrets: only_in_live_environment
  may_submit_orders: through_validated_order_intent_only
research_worker:
  may_read_live_secrets: false
  may_submit_orders: false
strategy_registry:
  accepts: immutable_version_plus_evidence
  rejects: mutable_or_unscored_candidate
```

### Core Invariants

- A rejected parse candidate may map to zero markets; every persisted and confirmable manual intent maps
  to exactly one exchange market, never both.
- KRW input has zero causal influence on any order.
- Raw Telegram text is secret-scanned before persistence; only redacted canonical text and the
  pre-redaction source-text hash persist.
- Every numeric order field has source provenance or a deterministic derivation.
- AI output cannot cross the execution boundary without deterministic validation.
- A confirmed intent is single-use and expires on time or material state change.
- Unknown submission outcome triggers reconciliation, never blind retry.
- Intent, leg, exchange order, fill, and protection generation have separate idempotent identities.
- Residual stop closes use monotonic exit-attempt sequences with one fenced close open at a time.
- Take-profit quantity never exceeds actual filled quantity.
- Exactly one fenced protection owner can submit a stop-loss close for a generation.
- Stop loss exits all intent-owned remaining exposure; venue outage leaves a latched critical retry loop.
- Futures exits cannot create reverse exposure.
- Perpetual v1 uses isolated margin, auto-add-margin off, and one active owner per contract.
- A dedicated bot subaccount is sole writer; external/orphaned state blocks new risk and is not auto-cancelled.
- Hard risk limits cannot be bypassed by confirming an order.
- Kill Switch cancels bot-owned exposure-increasing orders only; external/orphaned state awaits user decision.
- Automated live requires immutable strategy evidence; manual live requires separate engine-safety evidence
  and per-intent preview/confirmation.
- Every state-changing event is audit-linked and secret-redacted.
- SCORE_V1, RiskPolicy, strategy, and dataset versions are immutable promotion inputs.

### Reproducible Scoring and Promotion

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

- A frozen `evaluation_manifest` identifies non-overlapping UTC OOS and once-revealed final-holdout
  ranges plus dataset, strategy, RiskPolicy, and cost-model hashes. Each scored segment uses equal
  normalized capital, starts/ends flat with boundary costs, and excludes indicator warm-up.
- The scoring population concatenates every scored segment's net daily returns, mark-to-market execution
  events, and intent-level zero-to-zero round trips in timestamp order.
- `scored_calendar_days` is scored `[start,end)` seconds divided by 86,400. `CAGR` is
  `product(1+daily_net_return)^(365.2425/scored_calendar_days)-1`; `MDD` uses every input-bar
  close and execution event; `Calmar=CAGR/MDD`, with score input 3.0 only when MDD is zero and CAGR positive.
- `ProfitFactor` is positive completed-intent net PnL divided by absolute negative net PnL. Profit with no
  loss reports infinity but scores as 2.0; no completed trade scores as 0. Hard-gate Sharpe uses UTC daily
  net returns, zero risk-free rate, sample standard deviation, and `sqrt(365)` annualization.
- Stability fields use equal-capital OOS walk-forward segments and exclude final holdout. The largest
  positive share is 1 when there is no positive segment.
- `base_net_return` is geometric net return over the scoring population. `stressed_net_return` reruns the
  same manifest and candidate with fee rates and slippage values each at 1.5x; every other input is fixed.
- One intent-owned exposure round trip is one completed trade despite multiple entries, targets, or partial
  fills. Zero-fill expired order legs divided by submitted legs is the unfillable ratio; no submission is 1.
- Free parameters are all strategy or RiskPolicy dimensions assigned multiple values across recorded trials,
  including conditional dimensions; immutable venue metadata is excluded.
- Computation uses at least 28-digit Decimal precision without intermediate rounding. The final sum alone
  uses decimal `ROUND_HALF_EVEN` to two places. Undefined components score zero; undefined hard gates fail.
- `DSR_V1` covers every recorded trial. `PBO_CSCV_V1` splits the chronological OOS trial matrix into
  10 consecutive partitions differing in size by at most one, assigns remainder rows to earliest partitions,
  and evaluates all 252 possible 5/5 combinations. Version and input hash are retained;
  DSR >0 and PBO <=20% are mandatory hard gates, not replaceable penalties.

There is one frozen `SCORE_V1`; 1.5x costs are its cost-resilience input, not a second score. Testnet eligibility
requires `SCORE_V1 >=70` and `stressed_net_return >0`. Bounded automated live requires that same pre-testnet
frozen score to be at least 80 plus a passing testnet gate and explicit bounded-exposure approval. Testnet
performance never recomputes the research score. `ROLLING_SCORE_V1` uses the same formula on a five-segment
window containing both the latest 30 days and 30 completed trades and is demotion-only.

### Risk, Kill Switch, and Manual-Live Gate

```yaml
initial_automated_live_limits:
  planned_loss_per_trade_max: 0.005
  daily_realized_plus_unrealized_loss_max: 0.02
  live_peak_drawdown_max: 0.05
  futures_leverage_max: 5
  simultaneous_automated_positions_max: 3
kill_switch:
  actions:
    - PAUSE_NEW_EXPOSURE
    - CANCEL_BOT_OWNED_PENDING_ENTRIES
    - MAINTAIN_PROTECTIVE_EXITS_AND_RECONCILIATION
    - EMERGENCY_FLATTEN_ONLY_FOR_DEFINED_INCIDENTS
  latched_until_user_reconciliation: true
manual_live_gate:
  completed_testnet_intents_min: 30
  required_paths: [spot_buy, spot_sell, futures_long, futures_short, partial_fill,
                   cancel_fill_race, stop_to_zero, reconnect, restart, kill_switch]
  duplicates_max: 0
  unresolved_mismatches_max: 0
  secret_exposures_max: 0
  forced_liquidations_max: 0
  auto_deleveraging_events_max: 0
  separate_user_unlock: required
```

Manual USDT sizing and confirmation cannot bypass hard risk limits. Limit decreases apply immediately;
increases require a separate policy-change preview and re-authenticated approval. External/orphaned state is
never auto-cancelled or adopted. Emergency flatten is limited to stop failure, unexpected reverse exposure,
account compromise, or explicit user command; data loss alone first pauses, reconciles, and preserves exits.

### Audit and Retention Model

- Append-only `audit_event` records contain immutable hashes and causal references, never a short-TTL payload.
- Secret-scanned redacted canonical text lives in a separate `redacted_signal_payload` TTL store; unredacted
  Telegram text never reaches disk, logs, audit persistence, or error responses.
- Redacted canonical payload is deleted after one year. Deletion appends a tombstone and deletion event and
  does not mutate prior audit events.
- Source hashes, structured decisions, order/fill/balance/risk evidence, promotion evidence, and audit events
  remain for seven years. Reads, exports, and retention-policy changes are themselves audited.

### Proposed Module Map

```text
src/
  control/          Telegram auth, commands, previews, callbacks
  signals/          grammar, block splitter, extractors, provenance, validators
  domain/           intents, legs, orders, fills, positions, policies, states
  risk/             sizing, exposure, costs, stop policy, Kill Switch
  exchange/gate/    REST, spot WS, futures WS, precision, reconciliation
  execution/        orchestration, outbox, order state machine, recovery
  reporting/        event summaries, PnL, daily/weekly/monthly reports
  strategies/       immutable interfaces and approved strategy versions
  research/         datasets, backtests, walk-forward, scoring, promotion evidence
  audit/            append-only events and redaction
tests/
  unit/ contract/ integration/ replay/ chaos/ security/ backtest/
```

This map is architectural guidance, not an implementation plan. Exact files and tasks are deferred until
the user approves the specification and design.

### Promotion Decision

```text
if automated_intent and any backtest_gate fails:
    REJECT
else if automated_intent and (frozen_score_v1 < 70 or stressed_net_return <= 0):
    REJECT
else if automated_intent and automated_testnet_evidence missing:
    TESTNET_CANDIDATE
else if automated_intent and (frozen_score_v1 < 80 or automated_testnet_gate fails):
    HOLD_OR_RETIRE
else if automated_intent:
    BOUNDED_LIVE_CANDIDATE_REQUIRING_USER_APPROVAL

if manual_intent and manual_engine_gate missing:
    TESTNET_ONLY
else if manual_intent:
    BOUNDED_MANUAL_LIVE_CANDIDATE_REQUIRING_USER_APPROVAL_AND_PER_INTENT_CONFIRMATION
```

### Next Workflow Gate

The next permitted step is user review of this design and the feature specification. Only after approval
may `$speckit-plan` or the Superpowers writing-plans workflow create an implementation plan.
