"""Custom exceptions with standardized CLI exit codes."""

EXIT_SUCCESS = 0
EXIT_GIT_ENV_ERROR = 1
EXIT_ARG_ERROR = 2
EXIT_NO_AVAILABLE_WORKTREE = 3
EXIT_SAFETY_ERROR = 4
EXIT_LOCK_TIMEOUT = 5


class WtpError(Exception):
    """Base exception for git-wtp errors."""

    exit_code: int = EXIT_GIT_ENV_ERROR


class GitEnvError(WtpError):
    """Git command failure or incompatible repository/environment."""

    exit_code = EXIT_GIT_ENV_ERROR


class ArgError(WtpError):
    """Invalid CLI arguments or identifier format."""

    exit_code = EXIT_ARG_ERROR


class NoAvailableWorktreeError(WtpError):
    """No IDLE worktree available to acquire."""

    exit_code = EXIT_NO_AVAILABLE_WORKTREE


class SafetyError(WtpError):
    """Worktree state does not satisfy safety preconditions."""

    exit_code = EXIT_SAFETY_ERROR


class LockTimeoutError(WtpError):
    """Timed out waiting for the pool mutex lock."""

    exit_code = EXIT_LOCK_TIMEOUT
