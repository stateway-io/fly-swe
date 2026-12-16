"""One FIX or DIAGNOSE task, run in its own short-lived interpreter.

Running a task imports LiteLLM and mini-SWE-agent (~200 MB of RSS, plus
LiteLLM's model cost map and its refresh thread). Python never unloads an
imported module, so in the long-lived worker that memory stayed for the
process lifetime after the first task (issue #48). The worker therefore runs
each such task here:

    python -m issue_agent.runner.task_process <task-id> <fix|diagnose>

and the memory goes back to the OS when this process exits. The worker has
already claimed the task (status ``running``), checked its guards and resolved
its action; this process loads the same settings from the environment and
``config.yaml``, opens the SQLite store and the provider registry itself, and
hands the task to the runner exactly as the worker used to in-process.

Exit status: 0 when the runner returned (whatever the task's outcome, which
the runner records in the store), 1 on an unhandled exception (the traceback
goes to stderr), 2 on bad arguments, 3 when the task is not in the store.
"""

from __future__ import annotations

import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from issue_agent.config import get_settings
from issue_agent.hardening import make_undumpable
from issue_agent.logging import get_logger, setup_logging
from issue_agent.observability.prometheus_metrics import init_metrics
from issue_agent.policy.label_router import LabelAction
from issue_agent.providers.registry import ProviderRegistry
from issue_agent.queue.store import SQLiteStore

if TYPE_CHECKING:
    from issue_agent.config import Settings

logger = get_logger(__name__)

MODULE = "issue_agent.runner.task_process"

# The actions that need the agent stack; the worker handles the others
# (skip, triage) in-process, since they never import it.
ISOLATED_ACTIONS = frozenset({LabelAction.FIX, LabelAction.DIAGNOSE})

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_TASK_NOT_FOUND = 3


def run(
    task_id: str,
    action: LabelAction,
    *,
    settings: Settings,
    store: SQLiteStore,
    registry: ProviderRegistry,
) -> int:
    """Hand the task to its runner. The runner imports are local: they are
    what this process exists to pay for."""
    task = store.get_task(task_id)
    if task is None:
        logger.error("task_process_task_not_found", task_id=task_id)
        return EXIT_TASK_NOT_FOUND
    plugin = registry.get(task.provider_instance)

    if action is LabelAction.DIAGNOSE:
        from issue_agent.runner.diagnose import run_diagnosis

        run_diagnosis(store, task, settings, plugin)
    else:
        from issue_agent.runner import executor

        executor.run_task(store, task, settings, plugin)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    actions = {a.value: a for a in ISOLATED_ACTIONS}
    if len(args) != 2 or args[1] not in actions:
        print(
            f"usage: python -m {MODULE} <task-id> <{'|'.join(sorted(actions))}>",
            file=sys.stderr,
        )
        return EXIT_USAGE

    # The worker decides this process's lifetime. On a deploy, honcho sends
    # SIGTERM to the whole process group: the in-process worker used to finish
    # the task at hand and only then stop, so this process keeps running
    # too, until the task ends or the platform's SIGKILL (the run is then an
    # orphan, requeued on the next boot, as before).
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    # This process holds the worker's secrets and is the parent of every
    # command the agent runs (hardening.py).
    make_undumpable()
    settings = get_settings()
    setup_logging(settings.log_level, settings.agent_name)
    init_metrics(settings)
    store = SQLiteStore(str(Path(settings.data_dir) / "issue_agent.db"))
    try:
        return run(
            args[0],
            actions[args[1]],
            settings=settings,
            store=store,
            registry=ProviderRegistry.from_settings(settings),
        )
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
