"""Versioned adapter contracts loaded from the packaged baseline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.resources import load_yaml

CAPABILITY_KEYS = (
    "project_discovery",
    "startup_context",
    "stop_interception",
    "auto_continue",
    "pre_compact_checkpoint",
    "post_compact_recovery",
    "tool_pre_guard",
    "tool_post_observe",
    "session_end_observe",
)


@dataclass(frozen=True)
class AdapterAsset:
    """One packaged source, generated source, and concrete installation target."""

    package_source: str
    project_source: str
    target: str
    category: str


@dataclass(frozen=True)
class VersionCommand:
    """One side-effect-free host version command."""

    command: str
    args: tuple[str, ...]


@dataclass(frozen=True)
class AdapterContract:
    """Normative runtime view of one logical adapter."""

    adapter_id: str
    host_family: str
    host_surfaces: tuple[str, ...]
    assurance_class: str
    integration_mode: str
    tested_version_range: str | None
    docs_verified_at: str
    contract_version: str
    product_status: str
    version_commands: tuple[VersionCommand, ...]
    install_assets: tuple[AdapterAsset, ...]
    expected_capabilities: dict[str, str]


def adapter_contracts() -> dict[str, AdapterContract]:
    """Load all five contracts, rejecting duplicate or incomplete catalog data."""

    catalog = load_yaml("policies/adapter-baseline.yaml")
    contracts: dict[str, AdapterContract] = {}
    for raw in cast(list[dict[str, Any]], catalog["adapters"]):
        adapter_id = cast(str, raw["adapter_id"])
        if adapter_id in contracts:
            raise SupervisedError("adapter_catalog_invalid", "Adapter identities are duplicated.")
        capabilities = dict(cast(dict[str, str], raw["expected_capabilities"]))
        if set(capabilities) != set(CAPABILITY_KEYS):
            raise SupervisedError(
                "adapter_catalog_invalid", "An adapter capability vector is incomplete."
            )
        contracts[adapter_id] = AdapterContract(
            adapter_id=adapter_id,
            host_family=cast(str, raw["host_family"]),
            host_surfaces=tuple(cast(list[str], raw["host_surfaces"])),
            assurance_class=cast(str, raw["assurance_class"]),
            integration_mode=cast(str, raw["integration_mode"]),
            tested_version_range=cast(str | None, raw["tested_version_range"]),
            docs_verified_at=cast(str, raw["docs_verified_at"]),
            contract_version=cast(str, raw["contract_version"]),
            product_status=cast(str, raw["product_status"]),
            version_commands=tuple(
                VersionCommand(
                    command=cast(str, item["command"]),
                    args=tuple(cast(list[str], item["args"])),
                )
                for item in cast(list[dict[str, Any]], raw["version_commands"])
            ),
            install_assets=tuple(
                AdapterAsset(
                    package_source=cast(str, item["package_source"]),
                    project_source=cast(str, item["project_source"]),
                    target=cast(str, item["target"]),
                    category=cast(str, item["category"]),
                )
                for item in cast(list[dict[str, Any]], raw["install_assets"])
            ),
            expected_capabilities=capabilities,
        )
    if set(contracts) != {"codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"}:
        raise SupervisedError("adapter_catalog_invalid", "The five logical adapters must ship.")
    return contracts


def adapter_contract(adapter_id: str) -> AdapterContract:
    """Return one known logical adapter contract."""

    try:
        return adapter_contracts()[adapter_id]
    except KeyError as exc:
        raise SupervisedError(
            "adapter_unknown", f"Unknown logical adapter {adapter_id!r}."
        ) from exc
