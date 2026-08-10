"""Formal capability probing and local activation-state updates."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from supervised_project.adapters.catalog import (
    CAPABILITY_KEYS,
    AdapterContract,
    adapter_contract,
)
from supervised_project.adapters.local import HookAuditStore, adapter_log_root
from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes
from supervised_project.registry import LocalRegistry
from supervised_project.resources.validation import validate_instance
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes


@dataclass(frozen=True)
class ProbeObservation:
    """Optional functional evidence supplied by an isolated host probe."""

    detected_host_version: str | None = None
    hook_loaded: bool = False
    verified_capabilities: Mapping[str, bool] | None = None
    evidence_refs: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> ProbeObservation:
        """Parse a strict observation without accepting unknown capability names."""

        allowed = {
            "detected_host_version",
            "hook_loaded",
            "verified_capabilities",
            "evidence_refs",
        }
        if not set(value) <= allowed:
            raise SupervisedError(
                "adapter_probe_observation_invalid", "Probe observation has unknown fields."
            )
        version = value.get("detected_host_version")
        hook_loaded = value.get("hook_loaded", False)
        capabilities = value.get("verified_capabilities", {})
        evidence = value.get("evidence_refs", [])
        if version is not None and (not isinstance(version, str) or not version):
            raise SupervisedError(
                "adapter_probe_observation_invalid", "Detected host version is invalid."
            )
        if not isinstance(hook_loaded, bool) or not isinstance(capabilities, dict):
            raise SupervisedError(
                "adapter_probe_observation_invalid", "Probe observation flags are invalid."
            )
        if not set(capabilities) <= set(CAPABILITY_KEYS) or not all(
            isinstance(item, bool) for item in capabilities.values()
        ):
            raise SupervisedError(
                "adapter_probe_observation_invalid", "Verified capabilities are invalid."
            )
        if not isinstance(evidence, list) or not all(
            isinstance(item, str) and item for item in evidence
        ):
            raise SupervisedError(
                "adapter_probe_observation_invalid", "Probe evidence references are invalid."
            )
        return cls(
            detected_host_version=version,
            hook_loaded=hook_loaded,
            verified_capabilities=copy.deepcopy(cast(dict[str, bool], capabilities)),
            evidence_refs=tuple(cast(list[str], evidence)),
        )


class AdapterProbeManager:
    """Derive one formal local capability report from installed and host evidence."""

    def __init__(self, project_root: Path, *, registry: LocalRegistry | None = None) -> None:
        self.project_root = project_root.resolve()
        self.registry = registry or LocalRegistry()

    def probe(
        self,
        adapter_id: str,
        *,
        host_surface: str,
        observation: ProbeObservation | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Write a schema-valid report and update only the local registry gate."""

        timestamp, clock = _timestamp(now)
        contract = adapter_contract(adapter_id)
        if host_surface not in contract.host_surfaces:
            raise SupervisedError(
                "adapter_surface_invalid",
                "The requested host surface is not declared by this adapter.",
            )
        entry = self.registry.find(self.project_root)
        if entry is None or Path(entry.project_root) != self.project_root:
            raise SupervisedError("project_not_registered", "No exact local clone binding exists.")
        installed = next(
            (
                copy.deepcopy(item)
                for item in entry.installed_adapters
                if item.get("adapter_id") == adapter_id
            ),
            None,
        )
        if installed is None:
            raise SupervisedError("adapter_not_installed", "The adapter is not installed locally.")
        declaration = self._manifest_declaration(entry, adapter_id)
        integrity_ok, installed_files = self._installed_integrity(installed)
        installed_at = _audit_timestamp(installed.get("installed_at"))
        receipts = tuple(
            item
            for item in HookAuditStore(self.project_root, adapter_id).read()
            if _audit_timestamp(item.get("observed_at")) >= installed_at
        )
        supplied = observation or ProbeObservation()
        receipt_versions = _latest_receipt_versions(receipts)
        detected = supplied.detected_host_version
        if detected is None and len(receipt_versions) == 1:
            detected = next(iter(receipt_versions))
        if detected is None:
            detected = cast(str | None, installed["framework_version_detected"])
        version_conflict = bool(
            receipt_versions and (len(receipt_versions) != 1 or receipt_versions != {detected})
        )

        hook_loaded = supplied.hook_loaded or bool(receipts)
        capabilities = self._capabilities(
            contract,
            integrity_ok=integrity_ok,
            hook_loaded=hook_loaded,
            receipts=receipts,
            supplied=supplied,
        )
        required = cast(list[str], declaration["required_capabilities"])
        missing_required = sorted(item for item in required if not capabilities[item])
        reasons: list[str] = []
        if entry.activation_state == "disabled":
            activation_state = "disabled"
            probe_result = "not_run"
        elif not integrity_ok:
            activation_state = "incompatible"
            probe_result = "failed"
            reasons.append("installed_file_drift")
        elif detected is None:
            activation_state = "incompatible"
            probe_result = "failed"
            reasons.append("version_unverified")
        elif version_conflict:
            activation_state = "incompatible"
            probe_result = "failed"
            reasons.append("host_version_changed")
        elif contract.integration_mode != "rules_bridge" and not hook_loaded:
            activation_state = "installed_inactive"
            probe_result = "indeterminate"
            reasons.append("trust_pending")
        elif missing_required:
            activation_state = "incompatible"
            probe_result = "failed"
            reasons.extend(f"required_capability_missing_{item}" for item in missing_required)
        elif contract.assurance_class == "advisory":
            activation_state = "degraded"
            probe_result = "passed"
            reasons.append("advisory_only")
            if contract.product_status == "retired":
                reasons.append("product_retired")
        elif (
            contract.tested_version_range is None
            or not _version_in_range(detected, contract.tested_version_range)
        ):
            # B-05: active_verified requires the detected host version to fall
            # inside the adapter's declared tested range. Unknown, unparseable,
            # or out-of-range versions fail closed.
            activation_state = "incompatible"
            probe_result = "failed"
            reasons.append("host_version_out_of_range")
        elif not (supplied.evidence_refs or receipts):
            # B-05: activation requires host-produced evidence references
            # (caller-supplied refs or observed hook receipts); caller-provided
            # booleans alone cannot establish verified state.
            activation_state = "installed_inactive"
            probe_result = "indeterminate"
            reasons.append("evidence_missing")
        else:
            activation_state = "active_verified"
            probe_result = "passed"

        evidence_refs = list(supplied.evidence_refs)
        audit_path = HookAuditStore(self.project_root, adapter_id).path
        if receipts:
            evidence_refs.append(str(audit_path.relative_to(self.project_root).as_posix()))
        report: dict[str, Any] = {
            "schema_version": "0.1.0",
            "report_id": str(uuid.uuid4()),
            "project_uid": entry.project_uid,
            "workspace_instance_id": entry.workspace_instance_id,
            "adapter_id": adapter_id,
            "adapter_version": cast(str, installed["adapter_version"]),
            "host_family": contract.host_family,
            "host_surface": host_surface,
            "detected_host_version": detected,
            "tested_version_range": contract.tested_version_range,
            "docs_verified_at": contract.docs_verified_at,
            "contract_version": contract.contract_version,
            "integration_mode": contract.integration_mode,
            "assurance_class": contract.assurance_class,
            "activation_state": activation_state,
            "capabilities": capabilities,
            "capability_digest": hashlib.sha256(canonical_bytes(capabilities)).hexdigest(),
            "degradation_reasons": sorted(set(reasons)),
            "installed_files": installed_files,
            "probe": {
                "probe_id": str(uuid.uuid4()),
                "probed_at": timestamp,
                "result": probe_result,
                "evidence_refs": sorted(set(evidence_refs)),
            },
        }
        validate_instance(report, "schemas/adapter-capability.schema.json")
        log_root = adapter_log_root(self.project_root, adapter_id)
        # P5: keep a timestamped copy of every probe report so the audit chain
        # survives later probes; the current report stays at the stable path.
        report_path = log_root / "capability-report.json"
        atomic_write_bytes(report_path, stable_json_bytes(report))
        safe_stamp = timestamp.replace(":", "").replace("-", "").replace(".", "")
        atomic_write_bytes(
            log_root / f"capability-report-{safe_stamp}.json", stable_json_bytes(report)
        )
        # P5: append one audit line per probe (state/result/reasons/version).
        audit_line = stable_json_bytes(
            {
                "probed_at": timestamp,
                "probe_id": report["probe"]["probe_id"],
                "activation_state": activation_state,
                "probe_result": probe_result,
                "degradation_reasons": sorted(set(reasons)),
                "detected_host_version": detected,
            }
        )
        audit_path = log_root / "probe-audit.jsonl"
        with open(audit_path, "ab") as handle:
            handle.write(audit_line + b"\n")
        self.registry.set_activation_state(
            self.project_root, self._aggregate_activation(entry, adapter_id, report), now=clock
        )
        return report

    def _manifest_declaration(self, entry: Any, adapter_id: str) -> dict[str, Any]:
        path = self.project_root / "controller_manifest.json"
        try:
            raw = path.read_bytes()
            manifest = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "Controller manifest is unreadable."
            ) from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("project_uid") != entry.project_uid
            or hashlib.sha256(raw).hexdigest() != entry.controller_manifest_hash
        ):
            raise SupervisedError(
                "controller_manifest_mismatch", "Registered Controller identity changed."
            )
        declarations = cast(list[dict[str, Any]], manifest.get("adapters", []))
        declaration = next(
            (item for item in declarations if item.get("adapter_id") == adapter_id), None
        )
        if declaration is None:
            raise SupervisedError(
                "adapter_not_declared", "The Controller does not declare this adapter."
            )
        return declaration

    @staticmethod
    def _installed_integrity(
        installed: Mapping[str, Any],
    ) -> tuple[bool, list[dict[str, Any]]]:
        hashes = cast(dict[str, str], installed["installed_hashes"])
        result: list[dict[str, Any]] = []
        integrity_ok = True
        for path_text, expected in sorted(hashes.items()):
            path = Path(path_text)
            if not path.is_file() or path.is_symlink():
                integrity_ok = False
                actual = expected
            else:
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                integrity_ok = integrity_ok and actual == expected
            result.append({"path": path_text, "sha256": actual, "managed": True})
        return integrity_ok, result

    @staticmethod
    def _capabilities(
        contract: AdapterContract,
        *,
        integrity_ok: bool,
        hook_loaded: bool,
        receipts: tuple[dict[str, Any], ...],
        supplied: ProbeObservation,
    ) -> dict[str, bool]:
        capabilities = {key: False for key in CAPABILITY_KEYS}
        capabilities["project_discovery"] = integrity_ok
        if contract.integration_mode == "rules_bridge":
            capabilities["startup_context"] = integrity_ok
        elif hook_loaded:
            for key, expectation in contract.expected_capabilities.items():
                if expectation == "supported":
                    capabilities[key] = True
        names = {cast(str, item.get("event_name")) for item in receipts}
        if "PreCompact" in names:
            capabilities["pre_compact_checkpoint"] = True
        if "PostCompact" in names or any(
            item.get("event_name") == "SessionStart" and item.get("source") == "compact"
            for item in receipts
        ):
            capabilities["post_compact_recovery"] = True
        for key, value in dict(supplied.verified_capabilities or {}).items():
            if value and contract.expected_capabilities[key] == "unsupported":
                raise SupervisedError(
                    "adapter_capability_overclaim",
                    "Probe evidence cannot enable a contractually unsupported capability.",
                    details={"capability": key},
                )
            capabilities[key] = value
        return capabilities

    def _aggregate_activation(
        self,
        entry: Any,
        probed_adapter_id: str,
        report: Mapping[str, Any],
    ) -> str:
        if entry.activation_state == "disabled":
            return "disabled"
        states: list[str] = []
        for installed in entry.installed_adapters:
            adapter_id = cast(str, installed["adapter_id"])
            if adapter_id == probed_adapter_id:
                states.append(cast(str, report["activation_state"]))
                continue
            path = adapter_log_root(self.project_root, adapter_id) / "capability-report.json"
            if not path.exists():
                states.append("installed_inactive")
                continue
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                validate_instance(value, "schemas/adapter-capability.schema.json")
                states.append(cast(str, value["activation_state"]))
            except Exception as exc:
                raise SupervisedError(
                    "adapter_capability_report_invalid",
                    "A local capability report is invalid.",
                ) from exc
        for state in ("incompatible", "installed_inactive", "degraded", "active_verified"):
            if state in states:
                return state
        return "installed_inactive"


def _timestamp(now: datetime | None) -> tuple[str, datetime]:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise SupervisedError("clock_timezone_missing", "Probe clock must be timezone-aware.")
    utc = value.astimezone(timezone.utc)
    return utc.isoformat().replace("+00:00", "Z"), utc


def _parse_version(value: str) -> tuple[int, ...] | None:
    """Parse a dotted numeric version; None when not parseable."""
    try:
        parts = tuple(int(item) for item in value.strip().split("."))
    except (TypeError, ValueError):
        return None
    return parts if parts and all(part >= 0 for part in parts) else None


def _version_in_range(detected: str, tested_range: str) -> bool:
    """B-05: check a detected host version against a declared tested range.

    The range uses PEP-440 style comparison clauses joined by commas,
    e.g. \">=0.1.0,<0.2.0\" (clauses may omit whitespace). Unknown or
    unparseable ranges fail closed.
    """
    parsed = _parse_version(detected)
    if parsed is None:
        return False
    for clause in tested_range.split(","):
        clause = clause.strip()
        if not clause:
            continue
        op = clause[:2] if clause[:2] in (">=", "<=", "==") else clause[:1]
        bound = clause[len(op):].strip()
        bound_parsed = _parse_version(bound)
        if bound_parsed is None or op not in (">=", ">", "==", "<", "<="):
            return False
        if op == ">=":
            if not (parsed >= bound_parsed):
                return False
        elif op == ">":
            if not (parsed > bound_parsed):
                return False
        elif op == "==":
            if parsed != bound_parsed:
                return False
        elif op == "<":
            if not (parsed < bound_parsed):
                return False
        elif op == "<=":
            if not (parsed <= bound_parsed):
                return False
    return True


def _audit_timestamp(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(cast(str, value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise SupervisedError(
            "adapter_audit_invalid", "An adapter audit timestamp is invalid."
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SupervisedError(
            "adapter_audit_invalid", "An adapter audit timestamp lacks a UTC offset."
        )
    return parsed.astimezone(timezone.utc)


def _latest_receipt_versions(receipts: tuple[dict[str, Any], ...]) -> set[str]:
    versioned = [item for item in receipts if isinstance(item.get("host_version"), str)]
    if not versioned:
        return set()
    latest = max(_audit_timestamp(item.get("observed_at")) for item in versioned)
    return {
        cast(str, item["host_version"])
        for item in versioned
        if _audit_timestamp(item.get("observed_at")) == latest
    }
