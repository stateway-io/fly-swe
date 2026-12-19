"""``ci_failure``: did a watched change request's checks fail because of the
change, or because of the CI's own infrastructure
(docs/research/typesafe-classifier.md §6)?

A cost saver: only a failure clearly outside the code, with logs that show
no error in the code, skips the paid fix attempt (``HOLD``: the CI monitor
asks a human to re-run the checks). Any doubt goes on to the fix, as
without the basket.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.actions import Action, BasketSpec
from issue_agent.classifiers.bands import Band

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer
    from issue_agent.core.models import CICheck, CIFailureLog

NAME = "ci_failure"

INFRA = "failed_outside_the_code"
CODE = "shows_an_error_in_the_code"


def table(answers: Mapping[str, Answer], bands: Bands) -> Action:
    infra = bands.of_answer(answers[INFRA])
    code = bands.of_answer(answers[CODE])
    if infra is Band.FLAGGED and code is Band.CLEAR:
        return Action.HOLD
    return Action.PROCEED


SPEC = BasketSpec(name=NAME, required_ids=frozenset({INFRA, CODE}), table=table)


def build_state(failed: Sequence[CICheck], logs: Sequence[CIFailureLog]) -> dict[str, Any]:
    """One entry per failed check: its name, the forge's one-line summary
    and the end of its log (already capped by ``ci_monitor.log_max_chars``).
    Empty fields are left out."""
    excerpts = {entry.check_name: entry.excerpt for entry in logs}
    checks: list[dict[str, Any]] = []
    for check in failed:
        entry: dict[str, Any] = {"name": check.name}
        if check.summary.strip():
            entry["summary"] = check.summary
        excerpt = excerpts.get(check.name, "")
        if excerpt.strip():
            entry["log_tail"] = excerpt
        checks.append(entry)
    return {"failed_checks": checks}
