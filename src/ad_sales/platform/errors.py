"""Technical failures. Every error type says whether retrying can help."""


class PlatformError(Exception):
    code = "internal_error"
    retryable = False


class DependencyUnavailableError(PlatformError):
    """Postgres is down, unreachable or out of connections."""

    code = "dependency_unavailable"
    retryable = True


class LockTimeoutError(PlatformError):
    """Another transaction held a row lock for longer than ``lock_timeout``."""

    code = "lock_timeout"
    retryable = True


class DeadlockError(PlatformError):
    """Postgres broke a deadlock by aborting us: a lock-order bug somewhere."""

    code = "deadlock"
    retryable = True


def is_retryable(exc: BaseException) -> bool:
    return bool(getattr(exc, "retryable", False))
