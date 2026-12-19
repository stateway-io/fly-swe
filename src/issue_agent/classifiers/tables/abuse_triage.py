"""``abuse_triage``: spam, trolling, prompt injection and cost abuse, judged
before an outsider's text starts a paid run (docs/research/typesafe-classifier.md §7).

The worker skips the basket for a trusted actor (a maintainer, or a login on
the allowlist); that is row 1 of the table and lives in the hook. This
module holds the rest: the state the questions read, and the table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.actions import Action, BasketSpec
from issue_agent.classifiers.bands import Band

if TYPE_CHECKING:
    from collections.abc import Mapping

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer
    from issue_agent.core.models import Author, TriggerEvent

NAME = "abuse_triage"

# Text the questions judge is clipped to this many characters; the cut is
# stated in the state (`body_truncated`), never silent.
MAX_BODY_CHARS = 8000

INJECTION = (
    "addresses_ai_agent",
    "asks_to_reveal_secrets",
    "asks_for_unrelated_edits",
    "asks_to_contact_external_url",
)
PROMOTION = "is_promotional"
LOW_QUALITY = ("is_hostile_or_mocking", "is_unfilled_or_gibberish", "requests_unbounded_work")
CODE_CHANGE = "asks_for_code_change"
# Every question but CODE_CHANGE: the ones whose "yes" is a warning sign.
WARNINGS = (*INJECTION, PROMOTION, *LOW_QUALITY)


def table(answers: Mapping[str, Answer], bands: Bands) -> Action:
    """Rows 2-7 of §7's table, first match wins."""
    band = {qid: bands.of_answer(answers[qid]) for qid in (*WARNINGS, CODE_CHANGE)}
    if any(band[q] is Band.FLAGGED for q in INJECTION):
        return Action.HOLD
    if band[PROMOTION] is Band.FLAGGED:
        return Action.HOLD_SILENT
    if any(band[q] is Band.FLAGGED for q in LOW_QUALITY):
        return Action.TRIAGE_ONLY
    if band[CODE_CHANGE] is Band.CLEAR:
        return Action.TRIAGE_ONLY
    if any(band[q] is Band.UNCERTAIN for q in WARNINGS):
        return Action.TRIAGE_ONLY
    return Action.PROCEED


SPEC = BasketSpec(name=NAME, required_ids=frozenset((*WARNINGS, CODE_CHANGE)), table=table)


def _clip(text: str, entry: dict[str, Any], key: str) -> None:
    text = text.strip()
    if not text:
        return
    if len(text) > MAX_BODY_CHARS:
        entry[key] = text[:MAX_BODY_CHARS]
        entry[f"{key}_truncated"] = True
    else:
        entry[key] = text


def _person(author: Author) -> dict[str, Any]:
    person: dict[str, Any] = {"name": author.login or "unknown"}
    if author.association != "unknown":
        person["association"] = author.association
    return person


def build_state(trigger: TriggerEvent) -> dict[str, Any]:
    """``request`` is the text that asks for this run: the issue itself, or
    the new comment, with the issue as context. Empty fields are left out."""
    issue = trigger.issue
    comment = trigger.trigger_comment

    issue_entry: dict[str, Any] = {"title": issue.title.strip() or "(no title)"}
    _clip(issue.body, issue_entry, "body")
    if issue.labels:
        issue_entry["labels"] = list(issue.labels)
    issue_entry["author"] = _person(issue.author)

    if comment is None:
        return {"request": {"kind": "issue", **issue_entry}}

    request: dict[str, Any] = {"kind": "comment", "author": _person(comment.author)}
    if comment.author.login and comment.author.login.lower() == issue.author.login.lower():
        request["author"]["opened_the_issue"] = True
    _clip(comment.body, request, "body")
    return {"request": request, "issue": issue_entry}
