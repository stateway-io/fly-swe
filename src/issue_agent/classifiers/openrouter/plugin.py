"""OpenRouter's Decisions API (``POST /api/v1/decisions``).

One request carries the state and every question; OpenRouter routes it to
the System One model named by ``model`` (default ``typesafe/jev-1.16``) and
returns one typed answer per question. The key is an ordinary OpenRouter
key, so a deployment whose ``LLM_API_KEY`` is one needs nothing new.

Transient failures (timeouts, connection errors, 429 and 5xx) are retried
``max_retries`` times here, honouring ``Retry-After``; anything left over
is a ``ClassifierError`` for the caller's ``on_error``.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Self

import httpx

from issue_agent.classifiers.base import (
    Answer,
    ClassifierError,
    ClassifierPlugin,
    Question,
    Usage,
    Verdict,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from issue_agent.classifiers.settings import ClassifierProfile

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 524, 529})
_MAX_BACKOFF_SECONDS = 30.0
_ERROR_DETAIL_CHARS = 300


class OpenRouterClassifier(ClassifierPlugin):
    type = "openrouter"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "",
        timeout_seconds: float = 15,
        max_retries: int = 2,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._model = model
        self._max_retries = max_retries
        self._sleep = sleep
        self._url = (base_url or DEFAULT_BASE_URL).rstrip("/") + "/decisions"
        self._http = httpx.Client(
            timeout=timeout_seconds,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    @classmethod
    def from_profile(cls, profile: ClassifierProfile) -> Self:
        return cls(
            api_key=profile.api_key,
            model=profile.model,
            base_url=profile.base_url,
            timeout_seconds=profile.request_timeout_seconds,
            max_retries=profile.max_retries,
        )

    def ask(self, state: Mapping[str, Any], questions: Sequence[Question]) -> Verdict:
        if not questions:
            raise ClassifierError("no questions to ask")
        body = {
            "model": self._model,
            "state": dict(state),
            "questions": {q.id: _question_body(q) for q in questions},
        }
        data = self._post(body)
        raw_answers = data.get("answers")
        if not isinstance(raw_answers, dict):
            raise ClassifierError("reply has no `answers` object")
        answers = {q.id: _parse_answer(q, raw_answers.get(q.id)) for q in questions}
        return Verdict(
            answers=answers,
            model=str(data.get("model") or self._model),
            usage=_parse_usage(data.get("usage")),
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        attempt = 0
        while True:
            try:
                response = self._http.post(self._url, json=body)
            except httpx.HTTPError as exc:
                if attempt < self._max_retries:
                    self._sleep(_backoff(attempt, None))
                    attempt += 1
                    continue
                raise ClassifierError(f"request failed: {type(exc).__name__}") from exc

            if response.status_code in _RETRY_STATUSES and attempt < self._max_retries:
                self._sleep(_backoff(attempt, response.headers.get("retry-after")))
                attempt += 1
                continue
            if response.status_code != 200:
                raise ClassifierError(f"HTTP {response.status_code}: {_error_detail(response)}")
            try:
                data = response.json()
            except ValueError as exc:
                raise ClassifierError("reply is not JSON") from exc
            if not isinstance(data, dict):
                raise ClassifierError("reply is not a JSON object")
            return data


def _question_body(question: Question) -> dict[str, Any]:
    body: dict[str, Any] = {"type": question.type, "instructions": question.instructions}
    if question.criteria is not None:
        criteria = question.criteria
        body["criteria"] = list(criteria) if isinstance(criteria, tuple) else dict(criteria)
    return body


def _probability(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ClassifierError(f"{what} is not a number")
    p = float(value)
    if not 0.0 <= p <= 1.0:
        raise ClassifierError(f"{what} is outside [0, 1]")
    return p


def _probabilities(raw: Any, what: str) -> dict[str, float]:
    if not isinstance(raw, dict) or not raw:
        raise ClassifierError(f"{what} has no probabilities")
    return {str(k): _probability(v, f"{what} probability {k!r}") for k, v in raw.items()}


def _parse_answer(question: Question, raw: Any) -> Answer:
    what = f"answer {question.id!r}"
    if not isinstance(raw, dict):
        raise ClassifierError(f"{what} is missing")
    kind = raw.get("type")
    if kind == "refusal":
        return Answer(type="refusal")
    # `predicate` is the API's alias for noul.
    if kind == "predicate":
        kind = "noul"
    if kind != question.type:
        raise ClassifierError(f"{what} has type {kind!r}, asked {question.type!r}")

    if kind == "noul":
        return Answer(type="noul", noul=_probability(raw.get("noul"), what))

    probabilities = _probabilities(raw.get("probabilities"), what)
    if kind == "choice":
        choice = raw.get("choice")
        if not isinstance(choice, str) or choice not in probabilities:
            raise ClassifierError(f"{what} picks no known option")
        return Answer(type="choice", choice=choice, probabilities=probabilities)

    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, int | float):
        raise ClassifierError(f"{what} has no score")
    return Answer(type="score", score=float(score), probabilities=probabilities)


def _parse_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    tokens = raw.get("input_tokens")
    cost = raw.get("cost")
    return Usage(
        input_tokens=tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else 0,
        cost=float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None,
    )


def _backoff(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), _MAX_BACKOFF_SECONDS)
        except ValueError:
            pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _error_detail(response: httpx.Response) -> str:
    """The service's own error message, clipped. Never the request: it
    carries the key in a header and the issue text in the body."""
    try:
        data = response.json()
    except ValueError:
        return response.reason_phrase or "error"
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    text = message if isinstance(message, str) and message else response.reason_phrase
    return (text or "error")[:_ERROR_DETAIL_CHARS]
