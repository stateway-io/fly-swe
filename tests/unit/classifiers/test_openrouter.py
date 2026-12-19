"""classifiers/openrouter/plugin.py — the Decisions API client."""

from __future__ import annotations

import json

import httpx
import pytest

from issue_agent.classifiers.base import ClassifierError, Question
from issue_agent.classifiers.openrouter.plugin import (
    DEFAULT_BASE_URL,
    OpenRouterClassifier,
    _backoff,
)
from issue_agent.classifiers.settings import ClassifierSettings, resolve_profile

NOUL = Question(
    id="is_spam",
    type="noul",
    instructions="Is `text` spam?",
    criteria={"true": "Ads.", "false": "A bug report."},
)
CHOICE = Question(
    id="team",
    type="choice",
    instructions="Which team?",
    criteria={"billing": "Money.", "ops": None},
)
SCORE = Question(
    id="urgency", type="score", instructions="How urgent?", criteria=("Later", "Soon", "Now")
)


def _plugin(handler, *, max_retries: int = 0, sleeps: list[float] | None = None, **kwargs):
    return OpenRouterClassifier(
        api_key="sk-or-test",
        model="typesafe/jev-1.16",
        max_retries=max_retries,
        transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
        **kwargs,
    )


def _ok(answers: dict, **extra) -> httpx.Response:
    return httpx.Response(
        200, json={"model": "typesafe/jev-1.16-20261216", "answers": answers, **extra}
    )


def test_request_carries_model_state_questions_and_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(
            {
                "is_spam": {"type": "noul", "noul": 0.1},
                "team": {
                    "type": "choice",
                    "choice": "ops",
                    "probabilities": {"billing": 0.3, "ops": 0.7},
                },
                "urgency": {
                    "type": "score",
                    "score": 1.84,
                    "probabilities": {"0": 0.01, "1": 0.14, "2": 0.85},
                },
            },
            usage={"input_tokens": 120, "output_tokens": 0, "cost": 0.0000025},
        )

    verdict = _plugin(handler).ask({"text": "buy now"}, (NOUL, CHOICE, SCORE))

    request = seen[0]
    assert str(request.url) == f"{DEFAULT_BASE_URL}/decisions"
    assert request.headers["authorization"] == "Bearer sk-or-test"
    body = json.loads(request.content)
    assert body == {
        "model": "typesafe/jev-1.16",
        "state": {"text": "buy now"},
        "questions": {
            "is_spam": {
                "type": "noul",
                "instructions": "Is `text` spam?",
                "criteria": {"true": "Ads.", "false": "A bug report."},
            },
            "team": {
                "type": "choice",
                "instructions": "Which team?",
                "criteria": {"billing": "Money.", "ops": None},
            },
            "urgency": {
                "type": "score",
                "instructions": "How urgent?",
                "criteria": ["Later", "Soon", "Now"],
            },
        },
    }
    assert verdict.model == "typesafe/jev-1.16-20261216"
    assert verdict.answers["is_spam"].noul == 0.1
    assert verdict.answers["team"].choice == "ops"
    assert verdict.answers["team"].probabilities == {"billing": 0.3, "ops": 0.7}
    assert verdict.answers["urgency"].score == 1.84
    assert verdict.usage.input_tokens == 120
    assert verdict.usage.cost == 0.0000025


def test_a_noul_without_criteria_sends_none() -> None:
    bare = Question(id="q", type="noul", instructions="Is it?")

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["questions"]["q"] == {
            "type": "noul",
            "instructions": "Is it?",
        }
        return _ok({"q": {"type": "noul", "noul": 0.5}})

    assert _plugin(handler).ask({}, (bare,)).answers["q"].noul == 0.5


def test_custom_base_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://proxy.example/v1/decisions"
        return _ok({"is_spam": {"type": "noul", "noul": 0.0}})

    _plugin(handler, base_url="https://proxy.example/v1/").ask({}, (NOUL,))


def test_predicate_alias_and_refusal() -> None:
    other = Question(id="other", type="noul", instructions="?")

    def handler(_request: httpx.Request) -> httpx.Response:
        return _ok({"is_spam": {"type": "predicate", "noul": 0.95}, "other": {"type": "refusal"}})

    verdict = _plugin(handler).ask({}, (NOUL, other))
    assert verdict.answers["is_spam"].noul == 0.95
    assert verdict.answers["other"].refused


def test_missing_usage_and_model_fall_back() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"answers": {"is_spam": {"type": "noul", "noul": 1}}})

    verdict = _plugin(handler).ask({}, (NOUL,))
    assert verdict.model == "typesafe/jev-1.16"
    assert verdict.usage.input_tokens == 0
    assert verdict.usage.cost is None


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "yes",
        {"type": "choice", "choice": "x", "probabilities": {"x": 1.0}},
        {"type": "noul"},
        {"type": "noul", "noul": True},
        {"type": "noul", "noul": 1.5},
        {"type": "noul", "noul": "0.4"},
    ],
)
def test_malformed_noul_answers_are_errors(answer) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _ok({} if answer is None else {"is_spam": answer})

    with pytest.raises(ClassifierError):
        _plugin(handler).ask({}, (NOUL,))


@pytest.mark.parametrize(
    "answer",
    [
        {"type": "choice", "choice": "nope", "probabilities": {"billing": 1.0}},
        {"type": "choice", "choice": "ops", "probabilities": {}},
        {"type": "choice", "choice": "ops", "probabilities": {"ops": -0.1}},
    ],
)
def test_malformed_choice_answers_are_errors(answer) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _ok({"team": answer})

    with pytest.raises(ClassifierError):
        _plugin(handler).ask({}, (CHOICE,))


def test_a_score_without_a_score_is_an_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _ok({"urgency": {"type": "score", "probabilities": {"0": 1.0}}})

    with pytest.raises(ClassifierError):
        _plugin(handler).ask({}, (SCORE,))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=["a list"]),
        httpx.Response(200, json={"no": "answers"}),
    ],
)
def test_malformed_replies_are_errors(response) -> None:
    with pytest.raises(ClassifierError):
        _plugin(lambda _r: response).ask({}, (NOUL,))


def test_a_client_error_is_not_retried_and_names_the_service_message() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"error": {"code": 401, "message": "No auth credentials"}})

    with pytest.raises(ClassifierError, match="HTTP 401: No auth credentials") as excinfo:
        _plugin(handler, max_retries=3).ask({}, (NOUL,))
    assert len(calls) == 1
    assert "sk-or-test" not in str(excinfo.value)


def test_an_error_without_a_json_body_uses_the_reason() -> None:
    with pytest.raises(ClassifierError, match="HTTP 400: Bad Request"):
        _plugin(lambda _r: httpx.Response(400, content=b"<html>")).ask({}, (NOUL,))


def test_transient_statuses_are_retried_honouring_retry_after() -> None:
    sleeps: list[float] = []
    replies = iter(
        [
            httpx.Response(429, headers={"retry-after": "3"}),
            httpx.Response(503),
            _ok({"is_spam": {"type": "noul", "noul": 0.2}}),
        ]
    )
    verdict = _plugin(lambda _r: next(replies), max_retries=2, sleeps=sleeps).ask({}, (NOUL,))
    assert verdict.answers["is_spam"].noul == 0.2
    assert sleeps == [3.0, 2.0]


def test_transient_failures_past_max_retries_raise() -> None:
    sleeps: list[float] = []
    with pytest.raises(ClassifierError, match="HTTP 502"):
        _plugin(lambda _r: httpx.Response(502), max_retries=1, sleeps=sleeps).ask({}, (NOUL,))
    assert sleeps == [1.0]


def test_transport_errors_are_retried_then_raise() -> None:
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ClassifierError, match="ReadTimeout"):
        _plugin(handler, max_retries=2, sleeps=sleeps).ask({}, (NOUL,))
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize(
    ("attempt", "retry_after", "expected"),
    [
        (0, None, 1.0),
        (3, None, 8.0),
        (10, None, 30.0),
        (0, "999", 30.0),
        (0, "soon", 1.0),
        (0, "-4", 0.0),
    ],
)
def test_backoff(attempt, retry_after, expected) -> None:
    assert _backoff(attempt, retry_after) == expected


def test_from_profile_uses_the_resolved_profile() -> None:
    profile = resolve_profile(
        ClassifierSettings(
            base_url="https://p.example/v1", request_timeout_seconds=7, max_retries=4
        ),
        None,
        "sk-or-key",
    )
    plugin = OpenRouterClassifier.from_profile(profile)
    assert plugin._url == "https://p.example/v1/decisions"
    assert plugin._max_retries == 4
    assert plugin._http.timeout.read == 7
    assert plugin._http.headers["authorization"] == "Bearer sk-or-key"
