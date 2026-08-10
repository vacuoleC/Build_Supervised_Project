from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from supervised_project.errors import SupervisedError
from supervised_project.gitops import GitRepository


def test_git_initialization_exclusion_exact_commit_and_idempotency(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    repository = GitRepository(root)
    assert repository.is_repository() is False
    with pytest.raises(SupervisedError) as approval:
        repository.initialize(approved=False)
    assert approval.value.code == "git_init_approval_required"

    repository.initialize(approved=True)
    repository.initialize(approved=False)
    assert repository.top_level() == root.resolve()
    repository.ensure_candidate_excluded()
    repository.ensure_candidate_excluded()
    exclusion = (root / ".git/info/exclude").read_text(encoding="utf-8")
    assert exclusion.count("/.supervised-candidates/") == 1
    repository.assert_clean()

    payload = b"managed\n"
    (root / "managed.txt").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    record_id = "11111111-1111-4111-8111-111111111111"
    commit_hash = repository.commit_exact(
        ["managed.txt"],
        message="Managed commit",
        record_id=record_id,
        expected_hashes={"managed.txt": digest},
    )
    assert len(commit_hash) == 40
    assert (
        repository.commit_exact(
            ["managed.txt"],
            message="Managed commit",
            record_id=record_id,
            expected_hashes={"managed.txt": digest},
        )
        == commit_hash
    )
    assert (
        repository.find_record_commit(record_id, expected_hashes={"managed.txt": digest})
        == commit_hash
    )
    assert (
        repository.find_record_commit("22222222-2222-4222-8222-222222222222", expected_hashes={})
        is None
    )
    assert (
        len(
            repository.finalization_plan_hash(
                ["managed.txt"],
                message="Managed commit",
                record_id=record_id,
                expected_hashes={"managed.txt": digest},
            )
        )
        == 64
    )


def test_git_dirty_and_path_guards(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    repository = GitRepository(root)
    repository.initialize(approved=True)
    (root / "user.txt").write_text("dirty", encoding="utf-8")
    with pytest.raises(SupervisedError) as dirty:
        repository.assert_clean()
    assert dirty.value.code == "dirty_worktree"

    with pytest.raises(SupervisedError) as empty:
        repository.commit_exact([], message="none", record_id="1", expected_hashes={})
    assert empty.value.code == "git_path_set_empty"
    for path in ("../escape", "/absolute", "bad\\path"):
        with pytest.raises(SupervisedError) as invalid:
            repository.commit_exact([path], message="bad", record_id="1", expected_hashes={})
        assert invalid.value.code == "git_path_invalid"

    (root / "user.txt").unlink()
    with pytest.raises(SupervisedError) as missing:
        repository.commit_exact(
            ["missing.txt"], message="missing", record_id="1", expected_hashes={}
        )
    assert missing.value.code == "git_path_invalid"

    (root / "managed.txt").write_text("managed", encoding="utf-8")
    with pytest.raises(SupervisedError) as hash_scope:
        repository.commit_exact(["managed.txt"], message="scope", record_id="1", expected_hashes={})
    assert hash_scope.value.code == "git_expected_hash_scope_mismatch"


def test_git_subproject_paths_are_verified_from_repository_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    project = root / "projects/one"
    project.mkdir(parents=True)
    GitRepository(root).initialize(approved=True)
    repository = GitRepository(project)
    repository.ensure_candidate_excluded()
    assert "/projects/one/.supervised-candidates/" in (root / ".git/info/exclude").read_text(
        encoding="utf-8"
    )
    payload = b"subproject\n"
    (project / "file.txt").write_bytes(payload)
    commit = repository.commit_exact(
        ["file.txt"],
        message="Subproject",
        record_id="33333333-3333-4333-8333-333333333333",
        expected_hashes={"file.txt": hashlib.sha256(payload).hexdigest()},
    )
    assert len(commit) == 40


def test_existing_record_commit_must_have_exact_path_scope(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    repository = GitRepository(root)
    repository.initialize(approved=True)
    (root / "managed.txt").write_text("managed\n", encoding="utf-8")
    (root / "extra.txt").write_text("extra\n", encoding="utf-8")
    record_id = "44444444-4444-4444-8444-444444444444"
    subprocess.run(
        ["git", "-C", str(root), "add", "--", "managed.txt", "extra.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@localhost",
            "commit",
            "-m",
            "forged",
            "-m",
            f"Supervised-Record: {record_id}",
        ],
        check=True,
        capture_output=True,
    )
    digest = hashlib.sha256((root / "managed.txt").read_bytes()).hexdigest()

    with pytest.raises(SupervisedError) as scope:
        repository.find_record_commit(record_id, expected_hashes={"managed.txt": digest})
    assert scope.value.code == "git_commit_scope_mismatch"


def test_git_unavailable_and_failed_command_are_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    repository = GitRepository(root)

    def unavailable(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        raise OSError("missing")

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(SupervisedError) as missing:
        repository.is_repository()
    assert missing.value.code == "git_unavailable"

    def failed(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        return subprocess.CompletedProcess([], 1, "", "failure")

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SupervisedError) as command:
        repository.initialize(approved=True)
    assert command.value.code == "git_command_failed"
