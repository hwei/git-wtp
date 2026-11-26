"""Cross-process OS file locking for the worktree pool."""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from git_wtp.errors import GitEnvError, LockTimeoutError

DEFAULT_LOCK_TIMEOUT = 10.0
_POLL_INTERVAL = 0.05


def _try_lock_fd(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def pool_lock(git_common_dir: str, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[Path]:
    """Acquire an exclusive OS-level file lock under <git-common-dir>/wt-pool/pool.lock.

    The OS automatically releases the lock if the holding process exits abnormally.
    """
    lock_dir = Path(git_common_dir) / "wt-pool"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GitEnvError(f"Failed to create lock directory '{lock_dir}': {exc}") from exc

    lock_path = lock_dir / "pool.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    except OSError as exc:
        raise GitEnvError(f"Failed to open lock file '{lock_path}': {exc}") from exc

    # Ensure at least 1 byte exists for msvcrt.locking on Windows
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\x00")
    except OSError:
        pass

    deadline = time.monotonic() + max(0.0, timeout)
    acquired = False
    try:
        while True:
            if _try_lock_fd(fd):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise LockTimeoutError(
                    f"Timed out after {timeout:.1f}s waiting for pool lock: {lock_path}"
                )
            time.sleep(_POLL_INTERVAL)
        yield lock_path
    finally:
        if acquired:
            _unlock_fd(fd)
        try:
            os.close(fd)
        except OSError:
            pass
