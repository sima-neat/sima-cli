"""Serialize portal credential mutations across CLI processes.

Lock a separate, persistent file: the token file itself is replaced on rotation
and removed on logout, so locking its inode would not protect the next writer.
Only local reads and writes belong inside this lock, never HTTP or browser waits.

**The lock is not re-entrant, and taking it twice raises rather than blocking.**
It cannot be made re-entrant: a holder's read-compare-write assumes nothing
changed between its read and its write, so a nested write inside that window
would be clobbered by the outer one -- quiet credential corruption in place of a
loud failure. Nesting is a mistake in the code rather than a condition of the
machine, so it is refused at once, by name, on the first run that reaches it.

The marker is per thread, so one thread cannot be told it holds a lock another
thread took. **Two threads in one process still block each other** on the file
lock itself, exactly as two processes do: these are separate open file
descriptions, and nothing here makes them share. This path is single-threaded
today, and the guard below is not protection against threads.
"""

import os
import threading
from contextlib import contextmanager

# Per thread, never module-wide: a module-level flag would make a second thread
# raise for a lock it does not hold, which is a false report of the one mistake
# this exists to name.
_holder = threading.local()


class NestedCredentialWrite(RuntimeError):
    """The credential lock was taken while this thread already held it.

    Deliberately not an OSError, a ValueError or a TypeError: the rotation path
    in `sima_cli/cloudex/arthas.py` treats those as a write that did not happen
    and carries on with a warning, which is right for a full disk and wrong for
    a programming mistake that must not reach a release.
    """


@contextmanager
def token_file_lock(token_path):
    """Hold the credential lock for local reads and writes only.

    Raises:
        NestedCredentialWrite: if this thread already holds the lock.
    """
    if getattr(_holder, "holding", False):
        raise NestedCredentialWrite(
            "A portal credential writer was called from inside the credential lock. "
            "The enclosing block reads, compares and then writes, so its write would "
            "discard whatever the inner one stored. Move the inner write outside the "
            "lock, or pass the already-loaded credentials into it."
        )
    directory = os.path.dirname(token_path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor = os.open(token_path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    # Set before acquiring and cleared in the matching finally, so every exit
    # path clears it -- including one the body raises through, which would
    # otherwise leave this thread unable to take the lock again.
    _holder.holding = True
    try:
        with os.fdopen(descriptor, "r+b") as stream:
            if os.name == "nt":
                import msvcrt

                # Windows byte-range locks need one byte even before the first save.
                if os.fstat(stream.fileno()).st_size == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        _holder.holding = False


def remove_token_file(token_path):
    """Delete credentials without racing a rotation's conditional update."""
    with token_file_lock(token_path):
        try:
            os.remove(token_path)
        except FileNotFoundError:
            pass
