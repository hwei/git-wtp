"""Git CLI wrapper and NUL-delimited output parsers."""

from __future__ import annotations

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from git_wtp.errors import GitEnvError

IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "BISECT_START",
)
POOL_CONFIG_FILE = "wt-pool.config"
POOL_IDLE_BRANCH = "wt.idleBranch"
POOL_ACQUIRED_BASE = "wt.acquiredBase"


@dataclass(frozen=True)
class RawWorktree:
    """Raw worktree entry parsed from `git worktree list --porcelain -z`."""

    path: str
    head: Optional[str]
    branch: Optional[str]  # Short branch name (without refs/heads/), None if detached
    detached: bool
    bare: bool
    locked: Optional[str]  # None if unlocked, "" or reason string if locked
    prunable: Optional[str]  # None if not prunable, "" or reason string if prunable


def normalize_path(path: str) -> str:
    """Canonicalize a filesystem path for reliable comparison on Windows."""
    return os.path.normcase(os.path.realpath(path))


def format_path(path: str) -> str:
    """Format a path cleanly with forward slashes."""
    return Path(os.path.realpath(path)).as_posix()


def run_git_bytes(
    args: list[str],
    cwd: Optional[str] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Execute git with an explicit argument list (no shell) and return raw bytes."""
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", cwd])
    cmd.extend(args)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GitEnvError(f"Failed to execute git: {exc}") from exc

    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise GitEnvError(f"Git command failed ({' '.join(cmd)}): {detail}")

    return proc


def run_git_text(
    args: list[str],
    cwd: Optional[str] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute git and decode stdout/stderr as UTF-8."""
    proc = run_git_bytes(args, cwd=cwd, check=check)
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def get_common_dir(cwd: str) -> str:
    """Return the absolute path to the shared Git common directory."""
    proc = run_git_text(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=cwd,
    )
    return format_path(proc.stdout.strip())


def get_toplevel(cwd: str) -> str:
    """Return the absolute path to the current worktree root."""
    proc = run_git_text(
        ["rev-parse", "--path-format=absolute", "--show-toplevel"],
        cwd=cwd,
    )
    return format_path(proc.stdout.strip())


def is_worktree_config_enabled(cwd: str) -> bool:
    """Return True if extensions.worktreeConfig is enabled in local config."""
    proc = run_git_text(
        ["config", "--local", "--bool", "--get", "extensions.worktreeConfig"],
        cwd=cwd,
        check=False,
    )
    if proc.returncode != 0:
        return False
    return proc.stdout.strip().lower() == "true"


def check_and_enable_worktree_config(cwd: str) -> None:
    """Ensure extensions.worktreeConfig is enabled after checking for incompatible settings."""
    if is_worktree_config_enabled(cwd):
        return

    incompatible: list[str] = []
    for key in ("core.worktree", "core.bare"):
        proc = run_git_text(["config", "--local", "--get", key], cwd=cwd, check=False)
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if key == "core.worktree" or (key == "core.bare" and val.lower() == "true"):
                incompatible.append(f"{key}={val}")

    if incompatible:
        raise GitEnvError(
            "Cannot automatically enable extensions.worktreeConfig due to incompatible local "
            f"config ({', '.join(incompatible)}). Please migrate manually before registering."
        )

    run_git_text(["config", "--local", "extensions.worktreeConfig", "true"], cwd=cwd)


def _worktree_git_dir(wt_path: str) -> Path:
    proc = run_git_text(["rev-parse", "--absolute-git-dir"], cwd=wt_path)
    return Path(proc.stdout.rstrip("\r\n"))


def _read_config_file(path: Path, key: str) -> Optional[str]:
    if not path.exists():
        return None
    proc = run_git_text(["config", "--file", str(path), "--get", key], check=False)
    if proc.returncode == 1:
        return None
    if proc.returncode != 0:
        raise GitEnvError(f"Cannot read '{key}' from '{path}': {proc.stderr.strip()}")
    return proc.stdout.strip() or None


def _unset_config_file(path: Path, key: str) -> None:
    proc = run_git_text(["config", "--file", str(path), "--unset-all", key], check=False)
    if proc.returncode not in (0, 5):
        raise GitEnvError(f"Cannot unset '{key}' in '{path}': {proc.stderr.strip()}")


def set_pool_config(wt_path: str, key: str, value: str) -> None:
    path = _worktree_git_dir(wt_path) / POOL_CONFIG_FILE
    run_git_text(["config", "--file", str(path), key, value])


def unset_pool_config(wt_path: str, key: str) -> None:
    path = _worktree_git_dir(wt_path) / POOL_CONFIG_FILE
    if path.exists():
        _unset_config_file(path, key)


def read_pool_registrations(cwd: str, worktrees: list[RawWorktree]) -> dict[str, str]:
    """Read private registrations and fall back to legacy claims."""
    use_legacy_config = is_worktree_config_enabled(cwd)

    def read_entry(raw: RawWorktree) -> tuple[str, Optional[str], Optional[str]]:
        git_dir = _worktree_git_dir(raw.path)
        registered = _read_config_file(git_dir / POOL_CONFIG_FILE, POOL_IDLE_BRANCH)
        legacy = (
            _read_config_file(git_dir / "config.worktree", POOL_IDLE_BRANCH)
            if use_legacy_config
            else None
        )
        return raw.path, registered, legacy

    available = [
        raw for raw in worktrees
        if not raw.bare and raw.prunable is None and Path(raw.path).is_dir()
    ]
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(available)))) as executor:
        entries = list(executor.map(read_entry, available))

    registered_branches = {registered for _, registered, _ in entries if registered}
    registrations = {path: registered for path, registered, _ in entries if registered}
    registrations.update(
        (path, legacy) for path, registered, legacy in entries
        if legacy and not registered and legacy not in registered_branches
    )
    return registrations


def save_pool_registration(wt_path: str, idle_branch: str) -> None:
    """Persist a validated, exclusive registration while holding the pool lock."""
    git_dir = _worktree_git_dir(wt_path)
    target = git_dir / POOL_CONFIG_FILE
    legacy_path = git_dir / "config.worktree"
    registered = _read_config_file(target, POOL_IDLE_BRANCH)
    legacy = _read_config_file(legacy_path, POOL_IDLE_BRANCH)
    if registered != idle_branch:
        if legacy == idle_branch:
            acquired_base = _read_config_file(legacy_path, POOL_ACQUIRED_BASE)
            if acquired_base is not None:
                run_git_text(["config", "--file", str(target), POOL_ACQUIRED_BASE, acquired_base])
        # Publish ownership only after any acquired base is saved.
        run_git_text(["config", "--file", str(target), POOL_IDLE_BRANCH, idle_branch])
    if legacy:
        _unset_config_file(legacy_path, POOL_ACQUIRED_BASE)
        _unset_config_file(legacy_path, POOL_IDLE_BRANCH)


def list_worktrees_raw(cwd: str) -> list[RawWorktree]:
    """Parse `git worktree list --porcelain -z` into RawWorktree records."""
    proc = run_git_bytes(["worktree", "list", "--porcelain", "-z"], cwd=cwd)
    tokens = proc.stdout.split(b"\x00")

    records: list[RawWorktree] = []
    current: dict[str, object] = {}

    def flush() -> None:
        if "path" not in current:
            return
        records.append(
            RawWorktree(
                path=format_path(str(current["path"])),
                head=current.get("head"),  # type: ignore[arg-type]
                branch=current.get("branch"),  # type: ignore[arg-type]
                detached=bool(current.get("detached", False)),
                bare=bool(current.get("bare", False)),
                locked=current.get("locked"),  # type: ignore[arg-type]
                prunable=current.get("prunable"),  # type: ignore[arg-type]
            )
        )
        current.clear()

    for raw_tok in tokens:
        if raw_tok == b"":
            flush()
            continue
        tok = raw_tok.decode("utf-8", errors="replace")
        if tok.startswith("worktree "):
            current["path"] = tok[len("worktree ") :]
        elif tok.startswith("HEAD "):
            current["head"] = tok[len("HEAD ") :]
        elif tok.startswith("branch "):
            ref = tok[len("branch ") :]
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/") :]
            else:
                current["branch"] = ref
        elif tok == "detached":
            current["detached"] = True
        elif tok == "bare":
            current["bare"] = True
        elif tok == "locked":
            current["locked"] = ""
        elif tok.startswith("locked "):
            current["locked"] = tok[len("locked ") :]
        elif tok == "prunable":
            current["prunable"] = ""
        elif tok.startswith("prunable "):
            current["prunable"] = tok[len("prunable ") :]

    flush()
    return records


def is_working_tree_dirty(wt_path: str) -> bool:
    """Return True if worktree has staged, unstaged, or non-ignored untracked changes."""
    proc = run_git_bytes(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=wt_path,
    )
    return len(proc.stdout) > 0


def get_in_progress_ops(wt_path: str) -> list[str]:
    """Detect any in-progress Git operations (merge, rebase, cherry-pick, etc.)."""
    found: list[str] = []
    for marker in IN_PROGRESS_MARKERS:
        proc = run_git_text(
            ["rev-parse", "--path-format=absolute", "--git-path", marker],
            cwd=wt_path,
        )
        marker_path = proc.stdout.strip()
        if marker_path and os.path.exists(marker_path):
            found.append(marker)
    return found


def rev_parse_commit(cwd: str, ref: str) -> Optional[str]:
    """Resolve `ref` to a commit SHA, or return None if invalid/not a commit."""
    proc = run_git_text(
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=cwd,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def acquire_start_point(cwd: str, base: str, base_sha: str) -> str:
    """Pin caller-relative revisions; keep named refs for Git's tracking rules."""
    if base == "HEAD":
        return base_sha
    proc = run_git_text(
        ["rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", base],
        cwd=cwd,
        check=False,
    )
    full_ref = proc.stdout.strip()
    # HEAD, reflog selectors, and per-worktree refs may mean something different
    # in the destination. Only keep a direct spelling of a shared named ref.
    direct_refs = {
        base,
        f"refs/{base}",
        f"refs/heads/{base}",
        f"refs/remotes/{base}",
        f"refs/remotes/{base}/HEAD",
        f"refs/tags/{base}",
    }
    if (
        proc.returncode == 0
        and full_ref in direct_refs
        and full_ref.startswith(("refs/heads/", "refs/remotes/", "refs/tags/"))
    ):
        return base
    return base_sha


def is_valid_branch_name(cwd: str, branch: str) -> bool:
    """Validate branch name via `git check-ref-format`."""
    proc = run_git_text(
        ["check-ref-format", f"refs/heads/{branch}"],
        cwd=cwd,
        check=False,
    )
    return proc.returncode == 0


def branch_exists(cwd: str, branch: str) -> bool:
    """Return True if local branch `refs/heads/<branch>` exists."""
    proc = run_git_text(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=cwd,
        check=False,
    )
    return proc.returncode == 0


def create_branch(wt_path: str, branch: str, start_point: str = "HEAD") -> None:
    """Create a local branch at `start_point` without checking it out or tracking."""
    run_git_text(["branch", "--no-track", branch, start_point], cwd=wt_path)


def force_branch_no_track(wt_path: str, branch: str, start_point: str = "HEAD") -> None:
    """Force-move `branch` to `start_point` without setting upstream tracking."""
    run_git_text(["branch", "--no-track", "-f", branch, start_point], cwd=wt_path)


def switch_create_branch(wt_path: str, branch: str, base: str) -> None:
    """Create and switch to `branch` from `base`, protecting conflicting ignored files."""
    run_git_text(["switch", "--no-overwrite-ignore", "-c", branch, base], cwd=wt_path)


def switch_branch(wt_path: str, branch: str) -> None:
    """Switch to an existing `branch`, protecting conflicting ignored files."""
    run_git_text(["switch", "--no-overwrite-ignore", branch], cwd=wt_path)


def commit_distance(cwd: str, head_sha: str, base_sha: str) -> int:
    """Return symmetric commit distance `git rev-list --count <head>...<base>`."""
    if head_sha == base_sha:
        return 0
    proc = run_git_text(
        ["rev-list", "--count", f"{head_sha}...{base_sha}"],
        cwd=cwd,
    )
    return int(proc.stdout.strip())
