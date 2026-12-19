"""One truth table per implemented basket. A rollout step that adds a basket
adds its module here and its question file under ``classifiers/``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from issue_agent.classifiers.tables import abuse_triage, ci_failure, comment_intent, leak_gate

if TYPE_CHECKING:
    from issue_agent.classifiers.actions import BasketSpec

TABLES: dict[str, BasketSpec] = {
    spec.name: spec
    for spec in (
        abuse_triage.SPEC,
        leak_gate.SPEC,
        comment_intent.SPEC,
        ci_failure.SPEC,
    )
}
