"""Currency-block isolation for Telegram signal text."""

import re
from dataclasses import dataclass
from enum import StrEnum

from money_pipe.signals.models import SourceSpan

_BLOCK_MARKER = re.compile(r"(?im)^[ \t]*/(USDT|KRW|원화)[ \t]*$")


class CurrencyBlockKind(StrEnum):
    """Normalized signal currency block kind."""

    USDT = "USDT"
    KRW = "KRW"


@dataclass(frozen=True, slots=True)
class CurrencyBlock:
    """One isolated block and its absolute source coordinates."""

    kind: CurrencyBlockKind
    span: SourceSpan
    content_start: int
    text: str


def split_currency_blocks(text: str) -> tuple[CurrencyBlock, ...]:
    """Split supported markers without interpreting any block contents."""
    matches = tuple(_BLOCK_MARKER.finditer(text))
    blocks: list[CurrencyBlock] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        raw_kind = match.group(1).upper()
        kind = CurrencyBlockKind.USDT if raw_kind == "USDT" else CurrencyBlockKind.KRW
        blocks.append(
            CurrencyBlock(
                kind=kind,
                span=SourceSpan(match.start(), end),
                content_start=match.end(),
                text=text[match.end() : end],
            )
        )
    return tuple(blocks)
