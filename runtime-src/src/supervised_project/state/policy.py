"""Read-only interpretation of the frozen project transition catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.resources import load_yaml


@dataclass(frozen=True)
class Actor:
    """The two independently authorized actors requesting a state mutation."""

    initiator: str
    requester: str


@dataclass(frozen=True)
class TransitionRule:
    """One immutable transition policy entry."""

    id: str
    source: str
    target: str
    initiators: tuple[str, ...]
    requesters: tuple[str, ...]
    approval_policy: dict[str, Any]
    guards: tuple[dict[str, Any], ...]
    evidence_required: tuple[str, ...]
    transition_reason_codes: tuple[str, ...]

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> TransitionRule:
        actors = cast(dict[str, list[str]], value["allowed_actors"])
        return cls(
            id=cast(str, value["id"]),
            source=cast(str, value["from"]),
            target=cast(str, value["to"]),
            initiators=tuple(actors["initiators"]),
            requesters=tuple(actors["requesters"]),
            approval_policy=dict(cast(dict[str, Any], value["approval_policy"])),
            guards=tuple(dict(item) for item in cast(list[dict[str, Any]], value["guards"])),
            evidence_required=tuple(cast(list[str], value["evidence_required"])),
            transition_reason_codes=tuple(cast(list[str], value["transition_reason_codes"])),
        )


class StatePolicy:
    """Resolve transitions and state reasons without producing side effects."""

    def __init__(self) -> None:
        catalog = load_yaml("policies/state-transitions.yaml")
        event_catalog = load_yaml("policies/event-catalog.yaml")
        self.catalog_version = cast(str, catalog["catalog_version"])
        self.guard_registry_version = cast(str, catalog["guard_registry_version"])
        self.states = tuple(cast(list[str], catalog["states"]))
        self.terminal_states = frozenset(cast(list[str], catalog["terminal_states"]))
        self.transitions = tuple(
            TransitionRule.from_mapping(item)
            for item in cast(list[dict[str, Any]], catalog["transitions"])
        )
        reason_groups = cast(dict[str, list[str]], event_catalog["state_reason_groups"])
        terminal_groups = cast(dict[str, list[str]], event_catalog["terminal_state_reasons"])
        self._state_reasons = {
            state: frozenset(reasons)
            for state, reasons in (reason_groups | terminal_groups).items()
        }

    def resolve(
        self,
        source: str,
        target: str,
        actor: Actor,
        transition_reason_code: str,
    ) -> TransitionRule:
        """Return the sole policy entry matching edge, reason, and actor pair."""

        edges = [
            rule for rule in self.transitions if rule.source == source and rule.target == target
        ]
        if not edges:
            raise SupervisedError(
                "transition_not_allowed",
                f"No transition is registered from {source!r} to {target!r}.",
                details={"source": source, "target": target},
            )
        reason_matches = [
            rule for rule in edges if transition_reason_code in rule.transition_reason_codes
        ]
        if not reason_matches:
            raise SupervisedError(
                "transition_reason_not_allowed",
                f"Reason {transition_reason_code!r} is not valid for {source!r} -> {target!r}.",
                details={"source": source, "target": target, "reason": transition_reason_code},
            )
        actor_matches = [
            rule
            for rule in reason_matches
            if actor.initiator in rule.initiators and actor.requester in rule.requesters
        ]
        if not actor_matches:
            raise SupervisedError(
                "actor_not_allowed",
                "The initiator/requester pair is not authorized for this transition.",
                details={
                    "source": source,
                    "target": target,
                    "initiator": actor.initiator,
                    "requester": actor.requester,
                },
            )
        if len(actor_matches) != 1:
            raise SupervisedError(
                "ambiguous_transition_policy",
                "More than one transition policy matched the same request.",
                details={"transition_ids": [rule.id for rule in actor_matches]},
            )
        return actor_matches[0]

    def validate_state_reason(self, state: str, reason_code: str) -> None:
        """Require a standard reason for the target state or a namespaced extension."""

        if reason_code.startswith("x-"):
            return
        allowed = self._state_reasons.get(state, frozenset())
        if reason_code not in allowed:
            raise SupervisedError(
                "state_reason_not_allowed",
                f"Reason {reason_code!r} is not registered for state {state!r}.",
                details={"state": state, "reason": reason_code, "allowed": sorted(allowed)},
            )
