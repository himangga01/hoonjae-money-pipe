"""Opaque process capability for crossing order-write authority boundaries."""

from typing import Final, Never, Self, final


class OrderAuthorityError(ValueError):
    """Reject missing, forged, copied, or malformed order authority."""


_CAPABILITY_SEAL: Final = object()


@final
class OrderAuthorityCapability:
    """Nominal in-process authority minted only through the module-private issuer."""

    __slots__ = ("__seal",)

    def __new__(cls) -> Self:
        raise OrderAuthorityError("order_authority_factory_required")

    @classmethod
    def _mint(cls, seal: object) -> Self:
        if seal is not _CAPABILITY_SEAL:
            raise OrderAuthorityError("order_authority_factory_required")
        capability = object.__new__(cls)
        object.__setattr__(capability, "_OrderAuthorityCapability__seal", seal)
        return capability

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("order_authority_capability_immutable")

    def __repr__(self) -> str:
        return "OrderAuthorityCapability(<opaque>)"

    def __reduce__(self) -> Never:
        raise TypeError("order_authority_capability_not_serializable")


@final
class _OrderAuthorityFactory:
    """Module-private factory so the construction seal never crosses the API."""

    __slots__ = ()

    @staticmethod
    def issue() -> OrderAuthorityCapability:
        return OrderAuthorityCapability._mint(_CAPABILITY_SEAL)


_FACTORY: Final = _OrderAuthorityFactory()


def _mint_order_authority() -> OrderAuthorityCapability:
    """Mint one opaque capability for the trusted composition root and tests."""
    return _FACTORY.issue()


def require_order_authority(capability: object) -> OrderAuthorityCapability:
    """Return exact nominal authority or fail before any state change or I/O."""
    if (
        type(capability) is not OrderAuthorityCapability
        or getattr(capability, "_OrderAuthorityCapability__seal", None) is not _CAPABILITY_SEAL
    ):
        raise OrderAuthorityError("order_authority_required")
    return capability


__all__ = [
    "OrderAuthorityCapability",
    "OrderAuthorityError",
    "require_order_authority",
]
