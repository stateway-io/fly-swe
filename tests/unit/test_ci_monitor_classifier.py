"""The ``ci_failure`` basket in the CI monitor (classifier rollout step 6)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from issue_agent.classifiers.baskets import ClassifierService
from issue_agent.core.models import PRRef
from issue_agent.observability.ci_monitor import run_ci_monitor
from issue_agent.providers.registry import ProviderRegistry
from issue_agent.queue.store import SQLiteStore
from tests.fakes.fake_classifier import FakeClassifier, noul
from tests.fakes.fake_provider import FakeProviderWithCI
from tests.unit.test_ci_monitor import (
    KEY,
    PR,
    SHA,
    TARGET,
    _deliver,
    _issue_comments,
    _pr_comments,
    _settings,
    _status,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def store() -> SQLiteStore:
    s = SQLiteStore(":memory:")
    s.init()
    return s


@pytest.fixture
def plugin() -> FakeProviderWithCI:
    p = FakeProviderWithCI("github", secret="s")
    p.forge.prs[TARGET] = [PRRef(number=PR, url="u", head_ref="agent/issue-42")]
    return p


def _classified(tmp_path: Path, **block):
    block.setdefault("enabled", True)
    block.setdefault("shadow", False)
    block.setdefault("baskets", {"ci_failure": True})
    return _settings(tmp_path, CLASSIFIER=block)


def _sweep(store, settings, plugin, classifier: FakeClassifier | None):
    watch = store.get_ci_watch(*KEY)
    created = datetime.fromisoformat(watch.created_at.replace("Z", "+00:00"))
    service = (
        ClassifierService(settings.classifier_profile, plugin_factory=lambda _p: classifier)
        if classifier is not None
        else None
    )
    return run_ci_monitor(
        store,
        settings,
        ProviderRegistry({"github": plugin}),
        now=created + timedelta(minutes=1),
        classifier=service,
    )


def _fail_with(store, plugin, log: str) -> None:
    _deliver(store)
    plugin.forge.ci_statuses[(TARGET, SHA)] = _status("failure")
    plugin.forge.ci_logs[(TARGET, "e2e")] = log


INFRA = {"failed_outside_the_code": noul(0.98), "shows_an_error_in_the_code": noul(0.02)}
CODE = {"failed_outside_the_code": noul(0.01), "shows_an_error_in_the_code": noul(0.99)}


def test_an_infra_failure_gets_no_fix_and_asks_for_a_rerun(store, plugin, tmp_path):
    _fail_with(store, plugin, "The runner has received a shutdown signal.")
    classifier = FakeClassifier(INFRA)

    result = _sweep(store, _classified(tmp_path), plugin, classifier)

    assert result.infra_failure == 1
    assert result.fix_enqueued == 0
    watch = store.get_ci_watch(*KEY)
    assert watch.state == "infra_failure"
    assert watch.fix_task_id is None
    assert store.get_issue_work(*KEY).attempts == 0
    [pr_comment] = _pr_comments(plugin)
    [issue_comment] = _issue_comments(plugin)
    assert "infrastructure" in pr_comment
    assert "re-run" in issue_comment
    assert "e2e" in issue_comment
    [(state, _questions)] = classifier.calls
    assert state == {
        "failed_checks": [{"name": "e2e", "log_tail": "The runner has received a shutdown signal."}]
    }


@pytest.mark.parametrize(
    "answers",
    [
        CODE,
        {"failed_outside_the_code": noul(0.5), "shows_an_error_in_the_code": noul(0.02)},
        {"failed_outside_the_code": noul(0.98), "shows_an_error_in_the_code": noul(0.5)},
    ],
)
def test_a_code_failure_or_any_doubt_enqueues_the_fix(store, plugin, tmp_path, answers):
    _fail_with(store, plugin, "FAILED test_checkout")
    result = _sweep(store, _classified(tmp_path), plugin, FakeClassifier(answers))
    assert result.fix_enqueued == 1


def test_shadow_mode_enqueues_the_fix(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    result = _sweep(store, _classified(tmp_path, shadow=True), plugin, FakeClassifier(INFRA))
    assert result.fix_enqueued == 1


def test_the_basket_off_or_no_service_asks_nothing(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    classifier = FakeClassifier(error="must not be called")
    settings = _classified(tmp_path, baskets={"abuse_triage": True})
    assert _sweep(store, settings, plugin, classifier).fix_enqueued == 1
    assert classifier.calls == []


def test_no_service_enqueues_the_fix(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    assert _sweep(store, _classified(tmp_path), plugin, None).fix_enqueued == 1


def test_a_failed_call_under_retry_keeps_watching(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    result = _sweep(store, _classified(tmp_path), plugin, FakeClassifier(error="HTTP 503"))
    assert result.fix_enqueued == 0
    assert store.get_ci_watch(*KEY).state == "watching"
    assert _pr_comments(plugin) == []


def test_a_failed_call_under_fail_hands_over_to_a_human(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    settings = _classified(tmp_path, on_error="fail")
    result = _sweep(store, settings, plugin, FakeClassifier(error="HTTP 503"))
    assert result.exhausted == 1
    assert store.get_ci_watch(*KEY).state == "exhausted"
    [issue_comment] = _issue_comments(plugin)
    assert "could not be classified" in issue_comment


def test_a_failed_call_under_ignore_enqueues_the_fix(store, plugin, tmp_path):
    _fail_with(store, plugin, "runner lost")
    settings = _classified(tmp_path, on_error="ignore")
    assert _sweep(store, settings, plugin, FakeClassifier(error="x")).fix_enqueued == 1


def test_spent_attempts_stop_before_asking(store, plugin, tmp_path):
    _deliver(store, attempts=5)
    plugin.forge.ci_statuses[(TARGET, SHA)] = _status("failure")
    classifier = FakeClassifier(error="must not be called")
    assert _sweep(store, _classified(tmp_path), plugin, classifier).exhausted == 1
    assert classifier.calls == []
