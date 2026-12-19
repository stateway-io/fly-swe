"""``comment_intent``: does a new comment ask for anything, before it
starts a paid follow-up run (docs/research/typesafe-classifier.md §6)?

A cost saver, so it errs on running: only a comment that is clearly a
thank-you or an acknowledgement, and clearly asks for nothing, is dropped.
Any uncertainty proceeds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.actions import Action, BasketSpec
from issue_agent.classifiers.bands import Band

if TYPE_CHECKING:
    from collections.abc import Mapping

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer
    from issue_agent.core.models import TriggerEvent

NAME = "comment_intent"

ASKS = "asks_for_work"
THANKS = "is_only_thanks_or_ack"

MAX_BODY_CHARS = 4000


def table(answers: Mapping[str, Answer], bands: Bands) -> Action:
    asks = bands.of_answer(answers[ASKS])
    thanks = bands.of_answer(answers[THANKS])
    if thanks is Band.FLAGGED and asks is Band.CLEAR:
        return Action.DROP
    return Action.PROCEED


SPEC = BasketSpec(name=NAME, required_ids=frozenset({ASKS, THANKS}), table=table)


def build_state(trigger: TriggerEvent) -> dict[str, Any]:
    comment = trigger.trigger_comment
    body = comment.body if comment is not None else ""
    state: dict[str, Any] = {
        "comment": {"author": (comment.author.login if comment else trigger.actor.login)},
        "issue": {"title": trigger.issue.title or "(no title)"},
    }
    if body.strip():
        state["comment"]["body"] = body[:MAX_BODY_CHARS]
        if len(body) > MAX_BODY_CHARS:
            state["comment"]["body_truncated"] = True
    return state
