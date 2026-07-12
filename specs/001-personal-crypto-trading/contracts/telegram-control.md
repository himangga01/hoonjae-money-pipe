# 계약: Telegram 제어면

## 한국어 계약

### 전송과 인증

- Bot API는 outbound `getUpdates` long polling만 사용하고 webhook endpoint를 제공하지 않는다.
- 시작 시 webhook URL이 비어 있지 않으면 fail closed한다. pending update 삭제는 자동 수행하지 않는다.
- 정확히 하나의 허용된 숫자 user ID와 private chat ID만 상태 변경 명령을 보낼 수 있다.
- username, display name, forwarded sender와 channel/business/edited update는 권한 근거가 아니다.

### update 처리 순서

```text
receive update
-> validate type/user/chat
-> begin DB transaction
-> dedupe update_id and callback_query.id
-> apply deterministic domain transition
-> insert Telegram/Gate outbox messages
-> persist update watermark
-> commit
-> request next offset = committed watermark + 1
```

commit 전 offset 전진은 금지한다. commit 뒤 장애로 update가 재배달되면 unique receipt가 중복 상태
변경을 차단한다. 24시간을 넘긴 polling 장애는 입력 유실 가능 사건으로 latch한다.

### 명령 표면

조회: `/status`, `/balance`, `/orders`, `/positions`, `/strategy`, `/report`  
상태 변경: `/cancel`, `/exit`, `/stop`, `/resume`, `/backtest`, `/unlock_live`, 위험 변경, 자유 텍스트 시그널

- `/stop`의 신규 노출 pause는 즉시 실행한다.
- `/cancel`, `/exit`, `/resume`, live unlock, 위험 변경은 권위 snapshot·incident epoch에 결속된
  일회용 preview/confirmation을 요구한다.
- emergency flatten, live unlock과 위험 상향은 Telegram 세션과 독립된 TOTP step-up을 요구한다.
- callback은 항상 `answerCallbackQuery`로 접수 ACK하지만 거래 성공 메시지는 Gate 재조정 뒤에만 보낸다.

### 출력 안전

모든 메시지는 environment, MANUAL/AUTOMATED, SPOT/PERPETUAL, masked subaccount, live lock과 다음
동작을 표시한다. credential, bot token, 평문 user/chat ID, 전체 외부 API 응답은 보내지 않는다.

---

## AI-Structured English Contract

```yaml
contract: TELEGRAM_CONTROL_V1
transport: getUpdates_long_polling_only
webhook: prohibited
authorized_identity: [one_numeric_user_id, one_private_chat_id]
dedupe: [update_id, callback_query_id, callback_nonce]
commit_before_offset_advance: true
callback_ack_always: true
success_after_venue_reconciliation: true
high_risk_step_up: vault_backed_totp
pause_new_exposure_immediate: true
secret_output: prohibited
outage_over_24h: latched_input_loss_incident
```
