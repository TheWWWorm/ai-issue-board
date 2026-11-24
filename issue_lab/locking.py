"""Process-scoped locks released automatically when the owner exits."""
import contextlib
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextlib.contextmanager
def exclusive(path):
    # Keep the inode: unlinking the file could create two independent locks.
    with path.open("a+b") as file:
        deadline = time.monotonic() + 30
        while True:
            try:
                file.seek(0)
                if os.name == "nt":
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for {path.name}") from error
                time.sleep(.05)
        yield
