"""The classifier port and its canonical questions and answers.

A plugin turns canonical ``Question``s plus a JSON-like ``state`` into one
``Answer`` per question. No vendor type crosses this boundary, so a basket's
truth table never knows which service answered it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from issue_agent.classifiers.settings import ClassifierProfile

QuestionType = Literal["noul", "choice", "score"]
AnswerType = Literal["noul", "choice", "score", "refusal"]


@dataclass(frozen=True)
class Question:
    """One typed question. ``id`` names the answer; ``criteria`` is, by type:

    - ``noul``: optional ``{"true": ..., "false": ...}`` descriptions;
    - ``choice``: ``{option: description or None}``, at least one option;
    - ``score``: the levels, lowest first.
    """

    id: str
    type: QuestionType
    instructions: str
    criteria: Mapping[str, str | None] | tuple[str, ...] | None = None


@dataclass(frozen=True)
class Answer:
    """A plugin's answer to one question.

    - ``noul``: ``noul`` is the probability that the statement is true;
    - ``choice``: ``choice`` is the top option, ``probabilities`` maps every
      option to its probability;
    - ``score``: ``score`` is the expected level (0-based, may fall between
      levels), ``probabilities`` maps ``"0"``, ``"1"``... to each level's;
    - ``refusal``: the model declined; read it as not answered.
    """

    type: AnswerType
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    probabilities: Mapping[str, float] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        return self.type == "refusal"


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    # In the service's billing unit when it reports one; None otherwise.
    cost: float | None = None


@dataclass(frozen=True)
class Verdict:
    """Every answer of one request, keyed by question id."""

    answers: Mapping[str, Answer]
    model: str
    usage: Usage = field(default_factory=Usage)


class ClassifierError(Exception):
    """The call failed (network, auth, quota, malformed reply). Never an
    answer: the caller applies ``on_error``, it does not read a "no"."""


class ClassifierPlugin(ABC):
    """A classifier service. Implementations must return an ``Answer`` for
    every question asked, or raise ``ClassifierError`` — never a partial
    ``Verdict``."""

    type: ClassVar[str]

    @classmethod
    @abstractmethod
    def from_profile(cls, profile: ClassifierProfile) -> Self: ...

    @abstractmethod
    def ask(self, state: Mapping[str, Any], questions: Sequence[Question]) -> Verdict: ...
