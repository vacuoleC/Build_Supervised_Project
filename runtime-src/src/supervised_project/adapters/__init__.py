"""Five host adapters with formal capability probes and guarded hook recovery."""

from supervised_project.adapters.catalog import (
    CAPABILITY_KEYS,
    AdapterAsset,
    AdapterContract,
    adapter_contract,
    adapter_contracts,
)
from supervised_project.adapters.hooks import HookProcessor
from supervised_project.adapters.planners import BuiltinAdapterPlanner, builtin_planners
from supervised_project.adapters.probe import AdapterProbeManager, ProbeObservation

__all__ = [
    "CAPABILITY_KEYS",
    "AdapterAsset",
    "AdapterContract",
    "AdapterProbeManager",
    "BuiltinAdapterPlanner",
    "HookProcessor",
    "ProbeObservation",
    "adapter_contract",
    "adapter_contracts",
    "builtin_planners",
]
