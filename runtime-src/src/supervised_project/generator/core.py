"""Generate one project Controller Skill and its managed governance files."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

from supervised_project import __version__
from supervised_project.adapters.catalog import adapter_contracts
from supervised_project.errors import SupervisedError
from supervised_project.resources import load_yaml, resource_root
from supervised_project.resources.validation import validate_instance

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MODULE_ID = re.compile(r"^[a-z][a-z0-9-]*$")
_DOMAIN_FILES = frozenset(
    {"study_design.yaml", "content_design.yaml", "software_design.yaml", "data_design.yaml"}
)
_SNAPSHOTS = {
    "schemas/state-transitions.schema.json": "schemas/state-transitions.schema.json",
    "schemas/state-transitions.yaml": "policies/state-transitions.yaml",
    "schemas/work-item-lifecycle.schema.json": "schemas/work-item-lifecycle.schema.json",
    "schemas/work-item-lifecycle.yaml": "policies/work-item-lifecycle.yaml",
}


def snapshot_sources() -> dict[str, str]:
    """Return the exact generated snapshot-to-runtime resource mapping."""

    return dict(_SNAPSHOTS)


@dataclass(frozen=True)
class GeneratedBundle:
    """In-memory candidate output; no target project files have been written."""

    project_uid: str
    project_slug: str
    project_design_revision: int
    controller_revision: int
    files: Mapping[str, bytes]
    controller_manifest: Mapping[str, Any]
    controller_manifest_hash: str

    def file_hashes(self) -> dict[str, str]:
        return {
            path: hashlib.sha256(payload).hexdigest()
            for path, payload in sorted(self.files.items())
        }


class ProjectGenerator:
    """Turn a frozen design and Meta Skill asset into one managed Controller."""

    def generate(
        self,
        frozen_design: Mapping[str, Any],
        *,
        controller_template: Path,
        generated_at: str,
    ) -> GeneratedBundle:
        """Build deterministic bytes without mutating the target project."""

        design = copy.deepcopy(dict(frozen_design))
        self._validate_design(design)
        project_uid = cast(str, design["project_uid"])
        project_slug = cast(str, design["project_slug"])
        project_revision = cast(int, design["project_design_revision"])
        controller_revision = cast(int, design.get("controller_revision", 1))
        controller_path = f"skills/{project_slug}-controller/SKILL.md"
        controller_name = f"{project_slug}-controller"
        adapters = self._normalize_adapters(cast(list[Any], design["framework_adapters"]))

        modules = cast(list[dict[str, Any]], design["modules"])
        module_refs: list[dict[str, Any]] = []
        files: dict[str, bytes] = {}
        for module in modules:
            module_id = cast(str, module["module_id"])
            path = f"modules/{module_id}/module_design.yaml"
            module_refs.append(
                {
                    "module_id": module_id,
                    "module_uid": module["module_uid"],
                    "path": path,
                    "dependencies": copy.deepcopy(module.get("dependencies", [])),
                }
            )
            files[path] = self._yaml_bytes(module)

        domain_designs = cast(dict[str, Any], design.pop("domain_designs", {}))
        for path, value in sorted(domain_designs.items()):
            if path not in _DOMAIN_FILES or not isinstance(value, dict):
                raise SupervisedError(
                    "domain_design_invalid",
                    "Domain designs must use a declared root filename and mapping value.",
                )
            files[path] = self._yaml_bytes(cast(dict[str, Any], value))

        design["modules"] = module_refs
        design["controller"] = {
            "skill_name": controller_name,
            "path": controller_path,
            "controller_revision": controller_revision,
        }
        design.pop("controller_revision", None)
        files["project_design.yaml"] = self._yaml_bytes(design)

        substitutions = {
            "project_slug": project_slug,
            "project_id": cast(str, design["project_id"]),
            "project_uid": project_uid,
            "controller_revision": str(controller_revision),
        }
        files[controller_path] = self._render_controller(controller_template, substitutions)
        for target, source in _SNAPSHOTS.items():
            files[target] = (resource_root() / source).read_bytes().replace(b"\r\n", b"\n")

        contracts = adapter_contracts()
        for declaration in adapters:
            contract = contracts[cast(str, declaration["adapter_id"])]
            for asset in contract.install_assets:
                if asset.project_source in files:
                    raise SupervisedError(
                        "adapter_asset_conflict",
                        "Two generated resources declare the same adapter source path.",
                        details={"path": asset.project_source},
                    )
                package_path = resource_root() / asset.package_source
                try:
                    files[asset.project_source] = package_path.read_bytes().replace(
                        b"\r\n", b"\n"
                    )
                except OSError as exc:
                    raise SupervisedError(
                        "adapter_asset_missing",
                        "A packaged adapter source is missing.",
                        details={"path": asset.package_source},
                    ) from exc

        managed_files = [
            {
                "path": path,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "ownership": "generator",
                "category": self._category(path, controller_path),
            }
            for path, payload in sorted(files.items())
        ]
        guard_registry = load_yaml("policies/guard-registry.yaml")
        manifest: dict[str, Any] = {
            "schema_version": "0.1.0",
            "project_uid": project_uid,
            "project_slug": project_slug,
            "project_design_revision": project_revision,
            "controller_revision": controller_revision,
            "controller_skill": {"name": controller_name, "path": controller_path},
            "versions": {
                "generator": "0.1.0",
                "controller_spec": "0.1.0",
                "runtime": __version__,
                "schema": "0.1.0",
                "guard_registry": guard_registry["catalog_version"],
                "adapter": "0.1.0",
            },
            "managed_files": managed_files,
            "adapters": adapters,
            "generated_at": generated_at,
        }
        try:
            validate_instance(manifest, "schemas/controller-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "controller_manifest_invalid",
                "Generated Controller manifest failed its formal schema.",
            ) from exc
        manifest_bytes = self._json_bytes(manifest)
        files["controller_manifest.json"] = manifest_bytes
        return GeneratedBundle(
            project_uid=project_uid,
            project_slug=project_slug,
            project_design_revision=project_revision,
            controller_revision=controller_revision,
            files=files,
            controller_manifest=manifest,
            controller_manifest_hash=hashlib.sha256(manifest_bytes).hexdigest(),
        )

    @classmethod
    def _validate_design(cls, design: Mapping[str, Any]) -> None:
        # B-02: the frozen design must satisfy the formal closed schema first;
        # the hand-written checks below add semantic invariants the schema
        # cannot express (UUID format, slug shape, revision monotonicity).
        try:
            validate_instance(dict(design), "schemas/frozen-design.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "frozen_design_schema_invalid",
                "Frozen design does not satisfy frozen-design.schema.json.",
            ) from exc
        required = {
            "schema_version",
            "project_uid",
            "project_id",
            "project_slug",
            "project_design_revision",
            "root_goal",
            "final_acceptance",
            "modules",
            "framework_adapters",
        }
        missing = sorted(required - set(design))
        if missing:
            raise SupervisedError(
                "frozen_design_invalid",
                "Frozen design is missing required fields.",
                details={"missing": missing},
            )
        if design["schema_version"] != "0.1.0":
            raise SupervisedError(
                "frozen_design_invalid", "Unsupported frozen design schema version."
            )
        cls._validate_uuid(design["project_uid"], "project_uid")
        if not isinstance(design["project_id"], str) or not design["project_id"].strip():
            raise SupervisedError("frozen_design_invalid", "project_id must be non-empty.")
        slug = design["project_slug"]
        if not isinstance(slug, str) or _SLUG.fullmatch(slug) is None:
            raise SupervisedError(
                "frozen_design_invalid", "project_slug is not canonical kebab-case."
            )
        if (
            not isinstance(design["project_design_revision"], int)
            or design["project_design_revision"] < 1
        ):
            raise SupervisedError(
                "frozen_design_invalid", "project_design_revision must be positive."
            )
        if (
            not isinstance(design.get("controller_revision", 1), int)
            or design.get("controller_revision", 1) < 1
        ):
            raise SupervisedError("frozen_design_invalid", "controller_revision must be positive.")
        if not isinstance(design["root_goal"], (str, dict)):
            raise SupervisedError("frozen_design_invalid", "root_goal must be text or a mapping.")
        if not isinstance(design["final_acceptance"], list) or not design["final_acceptance"]:
            raise SupervisedError(
                "frozen_design_invalid", "final_acceptance must be a non-empty array."
            )
        modules = design["modules"]
        if not isinstance(modules, list) or not modules:
            raise SupervisedError("frozen_design_invalid", "At least one Module must be frozen.")
        seen: set[str] = set()
        for raw in modules:
            if not isinstance(raw, dict):
                raise SupervisedError("frozen_design_invalid", "Each Module must be a mapping.")
            module = cast(dict[str, Any], raw)
            for field in ("module_id", "module_uid", "goal", "acceptance_criteria"):
                if field not in module:
                    raise SupervisedError("frozen_design_invalid", f"A Module is missing {field}.")
            module_id = module["module_id"]
            if not isinstance(module_id, str) or _MODULE_ID.fullmatch(module_id) is None:
                raise SupervisedError("frozen_design_invalid", "module_id is invalid.")
            if module_id in seen:
                raise SupervisedError("frozen_design_invalid", "module_id values must be unique.")
            seen.add(module_id)
            cls._validate_uuid(module["module_uid"], "module_uid")
            dependencies = module.get("dependencies", [])
            if not isinstance(dependencies, list) or not all(
                isinstance(item, str) for item in dependencies
            ):
                raise SupervisedError("frozen_design_invalid", "Module dependencies are invalid.")
        if not isinstance(design["framework_adapters"], list):
            raise SupervisedError("frozen_design_invalid", "framework_adapters must be an array.")

    @staticmethod
    def _normalize_adapters(values: list[Any]) -> list[dict[str, Any]]:
        allowed = {"codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"}
        normalized: list[dict[str, Any]] = []
        for raw in values:
            if isinstance(raw, str):
                item = {"adapter_id": raw, "required": True, "required_capabilities": []}
            elif isinstance(raw, dict):
                item = copy.deepcopy(cast(dict[str, Any], raw))
                item.setdefault("required", True)
                item.setdefault("required_capabilities", [])
            else:
                raise SupervisedError(
                    "adapter_declaration_invalid", "Adapter declaration is invalid."
                )
            adapter_id = item.get("adapter_id")
            if adapter_id not in allowed:
                raise SupervisedError(
                    "adapter_declaration_invalid", f"Unknown logical adapter {adapter_id!r}."
                )
            if not isinstance(item["required"], bool) or not isinstance(
                item["required_capabilities"], list
            ):
                raise SupervisedError(
                    "adapter_declaration_invalid", "Adapter requirements are invalid."
                )
            normalized.append(item)
        if len({item["adapter_id"] for item in normalized}) != len(normalized):
            raise SupervisedError(
                "adapter_declaration_invalid", "Adapter declarations must be unique."
            )
        return sorted(normalized, key=lambda item: cast(str, item["adapter_id"]))

    @staticmethod
    def _render_controller(template: Path, substitutions: Mapping[str, str]) -> bytes:
        try:
            text = template.read_text(encoding="utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise SupervisedError(
                "controller_template_missing",
                "The Meta Skill Controller template is missing or unreadable.",
            ) from exc
        for key, value in substitutions.items():
            text = text.replace("{{" + key + "}}", value)
        if re.search(r"{{[a-zA-Z0-9_-]+}}", text):
            raise SupervisedError(
                "controller_template_unresolved",
                "The Controller template has unknown placeholders.",
            )
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            raise SupervisedError(
                "controller_skill_invalid", "Controller SKILL.md lacks frontmatter."
            )
        closing = text.find("\n---\n", 4)
        frontmatter = yaml.safe_load(text[4:closing])
        if not isinstance(frontmatter, dict) or set(frontmatter) != {"name", "description"}:
            raise SupervisedError(
                "controller_skill_invalid",
                "Controller frontmatter must contain only name and description.",
            )
        expected_name = f"{substitutions['project_slug']}-controller"
        if frontmatter["name"] != expected_name or not isinstance(frontmatter["description"], str):
            raise SupervisedError(
                "controller_skill_invalid", "Controller Skill identity is invalid."
            )
        lowered = text.lower()
        required_boundaries = (
            "call the supervised runtime",
            "do not write monitor.yaml",
            "do not append whatwedo.jsonl",
            "do not create module or leaf skills",
        )
        if any(phrase not in lowered for phrase in required_boundaries):
            raise SupervisedError(
                "controller_skill_boundary_invalid",
                "Controller template does not state every frozen runtime and Skill boundary.",
            )
        return (text.rstrip() + "\n").encode("utf-8")

    @staticmethod
    def _category(path: str, controller_path: str) -> str:
        if path == controller_path:
            return "controller_skill"
        if path.startswith("schemas/"):
            return "policy_snapshot"
        if path.startswith("modules/") or path.endswith("_design.yaml"):
            return "frozen_design"
        if path == "project_design.yaml":
            return "frozen_design"
        return "managed_control"

    @staticmethod
    def _yaml_bytes(value: Mapping[str, Any]) -> bytes:
        rendered = yaml.safe_dump(
            copy.deepcopy(dict(value)),
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=True,
        )
        return rendered.replace("\r\n", "\n").encode("utf-8")

    @staticmethod
    def _json_bytes(value: Mapping[str, Any]) -> bytes:
        rendered = json.dumps(
            dict(value), ensure_ascii=False, indent=2, sort_keys=True, separators=(",", ": ")
        )
        return (rendered + "\n").encode("utf-8")

    @staticmethod
    def _validate_uuid(value: object, field: str) -> None:
        try:
            parsed = uuid.UUID(cast(str, value))
        except (TypeError, ValueError) as exc:
            raise SupervisedError("frozen_design_invalid", f"{field} must be a UUID.") from exc
        if str(parsed) != value:
            raise SupervisedError("frozen_design_invalid", f"{field} must use canonical UUID text.")
