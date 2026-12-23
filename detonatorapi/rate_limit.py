"""
Anti brute force protection for password checks.

After MAX_ATTEMPTS failed passwords, all further attempts (even correct ones)
are rejected for COOLDOWN_SECONDS. This is global, not per client. Admin and
each profile password are counted separately.

The state is kept in memory, per process: DetonatorApi and DetonatorUi.
"""

import hmac
import logging
import math
import threading
import time
from typing import Callable, Dict, Tuple

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
COOLDOWN_SECONDS = 60

# name -> (number of failures, time of the last failure)
_failures: Dict[str, Tuple[int, float]] = {}
_lock = threading.Lock()


class TooManyAttempts(Exception):
    def __init__(self, retry_after: int):
        super().__init__(f"Too many failed attempts. Try again in {retry_after} seconds.")
        self.retry_after = retry_after


def attempt(name: str, verify: Callable[[], bool]) -> bool:
    """Run a password verification, unless there is a cooldown active"""
    with _lock:
        now = time.monotonic()
        count, last = _failures.get(name, (0, 0.0))
        if count >= MAX_ATTEMPTS:
            remaining = last + COOLDOWN_SECONDS - now
            if remaining > 0:
                raise TooManyAttempts(math.ceil(remaining))
            count = 0

        if verify():
            _failures.pop(name, None)
            return True

        _failures[name] = (count + 1, now)
        if count + 1 >= MAX_ATTEMPTS:
            logger.warning(f"Too many failed password attempts for '{name}', cooldown {COOLDOWN_SECONDS}s")
        return False


def reset() -> None:
    with _lock:
        _failures.clear()


def passwords_match(given: str, expected: str) -> bool:
    """Constant time string comparison, also working with non-ASCII characters"""
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
