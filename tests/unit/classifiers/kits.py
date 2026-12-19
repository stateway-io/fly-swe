"""Per-plugin kits for the classifier contract suite.

A kit builds its plugin with the network stubbed: ``build(answering=...)``
returns a plugin that answers the given questions, ``build(failing=True)``
one whose service is down. Adding a type to ``BUILTIN_CLASSIFIER_TYPES``
means adding a kit here; the contract suite fails until one exists.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import httpx

from issue_agent.classifiers.openrouter.plugin import OpenRouterClassifier
from tests.fakes.fake_classifier import FakeClassifier

if TYPE_CHECKING:
    from issue_agent.classifiers.base import ClassifierPlugin, Question


class ClassifierKit(Protocol):
    type: str

    def build(
        self, *, answering: tuple[Question, ...] = (), failing: bool = False
    ) -> ClassifierPlugin: ...


def wire_answer(question: Question) -> dict:
    """A well-formed Decisions API answer to ``question``."""
    if question.type == "noul":
        return {"type": "noul", "noul": 0.9, "confidence": 0.8}
    if question.type == "choice":
        options = list(question.criteria or {})
        probabilities = {k: (1.0 if i == 0 else 0.0) for i, k in enumerate(options)}
        return {"type": "choice", "choice": options[0], "probabilities": probabilities}
    levels = len(question.criteria or ())
    probabilities = {str(i): (1.0 if i == 0 else 0.0) for i in range(levels)}
    return {"type": "score", "score": 0.0, "probabilities": probabilities}


@dataclass
class OpenRouterKit:
    type: str = OpenRouterClassifier.type

    def build(
        self, *, answering: tuple[Question, ...] = (), failing: bool = False
    ) -> ClassifierPlugin:
        def handler(request: httpx.Request) -> httpx.Response:
            if failing:
                return httpx.Response(503, json={"error": {"code": 503, "message": "down"}})
            asked = json.loads(request.content)["questions"]
            answers = {q.id: wire_answer(q) for q in answering if q.id in asked}
            return httpx.Response(200, json={"model": "typesafe/jev-1.16", "answers": answers})

        return OpenRouterClassifier(
            api_key="test-key",
            model="typesafe/jev-1.16",
            max_retries=0,
            transport=httpx.MockTransport(handler),
            sleep=lambda _s: None,
        )


@dataclass
class FakeKit:
    type: str = FakeClassifier.type

    def build(
        self, *, answering: tuple[Question, ...] = (), failing: bool = False
    ) -> ClassifierPlugin:
        from tests.fakes.fake_classifier import noul

        if failing:
            return FakeClassifier(error="down")
        from issue_agent.classifiers.base import Answer

        canned = {}
        for q in answering:
            wire = wire_answer(q)
            if q.type == "noul":
                canned[q.id] = noul(wire["noul"])
            else:
                canned[q.id] = Answer(
                    type=q.type,
                    choice=wire.get("choice"),
                    score=wire.get("score"),
                    probabilities=wire["probabilities"],
                )
        return FakeClassifier(canned)


KITS: dict[str, ClassifierKit] = {kit.type: kit for kit in (OpenRouterKit(), FakeKit())}
