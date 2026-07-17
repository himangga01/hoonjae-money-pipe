"""Safe domain exceptions that expose only stable reason codes."""


class SafeDomainError(ValueError):
    """Reject invalid domain input without reflecting the original value."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class DecimalValueError(SafeDomainError):
    """A Decimal boundary received a prohibited representation."""


class UtcDatetimeError(SafeDomainError):
    """A datetime was naive or did not use the UTC offset."""


class QuantizationError(SafeDomainError):
    """A market value or quantum cannot be rounded safely."""


class LogicalSubmissionError(SafeDomainError):
    """A logical submission is incomplete or noncanonical."""


class LogicalSubmissionCollisionError(LogicalSubmissionError):
    """A digest or Gate client-text mapping is ambiguous."""
