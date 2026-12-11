"""Bounded refresh waits; callers outside the CLI keep their existing lock behavior."""
import contextvars
import fcntl
import os
import sys
import time
from .permissions import CommandError

WAIT = contextvars.ContextVar('refresh_lock_wait', default=False)


def acquire(fd, flags):
    if not WAIT.get() or not flags & fcntl.LOCK_EX:
        result = fcntl.flock(fd, flags)
        if flags & fcntl.LOCK_EX:
            _started(fd)
        return result
    deadline, announced = time.monotonic() + 300, False
    while True:
        try:
            result = fcntl.flock(fd, flags | fcntl.LOCK_NB)
            _started(fd)
            return result
        except BlockingIOError:
            if not announced:
                print('Another refresh is in progress; waiting up to 5 minutes.', file=sys.stderr)
                announced = True
            if time.monotonic() >= deadline:
                raise CommandError('busy', 'Another refresh is still running.', 'Wait for it to finish, then retry.', retryable=True) from None
            time.sleep(.1)


def _started(fd):
    try:
        os.utime(fd, None)
    except OSError:
        pass
