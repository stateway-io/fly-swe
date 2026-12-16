"""Process hardening for the service's own processes.

The agent's shell commands run as the same Unix user as the processes that
hold the service's secrets: the launcher, the web server, the worker and the
per-task process. The agent's own environment is an allowlist
(``runner/environment.py``), but on Linux a process can read another
process's ``/proc/<pid>/environ`` and ``/proc/<pid>/mem``, or attach to it
with ``ptrace``, whenever both run as the same user. Clearing the
"dumpable" flag (``prctl(PR_SET_DUMPABLE, 0)``) makes those ``/proc``
entries owned by root and refuses ``ptrace`` from a same-user process, so a
command the agent runs can't read secrets out of its parent processes.

The flag is reset on ``execve``: every process that holds secrets calls
``make_undumpable()`` itself, as early as it can. The processes the agent
starts stay dumpable, which is harmless: their environment is the allowlist.
"""

from __future__ import annotations

import ctypes
import sys

PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3


def _prctl(option: int, arg: int = 0) -> int:
    return ctypes.CDLL(None, use_errno=True).prctl(option, arg, 0, 0, 0)


def make_undumpable() -> bool:
    """Clear this process's dumpable flag. Returns True when it is cleared,
    False on a platform without ``prctl`` (anything but Linux) or if the
    call fails: the service still runs, as it did before this existed."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        return _prctl(PR_SET_DUMPABLE, 0) == 0
    except (OSError, AttributeError):
        return False


def is_dumpable() -> bool | None:
    """The dumpable flag of this process, or None off Linux."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return _prctl(PR_GET_DUMPABLE) != 0
    except (OSError, AttributeError):
        return None
