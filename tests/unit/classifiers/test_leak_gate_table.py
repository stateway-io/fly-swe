"""classifiers/tables/leak_gate.py and classifiers/leak_gate.yaml."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.actions import Action
from issue_agent.classifiers.bands import Bands
from issue_agent.classifiers.base import Answer
from issue_agent.classifiers.baskets import IMPLEMENTED_BASKETS, check_profile
from issue_agent.classifiers.questions import load_question_set
from issue_agent.classifiers.settings import BasketSwitches, ClassifierSettings, resolve_profile
from issue_agent.classifiers.tables.leak_gate import NAME, QUESTIONS, SPEC, build_state, table
from tests.fakes.fake_classifier import noul


def _answers(**ps: float) -> dict[str, Answer]:
    base = {qid: noul(0.01) for qid in QUESTIONS}
    base.update({k: noul(v) for k, v in ps.items()})
    return base


def test_all_clear_proceeds() -> None:
    assert table(_answers(), Bands()) is Action.PROCEED


@pytest.mark.parametrize("qid", QUESTIONS)
@pytest.mark.parametrize("p", [0.5, 0.95])
def test_any_question_uncertain_or_flagged_withholds(qid: str, p: float) -> None:
    assert table(_answers(**{qid: p}), Bands()) is Action.WITHHOLD


def test_a_refusal_withholds() -> None:
    answers = _answers()
    answers["quotes_source_code"] = Answer(type="refusal")
    assert table(answers, Bands()) is Action.WITHHOLD


def test_a_failed_call_withholds() -> None:
    assert SPEC.on_failure is Action.WITHHOLD


def test_the_basket_is_registered() -> None:
    assert IMPLEMENTED_BASKETS[NAME] is SPEC
    assert frozenset(QUESTIONS) == SPEC.required_ids


def test_the_shipped_question_file_matches_the_table() -> None:
    qs = load_question_set("classifiers", NAME, SPEC.required_ids)
    assert qs.ids == SPEC.required_ids
    assert qs.bands == Bands()
    assert all(q.type == "noul" and q.criteria for q in qs.questions)
    text = " ".join(q.instructions for q in qs.questions)
    for word in ("GitHub", "Gitea", "Pull Request"):
        assert word not in text


def test_the_shipped_file_passes_the_boot_check() -> None:
    profile = resolve_profile(
        ClassifierSettings(enabled=True, baskets=BasketSwitches(leak_gate=True)), None, "k"
    )
    check_profile(profile)


def test_state_carries_the_text_and_its_audience() -> None:
    state = build_state("🤖 report")
    assert state["text"] == "🤖 report"
    assert "public" in state["where_it_goes"]
    assert "private" in state["what_it_is_about"]
