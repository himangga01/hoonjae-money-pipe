# 장애 복구 Runbook

이 문서는 DB·Gate·Telegram·감사 장애에서 자본 보존과 재조정 가능성을 우선하는 복구 절차다.
모든 복구는 `LIVE LOCKED`에서 시작하며, 자동으로 live를 다시 열지 않는다.

## 1. 공통 초기 대응

1. 신규 exposure-increasing 주문을 즉시 차단한다.
2. live lock과 incident epoch를 단조 증가시킨다.
3. 기존 stop·target·reconciliation을 유지한다.
4. 마지막 durable outbox, audit head, tombstone head, reconciliation watermark를 reference로 기록한다.
5. Gate 열린 주문·체결·잔고·포지션은 read-only API로만 관찰한다.
6. API key, Telegram token, 원문과 private ID를 incident 기록에 넣지 않는다.

원인을 알 수 없으면 `UNKNOWN`을 유지하며 추측으로 주문 상태를 terminal 처리하지 않는다.

## 2. 장애 분류

| 상태 | 신규 위험 | 기존 보호 | 필수 복구 |
| --- | ---: | ---: | --- |
| Gate timeout/unknown | 차단 | 유지 | client text/Gate ID read reconciliation |
| PostgreSQL 단절 | 차단 | venue 보호 유지 | DB 복구 후 audit·Gate 재조정 |
| 디스크 고갈 | 차단 | 유지 | 쓰기 중단, 용량 복구, transaction 검증 |
| stale replica | 차단 | 유지 | primary 권위 snapshot 확보 |
| Telegram 단절 | 명령 수락 중단 | 유지 | durable ordered alert replay |
| anchor mismatch | 차단 | 유지 | 영구 `AUDIT_GAP`, 사용자 사건 종결 필요 |
| stop failure/reverse exposure | 차단 | 재시도 | latched-critical reconcile/exit loop |

## 3. Unknown 주문 복구

1. `UNKNOWN_IN_FLIGHT`의 logical submission hash, client text, request start/expiry를 읽는다.
2. 동일 주문 POST를 다시 보내지 않는다.
3. Gate order ID가 있으면 ID로, 없으면 client text와 고정된 시간 창으로 조회한다.
4. overlapping REST fills를 trade ID로 dedupe한다.
5. cumulative fill은 감소시키지 않고 authoritative 최대 watermark로 merge한다.
6. entry late fill을 같은 protection generation에 반영한다.
7. stop 교체는 새 stop의 authoritative `WORKING` 확인 뒤 기존 stop을 취소한다.
8. zero-fill cancellation과 partial/full fill disposition을 구분한다.
9. 안정된 terminal snapshot을 반복 확인한 뒤에만 reconciliation을 완료한다.

## 4. PostgreSQL PITR 준비

운영 전에 다음이 준비돼 있어야 한다.

- 암호화 daily base backup
- continuous WAL과 `archive_timeout=300s`
- PITR 자료 35일 보존
- 독립 WORM audit anchor와 tombstone catalog
- 저장소 밖 backup passphrase file
- 복원 전용 빈 경로와 별도 DB identity

backup 실행 예시는 값이 아닌 provider reference가 준비된 셸에서만 사용한다.

```sh
/opt/money-pipe/backup.sh
```

`deploy/postgres/backup.sh`는 `pg_basebackup --format=tar --wal-method=fetch`의 stdout을
FIFO로 직접 PBKDF2 암호화해 평문 PGDATA나 평문 tar를 디스크에 만들지 않는다. 이전 실행의
제한된 staging 경로는 다음 실행 전에 fail-closed 방식으로 정리한다. continuous WAL은 별도의
`archive-wal.sh`가 담당하고 `restore-wal.sh`가 checksum과 함께 검증하며 passphrase 값은
출력하지 않는다. 이 저장소에서는 실제 PostgreSQL 18 archive 환경 실행과 35일 보존 검증을
수행하지 않았으므로 상태는 `NOT_RUN`이다.

## 5. PITR 복원 순서

현재 복원 자동화 상태는 `SCAFFOLD`다. 복원 대상은 기존 PGDATA가 아닌 검증된 빈 절대 경로여야
한다. `restore.sh`는 먼저 `LIVE_LOCKED` sentinel을 만들고 base backup checksum을 확인한 뒤
복호화하며, 검증된 목표 시각을 `recovery_target_time`으로 기록하고 `recovery.signal`을 만든다.
그 뒤 의도적으로 종료 코드 78로 멈추므로 PostgreSQL을 시작하거나 복구 성공을 주장하지 않는다.

```sh
/opt/money-pipe/restore.sh
```

구현된 준비 순서는 다음과 같으며 바꾸지 않는다.

1. `LIVE_LOCKED` sentinel을 먼저 생성한다.
2. sidecar가 실제 암호화 base backup 파일명을 가리키는지 확인하고 `sha256sum -c`를 수행한다.
3. 빈 절대 복원 경로에 base backup을 복호화한다.
4. WAL restore command, `recovery_target_time`, `recovery_target_action=pause`를 기록한다.
5. `recovery.signal`을 생성한 뒤 `PITR_PREPARED_NOT_STARTED`로 fail-closed 종료한다.

다음 단계는 아직 구현·실행 증거가 없어 모두 `NOT_RUN`이다.

1. 격리 PostgreSQL 18을 시작해 continuous WAL을 지정 시각까지 실제 재생한다.
2. 독립 WORM tombstone catalog를 먼저 적용해 만료 payload 부활을 제거한다.
3. 전체 audit chain과 WORM anchor를 검증한다.
4. Gate 주문·체결·잔고·포지션을 read-only로 재조정한다.
5. 실제 RPO와 RTO를 측정하고 사용자 사건 종결까지 live lock을 유지한다.

목표는 RPO 5분 이하, RTO 60분 이하다. 목표 초과는 실패 증거로 그대로 기록하며 통과로 표현하지 않는다.
정적 스크립트 계약이나 in-memory 복구 판정 테스트는 실제 PITR 성공 증거가 아니다.

## 6. AUDIT_GAP 처리

audit head 또는 tombstone catalog가 WORM과 다르면:

1. `AUDIT_GAP`을 영구 latch한다.
2. live와 신규 위험을 잠근다.
3. 불일치 범위, 마지막 일치 sequence, 관련 archive hash만 기록한다.
4. TTL payload를 backup에서 되살리지 않는다.
5. 별도 감사 검증과 Gate authoritative reconciliation을 완료한다.
6. 정상 관측만으로 latch를 지우지 않는다.
7. 사용자가 사건 원인·영향·잔여 위험을 확인하고 명시적으로 종결해야 다음 승격을 검토할 수 있다.

## 7. 손절·Kill Switch 복구

1. intent를 `EXITING` 또는 `LATCHED_CRITICAL`로 유지한다.
2. entry·target cancel과 동시 fill을 먼저 재조정한다.
3. 종료 수량은 `min(intent ledger, authoritative attributable free+locked)`로 제한한다.
4. perpetual close는 반대 signed size와 `reduce_only=true`를 사용한다.
5. intent·protection generation·exit attempt sequence별 열린 fenced close는 하나만 허용한다.
6. venue 무응답이면 잔량을 반복 보고하고 reconcile/exit를 계속한다.
7. owned exposure 0을 authoritative snapshot으로 확인하기 전 종료 완료로 표시하지 않는다.

## 8. Telegram 복구

1. durable watermark 이후 update부터 long polling을 재개한다.
2. commit 전 offset을 전진시키지 않는다.
3. duplicate update/callback은 상태를 바꾸지 않고 ACK만 한다.
4. stale preview, callback, nonce, TOTP는 모두 거부한다.
5. 미전송 알림은 incident epoch와 causal order를 유지해 재생한다.
6. 지연이 5초를 넘으면 `DELAYED`를 표시한다.

## 9. 복구 완료 조건

아래를 모두 충족해도 live는 자동 해제되지 않는다.

- DB primary health와 저장공간 정상
- replica lag 허용 범위
- audit chain·tombstone·WORM 무결성 통과
- 만료 TTL payload 부활 0건
- Gate 열린 주문·체결·잔고·포지션 재조정 완료
- unknown-in-flight와 orphan state 해결
- 보호 수량과 authoritative owned exposure 일치
- 측정 RPO/RTO 기록
- ordered Telegram alert replay 완료
- 사용자 incident closure 감사 이벤트

live 재검토에는 별도 최신 promotion evidence, bounded exposure, 새 사용자 승인과 TOTP가 필요하다.

## 10. 복구 증거 양식

```text
incident_ref: <non-secret hash reference>
started_at_utc: <timestamp>
live_state: LOCKED
last_consistent_audit_head: <sha256 reference>
tombstone_catalog_head: <sha256 reference>
latest_recoverable_at_utc: <timestamp>
restore_completed_at_utc: <timestamp>
measured_rpo_seconds: <integer>
measured_rto_seconds: <integer>
audit_integrity: PASS | AUDIT_GAP
ttl_payload_resurrection_count: 0 | <count>
gate_reconciliation: COMPLETE | INCOMPLETE
owned_exposure_residue: <Decimal by currency/contract>
user_closure_event: <hash reference or MISSING>
external_boundary: VERIFIED | UNVERIFIED_REAL_POSTGRESQL_18 | UNVERIFIED_REAL_GATE_TESTNET
```

---

## AI-Structured English

```yaml
runbook: FAILURE_RECOVERY_V1
initial_state:
  live: LOCKED
  exposure_increasing_orders: BLOCKED
  existing_protection: PRESERVED
unknown_order:
  repost: prohibited
  authority: Gate_read_reconciliation
  fill_dedupe: trade_identity
  terminal_completion: stable_authoritative_snapshot_required
pitr:
  implementation_status: SCAFFOLD
  real_postgresql_18_restore: NOT_RUN
  encrypted_daily_base_backup: required
  base_backup_plaintext_on_disk: forbidden
  base_backup_stream: pg_basebackup_tar_stdout_to_fifo_to_encryption
  continuous_wal: required
  archive_timeout_seconds: 300
  retention_days: 35
  rpo_target_seconds: 300
  rto_target_seconds: 3600
restore_order:
  - create_live_locked_sentinel
  - bind_and_verify_encrypted_backup_checksum
  - decrypt_and_restore_base_backup
  - write_recovery_target_time
  - create_recovery_signal
  - stop_fail_closed_before_database_start
remaining_not_run:
  - replay_wal_to_target
  - apply_independent_tombstone_catalog
  - verify_audit_against_worm
  - reconcile_gate_read_only
  - measure_rpo_rto
  - require_user_incident_closure
audit_mismatch:
  state: AUDIT_GAP
  latch: permanent_until_explicit_user_closure
  live: LOCKED
stop_recovery:
  quantity_cap: min(intent_ledger, authoritative_attributable_balance)
  concurrent_fenced_close_max: 1
  reverse_exposure: prohibited
completion_never_implies_live_unlock: true
```
