"""What a basket's truth table returns, and what a basket is.

Kept apart from ``baskets.py`` so the tables (``classifiers/tables/``) can
import it without a cycle; ``baskets.py`` re-exports both.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer


class Action(StrEnum):
    PROCEED = "proceed"
    TRIAGE_ONLY = "triage_only"
    # Stop before any run; the hook acknowledges it on the issue.
    HOLD = "hold"
    # Stop before any run, without a reply (spam gets nothing back).
    HOLD_SILENT = "hold_silent"
    WITHHOLD = "withhold"
    # End the task quietly: the trigger asked for nothing (a thank-you).
    DROP = "drop"
    RETRY = "retry"
    FAIL = "fail"


@dataclass(frozen=True)
class BasketSpec:
    """``table`` maps a full set of answers to an action; it must give
    every combination an outcome. ``on_failure`` overrides ``on_error`` for a
    basket that must fail closed (the leak gate withholds)."""

    name: str
    required_ids: frozenset[str]
    table: Callable[[Mapping[str, Answer], Bands], Action]
    on_failure: Action | None = None
