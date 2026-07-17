"""Secret redaction must happen before any persistent representation exists."""

import hashlib
from dataclasses import asdict, fields

import pytest

from money_pipe.audit.redaction import REDACTION_VERSION, RedactionError, redact_and_hash


def fake_secret_material() -> tuple[str, str, str]:
    api_key = "gate-key-" + "K" * 32
    bot_token = str(123_000_000 + 456_789) + ":" + "T" * 35
    bearer = "bearer-" + "B" * 48
    return api_key, bot_token, bearer


def test_redact_and_hash_never_retains_secret_values() -> None:
    api_key, bot_token, bearer = fake_secret_material()
    raw = (
        "BTC_USDT LONG\r\n"
        f'{{"api_key":"{api_key}","note":"keep"}}\r\n'
        f"bot_token={bot_token}\r\n"
        f"Authorization: Bearer {bearer}"
    )

    payload = redact_and_hash(raw)
    persisted_shape = repr(asdict(payload))

    assert payload.source_hash == "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
    assert payload.redaction_version == REDACTION_VERSION
    assert payload.redacted_canonical_text.startswith("BTC_USDT LONG\n")
    assert "keep" in payload.redacted_canonical_text
    assert "[REDACTED:" in payload.redacted_canonical_text
    assert {field.name for field in fields(payload)} == {
        "source_hash",
        "redacted_canonical_text",
        "redaction_version",
    }
    for secret in (api_key, bot_token, bearer):
        assert secret not in payload.redacted_canonical_text
        assert secret not in repr(payload)
        assert secret not in persisted_shape


def test_unlabelled_telegram_token_and_private_key_block_are_redacted() -> None:
    _, bot_token, _ = fake_secret_material()
    private_body = "P" * 72
    raw = (
        f"token follows {bot_token}\n"
        "-----BEGIN PRIVATE KEY-----\n"
        f"{private_body}\n"
        "-----END PRIVATE KEY-----"
    )

    payload = redact_and_hash(raw)

    assert bot_token not in payload.redacted_canonical_text
    assert private_body not in payload.redacted_canonical_text
    assert "[REDACTED:TELEGRAM_BOT_TOKEN]" in payload.redacted_canonical_text
    assert "[REDACTED:PRIVATE_KEY]" in payload.redacted_canonical_text


@pytest.mark.parametrize("quote", ['"', "'"])
def test_quoted_assignment_secret_is_fully_redacted(quote: str) -> None:
    api_key, _, _ = fake_secret_material()
    raw = f"api_key={quote}{api_key}{quote}"

    payload = redact_and_hash(raw)

    assert api_key not in payload.redacted_canonical_text
    assert payload.redacted_canonical_text == "api_key=[REDACTED:API_KEY]"


def test_redaction_error_does_not_reflect_invalid_input() -> None:
    api_key, _, _ = fake_secret_material()
    invalid = {"api_key": api_key}

    with pytest.raises(RedactionError) as raised:
        redact_and_hash(invalid)  # type: ignore[arg-type]

    assert str(raised.value) == "text_input_required"
    assert api_key not in str(raised.value)
    assert api_key not in repr(raised.value)
