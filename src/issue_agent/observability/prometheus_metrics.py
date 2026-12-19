from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    start_http_server,
)
from prometheus_client.multiprocess import MultiProcessCollector

if TYPE_CHECKING:
    from issue_agent.config import Settings

# Multiprocess mode (issue #49): prometheus_client keeps samples in a
# per-process registry, and the exporter runs only in the web process, so
# observations made in the worker — and in the short-lived FIX/DIAGNOSE
# task children (runner/task_process.py) — would never be served. With
# PROMETHEUS_MULTIPROC_DIR set (fly.toml [env], a directory on the volume)
# every process writes its samples to files there, and the exporter
# aggregates them with a MultiProcessCollector (metrics_registry below).
# Without the env var (tests, single-process dev runs) the in-process
# registry is served as before.
_MULTIPROC_DIR_ENV_VARS = ("PROMETHEUS_MULTIPROC_DIR", "prometheus_multiproc_dir")


def multiproc_dir() -> str | None:
    """The prometheus_client multiprocess directory, or None in single-process
    mode."""
    for name in _MULTIPROC_DIR_ENV_VARS:
        value = os.environ.get(name)
        if value:
            return value
    return None


def ensure_multiproc_dir() -> None:
    """Create the multiprocess directory if that mode is enabled.

    prometheus_client mmap-opens one file per (metric kind, pid) in it as soon
    as a metric is constructed, so it must exist before this module builds its
    metrics; the call after these definitions runs at import time, before the
    first metric is created. Counter and histogram files outlive their
    (task-child) process on purpose: the exporter sums them, so totals survive
    the child that recorded them.
    """
    path = multiproc_dir()
    if path is not None:
        Path(path).mkdir(parents=True, exist_ok=True)


def metrics_registry() -> CollectorRegistry:
    """The registry the exporter serves: the shared files of every process in
    multiprocess mode, this process's own registry otherwise."""
    path = multiproc_dir()
    if path is None:
        return REGISTRY
    Path(path).mkdir(parents=True, exist_ok=True)
    registry = CollectorRegistry()
    MultiProcessCollector(registry, path=path)
    return registry


# Every process that imports this module constructs the metrics below (and so
# opens its files) at import time: create the directory first. A no-op without
# PROMETHEUS_MULTIPROC_DIR (tests, single-process dev runs).
ensure_multiproc_dir()

tasks_total = Counter(
    "issue_agent_tasks_total",
    "Total tasks processed by status",
    ["status", "provider_instance", "repo"],
)

llm_cost_usd_total = Counter(
    "issue_agent_llm_cost_usd_total",
    "Total LLM cost in USD",
    ["provider_instance", "repo"],
)

# In multiprocess mode (see metrics_registry below) every process writes to
# its own file and the exporter merges them: ``max`` keeps one series per
# label set instead of one per pid, so the web and the worker don't publish
# two different queue depths.
queue_depth = Gauge(
    "issue_agent_queue_depth",
    "Current number of pending tasks in the queue",
    multiprocess_mode="max",
)

budget_used_today_usd = Gauge(
    "issue_agent_budget_used_today_usd",
    "Total budget used today in USD",
    ["provider_instance", "repo"],
    multiprocess_mode="max",
)

# Cardinality stays bounded: one series per repo, mirroring
# the existing repo-labelled metrics. Every repo-labelled
# metric also carries `provider_instance`: the same owner/name can live on two
# forges (PRD Phase 4).
issue_work_resumes_total = Counter(
    "issue_agent_issue_work_resumes_total",
    "Number of times an issue_work item was resumed (a later FIX run picked "
    "up an already-open work item)",
    ["provider_instance", "repo"],
)

issue_work_attempts = Histogram(
    "issue_agent_issue_work_attempts",
    "Attempts an issue_work item took before it closed",
    ["provider_instance", "repo"],
    buckets=[1, 2, 3, 4, 5, 10],
)

issues_closed_total = Counter(
    "issue_agent_issues_closed_total",
    "Issues closed on the forge, by the forge's closing reason (completed, "
    "not_planned, duplicate; unknown when the forge doesn't say)",
    ["closed_as", "provider_instance", "repo"],
)

ci_monitor_outcomes_total = Counter(
    "issue_agent_ci_monitor_outcomes_total",
    "CI monitor verdicts on watched commits, by outcome (passed, "
    "fix_enqueued, exhausted, infra_failure, no_ci, conflicted, timed_out, cancelled)",
    ["outcome", "provider_instance", "repo"],
)

# Buckets are configurable (config.yaml `metrics:`); these Histograms are
# created lazily by init_metrics() instead of at import time, since
# prometheus_client bakes the bucket boundaries in at construction.
task_duration_seconds: Histogram | None = None
iterations: Histogram | None = None

_DEFAULT_TASK_DURATION_BUCKETS = [1, 5, 10, 30, 60, 120, 300, 600]
_DEFAULT_ITERATION_BUCKETS = [1, 5, 10, 20, 50, 100]


def init_metrics(settings: Settings) -> None:
    """Create the config-dependent Histograms. Call once at process startup,
    before any observe_task_result() call."""
    global task_duration_seconds, iterations

    if task_duration_seconds is None:
        task_duration_seconds = Histogram(
            "issue_agent_task_duration_seconds",
            "Task execution duration in seconds",
            buckets=settings.metrics_task_duration_buckets,
        )
    if iterations is None:
        iterations = Histogram(
            "issue_agent_iterations",
            "Number of iterations per task",
            buckets=settings.metrics_iteration_buckets,
        )


def observe_task_result(
    status: str,
    duration: float,
    cost: float,
    iteration_count: int,
    repo: str,
    *,
    provider_instance: str,
) -> None:
    tasks_total.labels(status=status, provider_instance=provider_instance, repo=repo).inc()
    if task_duration_seconds is not None:
        task_duration_seconds.observe(duration)
    llm_cost_usd_total.labels(provider_instance=provider_instance, repo=repo).inc(cost)
    if iterations is not None:
        iterations.observe(iteration_count)


def observe_resume(repo: str, *, provider_instance: str) -> None:
    issue_work_resumes_total.labels(provider_instance=provider_instance, repo=repo).inc()


def observe_issue_work_closed(repo: str, attempts: int, *, provider_instance: str) -> None:
    issue_work_attempts.labels(provider_instance=provider_instance, repo=repo).observe(attempts)


def observe_issue_closed(closed_as: str | None, repo: str, *, provider_instance: str) -> None:
    issues_closed_total.labels(
        closed_as=closed_as or "unknown", provider_instance=provider_instance, repo=repo
    ).inc()


def observe_ci_outcome(outcome: str, repo: str, *, provider_instance: str) -> None:
    ci_monitor_outcomes_total.labels(
        outcome=outcome, provider_instance=provider_instance, repo=repo
    ).inc()


def set_queue_depth(n: int) -> None:
    queue_depth.set(n)


def set_budget_used(cost: float, repo: str, *, provider_instance: str) -> None:
    budget_used_today_usd.labels(provider_instance=provider_instance, repo=repo).set(cost)


_metrics_server_started: set[int] = set()


def start_metrics_server(port: int) -> None:
    if port in _metrics_server_started:
        return
    start_http_server(port, registry=metrics_registry())
    _metrics_server_started.add(port)
