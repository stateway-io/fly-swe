from __future__ import annotations

import contextlib
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.baskets import Action, ClassifierService
from issue_agent.config import Settings, get_settings
from issue_agent.core.models import TriggerKind
from issue_agent.hardening import make_undumpable
from issue_agent.logging import bind_context, get_logger, setup_logging
from issue_agent.observability.alerts import send_budget_alert
from issue_agent.observability.audit import (
    prune_old_audit_files,
    write_audit_entry,
)
from issue_agent.observability.ci_monitor import run_ci_monitor
from issue_agent.observability.cleanup import reconcile_issue_work, run_maintenance
from issue_agent.observability.prometheus_metrics import (
    init_metrics,
    observe_task_result,
)
from issue_agent.policy.guards import (
    check_author_allowed,
    check_comment_author_allowed,
    check_daily_budget,
    check_repo_allowed,
    validate_task_payload,
)
from issue_agent.policy.label_router import LABEL_AGENT_SKIP, LabelAction, classify_labels
from issue_agent.policy.trust import actor_trusted, is_trusted_actor
from issue_agent.providers.registry import ProviderRegistry
from issue_agent.queue.models import Task, TaskStatus
from issue_agent.queue.store import SQLiteStore
from issue_agent.runner import task_process
from issue_agent.triage.builder import build_triage_comment

if TYPE_CHECKING:
    from issue_agent.core.models import TriggerEvent
    from issue_agent.providers.base import ProviderPlugin

logger = get_logger(__name__)

_RUNNING = True

# Tracks which (date, scope) pairs have already triggered a budget-exceeded
# alert, so a repo stuck against its daily cap doesn't spam the webhook once
# per blocked task — each scope still gets its own alert, independently.
_budget_alerted: dict[str, str] = {}


def _utcnow() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}"[:3] + "Z"


def _threshold_ts(seconds_ago: int) -> str:
    ts = datetime.now(UTC).timestamp() - seconds_ago
    dt = datetime.fromtimestamp(ts, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond:06d}"[:3] + "Z"


def _compute_backoff(retry_count: int, schedule: list[int]) -> int:
    idx = max(retry_count, 0)
    return schedule[min(idx, len(schedule) - 1)]


def _signal_handler(signum: int, frame: Any | None) -> None:
    global _RUNNING
    _RUNNING = False
    sig_logger = get_logger("signal")
    sig_logger.info("shutdown_requested", signal=signal.Signals(signum).name)


def _recover_orphan(store: SQLiteStore, settings: Settings, task: Task) -> bool:
    """Requeue one task that stopped running without reaching a final state
    (the machine restarted mid-run, or its task process was killed): back to
    pending with one more retry, or failed once ``max_task_retries`` is spent.
    True when it was requeued."""
    task_log = bind_context(logger, task_id=task.id)

    if task.retry_count >= settings.max_task_retries:
        store.update_status(
            task.id,
            TaskStatus.FAILED_TERMINAL,
            error="exceeded_recovery_retries",
        )
        store.append_task_event(
            task.id,
            "orphaned_recovery",
            {
                "action": "failed_terminal",
                "reason": "exceeded_recovery_retries",
                "last_heartbeat": task.heartbeat_at,
                "retry_count": task.retry_count,
            },
        )
        write_audit_entry(
            settings.data_dir,
            {
                "event": "orphan_recovery",
                "task_id": task.id,
                "provider_instance": task.provider_instance,
                "action": "failed_terminal",
                "reason": "exceeded_recovery_retries",
                "retry_count": task.retry_count,
            },
            level="error",
        )
        task_log.warning(
            "orphan_recovery_exhausted",
            retry_count=task.retry_count,
            last_heartbeat=task.heartbeat_at,
        )
        return False

    workspace = Path(settings.data_dir) / "workspaces" / task.id
    if workspace.exists():
        import shutil

        shutil.rmtree(workspace, ignore_errors=True)

    try:
        store.reset_to_pending(task.id, task.retry_count + 1)
    except sqlite3.IntegrityError:
        task_log.warning(
            "orphan_recovery_conflict",
            repo=task.repo,
            issue_number=task.issue_number,
            trigger_kind=task.trigger_kind,
        )
        store.update_status(
            task.id,
            TaskStatus.FAILED_TERMINAL,
            error="orphan_recovery_conflict",
        )
        store.append_task_event(
            task.id,
            "orphaned_recovery",
            {
                "action": "failed_terminal",
                "reason": "conflict_already_pending",
                "retry_count": task.retry_count,
                "last_heartbeat": task.heartbeat_at,
            },
        )
        write_audit_entry(
            settings.data_dir,
            {
                "event": "orphan_recovery",
                "task_id": task.id,
                "provider_instance": task.provider_instance,
                "action": "failed_terminal",
                "reason": "conflict_already_pending",
            },
            level="error",
        )
        return False

    store.append_task_event(
        task.id,
        "orphaned_recovery",
        {
            "action": "reset_to_pending",
            "retry_count": task.retry_count + 1,
            "last_heartbeat": task.heartbeat_at,
        },
    )
    write_audit_entry(
        settings.data_dir,
        {
            "event": "orphan_recovery",
            "task_id": task.id,
            "provider_instance": task.provider_instance,
            "action": "reset_to_pending",
            "retry_count": task.retry_count + 1,
        },
        level="warn",
    )

    task_log.info(
        "orphan_recovered",
        retry_count=task.retry_count + 1,
    )
    return True


def run_orphan_recovery(store: SQLiteStore, settings: Settings) -> int:
    threshold = _threshold_ts(settings.orphan_timeout_seconds)
    orphans = store.find_orphaned_tasks(threshold)
    if not orphans:
        return 0

    recovered = sum(_recover_orphan(store, settings, task) for task in orphans)

    if recovered:
        log = bind_context(logger)
        log.info(
            "orphan_recovery_complete",
            recovered=recovered,
            total=len(orphans),
        )

    return recovered


def _write_task_audit(
    settings: Settings,
    task: Task,
    outcome: str,
    level: str = "info",
    **extra: Any,
) -> None:
    write_audit_entry(
        settings.data_dir,
        {
            "event": "task_processed",
            "task_id": task.id,
            "provider_instance": task.provider_instance,
            "repo": task.repo,
            "issue_number": task.issue_number,
            "trigger_kind": task.trigger_kind.value,
            "label_category": task.label_category,
            "outcome": outcome,
            **extra,
        },
        level=level,
    )


_blocked_reasons: dict[str, str] = {
    "payload": "The webhook payload is invalid.",
    "repo": "The repository is not on the allowlist.",
    "author": "The issue author is not on the allowlist.",
    "budget": "The agent's daily budget has been exceeded.",
    "skip": "The issue was classified as out of scope by the label policy.",
}


def _build_blocked_comment(task: Task, reason: str, agent_name: str) -> str:
    return (
        f"🤖 **{agent_name}** — task not processed.\n\n"
        f"{reason}\n\n"
        f"Cost: US$ 0.00 | Iterations: 0\n\n"
        f"---\nTask: `{task.id}`"
    )


def _build_retry_exhausted_comment(
    task: Task, agent_name: str, resumable_branch: str | None = None
) -> str:
    resume_note = (
        f"The partial work is saved on branch `{resumable_branch}`; comment "
        f"on the issue to resume from it.\n\n"
        if resumable_branch
        else ""
    )
    return (
        f"🤖 **{agent_name}** — task cancelled after repeated failures.\n\n"
        f"The task was aborted after {task.retry_count} unsuccessful attempts. "
        f"Transient errors (GitHub 5xx, provider 429, network timeout) "
        f"persisted beyond the retry limit.\n\n"
        f"{resume_note}"
        f"Cost: US$ {task.cost_usd:.2f} | Iterations: {task.iterations}\n\n"
        f"---\nTask: `{task.id}` | _#{task.issue_number}_"
    )


def _post_blocked_comment(
    task: Task, settings: Settings, plugin: ProviderPlugin, guard: str, task_log: Any
) -> None:
    try:
        reason = _blocked_reasons.get(guard, "Motivo desconhecido.")
        comment = _build_blocked_comment(task, reason, settings.agent_name)
        plugin.client(task.repo).post_comment(task.issue_number, comment)
    except Exception:
        task_log.warning("blocked_comment_failed", guard=guard)


# How many of the issue's most recent comments the triage dedupe check
# reads. The forge adapters fetch the thread and slice client-side, so this
# stays one API call; it only needs to reach this service's own triage
# reply, which is posted right after the issue appears.
_TRIAGE_DEDUPE_COMMENT_LIMIT = 100


def _triage_comment_marker(comment: str) -> str:
    """The heading line of a templated triage comment — the stable marker
    the duplicate check looks for among the issue's existing comments."""
    return comment.splitlines()[0].strip() if comment else ""


def _own_triage_comment_already_posted(
    plugin: ProviderPlugin, task: Task, marker: str, task_log: Any
) -> bool:
    """True when this service already commented on the issue with the same
    triage marker heading.

    The triage reply must be at most once per issue (issue #58). GitHub
    fires ``issues.opened`` and ``issues.labeled`` for one issue creation,
    and the webhook's creation-task guard
    (``insert_task_unless_active_creation_task()``) only covers the first
    task while it is still pending/running. A triage-only task finishes in
    about a second — no agent run, one API comment — so the second
    delivery, arriving a couple of seconds later, slips past the guard,
    enqueues a duplicate task and posts the identical comment twice.
    Checking the issue's comments before posting makes the reply
    idempotent whichever path produced the duplicate task (a re-delivered
    event with a fresh delivery id, orphan recovery re-running a triage
    task after a restart, ...).

    Best effort: a forge error while reading the thread must not silence
    the triage reply — it only skips the dedupe. If the forge is really
    down, the post below fails too and is handled as before.
    """
    try:
        comments = plugin.client(task.repo).list_comments(
            task.issue_number, _TRIAGE_DEDUPE_COMMENT_LIMIT
        )
    except Exception:
        task_log.warning("triage_dedupe_check_failed")
        return False
    return any(c.author.is_self and marker in c.body.splitlines() for c in comments)


def _retry_policy(task: Task, settings: Settings) -> tuple[list[int], int]:
    """``(backoff schedule, max retries)`` for a recoverable task. A task
    the classifier couldn't judge (``on_error: retry``) waits on the
    classifier's own schedule and gets one retry per delay in it."""
    if task.error == CLASSIFIER_ERROR:
        route = settings.route_for(task.provider_instance, task.repo)
        schedule = list(settings.classifier_profile(route).backoff_schedule_seconds)
        if schedule:
            return schedule, len(schedule)
    return settings.backoff_schedule_seconds, settings.max_task_retries


def run_retry_recovery(store: SQLiteStore, settings: Settings, registry: ProviderRegistry) -> int:
    tasks = store.find_recoverable_tasks()
    if not tasks:
        return 0

    recovered = 0
    now = datetime.now(UTC)

    for task in tasks:
        task_log = bind_context(logger, task_id=task.id)

        completed_at: datetime | None = None
        if task.completed_at:
            with contextlib.suppress(ValueError, AttributeError):
                completed_at = datetime.fromisoformat(task.completed_at.replace("Z", "+00:00"))

        if completed_at is None:
            continue

        elapsed = (now - completed_at).total_seconds()
        schedule, max_retries = _retry_policy(task, settings)
        backoff = _compute_backoff(task.retry_count, schedule)

        if elapsed < backoff:
            continue

        if task.retry_count >= max_retries:
            store.update_status(
                task.id,
                TaskStatus.FAILED_TERMINAL,
                error="exhausted_retries",
            )
            store.append_task_event(
                task.id,
                "retry_exhausted",
                {
                    "action": "failed_terminal",
                    "reason": "exhausted_retries",
                    "retry_count": task.retry_count,
                    "elapsed_seconds": elapsed,
                    "backoff_seconds": backoff,
                },
            )
            _write_task_audit(
                settings,
                task,
                "failed_terminal",
                level="error",
                error="exhausted_retries",
                retry_count=task.retry_count,
                elapsed_seconds=elapsed,
                backoff_seconds=backoff,
            )
            task_log.warning(
                "retry_exhausted",
                retry_count=task.retry_count,
                elapsed_seconds=elapsed,
            )

            try:
                work = store.get_issue_work(task.provider_instance, task.repo, task.issue_number)
                resumable_branch = work.work_branch if work and work.state == "open" else None
                comment = _build_retry_exhausted_comment(
                    task, settings.agent_name, resumable_branch or None
                )
                plugin = registry.get(task.provider_instance)
                plugin.client(task.repo).post_comment(task.issue_number, comment)
            except Exception:
                task_log.warning("retry_exhausted_comment_failed")
        else:
            store.reset_to_pending(task.id, task.retry_count + 1)
            store.append_task_event(
                task.id,
                "retry_recovery",
                {
                    "action": "reset_to_pending",
                    "retry_count": task.retry_count + 1,
                    "elapsed_seconds": elapsed,
                    "backoff_seconds": backoff,
                },
            )
            _write_task_audit(
                settings,
                task,
                "retry_recovery",
                level="warn",
                retry_count=task.retry_count + 1,
                elapsed_seconds=elapsed,
                backoff_seconds=backoff,
            )
            task_log.info(
                "retry_recovered",
                retry_count=task.retry_count + 1,
                elapsed_seconds=elapsed,
            )
            recovered += 1

    if recovered:
        log = bind_context(logger)
        log.info(
            "retry_recovery_complete",
            recovered=recovered,
            total=len(tasks),
        )

    return recovered


def _abort_untrusted_actor(
    store: SQLiteStore,
    settings: Settings,
    task: Task,
    action: LabelAction,
    actor: str,
    task_log: Any,
) -> None:
    """The trust gate refused the run. Silent on the issue, like the
    comment-author filter: an outsider's every comment must not buy a reply."""
    reason = "actor_not_trusted"
    store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=reason)
    store.append_task_event(
        task.id,
        "state_change",
        {"from": "running", "to": "aborted_policy", "reason": reason, "action": action.value},
    )
    _write_task_audit(
        settings, task, "aborted_policy", level="warn", guard="trust_gate", error=reason
    )
    task_log.warning("guard_blocked", guard="trust_gate", reason=reason, actor=actor)
    observe_task_result(
        "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
    )


CLASSIFIER_ERROR = "classifier_error"
HELD_BY_CLASSIFIER = "held_by_classifier"
COMMENT_NOT_A_REQUEST = "comment_not_a_request"


def _build_hold_comment(agent_name: str) -> str:
    """Says nothing about why: naming the check that fired would tell an
    attacker how to rephrase. The reason is in the log only."""
    return (
        f"🤖 **{agent_name}** — waiting for a maintainer.\n\n"
        "Thanks for reaching out. A maintainer will take a look before the "
        "agent starts any work here."
    )


def _apply_abuse_triage(
    store: SQLiteStore,
    settings: Settings,
    task: Task,
    trigger: TriggerEvent,
    action: LabelAction,
    plugin: ProviderPlugin,
    classifier: ClassifierService,
    task_log: Any,
) -> LabelAction | None:
    """The ``abuse_triage`` basket in front of a FIX/DIAGNOSE run. Returns
    the action to carry on with, or None when the task ended here (held,
    failed, or waiting to retry).

    Skipped for the harness's own follow-ups (a CI failure) and for a
    trusted actor — row 1 of the basket's table: a maintainer's label or
    comment is how a held issue is released."""
    from issue_agent.classifiers.tables.abuse_triage import NAME, build_state

    route = settings.route_for(task.provider_instance, task.repo)
    if trigger.kind is TriggerKind.CI_FAILED or not classifier.enabled(NAME, route):
        return action
    trusted, _ = is_trusted_actor(
        trigger, settings, lambda login: plugin.client(task.repo).author_permission(login)
    )
    if trusted:
        return action

    decision = classifier.decide(
        NAME,
        build_state(trigger),
        route=route,
        task_id=task.id,
        repo=task.repo,
        issue_number=task.issue_number,
        provider_instance=task.provider_instance,
    )
    match decision.action:
        case Action.PROCEED:
            return action
        case Action.TRIAGE_ONLY:
            task_log.info("classifier_triage_only", basket=NAME, action=action.value)
            return LabelAction.TRIAGE_ONLY
        case Action.RETRY | Action.FAIL:
            _end_on_classifier_error(store, settings, task, NAME, decision.action)
            return None
        case _:
            # HOLD / HOLD_SILENT (WITHHOLD is the leak gate's, never this
            # basket's; held the same way, fail closed).
            _hold_for_maintainer(
                store,
                settings,
                task,
                plugin,
                task_log,
                reply=decision.action is not Action.HOLD_SILENT,
            )
            return None


def _end_on_classifier_error(
    store: SQLiteStore, settings: Settings, task: Task, basket: str, action: Action
) -> None:
    """A failed classifier call under ``on_error: retry`` (the task waits
    for the retry sweep, on the classifier's own schedule) or ``fail``."""
    if action is Action.RETRY:
        status, level = TaskStatus.FAILED_RECOVERABLE, "warn"
    else:
        status, level = TaskStatus.FAILED_TERMINAL, "error"
    store.update_status(task.id, status, error=CLASSIFIER_ERROR)
    store.append_task_event(
        task.id,
        "state_change",
        {"from": "running", "to": status.value, "reason": CLASSIFIER_ERROR},
    )
    _write_task_audit(
        settings, task, status.value, level=level, guard=basket, error=CLASSIFIER_ERROR
    )
    if status is TaskStatus.FAILED_TERMINAL:
        observe_task_result(
            "failed", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
        )


def _apply_comment_intent(
    store: SQLiteStore,
    settings: Settings,
    task: Task,
    trigger: TriggerEvent,
    classifier: ClassifierService,
    task_log: Any,
) -> bool:
    """The ``comment_intent`` basket in front of a run a new comment
    started. Returns False when the task ended here: the comment asked for
    nothing (dropped silently, like a comment from a filtered author), or
    the call failed under ``on_error: retry``/``fail``."""
    from issue_agent.classifiers.tables.comment_intent import NAME, build_state

    route = settings.route_for(task.provider_instance, task.repo)
    if trigger.kind is not TriggerKind.COMMENT_ADDED or not classifier.enabled(NAME, route):
        return True
    decision = classifier.decide(
        NAME,
        build_state(trigger),
        route=route,
        task_id=task.id,
        repo=task.repo,
        issue_number=task.issue_number,
        provider_instance=task.provider_instance,
    )
    if decision.action in (Action.RETRY, Action.FAIL):
        _end_on_classifier_error(store, settings, task, NAME, decision.action)
        return False
    if decision.action is not Action.DROP:
        return True
    store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=COMMENT_NOT_A_REQUEST)
    store.append_task_event(
        task.id,
        "state_change",
        {"from": "running", "to": "aborted_policy", "reason": COMMENT_NOT_A_REQUEST},
    )
    _write_task_audit(
        settings, task, "aborted_policy", level="info", guard=NAME, error=COMMENT_NOT_A_REQUEST
    )
    task_log.info("comment_not_a_request", basket=NAME)
    observe_task_result(
        "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
    )
    return False


def _hold_for_maintainer(
    store: SQLiteStore,
    settings: Settings,
    task: Task,
    plugin: ProviderPlugin,
    task_log: Any,
    *,
    reply: bool,
) -> None:
    """No run. ``agent-skip`` goes on the issue, so the hold shows and a
    maintainer releases it by removing the label (which routes as a request
    for a run, with the maintainer as the trusted actor)."""
    store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=HELD_BY_CLASSIFIER)
    store.append_task_event(
        task.id,
        "state_change",
        {"from": "running", "to": "aborted_policy", "reason": HELD_BY_CLASSIFIER},
    )
    _write_task_audit(
        settings,
        task,
        "aborted_policy",
        level="warn",
        guard="classifier",
        error=HELD_BY_CLASSIFIER,
    )
    task_log.warning("guard_blocked", guard="classifier", reason=HELD_BY_CLASSIFIER)
    client = plugin.client(task.repo)
    try:
        client.add_labels(task.issue_number, [LABEL_AGENT_SKIP])
    except Exception:
        task_log.warning("classifier_hold_label_failed")
    if reply:
        try:
            client.post_comment(task.issue_number, _build_hold_comment(settings.agent_name))
        except Exception:
            task_log.warning("classifier_hold_comment_failed")
    observe_task_result(
        "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
    )


def _run_task_process(
    store: SQLiteStore,
    task: Task,
    action: LabelAction,
    settings: Settings,
    task_log: Any,
) -> None:
    """Run a FIX/DIAGNOSE task in its own interpreter (runner/task_process.py)
    and wait for it, so the agent stack's memory leaves with that process
    (issue #48). Its stdout/stderr (structured logs) go straight to ours.

    An exit status > 0 is an unhandled exception in the runner, raised here
    so ``run_task`` fails the task exactly as it did in-process. A process
    killed by a signal (the OOM killer, most likely) is what a machine
    restart mid-run used to be: an orphan, requeued with one more retry."""
    cmd = [sys.executable, "-m", task_process.MODULE, task.id, action.value]
    returncode = subprocess.run(cmd, check=False).returncode
    if returncode == 0:
        return
    if returncode > 0:
        raise RuntimeError(f"task process exited with status {returncode}")

    signame = _signal_name(-returncode)
    task_log.error("task_process_killed", signal=signame)
    store.append_task_event(task.id, "error", {"error": "task_process_killed", "signal": signame})
    current = store.get_task(task.id)
    if current is not None and current.status is TaskStatus.RUNNING:
        _recover_orphan(store, settings, current)


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return str(signum)


def run_task(
    store: SQLiteStore,
    task: Task,
    settings: Settings,
    registry: ProviderRegistry,
    classifier: ClassifierService | None = None,
) -> None:
    task_log = bind_context(
        logger,
        task_id=task.id,
        issue_number=task.issue_number,
        repo=task.repo,
    )

    try:
        plugin = registry.get(task.provider_instance)
        store.append_task_event(
            task.id,
            "state_change",
            {"from": "pending", "to": "running"},
        )

        ok, msg = validate_task_payload(task)
        if not ok:
            store.update_status(task.id, TaskStatus.FAILED_TERMINAL, error=msg)
            store.append_task_event(
                task.id,
                "state_change",
                {"from": "running", "to": "failed_terminal", "reason": msg},
            )
            _write_task_audit(
                settings, task, "failed_terminal", level="warn", guard="payload", error=msg
            )
            task_log.warning("guard_blocked", guard="payload", reason=msg)
            _post_blocked_comment(task, settings, plugin, "payload", task_log)
            observe_task_result(
                "failed", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
            )
            return

        ok, msg = check_repo_allowed(task, settings)
        if not ok:
            store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=msg)
            store.append_task_event(
                task.id,
                "state_change",
                {"from": "running", "to": "aborted_policy", "reason": msg},
            )
            _write_task_audit(
                settings, task, "aborted_policy", level="warn", guard="repo", error=msg
            )
            task_log.warning("guard_blocked", guard="repo", reason=msg)
            _post_blocked_comment(task, settings, plugin, "repo", task_log)
            observe_task_result(
                "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
            )
            return

        ok, msg = check_author_allowed(task, settings)
        if not ok:
            store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=msg)
            store.append_task_event(
                task.id,
                "state_change",
                {"from": "running", "to": "aborted_policy", "reason": msg},
            )
            _write_task_audit(
                settings, task, "aborted_policy", level="warn", guard="author", error=msg
            )
            task_log.warning("guard_blocked", guard="author", reason=msg)
            _post_blocked_comment(task, settings, plugin, "author", task_log)
            observe_task_result(
                "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
            )
            return

        ok, msg = check_comment_author_allowed(
            task,
            settings,
            lambda login: plugin.client(task.repo).author_permission(login),
        )
        if not ok:
            store.update_status(task.id, TaskStatus.ABORTED_POLICY, error=msg)
            store.append_task_event(
                task.id,
                "state_change",
                {"from": "running", "to": "aborted_policy", "reason": msg},
            )
            _write_task_audit(
                settings, task, "aborted_policy", level="warn", guard="comment_author", error=msg
            )
            task_log.warning("guard_blocked", guard="comment_author", reason=msg)
            # No _post_blocked_comment: the ingestion filter this stands in
            # for drops silently, and so does this.
            observe_task_result(
                "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
            )
            return

        ok, msg = check_daily_budget(store, settings, scope=task.target_repo)
        if not ok:
            # Originally, the main loop checked the (global) budget *before*
            # ever calling fetch_next(), so a pending task just sat
            # untouched in the queue until the budget reset the next day.
            # Per-repo budgets dropped that proactive gate (correctly — the budget's
            # *scope* is task.target_repo, which isn't known before a task
            # is in hand) but that means fetch_next() now always hands us a
            # task, and this guard used to respond by aborting it
            # (ABORTED_BUDGET, a terminal status) instead of leaving it
            # queued. That turned "wait for tomorrow's reset" into "needs a
            # manual re-trigger forever." Requeue it instead: put it back to
            # pending (same retry_count — this isn't a task failure) and
            # sleep for one poll interval so this doesn't spin into a tight
            # fetch→check→requeue loop, mirroring the old gate's cadence.
            store.reset_to_pending(task.id, task.retry_count)
            store.append_task_event(
                task.id,
                "state_change",
                {
                    "from": "running",
                    "to": "pending",
                    "reason": msg,
                },
            )
            _write_task_audit(
                settings, task, "requeued_budget", level="warn", guard="budget", error=msg
            )
            today = datetime.now(UTC).strftime("%Y-%m-%d")
            alert_key = f"{today}:{task.target_repo}"
            if alert_key not in _budget_alerted:
                budget = store.get_daily_budget(today, task.target_repo)
                send_budget_alert(
                    settings.alert_webhook_url,
                    "per_task_budget_exceeded",
                    spent_usd=budget.total_cost_usd,
                    limit_usd=settings.max_daily_budget_usd,
                    task_id=task.id,
                    issue_number=task.issue_number,
                    repo=task.repo,
                )
                _budget_alerted[alert_key] = today
            task_log.warning("guard_blocked_requeued", guard="budget", reason=msg)
            # No _post_blocked_comment here: the task isn't done — it'll
            # run again automatically once the budget allows it — so
            # commenting "task aborted" on the issue every poll cycle
            # until then would just spam it.
            time.sleep(settings.poll_interval_seconds)
            return

        # validate_task_payload() above guarantees the trigger.
        trigger = task.trigger
        assert trigger is not None
        action = classify_labels(
            trigger.issue.labels,
            triage_only_categories=frozenset(settings.policy_triage_only_categories),
            diagnose_categories=frozenset(settings.policy_diagnose_categories),
        )

        if action in (LabelAction.FIX, LabelAction.DIAGNOSE):
            trusted, actor = actor_trusted(
                trigger,
                settings,
                lambda login: plugin.client(task.repo).author_permission(login),
            )
            if not trusted:
                if (
                    settings.policy_trust_gate_untrusted_action == "triage"
                    and trigger.kind is TriggerKind.ISSUE_OPENED
                ):
                    # The outsider still hears back; a maintainer's label or
                    # comment starts the run (policy/trust.py).
                    task_log.info("trust_gate_triage_only", actor=actor, action=action.value)
                    action = LabelAction.TRIAGE_ONLY
                else:
                    _abort_untrusted_actor(store, settings, task, action, actor, task_log)
                    return

        if action in (LabelAction.FIX, LabelAction.DIAGNOSE) and classifier is not None:
            if not _apply_comment_intent(store, settings, task, trigger, classifier, task_log):
                return
            next_action = _apply_abuse_triage(
                store, settings, task, trigger, action, plugin, classifier, task_log
            )
            if next_action is None:
                return
            action = next_action

        if action is LabelAction.SKIP:
            store.update_status(
                task.id,
                TaskStatus.ABORTED_POLICY,
                error="skipped_by_policy",
            )
            store.append_task_event(
                task.id,
                "state_change",
                {
                    "from": "running",
                    "to": "aborted_policy",
                    "action": action.value,
                },
            )
            _write_task_audit(
                settings,
                task,
                "aborted_policy",
                level="info",
                action=action.value,
            )
            task_log.info("task_skipped", action=action.value)
            _post_blocked_comment(task, settings, plugin, "skip", task_log)
            observe_task_result(
                "aborted", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
            )
            return

        elif action is LabelAction.TRIAGE_ONLY:
            try:
                # label_category is now resolved once, at webhook-ingestion
                # time (webhook/routes.py), via the single unified
                # get_label_category() — no need to recompute it here.
                category = task.label_category
                comment = build_triage_comment(
                    category, trigger, settings.agent_name, defang=settings.pr_defang_agent_text
                )
                marker = _triage_comment_marker(comment)
                already_posted = marker != "" and _own_triage_comment_already_posted(
                    plugin, task, marker, task_log
                )

                store.update_status(task.id, TaskStatus.SUCCEEDED)
                state_change: dict[str, Any] = {
                    "from": "running",
                    "to": "succeeded",
                    "action": action.value,
                    "category": category,
                }
                if already_posted:
                    state_change["reason"] = "duplicate_triage_comment"
                store.append_task_event(task.id, "state_change", state_change)
                _write_task_audit(
                    settings,
                    task,
                    "succeeded",
                    level="info",
                    action=action.value,
                    category=category,
                    duplicate=already_posted,
                )

                if not already_posted:
                    plugin.client(task.repo).post_comment(task.issue_number, comment)

                task_log.info(
                    "task_triage_comment_skipped_duplicate"
                    if already_posted
                    else "task_triage_commented",
                    action=action.value,
                    category=category,
                )
                observe_task_result(
                    "succeeded",
                    0.0,
                    0.0,
                    0,
                    task.target_repo,
                    provider_instance=task.provider_instance,
                )
            except Exception:
                task_log.exception("triage_comment_failed")
                store.append_task_event(
                    task.id,
                    "error",
                    {"error": "triage_comment_failed"},
                )
                _write_task_audit(
                    settings,
                    task,
                    "succeeded_with_comment_error",
                    level="warn",
                    action=action.value,
                    error="triage_comment_failed",
                )
                observe_task_result(
                    "succeeded",
                    0.0,
                    0.0,
                    0,
                    task.target_repo,
                    provider_instance=task.provider_instance,
                )

        elif action is LabelAction.DIAGNOSE and settings.isolate_tasks:
            _run_task_process(store, task, action, settings, task_log)

        elif action is LabelAction.DIAGNOSE:
            from issue_agent.runner.diagnose import run_diagnosis

            run_diagnosis(store, task, settings, plugin)

        elif action is LabelAction.FIX and settings.isolate_tasks:
            _run_task_process(store, task, action, settings, task_log)

        elif action is LabelAction.FIX:
            from issue_agent.runner import executor

            executor.run_task(store, task, settings, plugin)

        else:  # pragma: no cover — exhaustiveness guard, see test_worker.py
            raise AssertionError(f"unhandled LabelAction: {action!r}")

    except Exception:
        task_log.exception("task_processing_failed")
        store.update_status(
            task.id,
            TaskStatus.FAILED_TERMINAL,
            error="unhandled_worker_exception",
        )
        store.append_task_event(
            task.id,
            "error",
            {"error": "unhandled_worker_exception"},
        )
        _write_task_audit(
            settings,
            task,
            "failed_terminal",
            level="error",
            error="unhandled_worker_exception",
        )
        observe_task_result(
            "failed", 0.0, 0.0, 0, task.target_repo, provider_instance=task.provider_instance
        )


def main() -> None:
    global _RUNNING
    _RUNNING = True

    make_undumpable()
    settings = get_settings()
    setup_logging(settings.log_level, settings.agent_name)
    init_metrics(settings)

    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    db_path = str(data_dir / "issue_agent.db")
    store = SQLiteStore(db_path)
    store.init()
    registry = ProviderRegistry.from_settings(settings)
    classifier = ClassifierService(settings.classifier_profile)

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    log = bind_context(logger)
    log.info(
        "worker_started",
        db_path=db_path,
        poll_interval=settings.poll_interval_seconds,
        orphan_timeout=settings.orphan_timeout_seconds,
        max_task_retries=settings.max_task_retries,
    )

    pruned_count = len(
        prune_old_audit_files(settings.data_dir, max_days=settings.audit_retention_days)
    )
    if pruned_count:
        log.info("audit_pruned", files=pruned_count)

    recovered = run_orphan_recovery(store, settings)
    if recovered:
        log.info("orphan_recovery_done", recovered=recovered)

    run_maintenance(store, settings, registry)
    reconcile_issue_work(store, settings, registry)

    _last_maintenance: float = time.monotonic()
    _last_reconcile: float = time.monotonic()
    # -inf, not 0: the first loop pass sweeps right away (picking up watches
    # a restart interrupted) whatever the monotonic clock's origin — on Linux
    # it counts from boot, so on a fresh machine `now - 0` can be below the
    # poll interval.
    _last_ci_monitor: float = float("-inf")

    # No proactive budget check happens here: before fetch_next() there is
    # no task in hand yet, so the budget's scope (task.target_repo) isn't
    # known. The guard inside run_task checks the budget for that specific
    # task's scope before any work (and thus any cost) can happen.
    while _RUNNING:
        try:
            now = time.monotonic()
            if now - _last_maintenance > settings.cleanup_interval_minutes * 60:
                run_maintenance(store, settings, registry)
                _last_maintenance = now

            if now - _last_reconcile > settings.resume_reconcile_interval_minutes * 60:
                reconcile_issue_work(store, settings, registry)
                _last_reconcile = now

            if now - _last_ci_monitor > settings.ci_monitor_poll_interval_seconds:
                run_ci_monitor(store, settings, registry, classifier=classifier)
                _last_ci_monitor = now

            run_retry_recovery(store, settings, registry)

            task = store.fetch_next()
            if task is not None:
                run_task(store, task, settings, registry, classifier)
            else:
                time.sleep(settings.poll_interval_seconds)
        except Exception:
            logger.exception("worker_loop_error")
            time.sleep(settings.poll_interval_seconds)

    store.close()
    log.info("worker_stopped")


if __name__ == "__main__":
    main()
