"""Worktree pool state derivation and core operations."""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Optional

from git_wtp import git_adapter
from git_wtp.errors import (
    ArgError,
    GitEnvError,
    NoAvailableWorktreeError,
    SafetyError,
)
from git_wtp.git_adapter import RawWorktree
from git_wtp.locking import DEFAULT_LOCK_TIMEOUT, pool_lock

ID_PATTERN = re.compile(r"^wt-(\d{2,})$")
IDLE_PREFIX = "idle/"

STATUS_IDLE = "IDLE"
STATUS_BUSY = "BUSY"
STATUS_DIRTY = "DIRTY"
STATUS_BLOCKED = "BLOCKED"
STATUS_UNMANAGED = "UNMANAGED"


@dataclass(frozen=True)
class WorktreeInfo:
    """Derived state of a worktree in the pool."""

    id: Optional[str]
    path: str
    status: str
    branch: Optional[str]
    idleBranch: Optional[str]
    reason: Optional[str]
    head: Optional[str] = None

    def to_json_dict(self) -> dict[str, Optional[str]]:
        """Return the public JSON representation."""
        return {
            "id": self.id,
            "path": self.path,
            "status": self.status,
            "branch": self.branch,
            "idleBranch": self.idleBranch,
            "reason": self.reason,
        }


def validate_wt_id(wt_id: str) -> str:
    """Validate that `wt_id` matches `wt-<digits>` (at least 2 digits)."""
    if not ID_PATTERN.match(wt_id):
        raise ArgError(
            f"Invalid worktree ID '{wt_id}'. Expected format 'wt-XX' (e.g. 'wt-00', 'wt-01')."
        )
    return wt_id


def parse_id_from_idle_branch(idle_branch: Optional[str]) -> Optional[str]:
    """Extract worktree ID from `idle/<id>`, or return None if invalid."""
    if not idle_branch or not idle_branch.startswith(IDLE_PREFIX):
        return None
    candidate = idle_branch[len(IDLE_PREFIX) :]
    if not ID_PATTERN.match(candidate):
        return None
    return candidate


def _id_sort_key(wt: WorktreeInfo) -> tuple[int, int, str, str]:
    if wt.id is not None:
        m = ID_PATTERN.match(wt.id)
        if m:
            return (0, int(m.group(1)), wt.id, wt.path)
    if wt.status != STATUS_UNMANAGED:
        return (1, 0, wt.id or "", wt.path)
    return (2, 0, "", wt.path)


def _inspect_single_worktree(
    raw: RawWorktree,
    idle_branch: Optional[str],
) -> WorktreeInfo:
    """Inspect a single RawWorktree (read-only) and derive its initial state."""
    if raw.bare:
        return WorktreeInfo(
            id=None,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=None,
            reason="Bare repository is not a usable worktree",
            head=raw.head,
        )

    wt_id = parse_id_from_idle_branch(idle_branch)

    # Check path / prunable / locked first
    if raw.prunable is not None:
        detail = f": {raw.prunable}" if raw.prunable else ""
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=f"Worktree is prunable{detail}",
            head=raw.head,
        )

    if not os.path.isdir(raw.path):
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason="Worktree path does not exist",
            head=raw.head,
        )

    if raw.locked is not None:
        detail = f" ({raw.locked})" if raw.locked else ""
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=f"Worktree is locked{detail}",
            head=raw.head,
        )

    if idle_branch is None:
        return WorktreeInfo(
            id=None,
            path=raw.path,
            status=STATUS_UNMANAGED,
            branch=raw.branch,
            idleBranch=None,
            reason=None,
            head=raw.head,
        )

    if wt_id is None:
        return WorktreeInfo(
            id=None,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=f"Invalid wt.idleBranch '{idle_branch}'",
            head=raw.head,
        )

    if raw.detached or raw.branch is None:
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=None,
            idleBranch=idle_branch,
            reason="Detached HEAD",
            head=raw.head,
        )

    # Fail closed on any Git query errors
    try:
        ops = git_adapter.get_in_progress_ops(raw.path)
        if ops:
            return WorktreeInfo(
                id=wt_id,
                path=raw.path,
                status=STATUS_BLOCKED,
                branch=raw.branch,
                idleBranch=idle_branch,
                reason=f"Git operation in progress: {', '.join(ops)}",
                head=raw.head,
            )
        dirty = git_adapter.is_working_tree_dirty(raw.path)
    except GitEnvError as exc:
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=f"Git status check failed: {exc}",
            head=raw.head,
        )

    if raw.branch == idle_branch:
        if dirty:
            return WorktreeInfo(
                id=wt_id,
                path=raw.path,
                status=STATUS_DIRTY,
                branch=raw.branch,
                idleBranch=idle_branch,
                reason="Working tree has uncommitted changes or untracked files",
                head=raw.head,
            )
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_IDLE,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=None,
            head=raw.head,
        )

    if raw.branch.startswith(IDLE_PREFIX):
        return WorktreeInfo(
            id=wt_id,
            path=raw.path,
            status=STATUS_BLOCKED,
            branch=raw.branch,
            idleBranch=idle_branch,
            reason=f"Checked out wrong idle branch '{raw.branch}' (expected '{idle_branch}')",
            head=raw.head,
        )

    return WorktreeInfo(
        id=wt_id,
        path=raw.path,
        status=STATUS_BUSY,
        branch=raw.branch,
        idleBranch=idle_branch,
        reason=None,
        head=raw.head,
    )


def inspect_pool(cwd: str) -> list[WorktreeInfo]:
    """Inspect all worktrees in the repository and return sorted WorktreeInfo list."""
    raw_wts = git_adapter.list_worktrees_raw(cwd)
    registrations = git_adapter.read_pool_registrations(cwd, raw_wts)

    max_workers = max(1, min(8, len(raw_wts)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        infos = list(
            executor.map(
                lambda r: _inspect_single_worktree(r, registrations.get(r.path)),
                raw_wts,
            )
        )

    # Detect duplicate IDs / idleBranches across worktrees
    id_counts: dict[str, int] = {}
    for info in infos:
        if info.id is not None:
            id_counts[info.id] = id_counts.get(info.id, 0) + 1

    final_infos: list[WorktreeInfo] = []
    for info in infos:
        if info.id is not None and id_counts.get(info.id, 0) > 1:
            final_infos.append(
                WorktreeInfo(
                    id=info.id,
                    path=info.path,
                    status=STATUS_BLOCKED,
                    branch=info.branch,
                    idleBranch=info.idleBranch,
                    reason=f"Duplicate registration for '{info.id}'",
                    head=info.head,
                )
            )
        else:
            final_infos.append(info)

    final_infos.sort(key=_id_sort_key)
    return final_infos


def _find_current_worktree(cwd: str, infos: list[WorktreeInfo]) -> WorktreeInfo:
    toplevel = git_adapter.get_toplevel(cwd)
    norm_top = git_adapter.normalize_path(toplevel)
    for info in infos:
        if git_adapter.normalize_path(info.path) == norm_top:
            return info
    raise GitEnvError(f"Current worktree '{toplevel}' not found in git worktree list.")


def _find_worktree_by_id(wt_id: str, infos: list[WorktreeInfo]) -> WorktreeInfo:
    validate_wt_id(wt_id)
    for info in infos:
        if info.id == wt_id:
            return info
    raise ArgError(f"Worktree '{wt_id}' is not registered in this pool.")


def list_worktrees(cwd: str) -> list[WorktreeInfo]:
    """Return a snapshot of all worktrees in the pool."""
    return inspect_pool(cwd)


def register_worktree(
    cwd: str,
    wt_id: str,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, object]:
    """Register the current worktree under `wt_id` (`idle/<wt_id>`)."""
    validate_wt_id(wt_id)
    idle_branch = f"{IDLE_PREFIX}{wt_id}"
    common_dir = git_adapter.get_common_dir(cwd)

    with pool_lock(common_dir, timeout=lock_timeout):
        git_adapter.check_and_enable_worktree_config(cwd)
        infos = inspect_pool(cwd)
        current = _find_current_worktree(cwd, infos)

        # Check existing registration on current worktree
        if current.idleBranch is not None:
            if current.id == wt_id and current.idleBranch == idle_branch:
                if current.status == STATUS_BLOCKED and any(
                    info.id == wt_id and info.path != current.path for info in infos
                ):
                    raise SafetyError(f"Cannot register worktree: {current.reason}")
                # Idempotent: ensure idle branch exists
                created_branch = False
                if not git_adapter.branch_exists(current.path, idle_branch):
                    if current.branch is None:
                        raise SafetyError(
                            f"Cannot create missing idle branch '{idle_branch}' on detached HEAD."
                        )
                    git_adapter.create_branch(current.path, idle_branch, "HEAD")
                    created_branch = True
                git_adapter.save_pool_registration(current.path, idle_branch)
                return {
                    "id": wt_id,
                    "path": current.path,
                    "idleBranch": idle_branch,
                    "branch": current.branch,
                    "alreadyRegistered": True,
                    "createdBranch": created_branch,
                }
            raise SafetyError(
                f"Current worktree '{current.path}' is already registered as "
                f"'{current.id or current.idleBranch}'."
            )

        # Ensure ID / idleBranch is not used by another worktree
        for info in infos:
            if info.id == wt_id or info.idleBranch == idle_branch:
                raise SafetyError(
                    f"Worktree ID '{wt_id}' (branch '{idle_branch}') is already registered "
                    f"at '{info.path}'."
                )

        # Safety checks on current worktree
        if current.status == STATUS_BLOCKED:
            raise SafetyError(f"Cannot register worktree: {current.reason}")

        raw_list = git_adapter.list_worktrees_raw(cwd)
        norm_cur = git_adapter.normalize_path(current.path)
        raw_cur = next(
            (r for r in raw_list if git_adapter.normalize_path(r.path) == norm_cur),
            None,
        )
        if raw_cur is None:
            raise GitEnvError(f"Worktree '{current.path}' disappeared during registration.")
        if raw_cur.detached or raw_cur.branch is None:
            raise SafetyError("Cannot register a worktree with detached HEAD.")

        ops = git_adapter.get_in_progress_ops(current.path)
        if ops:
            raise SafetyError(
                f"Cannot register worktree while Git operation is in progress: {', '.join(ops)}"
            )
        if git_adapter.is_working_tree_dirty(current.path):
            raise SafetyError(
                "Cannot register worktree with uncommitted changes or untracked files."
            )

        completed_steps: list[str] = []
        try:
            if not git_adapter.branch_exists(current.path, idle_branch):
                git_adapter.create_branch(current.path, idle_branch, "HEAD")
                completed_steps.append(f"created branch '{idle_branch}'")
            git_adapter.save_pool_registration(current.path, idle_branch)
            completed_steps.append(f"set wt.idleBranch='{idle_branch}'")
        except Exception as exc:
            steps_msg = (
                f" Completed steps before failure: {', '.join(completed_steps)}."
                if completed_steps
                else ""
            )
            raise GitEnvError(f"Registration failed: {exc}.{steps_msg}") from exc

        return {
            "id": wt_id,
            "path": current.path,
            "idleBranch": idle_branch,
            "branch": raw_cur.branch,
            "alreadyRegistered": False,
            "createdBranch": f"created branch '{idle_branch}'" in completed_steps,
        }


def acquire_worktree(
    cwd: str,
    branch: str,
    base: str,
    wt_id: Optional[str] = None,
    strategy: str = "closest",
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    dry_run: bool = False,
) -> dict[str, object]:
    """Acquire an IDLE worktree, create `branch` from `base`, and switch to it.

    When `dry_run` is True, performs all validation and selection without
    creating `branch` or switching worktree branches.
    """
    if not branch or branch.startswith(IDLE_PREFIX):
        raise ArgError(
            f"Invalid task branch '{branch}': task branches must not use the '{IDLE_PREFIX}' namespace."
        )
    if not git_adapter.is_valid_branch_name(cwd, branch):
        raise ArgError(f"Invalid Git branch name: '{branch}'.")
    if strategy not in ("closest", "min-id"):
        raise ArgError(f"Invalid acquire strategy '{strategy}'. Expected 'closest' or 'min-id'.")
    if wt_id is not None:
        validate_wt_id(wt_id)

    common_dir = git_adapter.get_common_dir(cwd)

    with pool_lock(common_dir, timeout=lock_timeout):
        base_sha = git_adapter.rev_parse_commit(cwd, base)
        if base_sha is None:
            raise ArgError(f"Base ref '{base}' could not be resolved to a valid commit.")

        if git_adapter.branch_exists(cwd, branch):
            raise ArgError(f"Target branch '{branch}' already exists.")

        infos = inspect_pool(cwd)

        selected_distance: Optional[int] = None
        if wt_id is not None:
            target = _find_worktree_by_id(wt_id, infos)
            if target.status != STATUS_IDLE:
                detail = f" ({target.reason})" if target.reason else ""
                raise SafetyError(
                    f"Worktree '{wt_id}' is not IDLE (current status: {target.status}{detail})."
                )
        else:
            idle_wts = [info for info in infos if info.status == STATUS_IDLE]
            if not idle_wts:
                raise NoAvailableWorktreeError("No IDLE worktree available in pool.")

            if strategy == "min-id" or len(idle_wts) == 1:
                target = idle_wts[0]
            else:
                def calc_dist(wt: WorktreeInfo) -> int:
                    if not wt.head:
                        return 10**9
                    return git_adapter.commit_distance(wt.path, wt.head, base_sha)

                with ThreadPoolExecutor(max_workers=min(8, len(idle_wts))) as executor:
                    distances = list(executor.map(calc_dist, idle_wts))

                best_idx = 0
                best_dist = distances[0]
                for idx, dist in enumerate(distances[1:], start=1):
                    if dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                target = idle_wts[best_idx]
                selected_distance = best_dist

        if not dry_run:
            git_adapter.save_pool_registration(target.path, target.idleBranch)
            start_point = git_adapter.acquire_start_point(cwd, base, base_sha)
            git_adapter.switch_create_branch(target.path, branch, start_point)
            git_adapter.set_pool_config(target.path, git_adapter.POOL_ACQUIRED_BASE, base_sha)

        return {
            "id": target.id,
            "path": target.path,
            "branch": branch,
            "base": base,
            "idleBranch": target.idleBranch,
            "strategy": strategy,
            "commitDistance": selected_distance,
            "dryRun": dry_run,
        }


def release_worktree(
    cwd: str,
    wt_id: Optional[str] = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, object]:
    """Release a worktree back to its exclusive idle branch."""
    if wt_id is not None:
        validate_wt_id(wt_id)

    common_dir = git_adapter.get_common_dir(cwd)

    with pool_lock(common_dir, timeout=lock_timeout):
        infos = inspect_pool(cwd)
        if wt_id is not None:
            target = _find_worktree_by_id(wt_id, infos)
        else:
            target = _find_current_worktree(cwd, infos)

        if target.status == STATUS_UNMANAGED or target.idleBranch is None:
            raise SafetyError(
                f"Worktree '{target.path}' is not registered in the pool."
            )

        if target.status == STATUS_IDLE:
            git_adapter.save_pool_registration(target.path, target.idleBranch)
            git_adapter.unset_pool_config(target.path, git_adapter.POOL_ACQUIRED_BASE)
            return {
                "id": target.id,
                "path": target.path,
                "branch": target.idleBranch,
                "idleBranch": target.idleBranch,
                "previousBranch": target.branch,
                "alreadyIdle": True,
            }

        if target.status == STATUS_DIRTY:
            raise SafetyError(
                f"Cannot release worktree '{target.id}': {target.reason}"
            )

        if target.status == STATUS_BLOCKED:
            raise SafetyError(
                f"Cannot release worktree '{target.id}' (BLOCKED): {target.reason}"
            )

        # Status is BUSY: verify working tree is clean and exclusive idle branch exists
        if git_adapter.is_working_tree_dirty(target.path):
            raise SafetyError(
                f"Cannot release worktree '{target.id}': working tree has uncommitted "
                "changes or untracked files."
            )

        if not git_adapter.branch_exists(target.path, target.idleBranch):
            raise SafetyError(
                f"Cannot release worktree '{target.id}': exclusive idle branch "
                f"'{target.idleBranch}' does not exist."
            )

        previous_branch = target.branch
        git_adapter.save_pool_registration(target.path, target.idleBranch)
        # Repoint the exclusive idle branch to current HEAD before switching so
        # Git avoids a potentially expensive cross-history working-tree checkout.
        git_adapter.force_branch_no_track(target.path, target.idleBranch, "HEAD")
        git_adapter.switch_branch(target.path, target.idleBranch)
        git_adapter.unset_pool_config(target.path, git_adapter.POOL_ACQUIRED_BASE)

        return {
            "id": target.id,
            "path": target.path,
            "branch": target.idleBranch,
            "idleBranch": target.idleBranch,
            "previousBranch": previous_branch,
            "alreadyIdle": False,
        }
