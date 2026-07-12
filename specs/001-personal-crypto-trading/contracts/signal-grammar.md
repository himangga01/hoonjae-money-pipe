# 계약: 자연어 시그널 문법과 검증

## 한국어 계약

### 입력 경계

- 입력은 UTF-8 Telegram message text 한 건이다.
- `/USDT`, `/원화` 또는 `/KRW` 표식부터 다음 통화 블록 또는 끝까지를 독립 block으로 분리한다.
- 주문 후보에는 `/USDT` block만 들어가며 원화 block의 숫자·심볼·비중은 provenance에도 영향을 주지 않는다.
- 마스킹 전 원문은 메모리에서 source hash와 span을 계산한 직후 비가역 마스킹하고 영속화하지 않는다.

### 출력 스키마

```text
ParsedSignalV1
  symbol: Gate base/USDT 후보
  direction: LONG | SHORT
  market_candidates: SPOT | PERPETUAL 목록
  leverage: 단일 양수 또는 양수 오름차순 범위의 하한
  entries[]: {price, weight, source_span}
  targets[]: {price, optional_weight, source_span}
  stop: {price, source_span}
  current_price_condition: QUOTED_ONLY | QUOTED_OR_CURRENT
  excluded_spans[]: KRW block 위치
  errors[]: {code, field, source_span, safe_message}
```

### 필수 검증

1. 시장은 한 intent에서 SPOT 또는 PERPETUAL 하나만 선택한다.
2. SHORT + SPOT, SPOT + leverage는 거부한다.
3. leverage 범위는 `0 < lower <= upper`만 허용하고 lower를 선택한다. metadata/risk 상한을 넘으면 clamp 없이 거부한다.
4. LONG은 `entry1 > entry2 > ... > stop`, target 오름차순이고 SHORT은 반대다.
5. 0 이하 가격, 비중 합계 불일치, 누락된 stop, 모호한 복수 심볼은 거부한다.
6. `PRICE_OUTLIER_V1`: 인접 target gap `g=abs(next-current)/min(next,current)`가 0.50 초과이거나,
   다른 gap이 둘 이상이고 `g > 5 * median(other_gaps)`이면 전체 intent를 거부한다.
7. `QUOTED_OR_CURRENT`: LONG limit=`min(quoted,best_ask)`, SHORT limit=`max(quoted,best_bid)`이고
   이 치환 뒤 ladder를 다시 검증한다. 뒤 entry/stop/target을 통과하면 전체 거부한다.
8. quote는 2초 이하여야 하며 불리한 변화 0.5% 초과는 새 preview를 요구한다.

### Golden 계약

- ASTR 예제의 마지막 target `0.32`는 `PRICE_OUTLIER_V1`으로 거부한다.
- VVV 예제의 정상 target ladder는 통과한다.
- `/원화` block만 바꿔도 ParsedSignal 주문 필드 hash는 동일해야 한다.
- 같은 입력·metadata·quote·RiskPolicy는 byte-identical canonical structure를 만든다.

---

## AI-Structured English Contract

```yaml
contract: SIGNAL_GRAMMAR_V1
input: one_utf8_telegram_message
included_block: USDT
excluded_blocks: [KRW, 원화]
output: ParsedSignalV1
fail_closed:
  - ambiguous_symbol
  - missing_or_nonpositive_price
  - invalid_leverage_range
  - spot_short_or_spot_leverage
  - invalid_price_ladder
  - PRICE_OUTLIER_V1
  - stale_quote
  - adverse_price_change_over_0_005
determinism_key: [redacted_canonical_text, parser_version, metadata_hash, quote_snapshot, risk_policy_hash]
golden_tests: [ASTR_outlier_rejected, VVV_targets_accepted, KRW_zero_influence]
```
