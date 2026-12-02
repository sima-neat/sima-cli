"""Serialize portal credential mutations across CLI processes.

Lock a separate, persistent file: the token file itself is replaced on rotation
and removed on logout, so locking its inode would not protect the next writer.
Only local reads and writes belong inside this lock, never HTTP or browser waits.
The lock is not re-entrant: taking it while already holding it blocks for ever
with no error and no timeout, so never call a credential writer such as
`save_tokens` from inside a block that already holds it.
"""

import os
from contextlib import contextmanager


@contextmanager
def token_file_lock(token_path):
    """Hold the credential lock for local reads and writes only.

    Not re-entrant — nesting deadlocks silently rather than raising.
    """
    directory = os.path.dirname(token_path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor = os.open(token_path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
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


def remove_token_file(token_path):
    """Delete credentials without racing a rotation's conditional update."""
    with token_file_lock(token_path):
        try:
            os.remove(token_path)
        except FileNotFoundError:
            pass
