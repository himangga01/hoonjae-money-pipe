"""Instance-paired authority for one exact authenticated private-Telegram ingress."""

from dataclasses import dataclass
from typing import Self, final

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError


class ManualIngressAuthorityError(SafeDomainError):
    """Reject missing, forged, mismatched, or malformed ingress authority."""


@final
class ManualIngressCapability:
    """Opaque one-call proof minted by one configured issuer instance."""

    __slots__ = ("_chat_ref", "_principal_ref", "_seal")
    _chat_ref: str
    _principal_ref: str
    _seal: object

    def __new__(cls) -> Self:
        raise ManualIngressAuthorityError("manual_ingress_factory_required")

    @classmethod
    def _mint(cls, seal: object, principal_ref: str, chat_ref: str) -> Self:
        capability = object.__new__(cls)
        object.__setattr__(capability, "_seal", seal)
        object.__setattr__(capability, "_principal_ref", principal_ref)
        object.__setattr__(capability, "_chat_ref", chat_ref)
        return capability

    @property
    def principal_ref(self) -> str:
        return self._principal_ref

    @property
    def chat_ref(self) -> str:
        return self._chat_ref

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("manual_ingress_capability_immutable")

    def __repr__(self) -> str:
        return "ManualIngressCapability(<opaque>)"

    def __reduce__(self) -> str | tuple[object, ...]:
        raise TypeError("manual_ingress_capability_not_serializable")


@final
class ManualIngressIssuer:
    """Router-side issuer bound to one hashed principal and one hashed private chat."""

    __slots__ = ("_chat_ref", "_principal_ref", "_seal")
    _chat_ref: str
    _principal_ref: str
    _seal: object

    def __new__(cls) -> Self:
        raise ManualIngressAuthorityError("manual_ingress_pair_factory_required")

    @classmethod
    def _create(cls, seal: object, principal_ref: str, chat_ref: str) -> Self:
        issuer = object.__new__(cls)
        object.__setattr__(issuer, "_seal", seal)
        object.__setattr__(issuer, "_principal_ref", principal_ref)
        object.__setattr__(issuer, "_chat_ref", chat_ref)
        return issuer

    def issue(self) -> ManualIngressCapability:
        """Mint only the exact identity configured for this issuer instance."""
        return ManualIngressCapability._mint(
            self._seal,
            self._principal_ref,
            self._chat_ref,
        )

    def binds(self, principal_ref: str, chat_ref: str) -> bool:
        """Confirm router configuration without exposing a mutable identity surface."""
        return principal_ref == self._principal_ref and chat_ref == self._chat_ref

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("manual_ingress_issuer_immutable")


@final
class ManualIngressVerifier:
    """Service-side verifier paired with exactly one issuer instance and identity."""

    __slots__ = ("_chat_ref", "_principal_ref", "_seal")
    _chat_ref: str
    _principal_ref: str
    _seal: object

    def __new__(cls) -> Self:
        raise ManualIngressAuthorityError("manual_ingress_pair_factory_required")

    @classmethod
    def _create(cls, seal: object, principal_ref: str, chat_ref: str) -> Self:
        verifier = object.__new__(cls)
        object.__setattr__(verifier, "_seal", seal)
        object.__setattr__(verifier, "_principal_ref", principal_ref)
        object.__setattr__(verifier, "_chat_ref", chat_ref)
        return verifier

    def verify(self, capability: object) -> ManualIngressCapability:
        """Require this pair's seal and the exact configured hashed references."""
        if (
            type(capability) is not ManualIngressCapability
            or getattr(capability, "_seal", None) is not self._seal
            or getattr(capability, "_principal_ref", None) != self._principal_ref
            or getattr(capability, "_chat_ref", None) != self._chat_ref
        ):
            raise ManualIngressAuthorityError("authenticated_private_ingress_required")
        return capability

    def require_issuer(self, issuer: object) -> None:
        """Fail configuration unless the router holds this verifier's exact issuer."""
        if (
            type(issuer) is not ManualIngressIssuer
            or getattr(issuer, "_seal", None) is not self._seal
            or getattr(issuer, "_principal_ref", None) != self._principal_ref
            or getattr(issuer, "_chat_ref", None) != self._chat_ref
        ):
            raise ManualIngressAuthorityError("paired_ingress_issuer_required")

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("manual_ingress_verifier_immutable")


@dataclass(frozen=True, slots=True)
class ManualIngressPair:
    """Composition-only issuer/verifier pair for one authorized private chat."""

    issuer: ManualIngressIssuer
    verifier: ManualIngressVerifier


def create_manual_ingress_pair(
    *,
    principal_ref: str,
    chat_ref: str,
) -> ManualIngressPair:
    """Create a fresh pair; another pair with identical hashes is still not trusted."""
    if not is_canonical_sha256_reference(principal_ref) or not is_canonical_sha256_reference(
        chat_ref
    ):
        raise ManualIngressAuthorityError("authorized_private_principal_required")
    seal = object()
    return ManualIngressPair(
        issuer=ManualIngressIssuer._create(seal, principal_ref, chat_ref),
        verifier=ManualIngressVerifier._create(seal, principal_ref, chat_ref),
    )


__all__ = [
    "ManualIngressAuthorityError",
    "ManualIngressCapability",
    "ManualIngressIssuer",
    "ManualIngressPair",
    "ManualIngressVerifier",
    "create_manual_ingress_pair",
]
