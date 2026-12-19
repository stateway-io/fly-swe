"""Core ingestion filters over the canonical ``TriggerEvent`` (PRD §3.1).

The provider's webhook adapter only normalizes; whether a well-formed event
is worth a task is decided here, once, for every forge. Every check is on
canonical fields and none makes a network call, so the webhook handler
stays fast.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from issue_agent.core.models import TriggerKind
from issue_agent.policy.comment_filter import comment_author_allowed
from issue_agent.policy.label_router import (
    LABEL_AGENT_SKIP,
    label_change_routes,
    label_removal_routes,
    labels_can_trigger,
)

if TYPE_CHECKING:
    from issue_agent.config import Settings
    from issue_agent.core.models import TriggerEvent


_LIFECYCLE_KINDS = (TriggerKind.ISSUE_CLOSED, TriggerKind.ISSUE_REOPENED)
_CREATION_KINDS = (TriggerKind.ISSUE_OPENED, TriggerKind.LABEL_ADDED)


def ingestion_filter(trigger: TriggerEvent, settings: Settings) -> str | None:
    """The reason to drop ``trigger`` at the webhook, or None to keep it."""
    if trigger.kind in _LIFECYCLE_KINDS:
        return None
    labels = trigger.issue.labels
    normalized = {lb.strip().lower() for lb in labels if lb}
    # `policy.labels.ignore`: the operator's silent opt-out, unlike
    # `agent-skip`, which is acknowledged on the issue.
    if normalized & set(settings.policy_labels_ignore):
        return "ignored_label"
    if trigger.kind in _CREATION_KINDS:
        # An issue opened with no trigger label is not agent work yet:
        # dropped here like a disallowed comment, rather than becoming a
        # task the worker skips with an "out of scope" comment. The
        # `issues.labeled` that a later label sends starts it.
        if not labels_can_trigger(labels):
            return "no_trigger_label"
        trigger_on = set(settings.policy_labels_trigger_on)
        if trigger_on and LABEL_AGENT_SKIP not in normalized and not normalized & trigger_on:
            return "no_trigger_label"
    if trigger.kind is TriggerKind.LABEL_ADDED and trigger.actor.is_self:
        # The bot's own label change (an `agent-skip` the classifier's hold
        # adds) asks the agent for nothing, like its own comments.
        return "own_bot_label"
    if trigger.kind is TriggerKind.LABEL_ADDED:
        # `wontfix` added next to `docs` leaves the routing as it was: not a
        # request for another run. Without the added label (a forge that
        # sends only the set), the webhook handler checks the issue's work.
        if trigger.added_label is not None and not label_change_routes(labels, trigger.added_label):
            return "label_change_not_routing"
        # Lifting `agent-skip` is a request for a run; removing any other
        # label is not.
        if trigger.removed_label is not None and not label_removal_routes(
            labels, trigger.removed_label
        ):
            return "label_change_not_routing"
    if trigger.trigger_comment is not None:
        return _filter_comment(trigger, settings)
    return None


def _filter_comment(trigger: TriggerEvent, settings: Settings) -> str | None:
    """Ingestion filters for a new comment (``COMMENT_ADDED``), in order."""
    assert trigger.trigger_comment is not None
    if trigger.target_kind == "pr":
        # Never let a PR Conversation comment enqueue an issue-fix task,
        # regardless of whether repos.issues == repos.target. Reviews on the
        # agent's own PRs are a distinct, not-yet-built feature (a future "PR
        # review feedback loop" would consume a different trigger than this
        # one) — see the trigger-conditions doc for the current state.
        return "comment_on_pull_request"
    author = trigger.trigger_comment.author
    if author.is_self:
        return "own_bot_comment"
    if trigger.issue.state == "closed":
        return "issue_closed"
    if author.association != "unknown" and not comment_author_allowed(
        author=author,
        issue_author_login=trigger.issue.author.login,
        settings=settings,
    ):
        # Silent drop: no task, no GitHub comment, no cost. An
        # unknown association can't be judged here without a network call;
        # the worker re-checks it before spending anything (PRD §3.1).
        return "comment_author_not_allowed"
    return None
