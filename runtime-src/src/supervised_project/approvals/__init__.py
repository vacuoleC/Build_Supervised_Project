"""Approval signature support (cowork H1)."""

from supervised_project.approvals.signature import (
    canonical_approval_payload,
    generate_keypair,
    sign_approval,
    trusted_public_key_matches,
    verify_approval_signature,
)

__all__ = [
    "canonical_approval_payload",
    "generate_keypair",
    "sign_approval",
    "trusted_public_key_matches",
    "verify_approval_signature",
]
