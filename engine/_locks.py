"""Kernel advisory file locks (QA round 7). One primitive: try_lock(fd) — a
non-blocking exclusive lock on an open fd. The kernel owns the lifetime: the lock
vanishes when the fd closes or the holding process dies, however it dies, so no
staleness protocol exists. Import-guarded so each platform touches only its own
module (fcntl does not exist on Windows; msvcrt does not exist elsewhere)."""
import os

if os.name == "nt":
    import msvcrt

    def try_lock(fd):
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # first byte; may lie past EOF
            return True
        except OSError:
            return False
else:
    import fcntl

    def try_lock(fd):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
