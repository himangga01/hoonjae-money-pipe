# 계약: 연구 증거와 승격

## 한국어 계약

### 사전 등록과 데이터

- 결과를 보기 전에 strategy family, search space, selection rule, expected trials를 append-only registry에 등록한다.
- dataset, strategy, RiskPolicy, cost model, engine과 evaluation manifest를 content hash로 결속한다.
- 최종 365일 untouched holdout은 dataset의 정확한 `[start,end)` 기준으로 전역 한 번만 공개한다.
  candidate, RiskPolicy 또는 evaluation ID를 바꿔도 같은 구간을 재사용할 수 없다.
- 공개 결과는 `HOLDOUT_CONSUMPTION_V2` source receipt로 dataset/evaluation/strategy/RiskPolicy,
  구간, 거래 수와 receipt hash를 결속하며 scorecard 생성 전에 hash를 다시 계산한다.
- 열람된 실패·중단 trial은 같은 immutable trial/attempt를 완결 재실행하기 전까지 승격을 차단한다.

### 백테스트 게이트

- 최소 8개 walk-forward fold, positive fold >=70%
- `DSR_V1 >= 0.95`, `PBO_CSCV_V1 <= 0.20`
- 독립 holdout 365일·완료 거래 >=30
- holdout base와 모든 `COST_STRESS_V1` return >0
- Profit Factor >=1.20, Sharpe >=1.00, MDD <=20%, liquidation/ADL=0
- frozen `SCORE_V1 >=70`이면 testnet 후보

### 테스트넷과 live 후보

- 자동: 최소 30일과 30 completed trades 중 더 늦은 시점, frozen score >=80, 안전 사건 0
- 수동: 최소 30일과 30 intents, spot buy/sell, perpetual LONG/SHORT, partial fill, cancel/fill race,
  stop-to-zero, reconnect, restart, Kill Switch 포함, 안전 사건 0
- 모든 증거는 build, Gate adapter/API contract, DB schema, RiskPolicy, environment, hashed subaccount
  attestation에 결속한다.

### 승격 권한

현재 구현은 `REJECTED`, `TESTNET_CANDIDATE`, `TESTNET_ACTIVE`, `BOUNDED_LIVE_CANDIDATE`, `DEMOTED`를
계산할 수 있지만 live unlock은 별도 사용자 승인 event와 TOTP challenge 없이는 만들 수 없다.
백테스트 결과·점수·이 문서 승인만으로 실거래가 열리지 않는다.

---

## AI-Structured English Contract

```yaml
contract: PROMOTION_EVIDENCE_V1
pre_registration: mandatory_append_only
walk_forward_folds_min: 8
positive_fold_ratio_min: 0.70
dsr_probability_min: 0.95
pbo_max: 0.20
holdout: {days: 365, trades_min: 30, one_time_reveal: true}
holdout_receipt:
  source_type: HOLDOUT_CONSUMPTION_V2
  global_one_use_key: [dataset_id, holdout_start, holdout_end]
  bindings: [evaluation_id, strategy_hash, risk_policy_hash, completed_trades, minimum_trades]
  scorecard_recomputes_receipt_hash: true
holdout_hard_gates:
  base_and_all_stress_return: ">0"
  profit_factor_min: 1.20
  sharpe_min: 1.00
  mdd_max: 0.20
  liquidation_and_adl_max: 0
score_v1:
  testnet_candidate_min: 70
  bounded_live_candidate_frozen_min: 80
testnet: {days_min: 30, completed_trades_or_intents_min: 30, safety_incidents_max: 0}
attestation: [build, gate_contract, db_schema, risk_policy, environment, hashed_subaccount]
live_unlock:
  default: denied
  requires: [all_evidence, bounded_exposure, separate_user_approval, operation_bound_totp]
```
