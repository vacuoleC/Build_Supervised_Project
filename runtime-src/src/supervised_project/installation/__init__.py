"""Framework-neutral local adapter installation orchestration."""

from supervised_project.installation.core import (
    AdapterPlanner,
    InstallationManager,
    InstallationPlan,
    InstallOperation,
)

__all__ = ["AdapterPlanner", "InstallOperation", "InstallationManager", "InstallationPlan"]
