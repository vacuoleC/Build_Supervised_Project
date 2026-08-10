"""Git operations that never use broad staging patterns."""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes
from supervised_project.transactions.wal import atomic_write_bytes


class GitRepository:
    """Run exact-path Git checks and commits under one project root."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        if not self.project_root.is_dir():
            raise SupervisedError("project_root_missing", "The project root does not exist.")

    def is_repository(self) -> bool:
        result = self._run("rev-parse", "--is-inside-work-tree", check=False)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def initialize(self, *, approved: bool) -> None:
        """Initialize Git only under an explicit approval gate."""

        if self.is_repository():
            return
        if not approved:
            raise SupervisedError(
                "git_init_approval_required",
                "Creating a Git repository requires explicit approval.",
            )
        self._run("init")

    def top_level(self) -> Path:
        if not self.is_repository():
            raise SupervisedError("git_repository_missing", "The project is not inside Git.")
        return Path(self._run("rev-parse", "--show-toplevel").stdout.strip()).resolve()

    def ensure_candidate_excluded(self) -> None:
        """Add the frozen local-only candidate exclusion without touching .gitignore."""

        top = self.top_level()
        path = top / ".git" / "info" / "exclude"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        lines = text.replace("\r\n", "\n").splitlines()
        project_prefix = self.project_root.relative_to(top).as_posix()
        exclusion = (
            "/.supervised-candidates/"
            if project_prefix == "."
            else f"/{project_prefix}/.supervised-candidates/"
        )
        if exclusion not in lines:
            lines.append(exclusion)
            payload = "\n".join(lines).lstrip("\n") + "\n"
            atomic_write_bytes(path, payload.encode("utf-8"))

    def assert_clean(self) -> None:
        """Reject tracked, untracked, or staged user changes outside the excluded candidate area."""

        if not self.is_repository():
            return
        output = self._run("status", "--porcelain=v1", "--untracked-files=all", "--", ".").stdout
        if output.strip():
            raise SupervisedError(
                "dirty_worktree",
                "Materialization requires a clean worktree and index.",
                details={"status": output.splitlines()},
            )

    def commit_exact(
        self,
        paths: Iterable[str],
        *,
        message: str,
        record_id: str,
        expected_hashes: Mapping[str, str],
    ) -> str:
        """Stage only declared POSIX paths and commit with a ledger trailer."""

        normalized = tuple(sorted({self._validate_relative(path) for path in paths}))
        repository_paths = tuple(self._repository_path(path) for path in normalized)
        if not normalized:
            raise SupervisedError("git_path_set_empty", "No exact paths were supplied for commit.")
        existing = self.find_record_commit(record_id, expected_hashes=expected_hashes)
        if existing is not None:
            return existing
        for path in normalized:
            target = (self.project_root / Path(path)).resolve()
            if not target.is_relative_to(self.project_root) or not target.exists():
                raise SupervisedError(
                    "git_path_invalid", f"Declared commit path is missing or escapes: {path}."
                )
        normalized_expected = {self._validate_relative(path) for path in expected_hashes}
        if set(normalized) != normalized_expected:
            raise SupervisedError(
                "git_expected_hash_scope_mismatch",
                "Expected file hashes must cover exactly the approved commit path set.",
                details={
                    "approved_paths": normalized,
                    "hash_paths": sorted(normalized_expected),
                },
            )
        self._run("add", "--", *normalized)
        staged = tuple(
            line
            for line in self._run("diff", "--cached", "--name-only", "-z").stdout.split("\0")
            if line
        )
        if set(staged) != set(repository_paths):
            raise SupervisedError(
                "git_staging_scope_mismatch",
                "The staged path set differs from the approved exact operation set.",
                details={"expected": repository_paths, "actual": staged},
            )
        trailer = f"Supervised-Record: {record_id}"
        self._run(
            "-c",
            "user.name=supervised-runtime",
            "-c",
            "user.email=supervised-runtime@localhost",
            "commit",
            "-m",
            message,
            "-m",
            trailer,
        )
        commit_hash = cast(str, self._run("rev-parse", "HEAD").stdout).strip()
        self._verify_commit_files(commit_hash, expected_hashes)
        return commit_hash

    def find_record_commit(
        self,
        record_id: str,
        *,
        expected_hashes: Mapping[str, str],
    ) -> str | None:
        """Return an already-created exact initialization commit for idempotent recovery."""

        if not self.is_repository() or not self._has_head():
            return None
        result = self._run(
            "log",
            "--all",
            "--format=%H",
            "--fixed-strings",
            f"--grep=Supervised-Record: {record_id}",
            "-n",
            "2",
            check=False,
        )
        commits = [line for line in cast(str, result.stdout).splitlines() if line]
        if len(commits) > 1:
            raise SupervisedError(
                "git_record_binding_ambiguous",
                "More than one commit carries the same Supervised-Record trailer.",
            )
        if not commits:
            return None
        self._verify_commit_files(commits[0], expected_hashes)
        return commits[0]

    @staticmethod
    def finalization_plan_hash(
        paths: Iterable[str], *, message: str, record_id: str, expected_hashes: Mapping[str, str]
    ) -> str:
        value: dict[str, Any] = {
            "paths": sorted(set(paths)),
            "message": message,
            "record_id": record_id,
            "expected_hashes": dict(sorted(expected_hashes.items())),
        }
        return hashlib.sha256(canonical_bytes(value)).hexdigest()

    def _verify_commit_files(self, commit_hash: str, expected_hashes: Mapping[str, str]) -> None:
        expected_repository_paths = {
            self._repository_path(self._validate_relative(path)) for path in expected_hashes
        }
        changed = self._run(
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-only",
            "--no-renames",
            "-r",
            "-z",
            commit_hash,
        ).stdout
        actual_repository_paths = {path for path in cast(str, changed).split("\0") if path}
        if actual_repository_paths != expected_repository_paths:
            raise SupervisedError(
                "git_commit_scope_mismatch",
                f"Commit {commit_hash} contains paths outside its exact approved set.",
                details={
                    "expected": sorted(expected_repository_paths),
                    "actual": sorted(actual_repository_paths),
                },
            )
        for path, expected in expected_hashes.items():
            normalized = self._validate_relative(path)
            repository_path = self._repository_path(normalized)
            result = self._run("show", f"{commit_hash}:{repository_path}", check=False, text=False)
            if result.returncode != 0:
                raise SupervisedError(
                    "git_commit_content_mismatch",
                    f"Commit {commit_hash} does not contain {normalized}.",
                )
            actual = hashlib.sha256(result.stdout).hexdigest()
            if actual != expected:
                raise SupervisedError(
                    "git_commit_content_mismatch",
                    f"Commit {commit_hash} contains unexpected bytes for {normalized}.",
                )

    def _has_head(self) -> bool:
        return self._run("rev-parse", "--verify", "HEAD", check=False).returncode == 0

    @staticmethod
    def _validate_relative(path: str) -> str:
        posix = PurePosixPath(path)
        if (
            not path
            or "\\" in path
            or posix.is_absolute()
            or ".." in posix.parts
            or path != posix.as_posix()
        ):
            raise SupervisedError(
                "git_path_invalid", "Git operation paths must be normalized POSIX relatives."
            )
        return path

    def _repository_path(self, project_relative: str) -> str:
        top = self.top_level()
        prefix = self.project_root.relative_to(top)
        return (PurePosixPath(prefix.as_posix()) / project_relative).as_posix()

    def _run(
        self,
        *args: str,
        check: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess[Any]:
        env = os.environ.copy()
        env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
        try:
            result = subprocess.run(
                ["git", "-C", str(self.project_root), *args],
                check=False,
                capture_output=True,
                text=text,
                env=env,
            )
        except OSError as exc:
            raise SupervisedError("git_unavailable", "Git could not be executed.") from exc
        if check and result.returncode != 0:
            stderr = (
                result.stderr.strip() if text else result.stderr.decode(errors="replace").strip()
            )
            raise SupervisedError(
                "git_command_failed",
                "An exact Git operation failed.",
                details={"args": list(args), "stderr": stderr, "exit_code": result.returncode},
            )
        return result
