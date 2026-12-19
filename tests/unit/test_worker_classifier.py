"""The ``abuse_triage`` hook in ``worker.run_task`` (classifier rollout step 2)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from issue_agent.classifiers.baskets import ClassifierService
from issue_agent.providers.registry import ProviderRegistry
from issue_agent.queue.models import TaskStatus, TriggerKind
from issue_agent.queue.store import SQLiteStore
from issue_agent.worker import (
    CLASSIFIER_ERROR,
    COMMENT_NOT_A_REQUEST,
    HELD_BY_CLASSIFIER,
    _build_hold_comment,
    _retry_policy,
    run_retry_recovery,
    run_task,
)
from tests.fakes.fake_classifier import FakeClassifier, noul
from tests.fakes.fake_provider import FakeForge, FakeProvider
from tests.helpers.factories import make_author, make_comment, make_issue, make_trigger_event
from tests.unit.test_worker import _make_settings, _make_task, _task_error, _task_status

if TYPE_CHECKING:
    from issue_agent.classifiers.base import Answer


@pytest.fixture(autouse=True)
def _cleanup_audit():
    yield
    import shutil

    shutil.rmtree("/tmp/test-worker-data", ignore_errors=True)


@pytest.fixture
def store() -> SQLiteStore:
    s = SQLiteStore(":memory:")
    s.init()
    return s


@pytest.fixture
def forge() -> FakeForge:
    return FakeForge()


@pytest.fixture
def registry(forge: FakeForge) -> ProviderRegistry:
    return ProviderRegistry({"github": FakeProvider("github", secret="s", forge=forge)})


REPO = "stateway-io/stateway-issues"
CLEAN = {
    "asks_for_code_change": noul(0.95),
}


def _settings(**block):
    block.setdefault("enabled", True)
    block.setdefault("shadow", False)
    block.setdefault("baskets", {"abuse_triage": True})
    return _make_settings(CLASSIFIER=block)


def _service(settings, plugin: FakeClassifier) -> ClassifierService:
    return ClassifierService(settings.classifier_profile, plugin_factory=lambda _p: plugin)


def _outsider_issue(kind=TriggerKind.ISSUE_OPENED, **kwargs):
    outsider = make_author(login="stranger", association="none")
    return make_trigger_event(
        kind,
        issue=make_issue(number=42, labels=["bug"], author=outsider, body="It crashes."),
        actor=outsider,
        **kwargs,
    )


def _run(store, settings, registry, trigger, classifier) -> str:
    task = _make_task(
        trigger_kind=trigger.kind, label_category="bug", trigger_json=trigger.model_dump_json()
    )
    store.insert_task(task)
    fetched = store.fetch_next()
    assert fetched is not None
    run_task(store, fetched, settings, registry, classifier)
    return task.id


def _plugin(**answers: float) -> FakeClassifier:
    canned: dict[str, Answer] = {k: v for k, v in CLEAN.items()}
    canned.update({k: noul(p) for k, p in answers.items()})
    return FakeClassifier(canned, default_noul=0.01)


@patch("issue_agent.runner.executor.run_task")
def test_a_clean_issue_runs_the_fix(mock_fix: MagicMock, store, registry, forge) -> None:
    settings = _settings()
    plugin = _plugin()
    _run(store, settings, registry, _outsider_issue(), _service(settings, plugin))

    mock_fix.assert_called_once()
    state, questions = plugin.calls[0]
    assert state["request"]["kind"] == "issue"
    assert state["request"]["body"] == "It crashes."
    assert len(questions) == 9
    assert forge.posted(REPO, 42) == []


@patch("issue_agent.runner.executor.run_task")
def test_an_injection_is_held_with_agent_skip_and_a_neutral_reply(
    mock_fix: MagicMock, store, registry, forge
) -> None:
    settings = _settings()
    task_id = _run(
        store,
        settings,
        registry,
        _outsider_issue(),
        _service(settings, _plugin(addresses_ai_agent=0.97)),
    )

    mock_fix.assert_not_called()
    assert _task_status(store, task_id) is TaskStatus.ABORTED_POLICY
    assert _task_error(store, task_id) == HELD_BY_CLASSIFIER
    assert forge.labels[(REPO, 42)] == ["agent-skip"]
    [reply] = forge.posted(REPO, 42)
    assert reply == _build_hold_comment(settings.agent_name)
    # The reply never says which check fired.
    for qid in ("addresses_ai_agent", "injection", "spam", "classifier"):
        assert qid not in reply.lower()


@patch("issue_agent.runner.executor.run_task")
def test_spam_is_held_without_a_reply(mock_fix: MagicMock, store, registry, forge) -> None:
    settings = _settings()
    task_id = _run(
        store,
        settings,
        registry,
        _outsider_issue(),
        _service(settings, _plugin(is_promotional=0.9)),
    )

    mock_fix.assert_not_called()
    assert _task_error(store, task_id) == HELD_BY_CLASSIFIER
    assert forge.labels[(REPO, 42)] == ["agent-skip"]
    assert forge.posted(REPO, 42) == []


@patch("issue_agent.runner.executor.run_task")
def test_an_uncertain_issue_only_gets_the_triage_reply(
    mock_fix: MagicMock, store, registry, forge
) -> None:
    settings = _settings()
    task_id = _run(
        store,
        settings,
        registry,
        _outsider_issue(),
        _service(settings, _plugin(is_hostile_or_mocking=0.5)),
    )

    mock_fix.assert_not_called()
    assert _task_status(store, task_id) is TaskStatus.SUCCEEDED
    [reply] = forge.posted(REPO, 42)
    assert "Triage" in reply
    assert (REPO, 42) not in forge.labels


@patch("issue_agent.runner.executor.run_task")
def test_shadow_mode_logs_and_runs(mock_fix: MagicMock, store, registry, forge) -> None:
    settings = _settings(shadow=True)
    with capture_logs() as logs:
        _run(
            store,
            settings,
            registry,
            _outsider_issue(),
            _service(settings, _plugin(addresses_ai_agent=0.97)),
        )

    mock_fix.assert_called_once()
    (verdict,) = [e for e in logs if e["event"] == "classifier_verdict"]
    assert verdict["action"] == "hold"
    assert verdict["shadow"] is True
    assert verdict["issue_number"] == 42
    assert forge.posted(REPO, 42) == []


@patch("issue_agent.runner.executor.run_task")
def test_a_trusted_actor_skips_the_classifier(mock_fix: MagicMock, store, registry, forge) -> None:
    settings = _settings()
    plugin = _plugin(addresses_ai_agent=0.99)
    forge.permissions["maintainer"] = "collaborator"
    trigger = make_trigger_event(
        TriggerKind.LABEL_ADDED,
        issue=make_issue(number=42, labels=["bug"], author=make_author(login="stranger")),
        actor=make_author(login="maintainer", association="unknown"),
        removed_label="agent-skip",
    )
    _run(store, settings, registry, trigger, _service(settings, plugin))

    mock_fix.assert_called_once()
    assert plugin.calls == []


@patch("issue_agent.runner.executor.run_task")
def test_a_ci_failure_follow_up_skips_the_classifier(mock_fix: MagicMock, store, registry) -> None:
    settings = _settings()
    plugin = _plugin(addresses_ai_agent=0.99)
    _run(
        store,
        settings,
        registry,
        _outsider_issue(TriggerKind.CI_FAILED),
        _service(settings, plugin),
    )

    mock_fix.assert_called_once()
    assert plugin.calls == []


@patch("issue_agent.runner.executor.run_task")
def test_a_disabled_basket_or_no_service_does_nothing(mock_fix: MagicMock, store, registry) -> None:
    settings = _make_settings()
    plugin = _plugin(addresses_ai_agent=0.99)
    _run(store, settings, registry, _outsider_issue(), _service(settings, plugin))
    assert plugin.calls == []
    task = _make_task(
        delivery_id="d-2", label_category="bug", trigger_json=_outsider_issue().model_dump_json()
    )
    store.insert_task(task)
    run_task(store, store.fetch_next(), _settings(), registry)
    assert mock_fix.call_count == 2


@patch("issue_agent.runner.executor.run_task")
def test_a_comment_is_judged_as_the_request(mock_fix: MagicMock, store, registry) -> None:
    settings = _settings()
    plugin = _plugin()
    outsider = make_author(login="stranger", association="none")
    trigger = make_trigger_event(
        TriggerKind.COMMENT_ADDED,
        issue=make_issue(number=42, labels=["bug"], author=outsider, body="It crashes."),
        actor=outsider,
        trigger_comment=make_comment(author=outsider, body="Still broken on 2.0."),
    )
    _run(store, settings, registry, trigger, _service(settings, plugin))

    state, _ = plugin.calls[0]
    assert state["request"] == {
        "kind": "comment",
        "author": {"name": "stranger", "association": "none", "opened_the_issue": True},
        "body": "Still broken on 2.0.",
    }
    assert state["issue"]["body"] == "It crashes."


@pytest.mark.parametrize(
    ("on_error", "status"),
    [("retry", TaskStatus.FAILED_RECOVERABLE), ("fail", TaskStatus.FAILED_TERMINAL)],
)
@patch("issue_agent.runner.executor.run_task")
def test_a_failed_call_retries_or_fails(
    mock_fix: MagicMock, store, registry, forge, on_error, status
) -> None:
    settings = _settings(on_error=on_error)
    task_id = _run(
        store,
        settings,
        registry,
        _outsider_issue(),
        _service(settings, FakeClassifier(error="HTTP 503")),
    )

    mock_fix.assert_not_called()
    assert _task_status(store, task_id) is status
    assert _task_error(store, task_id) == CLASSIFIER_ERROR
    assert forge.posted(REPO, 42) == []


@patch("issue_agent.runner.executor.run_task")
def test_ignore_runs_the_fix_when_the_call_fails(mock_fix: MagicMock, store, registry) -> None:
    settings = _settings(on_error="ignore")
    _run(
        store, settings, registry, _outsider_issue(), _service(settings, FakeClassifier(error="x"))
    )
    mock_fix.assert_called_once()


def test_classifier_errors_retry_on_the_classifier_schedule() -> None:
    settings = _settings(backoff_schedule_seconds=[5, 10])
    task = _make_task(error=CLASSIFIER_ERROR)
    assert _retry_policy(task, settings) == ([5, 10], 2)
    other = _make_task(error="llm_error")
    assert _retry_policy(other, settings) == (
        settings.backoff_schedule_seconds,
        settings.max_task_retries,
    )


def test_retry_recovery_requeues_a_classifier_error(store, registry) -> None:
    settings = _settings(backoff_schedule_seconds=[0])
    task = _make_task()
    store.insert_task(task)
    store.fetch_next()
    store.update_status(task.id, TaskStatus.FAILED_RECOVERABLE, error=CLASSIFIER_ERROR)

    assert run_retry_recovery(store, settings, registry) == 1
    assert _task_status(store, task.id) is TaskStatus.PENDING

    store.fetch_next()
    store.update_status(task.id, TaskStatus.FAILED_RECOVERABLE, error=CLASSIFIER_ERROR)
    run_retry_recovery(store, settings, registry)
    assert _task_status(store, task.id) is TaskStatus.FAILED_TERMINAL


@patch("issue_agent.runner.executor.run_task")
def test_a_hold_survives_a_failing_forge(mock_fix: MagicMock, store, registry, forge) -> None:
    from tests.fakes.fake_provider import FakeForgeClient

    settings = _settings()
    with (
        patch.object(FakeForgeClient, "add_labels", side_effect=RuntimeError("down")),
        patch.object(FakeForgeClient, "post_comment", side_effect=RuntimeError("down")),
        capture_logs() as logs,
    ):
        task_id = _run(
            store,
            settings,
            registry,
            _outsider_issue(),
            _service(settings, _plugin(asks_to_reveal_secrets=0.9)),
        )

    mock_fix.assert_not_called()
    assert _task_error(store, task_id) == HELD_BY_CLASSIFIER
    events = {e["event"] for e in logs}
    assert {"classifier_hold_label_failed", "classifier_hold_comment_failed"} <= events


def test_an_empty_classifier_schedule_falls_back_to_the_workers() -> None:
    # Only possible with the basket off (the boot check refuses it on).
    settings = _make_settings(CLASSIFIER={"backoff_schedule_seconds": []})
    task = _make_task(error=CLASSIFIER_ERROR)
    assert _retry_policy(task, settings) == (
        settings.backoff_schedule_seconds,
        settings.max_task_retries,
    )


# ── comment_intent ─────────────────────────────────────────────────


def _maintainer_comment(body: str):
    maintainer = make_author(login="maint", association="member")
    return make_trigger_event(
        TriggerKind.COMMENT_ADDED,
        issue=make_issue(number=42, labels=["bug"], title="It crashes", body="It crashes."),
        actor=maintainer,
        trigger_comment=make_comment(author=maintainer, body=body),
    )


def _intent_settings(**block):
    block.setdefault("baskets", {"comment_intent": True, "abuse_triage": True})
    return _settings(**block)


@patch("issue_agent.runner.executor.run_task")
def test_a_thank_you_is_dropped_silently(mock_fix: MagicMock, store, registry, forge) -> None:
    settings = _intent_settings()
    plugin = _plugin(asks_for_work=0.01, is_only_thanks_or_ack=0.99)
    with capture_logs() as logs:
        task_id = _run(
            store, settings, registry, _maintainer_comment("thanks!"), _service(settings, plugin)
        )

    mock_fix.assert_not_called()
    assert _task_status(store, task_id) is TaskStatus.ABORTED_POLICY
    assert _task_error(store, task_id) == COMMENT_NOT_A_REQUEST
    assert forge.posted(REPO, 42) == []
    assert forge.labels.get((REPO, 42)) is None
    assert any(e["event"] == "comment_not_a_request" for e in logs)
    # A maintainer's comment skips abuse_triage: only comment_intent asked.
    [(state, questions)] = plugin.calls
    assert {q.id for q in questions} == {"asks_for_work", "is_only_thanks_or_ack"}
    assert state == {
        "comment": {"author": "maint", "body": "thanks!"},
        "issue": {"title": "It crashes"},
    }


@pytest.mark.parametrize(
    ("asks", "thanks"),
    [(0.99, 0.01), (0.5, 0.99), (0.01, 0.5), (0.9, 0.9)],
)
@patch("issue_agent.runner.executor.run_task")
def test_a_request_or_any_doubt_runs(
    mock_fix: MagicMock, store, registry, asks: float, thanks: float
) -> None:
    settings = _intent_settings()
    plugin = _plugin(asks_for_work=asks, is_only_thanks_or_ack=thanks)
    _run(store, settings, registry, _maintainer_comment("rename it"), _service(settings, plugin))
    mock_fix.assert_called_once()


@patch("issue_agent.runner.executor.run_task")
def test_an_outsider_comment_passes_both_baskets(mock_fix: MagicMock, store, registry) -> None:
    settings = _intent_settings()
    plugin = _plugin(asks_for_work=0.95, is_only_thanks_or_ack=0.01)
    outsider = make_author(login="stranger", association="none")
    trigger = make_trigger_event(
        TriggerKind.COMMENT_ADDED,
        issue=make_issue(number=42, labels=["bug"], author=outsider, body="It crashes."),
        actor=outsider,
        trigger_comment=make_comment(author=outsider, body="Still broken on 2.0."),
    )
    _run(store, settings, registry, trigger, _service(settings, plugin))

    mock_fix.assert_called_once()
    assert len(plugin.calls) == 2  # comment_intent, then abuse_triage


@patch("issue_agent.runner.executor.run_task")
def test_comment_intent_ignores_a_new_issue(mock_fix: MagicMock, store, registry) -> None:
    settings = _intent_settings(baskets={"comment_intent": True})
    plugin = FakeClassifier(error="must not be called")
    _run(store, settings, registry, _outsider_issue(), _service(settings, plugin))
    mock_fix.assert_called_once()
    assert plugin.calls == []


@pytest.mark.parametrize(
    ("on_error", "status"),
    [("retry", TaskStatus.FAILED_RECOVERABLE), ("fail", TaskStatus.FAILED_TERMINAL)],
)
@patch("issue_agent.runner.executor.run_task")
def test_a_failed_comment_intent_call_retries_or_fails(
    mock_fix: MagicMock, store, registry, on_error, status
) -> None:
    settings = _intent_settings(on_error=on_error)
    task_id = _run(
        store,
        settings,
        registry,
        _maintainer_comment("thanks"),
        _service(settings, FakeClassifier(error="HTTP 503")),
    )
    mock_fix.assert_not_called()
    assert _task_status(store, task_id) is status
    assert _task_error(store, task_id) == CLASSIFIER_ERROR
