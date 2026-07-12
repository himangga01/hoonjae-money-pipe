# 개인용 Telegram Gate AI 보조 자동거래 서비스 설계

**작성일**: 2026-07-10
**최종 검토일**: 2026-07-12
**승인일**: 2026-07-12
**상태**: Approved — 사용자 명시 승인 완료
**승인 기록**: [2026-07-12 명세·설계 승인](../../approvals/2026-07-12-personal-crypto-trading-spec-approval.md)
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

Research Worker는 별도 OS·container·DB 역할, network와 volume을 사용한다. live secret mount와
환경변수, 거래 endpoint egress, Docker socket, 운영 outbox와 promotion write를 모두 금지한다.
Strategy Registry에는 전용 promotion writer만 digest-pinned image, 코드 해시와 서명된 read-only
artifact를 등록한다. Trading Runtime은 등록된 불변 버전만 불러온다. 이 분리는 과도한 연구 작업이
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

- v1은 webhook을 금지하고 TLS outbound `getUpdates` long polling만 사용한다. 시작할 때
  `getWebhookInfo.url`이 비어 있지 않으면 거래 runtime을 fail-closed로 중지한다.
- 정확한 숫자 `User ID`와 `Chat ID`를 모두 검사한다.
- `private` 채팅만 허용하고 사용자명은 인증에 사용하지 않는다.
- 중복 `update_id`는 처리 결과와 함께 기록해 다시 실행하지 않는다.
- edited·channel·business update는 거래 명령으로 처리하지 않는다.
- 버튼에는 주문 내용 대신 서버가 보관한 일회용 난수 식별자만 넣는다.
- 확인 식별자는 60초 만료, 단일 사용, 소비 시각·요청 버전·callback nonce를 가진다.
- `/unlock_live`와 위험 한도 상향은 offline provisioning한 vault-backed TOTP를 추가로 요구한다.
  `/approve <challenge> <totp>` challenge는 30초·한 작업에만 유효하고 소비한 time-step을 재사용하지
  않는다. 10분 내 5회 실패하면 15분 step-up 잠금과 신규 노출 중지를 적용한다. TOTP 메시지는
  메모리에서 즉시 마스킹하고 영속화하지 않으며 복구·재등록은 실거래를 다시 잠근다.
- host-local operator CLI는 최초·복구 TOTP 결속, API key 회전과 `RELOCK`만 허용한다. 주문, 취소,
  position flatten과 위험 상향은 지원하지 않는다. Telegram 계정 상실 중 사용자가 Gate UI에서
  긴급 종료한 거래는 sole-writer 사고로 기록하고 `EXTERNAL/ORPHANED` 재조정·재승인 전 재개하지 않는다.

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

`/cancel`, `/exit`, `/resume`, live unlock과 위험 변경은 대상, 수량, `LIVE/TESTNET`,
`MANUAL/AUTOMATED`, `SPOT/PERPETUAL`, masked subaccount, 권위 snapshot과 incident epoch를 보여 주는
미리보기와 일회용 확인을 사용한다. `/stop`의 신규 노출 pause만 즉시 실행하고 emergency flatten은
별도 TOTP challenge를 요구한다. 모든 preview 상단에 환경과 live-lock 상태를 큰 표식으로 표시한다.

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
- 양수 오름차순 `4-5배`는 4배로 고정하되 Gate·risk tier·RiskPolicy 범위 밖이면 보정하지 않고 거부한다.
- `PRICE_OUTLIER_V1`은 LONG target 오름차순·SHORT 내림차순을 강제한다. 인접 target
  `p_i,p_(i+1)`에 `g_i=abs(p_(i+1)-p_i)/min(p_i,p_(i+1))`를 사용한다. `g_i>0.50`이거나 다른
  gap이 둘 이상이고 `g_i>5*median(other_gaps)`이면 전체 intent를 거부한다. 0 이하 가격도 거부하며,
  ASTR 마지막 `0.32` 거부와 VVV target 통과를 golden test로 고정한다.
- `제시가 혹은 현재가`는 2초 이하 best quote에서 LONG `min(quoted,best_ask)`, SHORT
  `max(quoted,best_bid)` limit으로 정한다. effective price가 다음 진입·손절·목표를 통과하거나 strict
  ladder 순서를 깨면 즉시체결·병합하지 않고 전체를 거부해 새 입력을 요구한다.
- 거래소 가격 단위, 최소 수량, 최소 금액과 선물 계약 승수를 검사한다.

#### 7.3 미리보기

미리보기는 원문 해석, 무시한 블록, 경고, 시장 하나, 입력 USDT, 진입별 주문량, 목표별 익절량,
손절 가격과 수량, 수수료·슬리피지 추정, 선물 증거금·명목 노출, 정상 손절 체결을 가정한 계획
손실과 gap 스트레스 손실, `MANUAL_V1` 한도 사용·잔여량을 표시하며 손실 상한 보장이 아님을 명시한다.
미리보기 생성부터 외부 제출 직전까지 LONG·현물은 best ask 상승률, SHORT은 best bid 하락률이
0.5%를 넘거나 quote가 2초보다 오래됨, 잔고·시장 metadata·포지션 모드·위험 정책이 바뀌면
확인 전후와 무관하게 폐기하고 새 계산을 요구한다.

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

`LOGICAL_SUBMISSION_V1`은 기능 명세 FR-030의 RFC 8785 field set으로 고정하고 ordinary Gate client
ID를 `t-h1` + 무패딩 lowercase Base32 SHA-256 앞 26자로 만든다. 전체 tuple mapping을 충돌 검사하고
retry에서도 바꾸지 않는다. price-trigger parent는 `id/id_string`, child는 `trade_id`를 사용한다.
parent ID 전 timeout은 canonical request fingerprint와 시간창으로 open·finished parent를 조회하고,
모호한 동안 replacement와 owner release를 금지한다.

금액과 수량은 이진 부동소수점이 아닌 십진수로 계산한다. 새 시장 metadata를 주문 직전에 읽고 수량
절댓값은 0 방향으로 내린다. 매수 진입 가격은 내리고 매도 진입 가격은 올려 추격을 만들지 않으며,
LONG·현물 손절 trigger는 올리고 SHORT 손절 trigger는 내려 더 이른 보호 쪽으로 맞춘다. 수수료 포함
예산 초과, 최소 수량 미달과 dust는 거부한다. 거래소가 정규화한 결과와 metadata hash도 의도에 보존한다.

도메인 상태 변경과 `outbox_message` 생성은 한 PostgreSQL transaction이다. 모든 intent/outbox는
`execution_attestation_id, live_epoch, risk_policy_epoch`을 가진다. 단일 durable dispatcher가 세 epoch와
claim fencing을 비교하고 `UNKNOWN_IN_FLIGHT`를 commit한 뒤 고정 expiry를 넣어 서명한다. in-memory
queue는 wake-up hint일 뿐이다. 이전 요청 expiry와 endpoint별 parent·child 상태가 terminal이 될 때까지
takeover·replacement를 금지한다. 오래된 worker와 다른 attestation·epoch의 전송은 거부한다.

### 9. 분할 진입, 익절과 손절

- 사용자가 입력한 USDT를 진입 비중으로 나눈다.
- 선물의 입력 USDT는 증거금 예산이고 명목 주문량은 적용 레버리지로 계산한다.
- 목표 주문은 계획 수량이 아니라 실제 체결 수량만 대상으로 만든다.
- 목표가 N개면 실제 체결 수량을 N등분하고 마지막 목표가가 반올림 잔량을 가진다.
- 현물 목표는 `익절 매도`, 선물 목표는 반대 포지션을 만들지 않는 `익절 종료`다.
- 첫 체결이 발생하는 즉시 거래소 조건 손절을 기본 보호 소유자로 설치한다. 로컬 감시는 같은 손절을
  동시에 제출하지 않으며, 재조정으로 거래소 보호 주문 부재를 확인하고 더 높은 fencing token의
  lease를 획득한 장애 복구 상황에서만 대체 손절을 제출한다.
- 제한된 live entry는 첫 부분체결부터 DB 장애 동안에도 venue-atomic attached 또는 position-bound
  보호가 유지됨을 Gate endpoint contract test로 증명해야 한다. non-reversing atomic protection을
  입증하지 못한 spot·perpetual adapter 경로는 testnet-only다.
- 손절 발동 시 Intent를 `EXITING`으로 고정하고 protection generation을 증가시킨다. 그다음 미체결
  진입과 목표에 취소 요청을 보내고, 취소·동시 체결을 재조정한 뒤 거래소 실잔량을 다시 읽는다.
  해당 세대의 새 exit attempt sequence와 고유 close ID로 의도 소유 잔량을 손절한다. 늦은 체결로
  잔량이 다시 생기면 기존 close 종료를 확인한 뒤 다음 sequence를 발급하고, 잔량이 0이 될 때까지
  같은 protection generation 안에서 반복한다.
- 현물은 base asset별 활성 Intent owner 하나만 허용한다. account-wide 예약은 열린 매도, triggered
  child와 체결 수량을 모두 포함한다. 현물 손절은 지갑 전체가 아니라 해당 Intent가 소유한
  `base fills - base fee + base rebate - exits` 수량만 매도한다. quote·third-token fee는 비용으로만
  기록하고 ledger와 권위 attributable free+locked balance 중 작은 값으로 모든 종료를 제한한다.
  외부 잔고가 불명확하면 사용자 판정 전 신규 종료를 차단한다.
- 손절이 부분체결·거절되면 신규 주문을 차단하고 잔량을 반복 재조정하며 최상위 경고를 보낸다.
- 증거금 부족에 의한 거래소 종료는 `강제청산`으로 분류하고 정상 손절과 구분한다.

### 10. Gate 어댑터 설계

주문 제출·취소·스냅샷 복구는 REST를 기본으로 하고, 시장·주문·체결·잔고·포지션 업데이트는
WebSocket을 사용한다.

#### 현물

- 별도 read/write 키를 사용하고 wallet·출금 권한을 모두 금지하며 IP 허용 목록을 강제한다.
- `quote=USDT`인 현물만 허용한다.
- 시장가 매수의 금액 단위와 시장가 매도의 수량 단위가 다른 점을 어댑터에서 통일한다.
- 최소 수량·금액, 가격 tick과 거래 상태를 매 preview와 제출 직전에 새로 읽고 metadata hash를 묶는다.
- 주문, 사용자 체결과 잔고 스트림을 구독한다.

#### USDT 무기한 선물

- 현물과 다른 read/write 키를 사용하고 wallet·출금 권한을 금지하며 IP 허용 목록을 강제한다.
- 계약 수량과 기초자산 수량을 혼동하지 않고 `quanto_multiplier`, `order_price_round`,
  `order_size_min/max`, `enable_decimal`을 매번 확인한다.
- 포지션 감소·익절·손절은 reduce-only 의미를 강제한다.
- `/futures/usdt/contracts`의 exact name, `type=direct`, `status=trading`, `in_delisting=false`만
  허용한다. `contract_type`은 상품 분류이므로 무기한 판정에 쓰지 않으며 `/delivery`, USDC와
  inverse 계약을 거부한다.
- v1은 isolated margin, auto-add-margin off, one-way mode를 고정한다. 같은 계약에는 수동·자동을
  합쳐 하나의 활성 Intent owner만 허용하며 모드 전환은 열린 주문·포지션이 없을 때만 허용한다.
  양수 오름차순 레버리지 범위의 하한이 contract·현재 risk tier·RiskPolicy 범위 안인지 검사하고,
  보정 없이 거부한다. isolated 설정 후 `pos_margin_mode`와 실제 leverage를 다시 조회한다.
- 미리보기는 입력 USDT가 증거금 예산임을 표시하고, 명목 노출·유지증거금·강제청산 거리·gap
  스트레스 손실을 보여준다. 계획 손실은 정상 손절 체결 가정값이지 손실 상한 보장이 아니다.
  현재 tier 유지증거금과 mark price로 보수적 청산 경계를 계산하고 stop이 gap·slippage buffer보다
  먼저 오지 않으면 주문을 거부한다. 보호 price-trigger는 Gate mark price type을 사용하고 부분체결,
  leverage·tier 변경과 제출 직전에 다시 검사한다. 거래소 `liq_price`는 참고값으로만 표시한다.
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

- `RESEARCH_PROTOCOL_V1`은 마지막 365일을 최종 완전 미사용 검증 구간으로 고정한다.
- 그 앞 구간은 최소 730일 expanding train, 90일 OOS, 90일 step으로 최소 8개 fold를 만든다.
- 각 OOS 전에 탐색 공간과 선택 규칙을 동결하고 lookback·최대 보유 기간만큼 purge·embargo한다.
- holdout은 완료 거래 30회 미만이면 승격 실패하며 OOS 집계 성과로 실패를 상쇄하지 않는다.
- 최종 완전 미사용 검증 구간을 열기 전에 전략 코드, 파라미터, 데이터 정제와 운영 RiskPolicy
  버전을 함께 동결한다. 결과를 본 뒤 하나라도 바꾸면 그 구간은 소진된 것으로 보고 다시
  holdout으로 사용하지 않는다. 다음 판정은 새로 쌓인 forward data 또는 사전에 정의한 nested
  walk-forward 외부 구간에서만 수행한다.
- 서로 겹치는 라벨이나 보유 기간이 있으면 학습·검증 경계에서 제거·격리한다.
- 결과를 보기 전에 family, 탐색 공간, 선택 규칙과 예상 trial을 등록하고 실행·실패·중단·수동 열람한
  모든 variant를 append-only trial registry에 기록한다. 버전 고정 `DSR_V1 >= 0.95`와
  `PBO_CSCV_V1 <= 0.20`은 대체 불가능한 하드 게이트다.
- 실행 전 constraint 거부는 matrix에서 제외하고 사유를 남긴다. 결과가 생성·열람된 trial이 실패·중단되면
  같은 immutable trial ID/attempt로 완결 재실행하며, 하나라도 미완료면 승격을 차단한다. 정상 무거래
  완료는 all-zero 열이다. DSR과 PBO는 holdout을 제외한 사전 등록 OOS 일별 행렬만 사용한다.

#### 비용·실행 모델

- 실제 Gate 수수료 등급과 maker/taker 비중
- 스프레드·변동성·주문 크기에 따른 슬리피지
- 선물 펀딩비와 마크 가격
- 최소 주문·가격 단위와 계약 승수
- 부분체결, 취소 지연, 신호 계산 지연과 다음 봉 체결
- 손절 gap과 시장 충격
- 강제청산·자동 디레버리징 가능성

`COST_STRESS_V1`의 모든 배율은 base 대비 한 번만 적용한다.

| 시나리오 | fee | slippage | funding debit/credit | signal/order/cancel delay | fill cap | stop gap |
| --- | ---: | ---: | --- | --- | ---: | ---: |
| A | 1.5 | 1.5 | 1 / 1 | 0 / 0 / 0 bar | base | 1 |
| B | 1 | 1 | 1.5 / 0 | 0 / 0 / 0 bar | base | 1 |
| C | 1 | 1 | 1 / 1 | 1 / 1 / 2 bar | 50% | 1 |
| Combined D | 1.5 | 1.5 | 1.5 / 0 | 1 / 1 / 2 bar | 50% | 1.5 |

C와 D는 maker 한 tick trade-through와 같은 bar에서 불리한 손절 우선을 함께 적용한다.

검증된 historical L2 호가가 없는 기간은 `OHLCV_FALLBACK_V1`로 고정한다. 신호가 만든 주문은
다음 bar부터만 체결 가능하고, bar당 base 체결 상한은 point-in-time 계약 승수로 환산한 base
volume의 1%다. maker 매수는 low가 limit보다 한 tick 이상 낮고 maker 매도는 high가 limit보다
한 tick 이상 높아야 한다. spread proxy는 `max(one_tick, 0.10*(high-low))`이며 C·D의 50% cap은
이 base 상한에 한 번만 적용한다. volume, tick 또는 multiplier를 검증할 수 없으면 해당 평가는
실패한다. 데이터 source·timeframe·모델 버전과 입력 해시는 evaluation manifest에 보존한다.

point-in-time Gate fee tier, risk tier와 contract metadata를 입력 해시로 보존한다. 모든 시나리오
순수익이 양수여야 하며 가장 낮은 수익을 `stressed_net_return`으로 사용한다.

#### 백테스트 → 테스트넷 게이트

- 양의 워크포워드 구간 비율 >= 70%
- DSR 확률 >= 95%
- backtest-overfitting 확률 <= 20%
- holdout 365일·30회에서 base와 모든 stress 순수익 > 0, Profit Factor >=1.20, Sharpe >=1.00,
  MDD <=20%, 강제청산·ADL = 0
- worst-case 비용 내성을 포함한 단일 동결 `SCORE_V1` >= 70점

#### 테스트넷 → 제한된 자동 실거래 게이트

- 최소 30일과 완료 거래 30회 중 더 늦은 시점까지 실행
- 테스트넷 순성과 > 0, 테스트넷 진입 전에 동결한 동일 `SCORE_V1` >= 80점
- 부분체결, cancel/fill 경합, 재연결, 재시작, 손절 후 잔여 노출 0과 Kill Switch 증거 보유
- 중복 주문, 미해결 상태 불일치, 비밀 노출, 강제청산·ADL = 0
- build hash, Gate adapter/API contract, DB schema, RiskPolicy, 환경과 hashed subaccount가 testnet
  증거와 동일하고 사용자가 고정 전략 버전과 제한 노출을 별도로 승인

#### 수동 실거래 엔진 게이트

- 전략 수익성 게이트를 적용하지 않고 실행 안전성만 판정한다.
- 최소 30일과 수동 intent 30건 중 더 늦은 시점까지 현물 매수·매도, 선물 LONG·SHORT, 부분체결,
  cancel/fill 경합, 전량 손절, 재연결, 재시작과 Kill Switch 경로 완료
- 중복 주문, 미해결 상태 불일치, 비밀 노출, 강제청산·ADL = 0
- 자동 gate와 동일한 execution artifact·계정 tuple을 보유하고, 사용자가 수동 시그널 수익성이
  검증된다는 뜻이 아님을 확인한 뒤 수동 실거래를 별도로 잠금 해제

#### 100점 점수

```text
clamp01(x) = min(1, max(0, x))
profitability = 12.5*clamp01(CAGR/0.50) + 12.5*clamp01((ProfitFactor-1.0)/1.0)
risk = 12.5*clamp01(1-MDD/0.20) + 12.5*clamp01(Calmar/3.0)
stability = 10*positive_walk_forward_ratio + 10*clamp01(1-largest_positive_segment_share)
cost_resilience = 15*clamp01(stressed_net_return/base_net_return)
execution_realism = 5*clamp01(completed_trades/100) + 5*clamp01(1-unfillable_order_ratio)
simplicity = 5*clamp01(1-free_parameter_count/10)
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
- `base_net_return`은 전체 점수 모집단의 기하 누적 순수익이다. `stressed_net_return`은 동일 후보의
  `COST_STRESS_V1` 중 가장 낮은 기하 누적 순수익이다. base 또는 어느 필수 stress든 0 이하면
  비용 내성은 0점이다.
- `completed_trades`는 intent 소유 노출 0→0 round trip 수다. `unfillable_order_ratio`는 유효 기간
  안에 체결 0으로 종료된 주문 구간/전체 제출 구간이며 제출이 없으면 1이다.
- `free_parameter_count`는 전체 trial에서 둘 이상의 값을 시험한 전략·RiskPolicy 독립 차원 수다.
- 최소 28자리 Decimal로 중간 반올림 없이 계산하고 최종 합계만 `ROUND_HALF_EVEN` 소수 둘째 자리로
  반올림한다. 계산 불가능한 구성요소는 0점, 계산 불가능한 하드 게이트는 승격 실패다.

`DSR_V1`과 `PBO_CSCV_V1`의 정확한 수식·matrix·tie·missing-data 계약은 기능 명세 VR-005와
VR-013을 따른다. `SCORE_V1`은 worst-case 비용 내성 입력을 포함하는 하나의 동결 점수이며 별도
스트레스 점수는 없다.
70점은 테스트넷 후보, 같은 테스트넷 진입 전 동결 점수 80점은 제한된 자동 실거래 후보 기준이다.
테스트넷 성과로 이 점수를 다시 계산하지 않는다. `ROLLING_SCORE_V1`은 승격이 아닌 강등 전용으로,
매일 00:05 UTC에 미실현 손익을 포함해 최근 30일과 최근 완료 거래 30회를 모두 포함하는 관찰창을
5개 동일 UTC 기간으로 나누고 같은 공식과 worst-case 비용 재생을 사용한다. 90일 안에 30회를
채우지 못하면 증거 부족으로 강등한다. 세부 정의와 hard gate 입력은 기능 명세 VR-005..VR-013을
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

수동 `MANUAL_V1`은 intent당 planned loss <= equity 0.5%, aggregate open risk <=2%, spot budget
<=10%, futures margin budget <=5%, futures notional <=20%, leverage <=5와 동시 manual intent <=3을
고정한다. 미리보기는 사용량과 잔여량을 모두 표시한다.

일일 손실은 bot subaccount 전체를 대상으로 00:00 UTC mark-to-market equity `E0`에서 시작한다.
`daily_loss=max(0,-(E_now-E0-net_external_cashflow)/E0)`이며 realized/unrealized PnL, fee와 funding을
포함한다. live drawdown은 외부 현금 흐름을 제거한 equity high-water mark를 분모로 하고 두 한도 모두
`>=` 경계에서 Kill Switch를 고정한다.

수동 주문은 사용자가 USDT를 직접 입력하지만 하드 한도를 초과하면 반드시 차단한다. 주문 확인만으로
우회할 수 없다. 확인할 때 계좌·심볼별 노출을 트랜잭션으로 예약하고, 제출 직전 거래소의 권위 상태로
잔고·노출·모드를 다시 검사한다. 한도를 낮추는 변경은 즉시 적용하고, 높이는 변경은 주문 흐름과
분리된 위험 정책 변경, 영향 미리보기, 작업별 vault-backed TOTP step-up과 확인이 필요하다.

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

주요 테이블은 authorized_user, step_up_challenge, redacted_signal_payload, raw_signal, parsed_signal,
confirmation, exposure_reservation, order_intent, order_leg, protection_generation, exchange_order, fill,
position_snapshot, external_state, outbox_message, risk_policy, strategy_version, trial_registry,
dataset_snapshot, backtest_run, scorecard, execution_attestation, promotion_decision, audit_event다.

감사 이벤트는 append-only로 기록하고 불변 해시와 참조만 가진다. 비밀 탐지·마스킹을 거친 canonical
원문 payload는 별도 TTL 저장소에 두고 감사 이벤트가 이를 참조한다. 원문 해시, 해석, 검증, 승인,
제출, 거래소 응답, 체결, 취소, 재조정, 위험 정책 변경, 전략 승격과 Kill Switch를 인과관계로 연결한다.
마스킹 전 원문은 암호화 여부와 관계없이 디스크에 쓰지 않으며 예외 모드를 두지 않는다.
주문·체결·잔고·위험·승격 증거는 7년 보존한다. 마스킹 canonical text payload는 1년 뒤 삭제하지만
기존 감사 이벤트는 수정하지 않고 삭제 사건과 tombstone을 append한다. 첫 1년은 canonical text부터
full-input replay를 보장하고 이후에는 원문 해시, 구조화 결정, 수치 provenance와 거래 증거의
integrity/causal replay만 7년 유지한다. 감사 조회·내보내기·보존 정책 변경도 감사 이벤트로 남긴다.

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
| Telegram 60초 단절 | `PAUSE_NEW_EXPOSURE`, 보호 종료·재조정 유지, 알림 outbox 재전송과 사용자 확인 대기 |
| DB outage·disk-full·commit 불명 | 신규 위험 중지, primary 복구, Gate client ID 재조정 전 제출 금지 |
| stale worker 재개 | dispatcher가 fencing epoch 불일치로 외부 전송 거부 |
| 데이터 무결성 실패 | 해당 데이터·전략 점수 무효화, 승격 차단 |
| 강제청산·ADL | Critical 사건, 전략 즉시 중지·강등, 사용자 재승인 전 잠금 |

### 17. 테스트 전략

- **단위 테스트**: 파서, 숫자 출처, 비중·가격 방향, 십진수 반올림, 점수식
- **속성 테스트**: 임의 가격·비중·LONG/SHORT에서 불변식과 중복 방지
- **상태 머신 테스트**: 가능한 전이만 허용하고 재생 결과가 동일함을 검증
- **계약 테스트**: Gate 요청·응답·오류·정밀도와 Telegram callback 계약
- **통합 테스트**: 테스트넷 주문, 부분체결, cancel/fill 경합, 목표, 손절 잔량 0과 잔고 반영
- **장애 주입**: 타임아웃, 중복 업데이트, 순서 뒤바뀜, 재연결, 재시작, 시계 오차, commit·send·ack
  모든 경계, DB partition·disk-full, 보호 owner lease 인수 뒤 stale worker 재개와 늦은 체결
- **재조정 테스트**: Intent·Leg·ExchangeOrder 상태, fill ID 중복 제거, protection generation,
  외부·고아 주문과 snapshot/event watermark
- **Golden backtest**: 고정 데이터·전략·비용의 거래 목록과 점수 해시
- **보안 테스트**: forged·edited·channel update, callback replay, stale·replayed TOTP, brute force,
  비밀 마스킹, wallet/출금 권한, IP allowlist와 research 권한·egress 거부
- **운영 리허설**: Kill Switch, Telegram 60초 단절, 키 폐기·교체, RPO/RTO 백업 복구,
  tombstone 적용, 감사 검증, 거래소 재조정과 실거래 재잠금

거래 핵심 로직은 테스트를 먼저 작성하고 예상 실패를 확인한 뒤 구현한다. 버그 수정은 원래 실패를
재현하는 테스트가 없으면 완료로 보지 않는다.

### 18. 배포와 환경 분리

```text
local/dev      가짜 거래소 또는 기록된 이벤트, 개발 Telegram bot
testnet        Gate 테스트넷 키, 별도 Telegram bot, 실거래 키 접근 불가
live           Gate 실거래 키, 별도 Telegram bot, 기본 잠금, 자동 전략/수동 엔진 게이트별 허용
research       거래 키 없음, 데이터·백테스트 전용
```

각 환경은 별도 설정, OS·DB identity, network, volume과 자격 증명을 가진다. research에는 live secret,
거래 endpoint egress, Docker socket과 promotion write가 없다. 이미지는 digest로 고정하고 전략 artifact는
서명을 검증한다. 운영 DB는 encrypted daily base backup과 continuous WAL로 RPO 5분, RTO 60분,
35일 PITR을 제공한다. 7년 monthly audit archive는 TTL payload를 포함하지 않는다. 복원은 tombstone을
먼저 적용하고 live-locked 상태에서 감사 무결성과 거래소 재조정을 통과해야 한다. 프로세스는 비정상
종료 뒤 자동 시작하되 재조정 완료 전에는 신규 주문을 받지 않는다.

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

사용자는 2026-07-12 명세·설계 승인에서 위 기본값을 변경 없이 수용했다. 이 승인은 구현 계획
단계 진입만 허용하며 실거래 권한을 만들지 않는다. 실거래 활성화에는 검증 증거와 별도의 사용자
승인이 계속 필요하다.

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
  identity: dedicated_os_container_and_db_role
  may_read_live_secrets: only_in_live_environment
  may_submit_orders: through_validated_order_intent_only
research_worker:
  identity: separate_os_container_and_read_only_db_role
  may_read_live_secrets: false
  may_submit_orders: false
  trading_endpoint_egress: denied
  docker_socket: absent
  operational_outbox_access: denied
  promotion_write: denied
strategy_registry:
  accepts: signed_read_only_artifact_plus_digest_pinned_build_and_evidence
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
- Telegram uses outbound-only long polling; forged/edited/channel/business updates are non-authoritative.
- Live unlock and higher risk require one-operation, non-replayable vault-backed TOTP step-up.
- Unknown submission outcome triggers reconciliation, never blind retry.
- Intent, leg, exchange order, fill, and protection generation have separate idempotent identities.
- Residual stop closes use monotonic exit-attempt sequences with one fenced close open at a time.
- Take-profit quantity never exceeds actual filled quantity.
- Exactly one fenced close can be in flight per intent; a durable dispatcher rechecks DB fencing before send.
- Stop loss exits all intent-owned remaining exposure; venue outage leaves a latched critical retry loop.
- Futures exits cannot create reverse exposure.
- Perpetual v1 uses isolated margin, auto-add-margin off, and one active owner per contract.
- Perpetual selection uses exact `/futures/usdt/contracts` name, `type=direct`, `status=trading`, and
  `in_delisting=false`; `contract_type` is never a perpetual discriminator.
- Gate client IDs use the collision-checked `t-h1` plus 26-character Base32 SHA-256 mapping.
- Quantity rounds toward zero; side/role-specific price rounding preserves budget, no-chase, and earlier stops.
- Planned futures stops must precede the conservative current-tier liquidation boundary and use mark trigger.
- Spot has one active intent owner per base asset with account-wide sell reservation.
- Domain state and outbox insertion are atomic; in-memory queues never authorize an external side effect.
- A dedicated bot subaccount is sole writer; external/orphaned state blocks new risk and is not auto-cancelled.
- Hard risk limits cannot be bypassed by confirming an order.
- Kill Switch cancels bot-owned exposure-increasing orders only; external/orphaned state awaits user decision.
- Automated live requires immutable strategy evidence; manual live requires separate engine-safety evidence
  and per-intent preview/confirmation.
- Testnet evidence is bound to build, adapter/API contract, schema, policy, environment, and hashed subaccount.
- Every state-changing event is audit-linked and secret-redacted.
- SCORE_V1, RiskPolicy, strategy, and dataset versions are immutable promotion inputs.

### Reproducible Scoring and Promotion

```text
clamp01(x) = min(1, max(0, x))
profitability = 12.5*clamp01(CAGR/0.50) + 12.5*clamp01((ProfitFactor-1.0)/1.0)
risk = 12.5*clamp01(1-MDD/0.20) + 12.5*clamp01(Calmar/3.0)
stability = 10*positive_walk_forward_ratio + 10*clamp01(1-largest_positive_segment_share)
cost_resilience = 15*clamp01(stressed_net_return/base_net_return)
execution_realism = 5*clamp01(completed_trades/100) + 5*clamp01(1-unfillable_order_ratio)
simplicity = 5*clamp01(1-free_parameter_count/10)
SCORE_V1 = round(sum(all_components), 2)
```

- `RESEARCH_PROTOCOL_V1` freezes a 365-day/30-trade final holdout and at least eight prior folds using
  730-day minimum expanding train, 90-day OOS, 90-day step, and lookback/holding-period purge/embargo.
  The `evaluation_manifest` binds UTC ranges plus dataset, strategy, RiskPolicy, and cost-model hashes.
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
- `COST_STRESS_V1` vectors `(fee, slippage, funding_debit, funding_credit, signal_delay, order_delay,
  cancel_delay, fill_cap, stop_gap)` are A `(1.5,1.5,1,1,0,0,0,base,1)`, B
  `(1,1,1.5,0,0,0,0,base,1)`, C `(1,1,1,1,1,1,2,50%,1)`, and combined D
  `(1.5,1.5,1.5,0,1,1,2,50%,1.5)`; all multipliers apply once relative to base. Every scenario return
  must be positive.
  `stressed_net_return` is the worst scenario; base <=0 or any required stress <=0 makes resilience zero.
- Without verified historical L2, `OHLCV_FALLBACK_V1` delays signal orders to the next bar, caps each bar at
  1% of point-in-time base-equivalent volume, requires one-tick maker trade-through, uses spread proxy
  `max(one_tick, 0.10*(high-low))`, and applies the C/D 50% cap once. Missing volume/tick/multiplier provenance
  fails evaluation; source, timeframe, model version, and hashes are immutable manifest inputs.
- One intent-owned exposure round trip is one completed trade despite multiple entries, targets, or partial
  fills. Zero-fill expired order legs divided by submitted legs is the unfillable ratio; no submission is 1.
- Free parameters are all strategy or RiskPolicy dimensions assigned multiple values across recorded trials,
  including conditional dimensions; immutable venue metadata is excluded.
- Computation uses at least 28-digit Decimal precision without intermediate rounding. The final sum alone
  uses decimal `ROUND_HALF_EVEN` to two places. Undefined components score zero; undefined hard gates fail.
- Before result access, family/search/selection protocol is registered. Every executed, failed, abandoned,
  or manually viewed variant appends to `trial_registry`. `DSR_V1` is the `[0,1]` probability formula in
  specification VR-005 and must be >=0.95. `PBO_CSCV_V1` uses daily OOS-return rows, every trial as columns,
  deterministic tie/rank/logit rules, 10 partitions and all 252 5/5 combinations; it must be <=0.20.
  Pre-execution constraint rejection is registry-only. Any result-accessed failed/aborted trial must rerun
  the same immutable trial ID/attempt to completion; any incomplete trial blocks promotion and completed
  no-trade is an all-zero column. DSR/PBO use preregistered pre-holdout OOS daily rows only. Missing matrix
  data, insufficient samples, or hash/sequence mismatch fails promotion.

There is one frozen `SCORE_V1`; worst-case stress is its cost-resilience input, not a second score. Testnet eligibility
requires `SCORE_V1 >=70` and every required stress return >0. Bounded automated live requires that same pre-testnet
frozen score to be at least 80 plus a passing testnet gate and explicit bounded-exposure approval. Testnet
performance never recomputes it. `ROLLING_SCORE_V1` is evaluated daily with open PnL, uses worst-case stress,
and is demotion-only; fewer than 30 completed trades within 90 live days also demotes.

### Risk, Kill Switch, and Manual-Live Gate

```yaml
initial_automated_live_limits:
  planned_loss_per_trade_max: 0.005
  daily_loss_trigger_gte: 0.02
  live_drawdown_trigger_gte: 0.05
  futures_leverage_max: 5
  simultaneous_automated_positions_max: 3
manual_v1_limits:
  planned_loss_per_intent_max: 0.005
  aggregate_open_risk_max: 0.02
  spot_budget_max: 0.10
  futures_margin_budget_max: 0.05
  futures_notional_max: 0.20
  futures_leverage_max: 5
  concurrent_intents_max: 3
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
  execution_attestation_tuple: required
  separate_user_unlock: required
high_risk_step_up:
  factor: vault_backed_totp
  challenge_seconds: 30
  one_operation_and_time_step: true
  five_failures_lock_minutes: 15
```

Manual USDT sizing and confirmation cannot bypass hard risk limits. Limit decreases apply immediately;
increases require a separate policy-change preview and re-authenticated approval. External/orphaned state is
never auto-cancelled or adopted. Emergency flatten is limited to stop failure, unexpected reverse exposure,
account compromise, or explicit user command; data loss alone first pauses, reconciles, and preserves exits.

### Audit and Retention Model

- Append-only `audit_event` records contain immutable hashes and causal references, never a short-TTL payload.
- Before live external mutation or TTL deletion, chain head and tombstone catalog synchronously commit to
  independent off-host WORM storage. Anchor mismatch creates permanent `AUDIT_GAP` and keeps live locked.
- Secret-scanned redacted canonical text lives in a separate `redacted_signal_payload` TTL store; unredacted
  Telegram text never reaches disk, logs, audit persistence, or error responses.
- Redacted canonical payload is deleted after one year. Deletion appends a tombstone and deletion event and
  does not mutate prior audit events.
- Full-input replay is guaranteed for the first year. Source hashes, structured decisions, numeric provenance,
  order/fill/balance/risk evidence, promotion evidence, and audit events then support integrity/causal replay
  for seven years. Reads, exports, and retention-policy changes are themselves audited.
- Dataset snapshots, strategy artifacts/execution image digests, RiskPolicy/cost models, evaluation manifests,
  trial registry/PBO matrices, scorecards, and schema versions are content-addressed and retained seven years.

### Transport, Outbox, and Recovery Contract

```yaml
telegram:
  mode: outbound_getUpdates_only
  webhook: prohibited
  outage_pause_seconds: 60
outbox:
  domain_mutation_and_insert: one_postgresql_transaction
  fields: [idempotency_key, claim_lease, fencing_token, attempt, next_retry_at, ack, poison]
  in_memory_queue: wakeup_hint_only
database_failure:
  before_commit_external_send: prohibited
  uncertain_commit_send_ack: pause_and_reconcile_by_gate_client_id
backup:
  encrypted_daily_base_plus_continuous_wal: true
  rpo_minutes_max: 5
  rto_minutes_max: 60
  pitr_retention_days: 35
  audit_anchor: independent_off_host_worm_zero_loss
  restore: [compare_anchor, apply_tombstones, latch_audit_gap_on_mismatch,
            live_locked, verify_audit, reconcile_gate]
```

The dispatcher is the only exchange side-effect writer and rechecks the current fencing epoch immediately
before each send. It polls unacked rows even if no in-memory notification exists. Telegram outage preserves
protective exits and reconciliation, durably queues alerts, and requires user acknowledgement before automation
resumes. A second user-control channel is intentionally excluded to preserve the Telegram-only product boundary.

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
else if automated_intent and (frozen_score_v1 < 70 or any_required_stress_return <= 0):
    REJECT
else if automated_intent and automated_testnet_evidence missing:
    TESTNET_CANDIDATE
else if automated_intent and (frozen_score_v1 < 80 or automated_testnet_gate fails
                              or execution_attestation_tuple changed):
    HOLD_OR_RETIRE
else if automated_intent:
    BOUNDED_LIVE_CANDIDATE_REQUIRING_USER_APPROVAL

if manual_intent and (manual_engine_gate missing or manual_engine_gate fails
                      or execution_attestation_tuple changed):
    TESTNET_ONLY
else if manual_intent and manual_engine_gate passed:
    BOUNDED_MANUAL_LIVE_CANDIDATE_REQUIRING_USER_APPROVAL_AND_PER_INTENT_CONFIRMATION
```

### Next Workflow Gate

The user explicitly approved this design and the feature specification on 2026-07-12, bound to commit
`54f79c136fd6528458a41c53ca95c9e474fab006`. The next permitted step is `$speckit-plan` or the
Superpowers writing-plans workflow. Planning has not yet been created, and live trading remains locked.
