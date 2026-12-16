"""The worker's task process through a real child interpreter (issue #48).

Cheap on purpose: the task is not in the store, so the child loads its
settings from the environment and ``CONFIG_FILE``, opens the store and exits
3 before any runner (and so LiteLLM) is imported. The runner dispatch itself
is covered in tests/unit/test_task_process.py.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

from issue_agent.queue.store import SQLiteStore
from issue_agent.runner import task_process

if TYPE_CHECKING:
    from pathlib import Path


def _child_env(tmp_path: Path) -> dict[str, str]:
    config = tmp_path / "config.yaml"
    config.write_text("providers:\n  github:\n    type: github\n    app_id: 123\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PROVIDERS__")}
    env.update(
        CONFIG_FILE=str(config),
        DATA_DIR=str(tmp_path),
        LLM_API_KEY="sk-test",
        PROVIDERS__GITHUB__WEBHOOK_SECRET="s",
        PROVIDERS__GITHUB__APP_PRIVATE_KEY="k",
    )
    return env


def test_real_child_reports_a_task_missing_from_its_store(tmp_path: Path) -> None:
    store = SQLiteStore(str(tmp_path / "issue_agent.db"))
    store.init()
    store.close()

    proc = subprocess.run(
        [sys.executable, "-m", task_process.MODULE, "no-such-task", "fix"],
        env=_child_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == task_process.EXIT_TASK_NOT_FOUND, proc.stderr
    assert "task_process_task_not_found" in proc.stdout + proc.stderr


def test_real_child_rejects_bad_arguments(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", task_process.MODULE, "task-id", "triage_only"],
        env=_child_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == task_process.EXIT_USAGE
    assert "usage:" in proc.stderr
