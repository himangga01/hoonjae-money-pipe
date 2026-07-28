"""Shared closed enums used by deterministic trading decisions."""

from enum import StrEnum


class OrderSide(StrEnum):
    """Venue order side."""

    BUY = "BUY"
    SELL = "SELL"


class PositionDirection(StrEnum):
    """Economic exposure direction."""

    LONG = "LONG"
    SHORT = "SHORT"


class MarketType(StrEnum):
    """Supported Gate market family."""

    SPOT = "SPOT"
    PERPETUAL = "PERPETUAL"


class VenueQuantityUnit(StrEnum):
    """Unit carried by an exchange order or fill payload."""

    BASE_ASSET = "BASE_ASSET"
    CONTRACT = "CONTRACT"


class OrderLegType(StrEnum):
    """Logical role of an order within an intent."""

    ENTRY = "ENTRY"
    TARGET = "TARGET"
    STOP = "STOP"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"


class SubmissionAction(StrEnum):
    """Logical venue mutation represented by a submission identity."""

    CREATE = "CREATE"
    AMEND = "AMEND"
    CANCEL = "CANCEL"
    CLOSE = "CLOSE"
