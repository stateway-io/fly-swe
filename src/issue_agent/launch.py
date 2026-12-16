"""Container entrypoint: ``honcho start``, from a process that is not dumpable.

honcho holds the service's whole environment, secrets included, for as long
as the container runs. Started as the ``honcho`` executable it would be a
dumpable process of the same user as the agent's shell commands, whose
``/proc/<pid>/environ`` those commands could read (see ``hardening.py``).
This module clears the flag and runs honcho's own entrypoint in-process, so
nothing is exec'd in between to reset it.
"""

from __future__ import annotations

import sys

from issue_agent.hardening import make_undumpable


def main(argv: list[str] | None = None) -> None:
    make_undumpable()
    from honcho.command import main as honcho_main

    honcho_main(["start"] if argv is None else argv)


if __name__ == "__main__":
    main(sys.argv[1:] or None)
