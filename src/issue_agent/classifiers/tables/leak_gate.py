"""``leak_gate``: text about to be posted on a public issue thread about a
private codebase (docs/research/typesafe-classifier.md §8).

A leak can't be taken back, so the basket fails closed: any question
flagged **or uncertain**, a refusal, or a failed call withholds the text.
The operator's ``internal_terms`` are matched in code by the hook
(``core/leak_gate.py``), never sent to the classifier.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.actions import Action, BasketSpec
from issue_agent.classifiers.bands import Band

if TYPE_CHECKING:
    from collections.abc import Mapping

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer

NAME = "leak_gate"

QUESTIONS = (
    "quotes_source_code",
    "names_internal_host",
    "contains_personal_data",
    "includes_raw_logs",
)


def table(answers: Mapping[str, Answer], bands: Bands) -> Action:
    if all(bands.of_answer(answers[qid]) is Band.CLEAR for qid in QUESTIONS):
        return Action.PROCEED
    return Action.WITHHOLD


SPEC = BasketSpec(
    name=NAME, required_ids=frozenset(QUESTIONS), table=table, on_failure=Action.WITHHOLD
)


def build_state(text: str) -> dict[str, Any]:
    return {
        "text": text,
        "where_it_goes": "A public discussion thread that anyone can read.",
        "what_it_is_about": "Work on a private codebase that the public cannot see.",
    }
