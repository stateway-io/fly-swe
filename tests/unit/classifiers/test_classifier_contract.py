"""The contract every classifier plugin keeps (classifiers/base.py)."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.base import ClassifierError, ClassifierPlugin, Question
from issue_agent.classifiers.registry import BUILTIN_CLASSIFIER_TYPES
from tests.unit.classifiers.kits import KITS

QUESTIONS = (
    Question(id="is_spam", type="noul", instructions="Is `text` spam?"),
    Question(
        id="team",
        type="choice",
        instructions="Which team owns `text`?",
        criteria={"billing": "Charges.", "support": None},
    ),
    Question(
        id="urgency",
        type="score",
        instructions="How urgent is `text`?",
        criteria=("Can wait", "This week", "Now"),
    ),
)


def test_every_builtin_type_has_a_kit() -> None:
    assert set(BUILTIN_CLASSIFIER_TYPES) <= set(KITS)


def test_every_builtin_type_is_a_plugin() -> None:
    for name, plugin_type in BUILTIN_CLASSIFIER_TYPES.items():
        assert issubclass(plugin_type, ClassifierPlugin)
        assert plugin_type.type == name


@pytest.fixture(params=sorted(KITS))
def kit(request):
    return KITS[request.param]


def test_answers_every_question_with_its_type(kit) -> None:
    verdict = kit.build(answering=QUESTIONS).ask({"text": "hello"}, QUESTIONS)
    assert set(verdict.answers) == {q.id for q in QUESTIONS}
    for q in QUESTIONS:
        assert verdict.answers[q.id].type == q.type
    assert 0.0 <= verdict.answers["is_spam"].noul <= 1.0
    assert verdict.answers["team"].choice in {"billing", "support"}
    assert verdict.answers["urgency"].score is not None
    assert verdict.model


def test_a_missing_answer_is_an_error_not_a_partial_verdict(kit) -> None:
    plugin = kit.build(answering=QUESTIONS[1:])
    with pytest.raises(ClassifierError):
        plugin.ask({"text": "hello"}, QUESTIONS)


def test_a_failed_service_raises_classifier_error(kit) -> None:
    with pytest.raises(ClassifierError):
        kit.build(failing=True).ask({"text": "hello"}, QUESTIONS)


def test_no_questions_is_an_error(kit) -> None:
    with pytest.raises(ClassifierError):
        kit.build().ask({"text": "hello"}, ())
