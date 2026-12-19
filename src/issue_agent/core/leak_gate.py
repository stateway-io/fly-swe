"""Publish guard: text about a private codebase must not reach a public
issue thread (the classifier's ``leak_gate`` basket, opt-in).

Every comment the harness posts on the issue passes through ``LeakGate.check``
(the executor's ``_Outbound.comment`` and the diagnosis comment). The gate is
active only when the route's issue thread may be public and its target may
be private (``RepoRoute.public_thread_about_private_code``) and the basket
is enabled. A withheld comment is replaced by a fixed message; its full text
goes to the task log, which is not published.

Two checks, in order:

1. the operator's ``classifier.leak_gate.internal_terms``, matched in code
   (case-insensitive whole words) and never sent anywhere;
2. the basket's questions, failing closed (a failed call withholds too).

In shadow mode both run and log, and the text is posted unchanged.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.baskets import Action, ClassifierService
from issue_agent.classifiers.tables.leak_gate import NAME, build_state
from issue_agent.logging import get_logger

if TYPE_CHECKING:
    from issue_agent.config import RepoRoute, Settings
    from issue_agent.queue.models import Task

logger = get_logger(__name__)

LEAK_GATE_COMMENT = (
    "🛑 An update was withheld here: it may expose details of the private "
    "code this work is about, and this thread is public. A maintainer can "
    "read it in the task log. Task: `{task_id}`."
)


def _term_pattern(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    if not terms:
        return None
    alternatives = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


class LeakGate:
    """Bound to one task. ``check(body)`` returns what may be posted."""

    def __init__(
        self,
        *,
        task_id: str,
        route: RepoRoute | None,
        shadow: bool,
        active: bool,
        internal_terms: tuple[str, ...],
        classifier: ClassifierService,
        log_context: dict[str, Any] | None = None,
    ) -> None:
        self._task_id = task_id
        self._route = route
        self._shadow = shadow
        self.active = active
        self._terms = _term_pattern(internal_terms)
        self._classifier = classifier
        self._log = logger.bind(task_id=task_id, basket=NAME, **(log_context or {}))

    @classmethod
    def for_task(
        cls, settings: Settings, task: Task, classifier: ClassifierService | None = None
    ) -> LeakGate:
        route = settings.route_for(task.provider_instance, task.repo)
        profile = settings.classifier_profile(route)
        classifier = classifier or ClassifierService(settings.classifier_profile)
        exposed = route.public_thread_about_private_code if route is not None else True
        return cls(
            task_id=task.id,
            route=route,
            shadow=profile.shadow,
            active=exposed and NAME in profile.baskets,
            internal_terms=profile.internal_terms,
            classifier=classifier,
            log_context={
                "repo": task.repo,
                "issue_number": task.issue_number,
                "provider_instance": task.provider_instance,
            },
        )

    def check(self, body: str) -> str:
        if not self.active or not body.strip():
            return body
        if self._terms is not None and self._terms.search(body):
            # Which term matched is not logged: the list itself is sensitive.
            return self._withhold(body, reason="internal_term")
        decision = self._classifier.decide(
            NAME, build_state(body), route=self._route, task_id=self._task_id
        )
        if decision.action is Action.WITHHOLD:
            return self._withhold(body, reason="classifier")
        return body

    def _withhold(self, body: str, *, reason: str) -> str:
        if self._shadow:
            self._log.info("leak_gate_would_withhold", reason=reason)
            return body
        # The task log is private; the thread is not.
        self._log.warning("leak_gate_withheld", reason=reason, withheld_text=body)
        return LEAK_GATE_COMMENT.format(task_id=self._task_id)
