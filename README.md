# git-wtp

A lightweight, persistent **Git Worktree Pool CLI** (`git-wtp` / `git wtp`) for developers and coding agents.

`git-wtp` manages a fixed pool of reusable Git worktrees so you don't have to repeatedly create/delete directories or rebuild large caches (such as Unity `Library/` or `node_modules/`). Allocation state is derived directly from Git's native per-worktree config and checked-out branches—no daemon, server, or database required.

## Installation

Using [`uv`](https://docs.astral.sh/uv/):

```sh
uv tool install -e .
```

Once installed, both `git-wtp` and `git wtp` work out of the box.

## Quick Start

1. **Register worktrees** (main worktree `wt-00` and linked worktrees `wt-01`, `wt-02`, ...):

```sh
cd /path/to/main-worktree
git wtp register wt-00

cd /path/to/wt-01
git wtp register wt-01
```

Each registered worktree gets an exclusive local idle branch (`idle/wt-00`, `idle/wt-01`, ...) recorded in `wt-pool.config` in that worktree's Git administration directory. Git leaves this file behind when creating another worktree, so a plain `git worktree add` starts outside the pool. `register` keeps your current branch checked out.

Upgrade all tools that use the same pool before running `register`, `acquire` or `release`. These commands migrate a unique legacy `wt.idleBranch` registration for the selected worktree under the pool lock. If old metadata already claims the same slot in multiple worktrees, check the paths with `git wtp list` and remove the copied key from each worktree that should be unmanaged with `git -C <path> config --worktree --unset-all wt.idleBranch`. The worktree that owns the slot can then be migrated normally.

2. **List pool status**:

```sh
git wtp list
git wtp list --json
```

3. **Acquire an idle worktree** for a new task branch:

```sh
git wtp acquire fix/shader-variant origin/main --json
# Preview selection without creating or switching branches:
git wtp acquire fix/shader-variant origin/main --dry-run
```

By default (`--strategy closest`), `acquire` picks the `IDLE` worktree whose `HEAD` has the smallest symmetric commit distance (`git rev-list --count <head>...<base>`) to `<base>`, minimizing checkout file churn and Unity re-import cost. You can also pass `--strategy min-id` or `--id wt-01`.
Relative bases such as `HEAD` and `HEAD~1` are resolved in the worktree where you run `acquire`, not in the selected slot. Named branches such as `origin/main` retain Git’s normal upstream tracking behavior.

4. **Release a worktree** back to its idle branch when done:

```sh
git wtp release
# or from any worktree:
git wtp release --id wt-01
```

`release` preserves your task branch and commits, and refuses to run if the working tree has uncommitted changes or untracked files.

## States

| Status | Meaning | Acquirable |
|---|---|---|
| `IDLE` | Registered, on its own `idle/wt-XX` branch, clean working tree, no in-progress Git op | Yes |
| `BUSY` | Registered, on a task branch | No |
| `DIRTY` | On its own `idle/wt-XX` branch, but has uncommitted or non-ignored untracked files | No |
| `BLOCKED` | Detached HEAD, merge/rebase/cherry-pick in progress, locked, prunable, duplicate ID, or wrong idle branch | No |
| `UNMANAGED` | Not registered in the pool | No |

## Exit Codes

- `0`: Success
- `1`: Git or environment error
- `2`: Invalid arguments
- `3`: No available `IDLE` worktree
- `4`: Safety precondition not met
- `5`: Pool lock timeout

## License

MIT
