"""Single-instance guard: two services on one state directory would both run
the control loop and the startup recovery would reset the other's jobs."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import PotteryError


class AlreadyRunning(PotteryError):
    """Another pottery process holds the state-directory lock."""


@contextmanager
def instance_lock(state_dir: Path) -> Iterator[Path]:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "service.lock"
    fh = open(path, "a+")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise AlreadyRunning(f"another pottery process is using {state_dir} (lock {path})") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        yield path
    finally:
        try:
            fh.close()  # closing releases the lock on both platforms
        except OSError:
            pass
