"""Stable runtime errors exposed to CLI, hooks, and adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class SupervisedError(RuntimeError):
    """A fail-closed error with a stable machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        recovery_command: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.recovery_command = recovery_command
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        """Return the public error protocol representation."""

        return {
            "status": "error",
            "error_code": self.code,
            "message": str(self),
            "recovery_command": self.recovery_command,
            "details": self.details,
        }
