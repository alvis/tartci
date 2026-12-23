"""Recover a pool-transition lock whose host crashed while it was held.

The lock is a directory (`tartci_pool_lock_acquire` in providers/common/pool.lib.sh)
that its owner removes on exit. A kernel panic or power loss leaves it behind, and
admission stays closed for as long as it exists. A dead owner pid proves nothing
within one boot, because a new owner can take the lock between the check and the
removal, so that case stays with `tartci pool repair-lock`. A lock that records an
earlier boot session is different: no process of that boot is left to own it,
whatever its pid belongs to now, and nobody can take it while it exists.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
from pathlib import Path
from typing import Optional

BOOT_FILE = "boot"
PID_FILE = "pid"


def default_path() -> Path:
    return Path(os.environ.get("TARTCI_POOL_TRANSITION_LOCK")
                or os.path.expanduser("~/.config/tartci/pool-transition.lock"))


def boot_session() -> str:
    """This boot's id, or "" when it cannot be read. Reads what `tartci_pool_boot_session`
    does; a boot time would not do, because it moves when the clock is set."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        result = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], text=True, capture_output=True,
                                check=False, timeout=3, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def _is_of_earlier_boot(lock: Path, current_boot: str) -> bool:
    try:
        if not stat.S_ISDIR(os.lstat(lock).st_mode) or not set(os.listdir(lock)) <= {PID_FILE, BOOT_FILE}:
            return False
    except OSError:
        return False
    try:
        recorded = os.readlink(lock / BOOT_FILE)  # a symlink whose text is the boot session
    except OSError:
        return False
    return bool(current_boot) and recorded != current_boot


def recover_earlier_boot(lock: Path, current_boot: str) -> Optional[str]:
    """Remove `lock` when it records another boot session than `current_boot`. Returns the
    pid it recorded ("unknown" without one), or None when the lock was left alone."""
    if not _is_of_earlier_boot(lock, current_boot):
        return None
    # One recoverer at a time, re-checking under a lock the kernel drops with its holder:
    # a second one must not remove the lock a new owner took after the first removed this one.
    with open(f"{lock}.recovery", "a", encoding="utf-8") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        if not _is_of_earlier_boot(lock, current_boot):
            return None
        # Rename first: a crash part way through the removal leaves no half-empty lock.
        stale = Path(f"{lock}.stale-{os.getpid()}")
        os.rename(lock, stale)
        # `pool repair-lock` does not take the guard, so it can have let a new owner in.
        if not _is_of_earlier_boot(stale, current_boot):
            os.rename(stale, lock)
            return None
    owner = "unknown"
    if (stale / PID_FILE).exists():
        owner = (stale / PID_FILE).read_text(encoding="utf-8", errors="replace").strip() or owner
        (stale / PID_FILE).unlink()
    (stale / BOOT_FILE).unlink()
    stale.rmdir()
    return owner
