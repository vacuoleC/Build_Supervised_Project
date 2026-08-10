"""Validate approval binding and prepare atomic use consumption."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, datetime, timezone
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.resources import load_yaml
from supervised_project.resources.validation import validate_instance


@dataclass(frozen=True)
class ApprovalSubject:
    """The exact object and hash an approval authorizes."""

    type: str
    uid: str
    sha256: str


class ApprovalEvaluator:
    """Evaluate policy records without persisting consumption itself."""

    def __init__(self) -> None:
        catalog = load_yaml("policies/approval-policies.yaml")
        policies = cast(list[dict[str, Any]], catalog["policies"])
        self._policies = {cast(str, policy["type"]): policy for policy in policies}

    def evaluate(
        self,
        policy: dict[str, Any],
        approval_record: dict[str, Any] | None,
        *,
        project_uid: str,
        lifecycle_epoch: int,
        subject: ApprovalSubject,
        current_uses: int,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Return a pending consumption or reject the approval fail-closed."""

        if now.tzinfo is None:
            raise SupervisedError(
                "timestamp_timezone_missing",
                "Approval evaluation time must include timezone.",
            )
        policy_type = cast(str, policy["type"])
        action = cast(str | None, policy["action"])
        if policy_type == "none":
            if approval_record is not None:
                raise SupervisedError(
                    "unexpected_approval",
                    "A transition with approval policy none must not consume an approval.",
                )
            return None
        if approval_record is None:
            raise SupervisedError(
                "approval_required", f"Approval policy {policy_type} requires a record."
            )
        try:
            validate_instance(approval_record, "schemas/approval-record.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "approval_record_invalid",
                "Approval record does not satisfy approval-record.schema.json.",
            ) from exc
        if approval_record["policy_type"] != policy_type:
            raise SupervisedError("approval_policy_mismatch", "Approval policy type mismatch.")
        if approval_record["action"] != action:
            raise SupervisedError("approval_action_mismatch", "Approval action mismatch.")
        registered = self._policies.get(policy_type)
        if registered is None or action not in cast(list[str], registered["allowed_actions"]):
            raise SupervisedError(
                "approval_action_unregistered", "Approval action is not registered."
            )
        if approval_record["project_uid"] != project_uid:
            raise SupervisedError("approval_project_mismatch", "Approval binds another project.")
        if approval_record["lifecycle_epoch"] != lifecycle_epoch:
            raise SupervisedError(
                "approval_epoch_mismatch", "Approval binds another lifecycle epoch."
            )
        if approval_record["subject_type"] != subject.type:
            raise SupervisedError(
                "approval_subject_type_mismatch", "Approval subject type mismatch."
            )
        if approval_record["subject_uid"] != subject.uid:
            raise SupervisedError("approval_subject_uid_mismatch", "Approval subject UID mismatch.")
        if approval_record["subject_hash"] != subject.sha256:
            raise SupervisedError(
                "approval_subject_hash_mismatch", "Approval subject hash mismatch."
            )
        scope = cast(dict[str, Any], approval_record["scope"])
        if scope["project_uid"] != project_uid or scope["lifecycle_epoch"] != lifecycle_epoch:
            raise SupervisedError(
                "approval_scope_mismatch", "Approval scope does not bind this project epoch."
            )
        if action not in cast(list[str], scope["actions"]):
            raise SupervisedError(
                "approval_scope_action_mismatch", "Action is outside approval scope."
            )
        if approval_record["revoked_at"] is not None:
            raise SupervisedError("approval_revoked", "Approval has been revoked.")
        # VUL-03 fix: tolerate bounded clock skew (e.g. sandbox UTC vs host local
        # wall clock) so a valid user approval is not rejected on sub-minute skew.
        if _parse_timestamp(cast(str, approval_record["issued_at"])) > now + timedelta(
            seconds=APPROVAL_CLOCK_TOLERANCE_SECONDS
        ):
            raise SupervisedError(
                "approval_not_yet_valid", "Approval issuance time is in the future."
            )
        expires_at = approval_record["expires_at"]
        if expires_at is not None and _parse_timestamp(cast(str, expires_at)) <= now:
            raise SupervisedError("approval_expired", "Approval has expired.")
        if policy_type in {"explicit", "user-directive"}:
            issued_by = cast(dict[str, Any], approval_record["issued_by"])
            if issued_by["actor_type"] != "user":
                raise SupervisedError(
                    "approval_issuer_invalid", "This policy requires a user issuer."
                )
        recorded_uses = cast(int, approval_record["used_count"])
        if recorded_uses != current_uses:
            raise SupervisedError(
                "approval_use_count_stale",
                "Approval used_count does not match the ledger-derived count.",
                details={"recorded": recorded_uses, "ledger": current_uses},
            )
        maximum = cast(int, approval_record["max_uses"])
        if current_uses >= maximum:
            raise SupervisedError("approval_exhausted", "Approval has no remaining uses.")
        return {
            "approval_id": cast(str, approval_record["approval_id"]),
            "expected_used_count": current_uses,
            "next_used_count": current_uses + 1,
            "applied": False,
        }


APPROVAL_CLOCK_TOLERANCE_SECONDS = 300


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise SupervisedError(
            "timestamp_timezone_missing", "Approval timestamps must include timezone."
        )
    return parsed.astimezone(timezone.utc)
