"""Ed25519 approval signing and verification (cowork H1).

The signature binds the canonical hash of the approval record without its
``signature`` field, so any change to the approved content (subject_hash,
issued_at, scope, ...) invalidates the signature. Verification requires the
signer's public key; unverifiable records fail closed.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes

ED25519_PUBLIC_KEY_HEX = 64
ED25519_SIGNATURE_HEX = 128


def canonical_approval_payload(approval: Mapping[str, Any]) -> bytes:
    """Return the canonical bytes that a signature must bind.

    The ``signature`` field itself is excluded so the signature is computed
    over exactly the approved content.
    """
    payload = copy.deepcopy(dict(approval))
    payload.pop("signature", None)
    return canonical_bytes(payload)


def sign_approval(approval: Mapping[str, Any], private_key_hex: str) -> dict[str, Any]:
    """Return a copy of ``approval`` with an Ed25519 signature attached.

    ``private_key_hex`` is the 64-hex-char seed/secret key (the signing half
    of an Ed25519 keypair, hex-encoded).
    """
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:  # pragma: no cover
        raise SupervisedError(
            "signature_crypto_unavailable",
            "The cryptography package is required for Ed25519 signing.",
        ) from exc
    try:
        private_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
        public_key = private_key.public_key().public_bytes_raw()
    except (ValueError, TypeError) as exc:
        raise SupervisedError(
            "signature_key_invalid", "The Ed25519 private key is not a 64-hex seed."
        ) from exc
    payload_hash = hashlib.sha256(canonical_approval_payload(approval)).hexdigest()
    signature_value = private_key.sign(bytes.fromhex(payload_hash)).hex()
    signed = copy.deepcopy(dict(approval))
    signed["signature"] = {
        "algorithm": "ed25519",
        "public_key": public_key.hex(),
        "signature_value": signature_value,
        "signed_payload_hash": payload_hash,
    }
    return signed


def verify_approval_signature(approval: Mapping[str, Any]) -> None:
    """Verify the approval's signature against its canonical payload.

    Raises SupervisedError with a stable error code on any failure; the
    public key embedded in the record is self-declared, so callers that need
    a trust root must additionally compare it against a trusted key.
    """
    signature = approval.get("signature")
    if not isinstance(signature, dict):
        raise SupervisedError(
            "approval_signature_missing", "The approval record has no signature."
        )
    public_key_hex = signature.get("public_key")
    signature_hex = signature.get("signature_value")
    payload_hash = signature.get("signed_payload_hash")
    if not (
        isinstance(public_key_hex, str)
        and len(public_key_hex) == ED25519_PUBLIC_KEY_HEX
        and isinstance(signature_hex, str)
        and len(signature_hex) == ED25519_SIGNATURE_HEX
        and isinstance(payload_hash, str)
        and len(payload_hash) == 64
    ):
        raise SupervisedError(
            "approval_signature_invalid", "The approval signature fields are malformed."
        )
    actual_hash = hashlib.sha256(canonical_approval_payload(approval)).hexdigest()
    if actual_hash != payload_hash:
        raise SupervisedError(
            "approval_signature_payload_mismatch",
            "The signed payload hash does not match the approval content.",
        )
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:  # pragma: no cover
        raise SupervisedError(
            "signature_crypto_unavailable",
            "The cryptography package is required for Ed25519 verification.",
        ) from exc
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        public_key.verify(bytes.fromhex(signature_hex), bytes.fromhex(payload_hash))
    except Exception as exc:
        raise SupervisedError(
            "approval_signature_invalid", "The approval signature verification failed."
        ) from exc


def trusted_public_key_matches(approval: Mapping[str, Any], trusted_key_hex: str) -> bool:
    """Return whether the record's embedded public key equals the trusted key."""
    signature = approval.get("signature")
    if not isinstance(signature, dict):
        return False
    return cast(str, signature.get("public_key", "")).lower() == trusted_key_hex.lower()


def generate_keypair() -> dict[str, str]:
    """Generate a fresh Ed25519 keypair (hex-encoded)."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:  # pragma: no cover
        raise SupervisedError(
            "signature_crypto_unavailable",
            "The cryptography package is required for Ed25519 key generation.",
        ) from exc
    private_key = Ed25519PrivateKey.generate()
    return {
        "private_key": private_key.private_bytes_raw().hex(),
        "public_key": private_key.public_key().public_bytes_raw().hex(),
    }
