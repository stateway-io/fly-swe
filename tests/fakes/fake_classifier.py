"""A classifier plugin with canned answers, for core and basket tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from issue_agent.classifiers.base import (
    Answer,
    ClassifierError,
    ClassifierPlugin,
    Question,
    Usage,
    Verdict,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from issue_agent.classifiers.settings import ClassifierProfile


def noul(p: float) -> Answer:
    return Answer(type="noul", noul=p)


class FakeClassifier(ClassifierPlugin):
    """Answers each question from ``answers`` (by id). A noul with no canned
    answer gets ``default_noul`` when set; any other gap raises
    ``ClassifierError``, as a real plugin must. ``error`` makes every call
    fail. Records every call in ``calls``."""

    type = "fake"

    def __init__(
        self,
        answers: Mapping[str, Answer] | None = None,
        *,
        default_noul: float | None = None,
        error: str | None = None,
        model: str = "fake/model-1",
    ) -> None:
        self.answers = dict(answers or {})
        self.default_noul = default_noul
        self.error = error
        self.model = model
        self.calls: list[tuple[dict[str, Any], tuple[Question, ...]]] = []

    @classmethod
    def from_profile(cls, profile: ClassifierProfile) -> Self:
        return cls(model=profile.model)

    def ask(self, state: Mapping[str, Any], questions: Sequence[Question]) -> Verdict:
        self.calls.append((dict(state), tuple(questions)))
        if self.error is not None:
            raise ClassifierError(self.error)
        if not questions:
            raise ClassifierError("no questions to ask")
        answers = {}
        for q in questions:
            answer = self.answers.get(q.id)
            if answer is None:
                if q.type != "noul" or self.default_noul is None:
                    raise ClassifierError(f"no answer for {q.type} {q.id!r}")
                answer = noul(self.default_noul)
            answers[q.id] = answer
        return Verdict(answers=answers, model=self.model, usage=Usage(input_tokens=10))
