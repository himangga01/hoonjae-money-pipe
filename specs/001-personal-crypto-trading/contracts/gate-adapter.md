# 계약: Gate API v4 어댑터

## 한국어 계약

### 환경

| 경계 | 테스트넷 |
| --- | --- |
| REST | `https://api-testnet.gateapi.io/api/v4` |
| Spot WS | `wss://ws-testnet.gate.com/v4/ws/spot` |
| USDT perpetual WS | `wss://ws-testnet.gate.com/v4/ws/futures/usdt` |

testnet/live URL·키·hashed subaccount는 서로 다른 설정 타입으로 주입한다. testnet 프로세스에서 live
host가 감지되면 시작을 거부한다. 키에는 withdrawal/wallet 권한이 없어야 한다.

### REST 인증

`KEY`, Unix초 `Timestamp`, `SIGN`을 사용한다. 서명 대상은 정확히 다음 bytes다.

```text
METHOD + "\n" + PATH_WITH_API_V4 + "\n" + ORIGINAL_QUERY + "\n"
+ SHA512(EXACT_BODY_BYTES) + "\n" + TIMESTAMP
```

HMAC-SHA512 lowercase hex를 만들고, 서명한 body bytes를 그대로 전송한다. `x-gate-exptime`은 stale
request 제한이며 멱등 키가 아니다.

### 주문 식별자

`LOGICAL_SUBMISSION_V1` canonical tuple을 RFC 8785 JSON으로 만든 뒤 SHA-256·base32하여
`t-h1` + 26자를 사용한다. 전체 tuple/hash/client text mapping을 unique 저장하고 hash 충돌을 검사한다.
Gate가 동일 `text`의 원자적 중복 억제를 보장하지 않으므로 같은 text 재전송은 금지하고 먼저 조회한다.

### 쓰기와 재조정

- 외부 call은 dispatcher가 outbox를 `UNKNOWN_IN_FLIGHT`로 commit한 뒤 한 번만 수행한다.
- timeout/connection loss는 open/finished order, fills, balance, position 조회로 전환한다.
- WS는 힌트다. fill identity는 `(environment, hashed_account, trade_id)`다.
- Gate order ID와 `id_string`, trigger parent ID, child `trade_id`, `finish_as`를 즉시 영속화한다.
- text 조회 보존은 가장 짧은 문서 계약인 60초를 recovery budget으로 사용한다.

### 시장·수량·종료

- spot은 quote=USDT, perpetual은 settle=USDT이며 delivery/USDC/inverse를 제외한다.
- perpetual contract는 `type=direct`, `status=trading`, `in_delisting=false`를 모두 확인한다.
- quantity는 0 방향, buy entry price는 내림, sell entry는 올림, LONG/spot stop은 올림,
  SHORT stop은 내림한다.
- partial futures close는 signed size + `reduce_only=true`가 기본이다. `close=true` 전체 종료는 최신
  authoritative position과 fenced owner를 확인한 경우에만 허용한다.
- amend 뒤 reduce-only 보호 주문 전체를 다시 조회한다.

---

## AI-Structured English Contract

```yaml
contract: GATE_ADAPTER_V1
write_transport: REST
event_transport: websocket_hint
signature: "HMAC_SHA512(METHOD\\nPATH\\nQUERY\\nSHA512(BODY_BYTES)\\nTIMESTAMP)"
client_text:
  format: t-h1_plus_26_lower_base32_sha256
  venue_idempotency_guaranteed: false
  local_mapping_unique: true
unknown_outcome: reconcile_never_blind_retry
authoritative: [rest_orders, fills, balances, positions]
perpetual_filter: {settle: USDT, type: direct, status: trading, in_delisting: false}
partial_close: {signed_size: opposite_position, reduce_only: true}
live_host_in_testnet: startup_failure
```
