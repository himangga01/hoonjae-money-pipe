"""Secret-free offline CLI for deterministic validation and evidence inspection."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from money_pipe.app import assemble_testnet_application, build_offline_settings
from money_pipe.config import Environment
from money_pipe.domain.enums import OrderSide
from money_pipe.domain.values import canonical_decimal_text
from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    AutomatedPromotionEvidence,
    EvidenceHashes,
    HoldoutEvidence,
    ManualPromotionEvidence,
    RegistryEvidence,
    SafetyIncidentCounts,
    TestnetEvidence,
)
from money_pipe.promotion.gates import (
    AutomatedPromotionGate,
    ManualPromotionGate,
    PromotionStage,
)
from money_pipe.research.costs import (
    BaseCostModel,
    CostScenarioName,
    scenario_by_name,
)
from money_pipe.research.dataset import MarketKind
from money_pipe.research.manifest import (
    DatasetFile,
    DatasetManifest,
    verify_manifest,
)
from money_pipe.research.replay import Bar, ReplayOrder, replay_ohlcv_fallback
from money_pipe.signals.models import ParsedSignal, SignalStatus
from money_pipe.signals.parser import parse_signal

_MAX_FIXTURE_BYTES = 8 * 1024 * 1024
_SAFE_REASON = re.compile(r"[a-z0-9][a-z0-9_:.-]{0,159}\Z")


class CliError(ValueError):
    """Stable CLI rejection that never contains user-controlled payload text."""


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        raise CliError("invalid_arguments")


def main(argv: Sequence[str] | None = None) -> int:
    """Run one offline command and emit exactly one compact JSON object."""
    try:
        arguments = _parser().parse_args(argv)
        payload, exit_code = _dispatch(arguments)
    except Exception as error:
        payload = {
            "live_locked": True,
            "reason_codes": [_safe_reason(error)],
            "status": "REJECTED",
        }
        exit_code = 2
    _emit(payload)
    return exit_code


def _parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(prog="money-pipe")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate-config")
    validate.add_argument("--environment", choices=("testnet", "live"), required=True)
    validate.add_argument("--offline", action="store_true")

    signal = commands.add_parser("parse-signal")
    signal.add_argument("--fixture", type=Path, required=True)
    signal.add_argument("--offline", action="store_true")

    research = commands.add_parser("research")
    research_commands = research.add_subparsers(dest="research_command", required=True)
    verify = research_commands.add_parser("verify-manifest")
    verify.add_argument("--fixture", type=Path, required=True)
    replay = research_commands.add_parser("replay")
    replay.add_argument("--fixture", type=Path, required=True)

    promotion = commands.add_parser("promotion")
    promotion_commands = promotion.add_subparsers(
        dest="promotion_command",
        required=True,
    )
    evaluate = promotion_commands.add_parser("evaluate")
    evaluate.add_argument("--fixture", type=Path, required=True)
    return parser


def _dispatch(arguments: argparse.Namespace) -> tuple[dict[str, object], int]:
    if arguments.command == "validate-config":
        return _validate_config(arguments)
    if arguments.command == "parse-signal":
        return _parse_signal(arguments)
    if arguments.command == "research":
        if arguments.research_command == "verify-manifest":
            return _verify_research_manifest(arguments.fixture)
        if arguments.research_command == "replay":
            return _replay_research_fixture(arguments.fixture)
    if arguments.command == "promotion" and arguments.promotion_command == "evaluate":
        return _evaluate_promotion_fixture(arguments.fixture)
    raise CliError("unsupported_command")


def _validate_config(arguments: argparse.Namespace) -> tuple[dict[str, object], int]:
    if arguments.offline is not True:
        raise CliError("offline_flag_required")
    environment = Environment(arguments.environment)
    settings = build_offline_settings(environment)
    if environment is Environment.LIVE:
        return (
            {
                "environment": environment.value,
                "live_locked": True,
                "offline": True,
                "reason_codes": ["live_offline_promotion_evidence_required"],
                "status": "REJECTED",
            },
            2,
        )
    application = assemble_testnet_application(settings)
    return (
        {
            "database_enabled": application.database_enabled,
            "environment": application.environment.value,
            "exchange_send_enabled": application.exchange_send_enabled,
            "gate_base_url": application.settings.gate_base_url,
            "live_locked": True,
            "network_enabled": application.network_enabled,
            "offline": application.offline,
            "status": "VALID",
            "telegram_enabled": application.telegram_enabled,
        },
        0,
    )


def _parse_signal(arguments: argparse.Namespace) -> tuple[dict[str, object], int]:
    if arguments.offline is not True:
        raise CliError("offline_flag_required")
    text = _read_text_fixture(arguments.fixture)
    parsed = parse_signal(text)
    return _signal_payload(parsed), 0 if parsed.status is SignalStatus.VALID else 2


def _signal_payload(parsed: ParsedSignal) -> dict[str, object]:
    return {
        "direction": None if parsed.direction is None else parsed.direction.value,
        "entry_count": len(parsed.entries),
        "error_codes": [code.value for code in parsed.error_codes],
        "excluded_block_count": len(parsed.excluded_spans),
        "live_locked": True,
        "market_candidates": [market.value for market in parsed.market_candidates],
        "offline": True,
        "order_fields_hash": parsed.order_fields_hash,
        "preview_candidate": parsed.status is SignalStatus.VALID,
        "selected_leverage": _optional_decimal(parsed.selected_leverage),
        "status": parsed.status.value,
        "symbol": parsed.symbol,
        "target_count": len(parsed.targets),
    }


def _verify_research_manifest(path: Path) -> tuple[dict[str, object], int]:
    document = _read_json_fixture(path)
    manifest, expected = _dataset_manifest(document)
    dataset_id = verify_manifest(manifest, expected)
    return (
        {
            "dataset_id": dataset_id,
            "file_count": len(manifest.files),
            "live_locked": True,
            "market": manifest.market,
            "market_kind": manifest.market_kind.value,
            "status": "VALID",
        },
        0,
    )


def _replay_research_fixture(path: Path) -> tuple[dict[str, object], int]:
    document = _read_json_fixture(path)
    order_payload = _required_mapping(document, "order")
    bars_payload = _required_list(document, "bars")
    costs_payload = _mapping(document.get("base_costs", {}), "base_costs")
    order = ReplayOrder(
        order_id=_required_string(order_payload, "order_id"),
        side=OrderSide(_required_string(order_payload, "side").upper()),
        quantity=_decimal(order_payload.get("quantity")),
        limit_price=_decimal(order_payload.get("limit_price")),
        signal_bar_index=_integer(order_payload.get("signal_bar_index")),
        maker=_boolean(order_payload.get("maker", True)),
        expires_after_bars=_optional_integer(order_payload.get("expires_after_bars")),
    )
    bars = tuple(_bar(item) for item in bars_payload)
    scenario_name = CostScenarioName(
        _string(document.get("scenario", "BASE"), "scenario").upper()
    )
    result = replay_ohlcv_fallback(
        order,
        bars,
        base_costs=BaseCostModel(
            fee_rate=_decimal(costs_payload.get("fee_rate", "0")),
            slippage_rate=_decimal(costs_payload.get("slippage_rate", "0")),
            funding_debit_rate=_decimal(
                costs_payload.get("funding_debit_rate", "0")
            ),
            funding_credit_rate=_decimal(
                costs_payload.get("funding_credit_rate", "0")
            ),
        ),
        scenario=scenario_by_name(scenario_name),
        source_hash=_optional_string(document.get("source_hash")),
        timeframe=_string(document.get("timeframe", "unknown"), "timeframe"),
    )
    _match_optional_hash(document, "expected_input_hash", result.input_hash)
    _match_optional_hash(document, "expected_event_hash", result.event_hash)
    return (
        {
            "cost_model_version": result.cost_model_version,
            "event_hash": result.event_hash,
            "fill_count": len(result.fills),
            "input_hash": result.input_hash,
            "live_locked": True,
            "model_version": result.model_version,
            "remaining_quantity": canonical_decimal_text(
                result.remaining_quantity
            ),
            "status": "VALID",
        },
        0,
    )


def _evaluate_promotion_fixture(path: Path) -> tuple[dict[str, object], int]:
    document = _read_json_fixture(path)
    evidence_payload = _mapping(document.get("evidence", document), "evidence")
    evidence_type = _string(
        document.get("evidence_type", document.get("decision_type", "automated")),
        "evidence_type",
    ).casefold()
    if evidence_type in {"manual", "manual_live_engine"}:
        evidence = _manual_evidence(evidence_payload)
        decision = ManualPromotionGate().evaluate(evidence)
    else:
        evidence = _automated_evidence(evidence_payload)
        target = PromotionStage(
            _string(
                document.get("target", PromotionStage.TESTNET_CANDIDATE.value),
                "target",
            ).upper()
        )
        decision = AutomatedPromotionGate().evaluate(evidence, target=target)
    payload = {
        "decision_hash": decision.decision_hash,
        "decision_type": decision.decision_type,
        "eligible": decision.eligible,
        "evidence_hash": decision.evidence_hash,
        "live_locked": True,
        "missing_evidence": list(decision.missing_evidence),
        "stage": decision.stage.value,
        "status": "VALID" if decision.eligible else "REJECTED",
    }
    return payload, 0 if decision.eligible else 2


def _dataset_manifest(
    document: dict[str, object],
) -> tuple[DatasetManifest, str]:
    manifest_payload = _mapping(document.get("manifest", document), "manifest")
    files_payload = _required_list(manifest_payload, "files")
    writer_payload = _mapping(manifest_payload.get("writer", {}), "writer")
    files = tuple(_dataset_file(item) for item in files_payload)
    manifest = DatasetManifest(
        source=_required_string(manifest_payload, "source"),
        market=_required_string(manifest_payload, "market"),
        market_kind=MarketKind(
            _required_string(manifest_payload, "market_kind").upper()
        ),
        cutoff_at=_datetime(manifest_payload.get("cutoff_at")),
        files=files,
        ingestion_commit=_required_string(manifest_payload, "ingestion_commit"),
        image_digest=_required_string(manifest_payload, "image_digest"),
        writer=_string(
            writer_payload.get("name", manifest_payload.get("writer_name")),
            "writer",
        ),
        writer_version=_string(
            writer_payload.get(
                "version",
                manifest_payload.get("writer_version"),
            ),
            "writer_version",
        ),
        writer_options=tuple(
            _string(item, "writer_option")
            for item in _list(
                writer_payload.get(
                    "options",
                    manifest_payload.get("writer_options", []),
                ),
                "writer_options",
            )
        ),
        timezone=_string(manifest_payload.get("timezone", "UTC"), "timezone"),
        parent_hash=_optional_string(manifest_payload.get("parent_hash")),
        schema_version=_string(
            manifest_payload.get("schema_version", "DATASET_MANIFEST_V1"),
            "schema_version",
        ),
    )
    expected = _optional_string(document.get("expected_dataset_id"))
    if expected is None:
        expected = _optional_string(manifest_payload.get("dataset_id"))
    return manifest, expected or manifest.dataset_id


def _dataset_file(value: object) -> DatasetFile:
    payload = _mapping(value, "dataset_file")
    event = _mapping(payload.get("event_time", {}), "event_time")
    available = _mapping(payload.get("available_at", {}), "available_at")
    return DatasetFile(
        path=_required_string(payload, "path"),
        byte_length=_integer(payload.get("byte_length")),
        sha256=_required_string(payload, "sha256"),
        row_count=_integer(payload.get("row_count")),
        schema_fingerprint=_required_string(payload, "schema_fingerprint"),
        event_time_start=_datetime(
            event.get("start", payload.get("event_time_start"))
        ),
        event_time_end=_datetime(event.get("end", payload.get("event_time_end"))),
        available_at_start=_datetime(
            available.get("start", payload.get("available_at_start"))
        ),
        available_at_end=_datetime(
            available.get("end", payload.get("available_at_end"))
        ),
    )


def _bar(value: object) -> Bar:
    payload = _mapping(value, "bar")
    return Bar(
        opened_at=_datetime(payload.get("opened_at")),
        available_at=_datetime(payload.get("available_at")),
        open=_decimal(payload.get("open")),
        high=_decimal(payload.get("high")),
        low=_decimal(payload.get("low")),
        close=_decimal(payload.get("close")),
        venue_volume=_decimal(
            payload.get("venue_volume", payload.get("base_volume"))
        ),
        tick_size=_decimal(payload.get("tick_size")),
        quanto_multiplier=_decimal(payload.get("quanto_multiplier", "1")),
    )


def _automated_evidence(payload: dict[str, object]) -> AutomatedPromotionEvidence:
    return AutomatedPromotionEvidence(
        hashes=_evidence_hashes(_required_mapping(payload, "hashes")),
        positive_folds=_integer(payload.get("positive_folds")),
        total_folds=_integer(payload.get("total_folds")),
        dsr_probability=_decimal(payload.get("dsr_probability")),
        pbo=_decimal(payload.get("pbo")),
        frozen_score=_decimal(payload.get("frozen_score")),
        holdout=_holdout(_required_mapping(payload, "holdout")),
        registry=_registry(_required_mapping(payload, "registry")),
        testnet=_optional_testnet(payload.get("testnet")),
        bounded_exposure_usdt=_optional_decimal_value(
            payload.get("bounded_exposure_usdt")
        ),
        approval=_optional_approval(payload.get("approval")),
    )


def _manual_evidence(payload: dict[str, object]) -> ManualPromotionEvidence:
    return ManualPromotionEvidence(
        hashes=_evidence_hashes(_required_mapping(payload, "hashes")),
        testnet=_testnet(_required_mapping(payload, "testnet")),
        approval=_optional_approval(payload.get("approval")),
    )


def _evidence_hashes(payload: dict[str, object]) -> EvidenceHashes:
    return EvidenceHashes(
        dataset_hash=_required_string(payload, "dataset_hash"),
        strategy_hash=_required_string(payload, "strategy_hash"),
        risk_policy_hash=_required_string(payload, "risk_policy_hash"),
        backtest_hash=_required_string(payload, "backtest_hash"),
        score_formula_hash=_required_string(payload, "score_formula_hash"),
        scorecard_hash=_required_string(payload, "scorecard_hash"),
        promotion_policy_hash=_required_string(
            payload,
            "promotion_policy_hash",
        ),
        registry_hash=_required_string(payload, "registry_hash"),
    )


def _holdout(payload: dict[str, object]) -> HoldoutEvidence:
    return HoldoutEvidence(
        calendar_days=_integer(payload.get("calendar_days")),
        completed_trades=_integer(payload.get("completed_trades")),
        base_net_return=_decimal(payload.get("base_net_return")),
        stress_net_returns=tuple(
            _decimal(value)
            for value in _required_list(payload, "stress_net_returns")
        ),
        profit_factor=_decimal(payload.get("profit_factor")),
        sharpe=_decimal(payload.get("sharpe")),
        max_drawdown=_decimal(payload.get("max_drawdown")),
        liquidation_count=_integer(payload.get("liquidation_count", 0)),
        adl_count=_integer(payload.get("adl_count", 0)),
    )


def _registry(payload: dict[str, object]) -> RegistryEvidence:
    return RegistryEvidence(
        preregistered=_boolean(payload.get("preregistered")),
        all_attempts_complete=_boolean(payload.get("all_attempts_complete")),
        sequence_matches=_boolean(payload.get("sequence_matches")),
        code_and_data_match=_boolean(payload.get("code_and_data_match")),
        matrix_hash_matches=_boolean(payload.get("matrix_hash_matches")),
    )


def _optional_testnet(value: object) -> TestnetEvidence | None:
    return None if value is None else _testnet(_mapping(value, "testnet"))


def _testnet(payload: dict[str, object]) -> TestnetEvidence:
    safety_payload = _mapping(payload.get("safety", {}), "safety")
    return TestnetEvidence(
        calendar_days=_integer(payload.get("calendar_days")),
        completed_count=_integer(payload.get("completed_count")),
        net_return=_decimal(payload.get("net_return")),
        safety=SafetyIncidentCounts(
            duplicate_orders=_integer(safety_payload.get("duplicate_orders", 0)),
            unresolved_mismatches=_integer(
                safety_payload.get("unresolved_mismatches", 0)
            ),
            secret_exposures=_integer(safety_payload.get("secret_exposures", 0)),
            forced_liquidations=_integer(
                safety_payload.get("forced_liquidations", 0)
            ),
            adl_events=_integer(safety_payload.get("adl_events", 0)),
        ),
        execution_attestation_id=_required_string(
            payload,
            "execution_attestation_id",
        ),
        live_epoch=_integer(payload.get("live_epoch")),
        risk_policy_epoch=_integer(payload.get("risk_policy_epoch")),
        audit_hash=_required_string(payload, "audit_hash"),
        scenarios=frozenset(
            _string(value, "scenario")
            for value in _list(payload.get("scenarios", []), "scenarios")
        ),
    )


def _optional_approval(value: object) -> ApprovalEvidence | None:
    if value is None:
        return None
    if isinstance(value, str):
        return ApprovalEvidence(value)
    payload = _mapping(value, "approval")
    return ApprovalEvidence(_required_string(payload, "approval_event_hash"))


def _read_text_fixture(path: Path) -> str:
    try:
        size = path.stat().st_size
        if size > _MAX_FIXTURE_BYTES:
            raise CliError("fixture_too_large")
        return path.read_text(encoding="utf-8")
    except CliError:
        raise
    except (OSError, UnicodeError):
        raise CliError("fixture_unavailable") from None


def _read_json_fixture(path: Path) -> dict[str, object]:
    try:
        value: object = json.loads(_read_text_fixture(path))
    except json.JSONDecodeError:
        raise CliError("invalid_json_fixture") from None
    return _mapping(value, "fixture")


def _required_mapping(
    payload: dict[str, object],
    key: str,
) -> dict[str, object]:
    return _mapping(payload.get(key), key)


def _mapping(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) for key in value
    ):
        raise CliError(f"{field}_mapping_required")
    return value


def _required_list(payload: dict[str, object], key: str) -> list[object]:
    return _list(payload.get(key), key)


def _list(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise CliError(f"{field}_list_required")
    return value


def _required_string(payload: dict[str, object], key: str) -> str:
    return _string(payload.get(key), key)


def _string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise CliError(f"{field}_string_required")
    return value


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    return _string(value, "optional_value")


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CliError("integer_required")
    return value


def _optional_integer(value: object) -> int | None:
    return None if value is None else _integer(value)


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise CliError("boolean_required")
    return value


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise CliError("exact_decimal_required")
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError):
        raise CliError("exact_decimal_required") from None
    if not result.is_finite():
        raise CliError("finite_decimal_required")
    return result


def _optional_decimal_value(value: object) -> Decimal | None:
    return None if value is None else _decimal(value)


def _optional_decimal(value: Decimal | None) -> str | None:
    return None if value is None else canonical_decimal_text(value)


def _datetime(value: object) -> datetime:
    raw = _string(value, "datetime")
    try:
        result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise CliError("utc_datetime_required") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise CliError("utc_datetime_required")
    return result


def _match_optional_hash(
    payload: dict[str, object],
    field: str,
    actual: str,
) -> None:
    expected = _optional_string(payload.get(field))
    if expected is not None and expected != actual:
        raise CliError(f"{field}_mismatch")


def _safe_reason(error: BaseException) -> str:
    if isinstance(error, CliError):
        candidate = str(error)
    else:
        code = getattr(error, "code", None)
        candidate = code if isinstance(code, str) else str(error)
    normalized = candidate.casefold()
    return normalized if _SAFE_REASON.fullmatch(normalized) else "operation_rejected"


def _emit(payload: dict[str, object]) -> None:
    print(
        json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    )
