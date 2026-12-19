"""core/leak_gate.py: the publish guard for public threads about private code."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from issue_agent.classifiers.base import ClassifierError
from issue_agent.classifiers.baskets import ClassifierService
from issue_agent.classifiers.tables.leak_gate import QUESTIONS
from issue_agent.core.leak_gate import LEAK_GATE_COMMENT, LeakGate
from tests.fakes.fake_classifier import FakeClassifier, noul
from tests.unit.test_worker import _make_settings, _make_task

CLEAR = {qid: noul(0.01) for qid in QUESTIONS}


def _settings(*, visibility=None, terms=None, **block):
    block.setdefault("enabled", True)
    block.setdefault("shadow", False)
    block.setdefault("baskets", {"leak_gate": True})
    if terms is not None:
        block["leak_gate"] = {"internal_terms": terms}
    route = {
        "issues": "stateway-io/stateway-issues",
        "target": "stateway-io/stateway-agent-fixtures",
    }
    if visibility is not None:
        route["visibility"] = visibility
    return _make_settings(CLASSIFIER=block, REPO_ROUTES=[route])


def _gate(settings, plugin: FakeClassifier) -> LeakGate:
    service = ClassifierService(settings.classifier_profile, plugin_factory=lambda _p: plugin)
    return LeakGate.for_task(settings, _make_task(id="task-1"), service)


def test_a_clear_text_is_posted_unchanged() -> None:
    plugin = FakeClassifier(CLEAR)
    gate = _gate(_settings(), plugin)
    assert gate.active
    assert gate.check("🤖 opened a fix.") == "🤖 opened a fix."
    assert len(plugin.calls) == 1
    state, _questions = plugin.calls[0]
    assert state["text"] == "🤖 opened a fix."


def test_a_flagged_text_is_replaced_and_kept_in_the_log() -> None:
    plugin = FakeClassifier({**CLEAR, "quotes_source_code": noul(0.97)})
    gate = _gate(_settings(), plugin)
    with capture_logs() as logs:
        posted = gate.check("```py\nsecret_algo()\n```")
    assert posted == LEAK_GATE_COMMENT.format(task_id="task-1")
    assert "task-1" in posted
    [entry] = [e for e in logs if e["event"] == "leak_gate_withheld"]
    assert entry["reason"] == "classifier"
    assert entry["withheld_text"] == "```py\nsecret_algo()\n```"


def test_an_uncertain_text_is_withheld() -> None:
    plugin = FakeClassifier({**CLEAR, "includes_raw_logs": noul(0.5)})
    assert _gate(_settings(), plugin).check("two tests failed") != "two tests failed"


def test_a_failed_call_withholds_even_with_on_error_ignore() -> None:
    plugin = FakeClassifier({}, error=ClassifierError("down"))
    gate = _gate(_settings(on_error="ignore"), plugin)
    assert gate.check("report") == LEAK_GATE_COMMENT.format(task_id="task-1")


def test_an_internal_term_withholds_without_asking_the_classifier() -> None:
    plugin = FakeClassifier(CLEAR)
    gate = _gate(_settings(terms=["Zephyr-DB", " "]), plugin)
    with capture_logs() as logs:
        posted = gate.check("Tests can't reach zephyr-db from the runner.")
    assert posted.startswith("🛑")
    assert plugin.calls == []
    [entry] = [e for e in logs if e["event"] == "leak_gate_withheld"]
    assert entry["reason"] == "internal_term"
    # The list itself is sensitive: the log never names the matching term.
    assert "term" not in entry


@pytest.mark.parametrize("text", ["zephyr-dbx is fine", "notzephyr-db here"])
def test_terms_match_whole_words_only(text: str) -> None:
    plugin = FakeClassifier(CLEAR)
    assert _gate(_settings(terms=["zephyr-db"]), plugin).check(text) == text


def test_shadow_mode_logs_and_posts_unchanged() -> None:
    plugin = FakeClassifier(CLEAR)
    gate = _gate(_settings(shadow=True, terms=["zephyr"]), plugin)
    with capture_logs() as logs:
        assert gate.check("zephyr is down") == "zephyr is down"
    assert any(e["event"] == "leak_gate_would_withhold" for e in logs)


def test_a_flagged_answer_in_shadow_mode_posts_unchanged() -> None:
    plugin = FakeClassifier({**CLEAR, "quotes_source_code": noul(0.97)})
    assert _gate(_settings(shadow=True), plugin).check("code") == "code"


@pytest.mark.parametrize(
    "visibility",
    [{"issues": "private"}, {"issues": "public", "target": "public"}],
)
def test_the_gate_is_off_when_the_thread_cannot_expose_private_code(visibility) -> None:
    plugin = FakeClassifier({}, error=ClassifierError("must not be called"))
    gate = _gate(_settings(visibility=visibility), plugin)
    assert not gate.active
    assert gate.check("anything") == "anything"


def test_the_gate_is_off_with_the_basket_off() -> None:
    settings = _settings(baskets={"abuse_triage": True})
    assert not _gate(settings, FakeClassifier({})).active


def test_an_unrouted_repo_counts_as_exposed() -> None:
    settings = _settings()
    plugin = FakeClassifier(CLEAR)
    service = ClassifierService(settings.classifier_profile, plugin_factory=lambda _p: plugin)
    gate = LeakGate.for_task(settings, _make_task(repo="someone/else"), service)
    assert gate.active


def test_an_empty_body_is_not_checked() -> None:
    plugin = FakeClassifier({}, error=ClassifierError("must not be called"))
    assert _gate(_settings(), plugin).check("  ") == "  "


def test_for_task_builds_its_own_service_when_none_is_given() -> None:
    gate = LeakGate.for_task(_settings(visibility={"issues": "private"}), _make_task())
    assert not gate.active
