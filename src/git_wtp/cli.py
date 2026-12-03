"""Command-line interface for git-wtp."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

from git_wtp import __version__, pool
from git_wtp.errors import EXIT_SUCCESS, WtpError
from git_wtp.locking import DEFAULT_LOCK_TIMEOUT


def _default_lock_timeout() -> float:
    raw = os.environ.get("WTP_LOCK_TIMEOUT")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_LOCK_TIMEOUT


def _format_list_table(worktrees: list[pool.WorktreeInfo]) -> str:
    rows: list[tuple[str, str, str, str]] = []
    for wt in worktrees:
        wt_id = wt.id or "-"
        branch = wt.branch or "(detached)"
        rows.append((wt_id, wt.status, branch, wt.path))

    id_w = max([len("ID"), *(len(r[0]) for r in rows)], default=2)
    st_w = max([len("STATUS"), *(len(r[1]) for r in rows)], default=6)
    br_w = max([len("BRANCH"), *(len(r[2]) for r in rows)], default=6)

    lines = [f"{'ID':<{id_w}}  {'STATUS':<{st_w}}  {'BRANCH':<{br_w}}  PATH"]
    for wt_id, status, branch, path in rows:
        lines.append(f"{wt_id:<{id_w}}  {status:<{st_w}}  {branch:<{br_w}}  {path}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-wtp",
        description="Manage a persistent, reusable Git worktree pool.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=_default_lock_timeout(),
        help="Seconds to wait for the pool mutex lock (default: 10.0).",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # list
    p_list = subparsers.add_parser("list", help="List all worktrees and their pool status.")
    p_list.add_argument("--json", action="store_true", help="Output JSON to stdout.")

    # register
    p_reg = subparsers.add_parser(
        "register",
        help="Register the current worktree into the pool.",
    )
    p_reg.add_argument("id", help="Worktree ID in format wt-XX (e.g. wt-00, wt-01).")

    # acquire
    p_acq = subparsers.add_parser(
        "acquire",
        help="Acquire an IDLE worktree and create a task branch from base.",
    )
    p_acq.add_argument("branch", help="New task branch name to create.")
    p_acq.add_argument("base", help="Base commit/ref to branch from.")
    p_acq.add_argument("--id", dest="wt_id", default=None, help="Acquire a specific worktree ID.")
    p_acq.add_argument(
        "--strategy",
        choices=("closest", "min-id"),
        default="closest",
        help="Selection strategy among IDLE worktrees (default: closest).",
    )
    p_acq.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview which worktree would be acquired without modifying branches.",
    )
    p_acq.add_argument("--json", action="store_true", help="Output JSON to stdout.")

    # release
    p_rel = subparsers.add_parser(
        "release",
        help="Release a worktree back to its exclusive idle branch.",
    )
    p_rel.add_argument(
        "--id",
        dest="wt_id",
        default=None,
        help="Release a specific worktree ID (defaults to current worktree).",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Redirected JSON must use UTF-8 even on Windows with a local code page.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    cwd = os.getcwd()

    try:
        if args.command == "list":
            wts = pool.list_worktrees(cwd)
            if args.json:
                payload = {"worktrees": [wt.to_json_dict() for wt in wts]}
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(_format_list_table(wts))
            return EXIT_SUCCESS

        if args.command == "register":
            res = pool.register_worktree(cwd, args.id, lock_timeout=args.lock_timeout)
            if res["alreadyRegistered"]:
                print(f"Worktree '{res['id']}' already registered at {res['path']}")
            else:
                print(
                    f"Registered '{res['id']}' (idleBranch={res['idleBranch']}, "
                    f"currentBranch={res['branch']}) at {res['path']}"
                )
            return EXIT_SUCCESS

        if args.command == "acquire":
            res = pool.acquire_worktree(
                cwd,
                branch=args.branch,
                base=args.base,
                wt_id=args.wt_id,
                strategy=args.strategy,
                lock_timeout=args.lock_timeout,
                dry_run=args.dry_run,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                prefix = "[dry-run] " if args.dry_run else ""
                print(f"{prefix}{res['id']}  {res['branch']}  {res['path']}")
            return EXIT_SUCCESS

        if args.command == "release":
            res = pool.release_worktree(
                cwd,
                wt_id=args.wt_id,
                lock_timeout=args.lock_timeout,
            )
            if res["alreadyIdle"]:
                print(f"Worktree '{res['id']}' is already IDLE at {res['path']}")
            else:
                print(
                    f"Released '{res['id']}' ({res['previousBranch']} -> {res['idleBranch']}) "
                    f"at {res['path']}"
                )
            return EXIT_SUCCESS

    except WtpError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.exit_code

    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
