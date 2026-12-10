from __future__ import annotations

import errno
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

MSK = timezone(timedelta(hours=3), name="MSK")

# First os.replace() attempt is immediate.
# These delays are used only after WinError 5 / PermissionError from the
# preceding attempt.
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (0.20, 0.50, 1.00, 2.00)


def _project_root() -> Path:
    # <root>/Scripts/python/atomic_write_retry.py
    return Path(__file__).resolve().parents[2]


def _log_path() -> Path:
    return _project_root() / "Logs" / "downstream" / "atomic_write_retry.log"


def _fallback_log(message: str) -> None:
    """Best-effort plain append; logging must never break the write itself."""
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"{stamp} MSK | {message}\n")
    except Exception:
        pass


def _is_retryable_permission_error(exc: PermissionError) -> bool:
    # Windows / OneDrive transient lock normally surfaces as WinError 5.
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror == 5

    # Conservative fallback for Python/platform variants where winerror is not
    # populated but PermissionError carries EACCES / EPERM.
    return getattr(exc, "errno", None) in {errno.EACCES, errno.EPERM}


def safe_os_replace(
    source: str | os.PathLike[str],
    target: str | os.PathLike[str],
    *,
    retry_delays: Iterable[float] = DEFAULT_RETRY_DELAYS,
    logger: Callable[[str], None] | None = None,
) -> None:
    """
    os.replace() with narrow retries for transient PermissionError/WinError 5.

    Behavior:
      immediate attempt
      -> wait 0.20s
      -> retry
      -> wait 0.50s
      -> retry
      -> wait 1.00s
      -> retry
      -> wait 2.00s
      -> final retry

    Any non-retryable error is raised immediately.
    After all retries, the original PermissionError behavior is preserved.
    """
    source_path = os.fspath(source)
    target_path = os.fspath(target)
    delays = tuple(float(value) for value in retry_delays)
    emit = logger or _fallback_log

    attempt = 1
    retried = False

    while True:
        try:
            os.replace(source_path, target_path)
            if retried:
                emit(
                    "ATOMIC_REPLACE recovered "
                    f"attempt={attempt} source={source_path!r} target={target_path!r}"
                )
            return
        except PermissionError as exc:
            if not _is_retryable_permission_error(exc):
                raise

            delay_index = attempt - 1
            if delay_index >= len(delays):
                emit(
                    "ATOMIC_REPLACE exhausted "
                    f"attempts={attempt} winerror={getattr(exc, 'winerror', None)!r} "
                    f"source={source_path!r} target={target_path!r} error={exc!r}"
                )
                raise

            delay = delays[delay_index]
            retried = True
            emit(
                "ATOMIC_REPLACE retry "
                f"failed_attempt={attempt} next_delay_s={delay:.2f} "
                f"winerror={getattr(exc, 'winerror', None)!r} "
                f"source={source_path!r} target={target_path!r}"
            )
            time.sleep(delay)
            attempt += 1
