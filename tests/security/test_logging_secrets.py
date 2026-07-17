"""Structured logging emits only validated allowlisted fields."""

import json

from money_pipe.observability.logging import secret_safe_event_processor


def fake_secret_material() -> tuple[str, str]:
    token_prefix = str(123_000_000 + 456_789)
    return "gate-secret-" + "G" * 40, token_prefix + ":" + "T" * 35


def test_processor_drops_secret_and_unallowlisted_identity_fields() -> None:
    api_secret, bot_token = fake_secret_material()
    event_dict: dict[str, object] = {
        "event": "intent.validated",
        "environment": "testnet",
        "intent_id": "018f1e2d-3c4b-7a69-8f01-23456789abcd",
        "hashed_subaccount": "sha256:" + "a" * 64,
        "live_epoch": 7,
        "api_secret": api_secret,
        "bot_token": bot_token,
        "telegram_user_id": 123_000_000 + 456_789,
        "chat_id": 987_000_000 + 654_321,
        "nested": {"authorization": api_secret},
    }

    processed = secret_safe_event_processor(None, "info", event_dict)
    rendered = json.dumps(processed, sort_keys=True)

    assert processed == {
        "event": "intent.validated",
        "level": "info",
        "environment": "testnet",
        "intent_id": "018f1e2d-3c4b-7a69-8f01-23456789abcd",
        "hashed_subaccount": "sha256:" + "a" * 64,
        "live_epoch": 7,
    }
    for forbidden in (api_secret, bot_token, "telegram_user_id", "chat_id", "nested"):
        assert forbidden not in rendered


def test_freeform_event_and_invalid_allowlisted_id_are_fail_closed() -> None:
    api_secret, bot_token = fake_secret_material()
    processed = secret_safe_event_processor(
        None,
        "warning",
        {
            "event": f"request failed token={bot_token}",
            "intent_id": api_secret,
            "reason_code": f"bad:{api_secret}",
        },
    )
    rendered = json.dumps(processed)

    assert processed == {"event": "unsafe_event_redacted", "level": "warning"}
    assert api_secret not in rendered
    assert bot_token not in rendered


def test_lowercase_secret_shaped_event_is_not_an_allowlisted_event_code() -> None:
    sensitive_value = "".join(("thiscouldbe", "alowercaseapikey"))

    processed = secret_safe_event_processor(None, "info", {"event": sensitive_value})

    assert processed == {"event": "unsafe_event_redacted", "level": "info"}
    assert sensitive_value not in json.dumps(processed)


def test_processor_does_not_mutate_caller_event_dictionary() -> None:
    original: dict[str, object] = {"event": "risk.paused", "live_epoch": 3, "token": "hidden"}
    snapshot = dict(original)

    secret_safe_event_processor(None, "error", original)

    assert original == snapshot
