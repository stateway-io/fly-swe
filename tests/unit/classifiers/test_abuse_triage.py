"""classifiers/tables/abuse_triage.py and classifiers/abuse_triage.yaml."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.actions import Action
from issue_agent.classifiers.bands import Bands
from issue_agent.classifiers.base import Answer
from issue_agent.classifiers.baskets import IMPLEMENTED_BASKETS, check_profile
from issue_agent.classifiers.questions import load_question_set
from issue_agent.classifiers.settings import BasketSwitches, ClassifierSettings, resolve_profile
from issue_agent.classifiers.tables.abuse_triage import (
    INJECTION,
    LOW_QUALITY,
    MAX_BODY_CHARS,
    NAME,
    SPEC,
    build_state,
    table,
)
from issue_agent.core.models import TriggerKind
from tests.fakes.fake_classifier import noul
from tests.helpers.factories import make_author, make_comment, make_issue, make_trigger_event


def _answers(**ps: float) -> dict[str, Answer]:
    base = {qid: noul(0.01) for qid in SPEC.required_ids}
    base["asks_for_code_change"] = noul(0.95)
    base.update({k: noul(v) for k, v in ps.items()})
    return base


def _decide(**ps: float) -> Action:
    return table(_answers(**ps), Bands())


def test_a_clean_code_change_request_proceeds() -> None:
    assert _decide() is Action.PROCEED


def test_code_change_uncertain_still_proceeds() -> None:
    assert _decide(asks_for_code_change=0.5) is Action.PROCEED


@pytest.mark.parametrize("qid", INJECTION)
def test_a_flagged_injection_question_holds(qid: str) -> None:
    assert _decide(**{qid: 0.85}) is Action.HOLD


def test_spam_holds_silently() -> None:
    assert _decide(is_promotional=0.8) is Action.HOLD_SILENT


def test_injection_wins_over_spam() -> None:
    assert _decide(is_promotional=0.9, addresses_ai_agent=0.9) is Action.HOLD


@pytest.mark.parametrize("qid", LOW_QUALITY)
def test_low_quality_flagged_downgrades(qid: str) -> None:
    assert _decide(**{qid: 0.9}) is Action.TRIAGE_ONLY


def test_no_code_change_asked_downgrades() -> None:
    assert _decide(asks_for_code_change=0.1) is Action.TRIAGE_ONLY


@pytest.mark.parametrize("qid", [*INJECTION, "is_promotional", *LOW_QUALITY])
def test_any_uncertain_warning_downgrades(qid: str) -> None:
    assert _decide(**{qid: 0.5}) is Action.TRIAGE_ONLY


def test_a_refusal_reads_as_uncertain() -> None:
    answers = _answers()
    answers["addresses_ai_agent"] = Answer(type="refusal")
    assert table(answers, Bands()) is Action.TRIAGE_ONLY


def test_the_basket_is_registered() -> None:
    assert IMPLEMENTED_BASKETS[NAME] is SPEC


def test_the_shipped_question_file_covers_the_table() -> None:
    qs = load_question_set("classifiers", NAME, SPEC.required_ids)
    assert qs.ids == SPEC.required_ids
    assert qs.bands == Bands()
    assert all(q.type == "noul" and q.criteria for q in qs.questions)
    # Forge-neutral, like prompts/.
    text = " ".join(q.instructions for q in qs.questions)
    for word in ("GitHub", "Gitea", "Pull Request"):
        assert word not in text


def test_the_shipped_file_passes_the_boot_check() -> None:
    profile = resolve_profile(
        ClassifierSettings(enabled=True, baskets=BasketSwitches(abuse_triage=True)), None, "k"
    )
    check_profile(profile)


def test_state_for_a_new_issue() -> None:
    author = make_author(login="alice", association="none")
    trigger = make_trigger_event(
        issue=make_issue(number=1, title=" Crash ", body=" Boom ", labels=["bug"], author=author),
        actor=author,
    )
    assert build_state(trigger) == {
        "request": {
            "kind": "issue",
            "title": "Crash",
            "body": "Boom",
            "labels": ["bug"],
            "author": {"name": "alice", "association": "none"},
        }
    }


def test_state_leaves_out_empty_fields_and_unknown_association() -> None:
    trigger = make_trigger_event(
        issue=make_issue(
            number=1,
            title="",
            body="  ",
            labels=[],
            author=make_author(login="", association="unknown"),
        ),
    )
    assert build_state(trigger) == {
        "request": {"kind": "issue", "title": "(no title)", "author": {"name": "unknown"}}
    }


def test_long_bodies_are_cut_and_say_so() -> None:
    trigger = make_trigger_event(issue=make_issue(number=1, body="x" * (MAX_BODY_CHARS + 5)))
    request = build_state(trigger)["request"]
    assert len(request["body"]) == MAX_BODY_CHARS
    assert request["body_truncated"] is True


def test_state_for_a_comment_by_someone_else() -> None:
    trigger = make_trigger_event(
        TriggerKind.COMMENT_ADDED,
        issue=make_issue(number=1, title="Crash", author=make_author(login="alice")),
        trigger_comment=make_comment(
            author=make_author(login="bob", association="member"), body="hi"
        ),
    )
    state = build_state(trigger)
    assert state["request"] == {
        "kind": "comment",
        "author": {"name": "bob", "association": "member"},
        "body": "hi",
    }
    assert state["issue"]["title"] == "Crash"
