"""Trust gate: whose text may drive the agent (opt-in, ``policy.trust_gate``).

On a public repo anyone can open an issue, and an issue form can label it on
the way in, so the label router alone would start a fix run from a
stranger's text. With the gate on, a fix or diagnose run needs a trusted
*actor* — whoever caused the event: the issue's opener (``opened``), the
labeler (``labeled``) or the commenter (``comment``). An outsider's issue
still runs once a maintainer labels it or comments on it, because the
maintainer is then the actor.

Trusted means a canonical association in
``policy.trust_gate.trusted_associations`` or a login on ``ALLOWED_AUTHORS``
or ``comments.author_filter.allowlist``. The association comes from the
event when the forge reported it, else from ``ForgeClient.author_permission``;
a lookup that fails counts as untrusted (fail closed).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from issue_agent.core.models import TriggerKind

if TYPE_CHECKING:
    from collections.abc import Callable

    from issue_agent.config import Settings
    from issue_agent.core.models import Association, Author, TriggerEvent


def _event_author(trigger: TriggerEvent) -> Author:
    """The actor, with the association the event carried for them, if any.
    A webhook's ``sender`` has none; the issue's and the comment's authors
    do, and on ``opened`` / ``comment`` they are the actor."""
    if trigger.trigger_comment is not None:
        return trigger.trigger_comment.author
    if trigger.kind is TriggerKind.ISSUE_OPENED:
        return trigger.issue.author
    return trigger.actor


def actor_trusted(
    trigger: TriggerEvent,
    settings: Settings,
    author_permission: Callable[[str], Association],
) -> tuple[bool, str]:
    """``(trusted, login)`` for the trigger's actor. Always trusted with the
    gate off, and for the harness's own follow-ups (a CI failure on a PR an
    earlier, already-trusted run opened)."""
    if not settings.policy_trust_gate_enabled or trigger.kind is TriggerKind.CI_FAILED:
        return True, trigger.actor.login
    return is_trusted_actor(trigger, settings, author_permission)


def is_trusted_actor(
    trigger: TriggerEvent,
    settings: Settings,
    author_permission: Callable[[str], Association],
) -> tuple[bool, str]:
    """``(trusted, login)`` by the trust rule alone, whether or not the gate
    is on: a login on ``ALLOWED_AUTHORS`` or the comment allowlist, or an
    association in ``trusted_associations``. The classifier's
    ``abuse_triage`` basket skips a trusted actor even with the gate off."""
    author = _event_author(trigger)
    login = (author.login or trigger.actor.login or "").strip()
    if not login or author.is_self:
        # The agent's own comments never start a run (ingestion drops them).
        return False, login

    allowlist = {
        a.strip().lower()
        for a in [*settings.allowed_authors, *settings.comments_author_filter_allowlist]
    }
    if login.lower() in allowlist:
        return True, login

    association = author.association
    if association == "unknown":
        try:
            association = author_permission(login)
        except Exception:
            association = "unknown"
    trusted = {a.strip().lower() for a in settings.policy_trust_gate_trusted_associations}
    return association != "unknown" and association in trusted, login
