# 계약: Transactional Outbox와 재조정

## 한국어 계약

### 원자성

주문 intent/leg/protection 상태 변경과 `outbox_message` insert는 같은 PostgreSQL transaction이다.
DB commit 전에는 Gate 또는 Telegram 외부 call을 할 수 없다. in-memory queue는 wake-up hint일 뿐이며
dispatcher는 미ack 행을 지속 polling한다.

### Claim과 fencing

1. dispatcher가 `PENDING`을 `CLAIMED`로 바꾸고 monotonic fencing token과 lease를 받는다.
2. 외부 전송 직전에 current execution attestation, `live_epoch`, `risk_policy_epoch`, claim token을 재검사한다.
3. Gate write는 fixed request expiry와 함께 `UNKNOWN_IN_FLIGHT`를 먼저 commit한다.
4. 성공 응답 또는 권위 재조정으로 확인된 결과만 `ACKED`로 만든다.
5. stale worker, 만료 token, epoch mismatch는 외부 call 없이 거부한다.

### 장애별 동작

| 장애 위치 | 필수 결과 |
| --- | --- |
| domain commit 전 | 외부 call 0, 재처리 가능 |
| commit 후 claim 전 | polling으로 다시 발견 |
| `UNKNOWN_IN_FLIGHT` 후 send 전 | expiry 후 조회·재조정, 즉시 replacement 금지 |
| send 후 응답 전 | client text/fingerprint와 fill로 재조정 |
| ack commit 전 | 재조회로 동일 결과 확인; duplicate send 금지 |
| DB outage/disk full/stale replica | 신규 위험 pause; primary 복구 후 재조정 |
| lease takeover 뒤 stale worker 재개 | fencing token 비교로 send 0 |

### 재연결·재시작

신규 위험을 먼저 막고 REST snapshot, open/recent finished orders, overlapping fills, balances, positions를
병합한다. mismatch가 30초 넘으면 Kill Switch를 latch한다. 2분 안에 snapshot과 watermark를 재구성하지
못하면 계속 차단한다. 외부·고아 상태는 자동 취소·귀속하지 않는다.

### 손절 복구

손절은 intent를 `EXITING`으로 latch하고 entry/target 취소와 동시 fill을 먼저 재조정한다. 권위 owned
quantity마다 새 exit sequence를 만들고 intent당 열린 fenced close는 하나만 허용한다. venue 장애로
0에 도달하지 못하면 `LATCHED_CRITICAL`을 유지하고 복구 시까지 reconcile/exit를 반복한다.

---

## AI-Structured English Contract

```yaml
contract: OUTBOX_RECONCILIATION_V1
atomic_transaction: [domain_mutation, outbox_insert]
external_call_before_commit: prohibited
dispatcher_count: one_logical_writer
pre_send_checks: [claim_fence, attestation, live_epoch, risk_policy_epoch]
gate_send_state_before_call: UNKNOWN_IN_FLIGHT
unknown_result: authoritative_reconciliation
blind_retry: prohibited
recovery_deadlines:
  mismatch_latch_seconds: 30
  snapshot_rebuild_seconds: 120
stop_invariant:
  one_fenced_close_per_intent: true
  retry_sequence_monotonic: true
  terminal: [zero_owned_exposure, LATCHED_CRITICAL]
```
