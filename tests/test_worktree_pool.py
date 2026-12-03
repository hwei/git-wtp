"""Integration tests for git-wtp using real temporary Git repositories and worktrees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from git_wtp.cli import main as cli_main
from git_wtp.errors import (
    EXIT_ARG_ERROR,
    EXIT_GIT_ENV_ERROR,
    EXIT_NO_AVAILABLE_WORKTREE,
    EXIT_SAFETY_ERROR,
    EXIT_SUCCESS,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(base_dir: Path, name: str = "main repo") -> Path:
    repo = base_dir / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / ".gitignore").write_text("Library/\n*.cache\n", encoding="utf-8")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _add_worktree(repo: Path, wt_dir: Path, branch: str) -> Path:
    _git(repo, "worktree", "add", "-b", branch, str(wt_dir), "main")
    return wt_dir


def _run_cli(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "git_wtp.cli", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_legacy_registration_migration_and_manual_worktree_add(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "branch", "idle/wt-00")
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "wt.idleBranch", "idle/wt-00")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", "--worktree", "wt.acquiredBase", base)

    copied = _add_worktree(repo, tmp_path / "copied", "copied")
    code, _, error = _run_cli(repo, "release")
    assert code == EXIT_SAFETY_ERROR
    assert "Duplicate registration" in error
    assert _git(repo, "config", "--worktree", "--get", "wt.idleBranch") == "idle/wt-00"

    _git(copied, "config", "--worktree", "--unset-all", "wt.idleBranch")
    assert _run_cli(repo, "register", "wt-00")[0] == EXIT_SUCCESS
    metadata = Path(_git(repo, "rev-parse", "--absolute-git-dir")) / "wt-pool.config"
    assert _git(repo, "config", "--file", str(metadata), "--get", "wt.acquiredBase") == base
    assert "wt.idlebranch" not in _git(repo, "config", "--worktree", "--name-only", "--list")

    manual = _add_worktree(repo, tmp_path / "manual", "manual")
    code, listed, error = _run_cli(manual, "list", "--json")
    assert code == EXIT_SUCCESS, error
    assert [(row["id"], row["status"]) for row in json.loads(listed)["worktrees"]] == [
        ("wt-00", "BUSY"), (None, "UNMANAGED"), (None, "UNMANAGED")
    ]
    assert _run_cli(repo, "release")[0] == EXIT_SUCCESS


def test_register_list_acquire_release_and_closest_strategy(tmp_path: Path) -> None:
    # Include spaces and Unicode in paths
    root = tmp_path / "工作区 space"
    main_wt = _init_repo(root, "main tree")
    wt1 = _add_worktree(main_wt, root / "wt 01", "slot-1")
    wt2 = _add_worktree(main_wt, root / "wt-02", "slot-2")
    unmanaged = _add_worktree(main_wt, root / "unmanaged", "other")

    # Add 3 commits on main, and advance wt1 closer to main than main_wt
    for i in range(3):
        (main_wt / f"f{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        _git(main_wt, "add", f"f{i}.txt")
        _git(main_wt, "commit", "-m", f"c{i}")

    # main_wt is on main (distance 0 to main); wt1 is 3 commits behind main;
    # wt2 is at initial commit (3 commits behind main).
    # Switch main_wt back to a branch at initial commit? Let's make wt1 at main and main_wt older:
    _git(wt1, "merge", "--ff-only", "main")
    # Create an older commit on main_wt's branch so main_wt is 1 commit away from main,
    # while wt1 is 0 commits away from main.
    _git(main_wt, "checkout", "-b", "old-slot", "HEAD~2")

    # Register main_wt as wt-00, wt1 as wt-01, wt2 as wt-02 (leave unmanaged unregistered)
    rc, _, err = _run_cli(main_wt, "register", "wt-00")
    assert rc == EXIT_SUCCESS, err
    # Idempotent re-register
    rc, _, err = _run_cli(main_wt, "register", "wt-00")
    assert rc == EXIT_SUCCESS, err
    # Different ID rejected
    rc, _, _ = _run_cli(main_wt, "register", "wt-99")
    assert rc == EXIT_SAFETY_ERROR

    rc, _, err = _run_cli(wt1, "register", "wt-01")
    assert rc == EXIT_SUCCESS, err
    rc, _, err = _run_cli(wt2, "register", "wt-02")
    assert rc == EXIT_SUCCESS, err

    # Duplicate ID on another worktree rejected
    rc, _, _ = _run_cli(unmanaged, "register", "wt-01")
    assert rc == EXIT_SAFETY_ERROR

    # Switch each to its idle branch -> IDLE
    _git(main_wt, "switch", "idle/wt-00")
    _git(wt1, "switch", "idle/wt-01")
    _git(wt2, "switch", "idle/wt-02")

    # Query from unmanaged worktree returns the exact same pool sorted by ID with unmanaged last
    rc, out, err = _run_cli(unmanaged, "list", "--json")
    assert rc == EXIT_SUCCESS, err
    data = json.loads(out)
    ids = [w["id"] for w in data["worktrees"]]
    assert ids == ["wt-00", "wt-01", "wt-02", None]
    assert [w["status"] for w in data["worktrees"]] == ["IDLE", "IDLE", "IDLE", "UNMANAGED"]

    # Acquire with default closest strategy: wt-01 is at main (distance 0),
    # whereas wt-00 is 2 commits behind main and wt-02 is 3 commits behind.
    rc, out, err = _run_cli(main_wt, "acquire", "feat/closest-test", "main", "--json")
    assert rc == EXIT_SUCCESS, err
    acq = json.loads(out)
    assert acq["id"] == "wt-01"
    assert acq["commitDistance"] == 0
    assert acq["branch"] == "feat/closest-test"
    assert _git(wt1, "branch", "--show-current") == "feat/closest-test"

    # Make a commit on feat/closest-test and release wt-01 from main_wt using --id
    (wt1 / "work.txt").write_text("done\n", encoding="utf-8")
    _git(wt1, "add", "work.txt")
    _git(wt1, "commit", "-m", "work")

    rc, _, err = _run_cli(main_wt, "release", "--id", "wt-01")
    assert rc == EXIT_SUCCESS, err
    assert _git(wt1, "branch", "--show-current") == "idle/wt-01"

    # Task branch and its commit are preserved
    assert _git(wt1, "rev-parse", "--verify", "feat/closest-test")

    # Idempotent release
    rc, _, err = _run_cli(wt1, "release")
    assert rc == EXIT_SUCCESS, err


def test_dirty_states_and_ignored_cache_protection(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo")
    wt1 = _add_worktree(repo, tmp_path / "wt1", "t1")

    _run_cli(repo, "register", "wt-00")
    _run_cli(wt1, "register", "wt-01")
    _git(repo, "switch", "idle/wt-00")
    _git(wt1, "switch", "idle/wt-01")

    # Ignored Library/ cache does NOT make worktree DIRTY and survives acquire/release
    lib_dir = repo / "Library"
    lib_dir.mkdir()
    cache_file = lib_dir / "shader.bin"
    cache_file.write_text("cached-data", encoding="utf-8")

    rc, out, _ = _run_cli(repo, "list", "--json")
    assert rc == EXIT_SUCCESS
    assert json.loads(out)["worktrees"][0]["status"] == "IDLE"

    # Acquire wt-00 explicitly, verify Library cache preserved
    rc, _, err = _run_cli(repo, "acquire", "feat/task-a", "main", "--id", "wt-00")
    assert rc == EXIT_SUCCESS, err
    assert cache_file.read_text(encoding="utf-8") == "cached-data"

    # Non-ignored untracked file blocks release while BUSY
    untracked = repo / "scratch.txt"
    untracked.write_text("untracked", encoding="utf-8")
    rc, _, _ = _run_cli(repo, "release")
    assert rc == EXIT_SAFETY_ERROR
    untracked.unlink()

    # Staged modification blocks release while BUSY
    (repo / "README.md").write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    rc, _, _ = _run_cli(repo, "release")
    assert rc == EXIT_SAFETY_ERROR
    _git(repo, "reset", "HEAD", "--", "README.md")
    _git(repo, "checkout", "--", "README.md")

    # Clean release succeeds and preserves Library/
    rc, _, err = _run_cli(repo, "release")
    assert rc == EXIT_SUCCESS, err
    assert cache_file.read_text(encoding="utf-8") == "cached-data"

    # Tracked modification on idle branch marks DIRTY and blocks acquire
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    rc, out, _ = _run_cli(repo, "list", "--json")
    assert json.loads(out)["worktrees"][0]["status"] == "DIRTY"
    rc, _, _ = _run_cli(repo, "acquire", "feat/should-fail", "main", "--id", "wt-00")
    assert rc == EXIT_SAFETY_ERROR


def test_blocked_states_and_invalid_acquire_args(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo")
    wt1 = _add_worktree(repo, tmp_path / "wt1", "t1")
    _run_cli(repo, "register", "wt-00")
    _run_cli(wt1, "register", "wt-01")

    # Detached HEAD -> BLOCKED
    _git(wt1, "checkout", "--detach")
    rc, out, _ = _run_cli(repo, "list", "--json")
    assert rc == EXIT_SUCCESS
    statuses = {w["id"]: w["status"] for w in json.loads(out)["worktrees"]}
    assert statuses["wt-01"] == "BLOCKED"

    # Wrong idle branch -> BLOCKED
    _git(wt1, "switch", "idle/wt-00")
    rc, out, _ = _run_cli(repo, "list", "--json")
    statuses = {w["id"]: w["status"] for w in json.loads(out)["worktrees"]}
    assert statuses["wt-01"] == "BLOCKED"

    # In-progress merge -> BLOCKED
    _git(wt1, "switch", "t1")
    git_dir = Path(_git(wt1, "rev-parse", "--path-format=absolute", "--git-dir"))
    (git_dir / "MERGE_HEAD").write_text(_git(wt1, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    rc, out, _ = _run_cli(repo, "list", "--json")
    statuses = {w["id"]: w["status"] for w in json.loads(out)["worktrees"]}
    assert statuses["wt-01"] == "BLOCKED"
    (git_dir / "MERGE_HEAD").unlink()

    # Nonexistent base or already existing branch -> non-destructive failure
    _git(repo, "switch", "idle/wt-00")
    rc, _, _ = _run_cli(repo, "acquire", "feat/bad-base", "nonexistent-ref")
    assert rc == EXIT_ARG_ERROR
    rc, _, _ = _run_cli(repo, "acquire", "main", "main")
    assert rc == EXIT_ARG_ERROR
    rc, _, _ = _run_cli(repo, "acquire", "idle/custom", "main")
    assert rc == EXIT_ARG_ERROR


def test_concurrent_acquire_only_one_wins(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo")
    _run_cli(repo, "register", "wt-00")
    _git(repo, "switch", "idle/wt-00")

    def worker(idx: int) -> int:
        rc, _, _ = _run_cli(repo, "acquire", f"feat/race-{idx}", "main")
        return rc

    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(worker, [1, 2]))

    assert sorted(results) == [EXIT_SUCCESS, EXIT_NO_AVAILABLE_WORKTREE]


def test_incompatible_core_worktree_rejected(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo")
    _git(repo, "config", "--local", "core.worktree", str(repo))
    rc, _, err = _run_cli(repo, "register", "wt-00")
    assert rc == EXIT_GIT_ENV_ERROR
    assert "core.worktree" in err


def test_acquire_dry_run_previews_without_mutating_state(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo")
    wt1 = _add_worktree(repo, tmp_path / "wt1", "slot-1")

    (repo / "new.txt").write_text("ahead\n", encoding="utf-8")
    _git(repo, "add", "new.txt")
    _git(repo, "commit", "-m", "advance main")

    # wt1 is at main (distance 0), repo is moved back 1 commit (distance 1)
    _git(wt1, "merge", "--ff-only", "main")
    _git(repo, "checkout", "-b", "old-slot", "HEAD~1")

    assert _run_cli(repo, "register", "wt-00")[0] == EXIT_SUCCESS
    assert _run_cli(wt1, "register", "wt-01")[0] == EXIT_SUCCESS
    _git(repo, "switch", "idle/wt-00")
    _git(wt1, "switch", "idle/wt-01")

    # Dry run with JSON picks wt-01 (closest) without creating branch or switching
    rc, out, err = _run_cli(repo, "acquire", "feat/preview", "main", "--dry-run", "--json")
    assert rc == EXIT_SUCCESS, err
    data = json.loads(out)
    assert data["id"] == "wt-01"
    assert data["branch"] == "feat/preview"
    assert data["commitDistance"] == 0
    assert data["dryRun"] is True
    assert _git(wt1, "branch", "--show-current") == "idle/wt-01"
    assert _git(repo, "branch", "--list", "feat/preview") == ""

    # Dry run plain text output includes [dry-run] prefix and still leaves state untouched
    rc, out, err = _run_cli(repo, "acquire", "feat/preview", "main", "--dry-run")
    assert rc == EXIT_SUCCESS, err
    assert out.startswith("[dry-run] wt-01  feat/preview  ")
    assert _git(repo, "branch", "--list", "feat/preview") == ""

    # Dry run with explicit --id
    rc, out, err = _run_cli(
        repo, "acquire", "feat/preview", "main", "--id", "wt-00", "--dry-run", "--json"
    )
    assert rc == EXIT_SUCCESS, err
    assert json.loads(out)["id"] == "wt-00"
    assert _git(repo, "branch", "--show-current") == "idle/wt-00"

    # Validation still fails under --dry-run
    rc, _, _ = _run_cli(repo, "acquire", "main", "main", "--dry-run")
    assert rc == EXIT_ARG_ERROR


@pytest.mark.parametrize("base", ["HEAD", "HEAD~1", "@{-1}"])
def test_acquire_resolves_revision_in_calling_worktree(tmp_path: Path, base: str) -> None:
    repo = _init_repo(tmp_path)
    wt1 = _add_worktree(repo, tmp_path / "wt-01", "slot-1")
    _git(repo, "commit", "--allow-empty", "-m", "advance caller")
    _git(repo, "commit", "--allow-empty", "-m", "advance caller again")
    _git(repo, "switch", "-c", "caller")
    assert _run_cli(wt1, "register", "wt-01")[0] == EXIT_SUCCESS
    _git(wt1, "switch", "idle/wt-01")

    expected = _git(repo, "rev-parse", base)
    assert expected != _git(wt1, "rev-parse", "HEAD")
    rc, out, err = _run_cli(repo, "acquire", "fix/caller-base", base, "--id", "wt-01", "--json")
    assert rc == EXIT_SUCCESS, err
    assert json.loads(out)["base"] == base
    assert _git(wt1, "branch", "--show-current") == "fix/caller-base"
    assert _git(wt1, "rev-parse", "HEAD") == expected


@pytest.mark.parametrize("auto_setup_merge, upstream", [("true", "origin/main"), ("false", "")])
def test_acquire_preserves_named_remote_tracking(
    tmp_path: Path, auto_setup_merge: str, upstream: str
) -> None:
    repo = _init_repo(tmp_path)
    wt1 = _add_worktree(repo, tmp_path / "wt-01", "slot-1")
    _git(repo, "commit", "--allow-empty", "-m", "advance remote base")
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "config", "branch.autoSetupMerge", auto_setup_merge)
    assert _run_cli(wt1, "register", "wt-01")[0] == EXIT_SUCCESS
    _git(wt1, "switch", "idle/wt-01")

    rc, _, err = _run_cli(repo, "acquire", "fix/remote-base", "origin/main", "--id", "wt-01")
    assert rc == EXIT_SUCCESS, err
    assert _git(wt1, "rev-parse", "HEAD") == _git(repo, "rev-parse", "origin/main")
    actual_upstream = _git(repo, "for-each-ref", "--format=%(upstream:short)", "refs/heads/fix/remote-base")
    assert actual_upstream == upstream


def test_release_repoints_idle_branch_without_tracking(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt1 = _add_worktree(repo, tmp_path / "wt-01", "slot-1")
    _git(repo, "config", "branch.autoSetupMerge", "always")
    assert _run_cli(wt1, "register", "wt-01")[0] == EXIT_SUCCESS
    _git(wt1, "switch", "idle/wt-01")
    old_idle_sha = _git(wt1, "rev-parse", "idle/wt-01")

    rc, _, err = _run_cli(repo, "acquire", "feat/repoint-test", "main", "--id", "wt-01")
    assert rc == EXIT_SUCCESS, err
    (wt1 / "feature.txt").write_text("new work\n", encoding="utf-8")
    _git(wt1, "add", "feature.txt")
    _git(wt1, "commit", "-m", "feature commit")
    task_sha = _git(wt1, "rev-parse", "feat/repoint-test")
    assert task_sha != old_idle_sha

    rc, _, err = _run_cli(wt1, "release")
    assert rc == EXIT_SUCCESS, err
    assert _git(wt1, "branch", "--show-current") == "idle/wt-01"
    assert _git(wt1, "rev-parse", "idle/wt-01") == task_sha
    assert _git(wt1, "rev-parse", "feat/repoint-test") == task_sha
    idle_upstream = _git(
        repo, "for-each-ref", "--format=%(upstream:short)", "refs/heads/idle/wt-01"
    )
    assert idle_upstream == ""
