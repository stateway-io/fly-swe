"""classifiers/baskets.py — the service the harness calls."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from issue_agent.classifiers.bands import Band
from issue_agent.classifiers.baskets import (
    Action,
    BasketSpec,
    ClassifierService,
    check_profile,
)
from issue_agent.classifiers.settings import (
    BasketSwitches,
    ClassifierSettings,
    RepoClassifierOverride,
    resolve_profile,
)
from tests.fakes.fake_classifier import FakeClassifier, noul

if TYPE_CHECKING:
    from pathlib import Path

QUESTIONS = """
version: 3
questions:
  - {id: is_spam, type: noul, instructions: "Is `issue` spam?"}
  - {id: is_rude, type: noul, instructions: "Is `issue` rude?"}
"""


def _table(answers, bands):
    if bands.of_answer(answers["is_spam"]) is Band.FLAGGED:
        return Action.HOLD
    if bands.of_answer(answers["is_rude"]) is not Band.CLEAR:
        return Action.TRIAGE_ONLY
    return Action.PROCEED


SPEC = BasketSpec(name="abuse_triage", required_ids=frozenset({"is_spam", "is_rude"}), table=_table)
LEAK = BasketSpec(
    name="leak_gate",
    required_ids=frozenset({"is_spam"}),
    table=lambda _a, _b: Action.PROCEED,
    on_failure=Action.WITHHOLD,
)


@pytest.fixture
def qdir(tmp_path: Path) -> str:
    (tmp_path / "abuse_triage.yaml").write_text(QUESTIONS)
    (tmp_path / "leak_gate.yaml").write_text(QUESTIONS)
    return str(tmp_path)


def _service(qdir: str, plugin: FakeClassifier, *, override=None, **block):
    block.setdefault("enabled", True)
    block.setdefault("baskets", BasketSwitches(abuse_triage=True, leak_gate=True))
    settings = ClassifierSettings(questions_dir=qdir, **block)
    built: list = []

    def factory(profile):
        built.append(profile)
        return plugin

    service = ClassifierService(
        lambda route: resolve_profile(settings, route, "key"),
        specs={"abuse_triage": SPEC, "leak_gate": LEAK},
        plugin_factory=factory,
    )
    return service, built


def test_a_disabled_basket_does_not_call_the_plugin(qdir: str) -> None:
    plugin = FakeClassifier(default_noul=0.99)
    service, _ = _service(qdir, plugin, enabled=False)
    decision = service.decide("abuse_triage", {"issue": "x"})
    assert decision.action is Action.PROCEED
    assert not decision.ran
    assert plugin.calls == []
    assert not service.enabled("abuse_triage")


def test_a_per_repo_override_turns_a_basket_off(qdir: str) -> None:
    plugin = FakeClassifier(default_noul=0.99)
    service, _ = _service(qdir, plugin, shadow=False)
    off = RepoClassifierOverride.model_validate({"baskets": {"abuse_triage": False}})
    assert not service.decide("abuse_triage", {}, route=off).ran
    assert service.decide("abuse_triage", {}).action is Action.HOLD


@pytest.mark.parametrize(
    ("spam", "rude", "action"),
    [
        (0.9, 0.0, Action.HOLD),
        (0.1, 0.5, Action.TRIAGE_ONLY),
        (0.1, 0.1, Action.PROCEED),
    ],
)
def test_acting_mode_returns_the_table_action(qdir, spam, rude, action) -> None:
    plugin = FakeClassifier({"is_spam": noul(spam), "is_rude": noul(rude)})
    service, _ = _service(qdir, plugin, shadow=False)
    decision = service.decide("abuse_triage", {"issue": {"title": "t"}})
    assert decision.action is action
    assert decision.verdict_action is action
    assert decision.ran and not decision.shadow
    state, asked = plugin.calls[0]
    assert state == {"issue": {"title": "t"}}
    assert [q.id for q in asked] == ["is_spam", "is_rude"]


def test_shadow_mode_logs_the_verdict_and_proceeds(qdir: str) -> None:
    plugin = FakeClassifier({"is_spam": noul(0.95), "is_rude": noul(0.0)})
    service, _ = _service(qdir, plugin)
    with capture_logs() as logs:
        decision = service.decide("abuse_triage", {}, task_id="t-1")
    assert decision.action is Action.PROCEED
    assert decision.verdict_action is Action.HOLD
    assert decision.shadow
    (entry,) = [e for e in logs if e["event"] == "classifier_verdict"]
    assert entry["basket"] == "abuse_triage"
    assert entry["task_id"] == "t-1"
    assert entry["classifier"] == "openrouter"
    assert entry["model"] == "fake/model-1"
    assert entry["question_set_version"] == 3
    assert entry["action"] == "hold"
    assert entry["shadow"] is True
    assert entry["input_tokens"] == 10
    assert entry["answers"]["is_spam"] == {"type": "noul", "band": "flagged", "p": 0.95}


@pytest.mark.parametrize(
    ("on_error", "action"),
    [("retry", Action.RETRY), ("fail", Action.FAIL), ("ignore", Action.PROCEED)],
)
def test_a_failed_call_applies_on_error(qdir, on_error, action) -> None:
    service, _ = _service(qdir, FakeClassifier(error="HTTP 503"), shadow=False, on_error=on_error)
    with capture_logs() as logs:
        decision = service.decide("abuse_triage", {})
    assert decision.action is action
    assert decision.error == "HTTP 503"
    assert decision.verdict_action is None
    (entry,) = [e for e in logs if e["event"] == "classifier_error"]
    assert entry["log_level"] == "warning"
    assert entry["on_error"] == on_error


def test_a_fail_closed_basket_ignores_on_error(qdir: str) -> None:
    service, _ = _service(qdir, FakeClassifier(error="down"), shadow=False, on_error="ignore")
    assert service.decide("leak_gate", {}).action is Action.WITHHOLD


def test_shadow_mode_never_acts_on_an_error(qdir: str) -> None:
    service, _ = _service(qdir, FakeClassifier(error="down"), on_error="fail")
    decision = service.decide("leak_gate", {})
    assert decision.action is Action.PROCEED
    assert decision.error == "down"


def test_plugins_and_question_sets_are_cached(qdir: str) -> None:
    service, built = _service(qdir, FakeClassifier(default_noul=0.0), shadow=False)
    service.decide("abuse_triage", {})
    service.decide("abuse_triage", {})
    assert len(built) == 1


def _profile(qdir: str, **block):
    block.setdefault("enabled", True)
    return resolve_profile(
        ClassifierSettings(questions_dir=qdir, **block), None, block.pop("key", "k")
    )


def test_check_profile_accepts_an_implemented_basket(qdir: str) -> None:
    check_profile(_profile(qdir, baskets=BasketSwitches(abuse_triage=True)), {"abuse_triage": SPEC})


def test_check_profile_accepts_a_disabled_classifier(qdir: str) -> None:
    check_profile(_profile(qdir, enabled=False, baskets=BasketSwitches(abuse_triage=True)), {})


@pytest.mark.parametrize(
    ("block", "specs", "message"),
    [
        ({"provider": "nope"}, {}, "is not one of"),
        ({"baskets": BasketSwitches(ci_failure=True)}, {}, "not implemented yet"),
        (
            {"baskets": BasketSwitches(abuse_triage=True), "backoff_schedule_seconds": []},
            None,
            "empty",
        ),
    ],
)
def test_check_profile_rejects(qdir, block, specs, message) -> None:
    specs = {"abuse_triage": SPEC} if specs is None else specs
    with pytest.raises(ValueError, match=message):
        check_profile(_profile(qdir, **block), specs)


def test_check_profile_needs_a_key(qdir: str) -> None:
    profile = resolve_profile(
        ClassifierSettings(
            enabled=True, questions_dir=qdir, baskets=BasketSwitches(abuse_triage=True)
        ),
        None,
        "",
    )
    with pytest.raises(ValueError, match="no API key"):
        check_profile(profile, {"abuse_triage": SPEC})


def test_check_profile_loads_the_question_file(tmp_path: Path) -> None:
    profile = _profile(str(tmp_path), baskets=BasketSwitches(abuse_triage=True))
    with pytest.raises(ValueError, match="cannot read"):
        check_profile(profile, {"abuse_triage": SPEC})


def test_no_basket_is_implemented_yet() -> None:
    from issue_agent.classifiers.baskets import IMPLEMENTED_BASKETS
    from issue_agent.classifiers.settings import BASKETS

    assert set(IMPLEMENTED_BASKETS) <= set(BASKETS)


def test_build_classifier_picks_the_registered_type() -> None:
    from issue_agent.classifiers.openrouter.plugin import OpenRouterClassifier
    from issue_agent.classifiers.registry import build_classifier

    profile = resolve_profile(ClassifierSettings(), None, "k")
    assert isinstance(build_classifier(profile), OpenRouterClassifier)
    with pytest.raises(ValueError, match="unknown classifier provider 'nope'"):
        build_classifier(profile.model_copy(update={"provider": "nope"}))


def test_choice_and_score_answers_are_logged() -> None:
    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer
    from issue_agent.classifiers.baskets import _answer_log

    choice = Answer(type="choice", choice="ops", probabilities={"ops": 0.912345, "billing": 0.08})
    assert _answer_log(choice, Bands()) == {
        "type": "choice",
        "band": "flagged",
        "choice": "ops",
        "probabilities": {"ops": 0.9123, "billing": 0.08},
    }
    score = Answer(type="score", score=1.84, probabilities={"0": 0.01, "1": 0.14, "2": 0.85})
    assert _answer_log(score, Bands()) == {
        "type": "score",
        "score": 1.84,
        "probabilities": {"0": 0.01, "1": 0.14, "2": 0.85},
    }
    assert _answer_log(Answer(type="refusal"), Bands()) == {"type": "refusal", "band": "uncertain"}
