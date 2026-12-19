"""classifiers/tables/comment_intent.py and classifiers/comment_intent.yaml."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.actions import Action
from issue_agent.classifiers.bands import Bands
from issue_agent.classifiers.baskets import IMPLEMENTED_BASKETS, check_profile
from issue_agent.classifiers.questions import load_question_set
from issue_agent.classifiers.settings import BasketSwitches, ClassifierSettings, resolve_profile
from issue_agent.classifiers.tables.comment_intent import (
    ASKS,
    MAX_BODY_CHARS,
    NAME,
    SPEC,
    THANKS,
    build_state,
    table,
)
from issue_agent.core.models import TriggerKind
from tests.fakes.fake_classifier import noul
from tests.helpers.factories import make_author, make_comment, make_issue, make_trigger_event


@pytest.mark.parametrize(
    ("asks", "thanks", "action"),
    [
        (0.01, 0.99, Action.DROP),
        (0.01, 0.5, Action.PROCEED),
        (0.5, 0.99, Action.PROCEED),
        (0.99, 0.99, Action.PROCEED),
        (0.99, 0.01, Action.PROCEED),
        (0.01, 0.01, Action.PROCEED),
    ],
)
def test_only_a_clear_thank_you_is_dropped(asks: float, thanks: float, action: Action) -> None:
    assert table({ASKS: noul(asks), THANKS: noul(thanks)}, Bands()) is action


def test_the_basket_is_registered_and_follows_on_error() -> None:
    assert IMPLEMENTED_BASKETS[NAME] is SPEC
    assert SPEC.on_failure is None


def test_the_shipped_question_file_matches_the_table() -> None:
    qs = load_question_set("classifiers", NAME, SPEC.required_ids)
    assert qs.ids == SPEC.required_ids
    assert all(q.type == "noul" and q.criteria for q in qs.questions)
    check_profile(
        resolve_profile(
            ClassifierSettings(enabled=True, baskets=BasketSwitches(comment_intent=True)),
            None,
            "k",
        )
    )


def _comment_trigger(body: str, title: str = "Broken"):
    author = make_author(login="ana")
    return make_trigger_event(
        TriggerKind.COMMENT_ADDED,
        issue=make_issue(title=title),
        actor=author,
        trigger_comment=make_comment(author=author, body=body),
    )


def test_state_holds_the_comment_and_the_issue_title() -> None:
    assert build_state(_comment_trigger("thanks")) == {
        "comment": {"author": "ana", "body": "thanks"},
        "issue": {"title": "Broken"},
    }


def test_state_cuts_a_long_comment_and_leaves_out_an_empty_one() -> None:
    long = build_state(_comment_trigger("x" * (MAX_BODY_CHARS + 5)))
    assert len(long["comment"]["body"]) == MAX_BODY_CHARS
    assert long["comment"]["body_truncated"] is True
    assert "body" not in build_state(_comment_trigger("  ", title=""))["comment"]
    assert build_state(_comment_trigger("", title=""))["issue"]["title"] == "(no title)"


def test_state_falls_back_to_the_actor_without_a_comment() -> None:
    trigger = make_trigger_event(
        TriggerKind.COMMENT_ADDED, actor=make_author(login="bo"), trigger_comment=None
    )
    assert build_state(trigger)["comment"] == {"author": "bo"}
