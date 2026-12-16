"""Multiprocess Prometheus export (issue #49).

The exporter runs only in the web process, while the samples are taken in the
worker and in the short-lived FIX/DIAGNOSE task children. With
``PROMETHEUS_MULTIPROC_DIR`` set, each process writes its samples to files in
that directory and ``metrics_registry()`` gives the exporter a registry that
aggregates them; without it (tests, single-process dev runs) the in-process
registry is served as before.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

from prometheus_client import REGISTRY, generate_latest

from issue_agent.observability import prometheus_metrics as pm

if TYPE_CHECKING:
    import pytest


_CHILD_SCRIPT = (
    "from issue_agent.observability.prometheus_metrics import observe_task_result; "
    "observe_task_result("
    "'succeeded', 12.0, 1.25, 4, 'owner/repo', provider_instance='github')"
)


def _clear_multiproc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(pm._MULTIPROC_DIR_ENV_VARS[0], raising=False)
    monkeypatch.delenv(pm._MULTIPROC_DIR_ENV_VARS[1], raising=False)


def _run_child(script: str, path) -> None:
    """Run `script` in a child interpreter with multiprocess mode enabled —
    the way the worker and every FIX/DIAGNOSE task child run."""
    env = {**os.environ, pm._MULTIPROC_DIR_ENV_VARS[0]: str(path)}
    subprocess.run([sys.executable, "-c", script], env=env, check=True)


class TestMultiprocDir:
    def test_is_none_without_the_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_multiproc_env(monkeypatch)
        assert pm.multiproc_dir() is None

    def test_reads_the_env_var(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        path = tmp_path / "prometheus-multiproc"
        monkeypatch.setenv(pm._MULTIPROC_DIR_ENV_VARS[0], str(path))
        assert pm.multiproc_dir() == str(path)

    def test_is_created_by_importing_the_module(self, tmp_path) -> None:
        """The metrics build their storage at import time, so the directory
        must exist before any process imports the module — no process may have
        to create it first."""
        path = tmp_path / "prometheus-multiproc"
        _run_child("import issue_agent.observability.prometheus_metrics", path)
        assert path.is_dir()

    def test_is_not_created_without_the_env_var(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.delenv(pm._MULTIPROC_DIR_ENV_VARS[0], raising=False)
        pm.ensure_multiproc_dir()
        assert list(tmp_path.iterdir()) == []


class TestMetricsRegistry:
    def test_serves_the_process_registry_without_multiproc_dir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_multiproc_env(monkeypatch)
        assert pm.metrics_registry() is REGISTRY

    def test_serves_a_multiprocess_collector_with_multiproc_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        path = tmp_path / "prometheus-multiproc"
        monkeypatch.setenv(pm._MULTIPROC_DIR_ENV_VARS[0], str(path))
        registry = pm.metrics_registry()
        assert registry is not REGISTRY
        assert path.is_dir()
        # The collector reads the directory at scrape time, so an empty one is
        # fine: it serves no samples until a process writes some.
        assert generate_latest(registry) == b""


class TestWorkerSamplesReachTheExporter:
    def test_other_process_samples_are_aggregated(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """Regression (issue #49): observations from another process — the
        worker, or a task child — must reach the registry the exporter
        serves."""
        path = tmp_path / "prometheus-multiproc"
        _run_child(_CHILD_SCRIPT, path)

        monkeypatch.setenv(pm._MULTIPROC_DIR_ENV_VARS[0], str(path))
        body = generate_latest(pm.metrics_registry()).decode("utf-8")

        tasks_lines = [
            line for line in body.splitlines() if line.startswith("issue_agent_tasks_total{")
        ]
        assert len(tasks_lines) == 1
        assert 'status="succeeded"' in tasks_lines[0]
        assert 'provider_instance="github"' in tasks_lines[0]
        assert 'repo="owner/repo"' in tasks_lines[0]
        assert tasks_lines[0].endswith(" 1.0")

        cost_lines = [
            line for line in body.splitlines() if line.startswith("issue_agent_llm_cost_usd_total{")
        ]
        assert len(cost_lines) == 1
        assert cost_lines[0].endswith(" 1.25")

    def test_gauge_samples_merge_without_pid_labels(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """In multiprocess mode every process would otherwise publish its own
        series (one per pid), so the web and the worker would report two
        different queue depths: gauges merge with ``max``."""
        path = tmp_path / "prometheus-multiproc"
        script = (
            "from issue_agent.observability.prometheus_metrics import set_queue_depth; "
            "set_queue_depth(2)"
        )
        _run_child(script, path)

        monkeypatch.setenv(pm._MULTIPROC_DIR_ENV_VARS[0], str(path))
        body = generate_latest(pm.metrics_registry()).decode("utf-8")
        lines = [line for line in body.splitlines() if line.startswith("issue_agent_queue_depth")]
        assert len(lines) == 1
        assert lines[0].endswith(" 2.0")
