"""Certainty bands: a probability read as clear, uncertain or flagged.

The defaults are the Pareto split (``p < 0.2`` clear, ``p >= 0.8``
flagged). A basket's question file may set its own; the config never does.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from issue_agent.classifiers.base import Answer

DEFAULT_CLEAR_BELOW = 0.2
DEFAULT_FLAGGED_AT = 0.8


class Band(StrEnum):
    CLEAR = "clear"
    UNCERTAIN = "uncertain"
    FLAGGED = "flagged"


@dataclass(frozen=True)
class Bands:
    clear_below: float = DEFAULT_CLEAR_BELOW
    flagged_at: float = DEFAULT_FLAGGED_AT

    def __post_init__(self) -> None:
        if not 0.0 < self.clear_below < self.flagged_at <= 1.0:
            raise ValueError(
                "bands need 0 < clear_below < flagged_at <= 1, got "
                f"clear_below={self.clear_below}, flagged_at={self.flagged_at}"
            )

    def of(self, p: float) -> Band:
        if p < self.clear_below:
            return Band.CLEAR
        if p >= self.flagged_at:
            return Band.FLAGGED
        return Band.UNCERTAIN

    def of_answer(self, answer: Answer) -> Band | None:
        """The band of a noul's probability, or of a choice's top option.

        A refusal is UNCERTAIN: not answered, so never read as clear. A
        score has no single probability to band (read its levels), so None.
        """
        if answer.refused:
            return Band.UNCERTAIN
        if answer.type == "noul" and answer.noul is not None:
            return self.of(answer.noul)
        if answer.type == "choice" and answer.choice is not None:
            return self.of(answer.probabilities.get(answer.choice, 0.0))
        return None
