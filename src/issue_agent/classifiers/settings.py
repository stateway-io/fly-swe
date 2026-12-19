"""The ``classifier:`` config block, its per-repo override and the resolved
profile one task runs with.

There is no setting per question or per threshold: the config turns
baskets on and picks the shared plumbing. What a basket asks lives in its
question file (``classifiers/<basket>.yaml``).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The baskets of the opportunity map (docs/research/typesafe-classifier.md §6).
BASKETS: tuple[str, ...] = (
    "abuse_triage",
    "leak_gate",
    "category_suggestion",
    "comment_intent",
    "check_effectiveness",
    "ci_failure",
    "report_quality",
)

OnError = Literal["fail", "retry", "ignore"]


class BasketSwitches(BaseModel):
    model_config = ConfigDict(extra="forbid")

    abuse_triage: bool = False
    leak_gate: bool = False
    category_suggestion: bool = False
    comment_intent: bool = False
    check_effectiveness: bool = False
    ci_failure: bool = False
    report_quality: bool = False


class LeakGateSettings(BaseModel):
    """``classifier.leak_gate``: data for the leak gate basket, not wording.
    ``internal_terms`` are names (services, hosts, customers) that must never
    reach a public thread. They are matched in code, case-insensitively, as
    whole words, and never sent to the classifier. Keep them in the
    production config only: they are sensitive, so never commit them."""

    model_config = ConfigDict(extra="forbid")

    internal_terms: list[str] = Field(default_factory=list)


class ClassifierSettings(BaseModel):
    """The global ``classifier:`` block. Names match the ``llm:`` and
    ``worker:`` keys they mirror. The API key is not here: it is a secret
    (``CLASSIFIER_API_KEY``, else ``LLM_API_KEY``) and ``extra="forbid"``
    rejects an ``api_key`` written in config.yaml."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: str = "openrouter"
    model: str = "typesafe/jev-1.16"
    base_url: str = ""
    request_timeout_seconds: int = Field(default=15, ge=1)
    max_retries: int = Field(default=2, ge=0)
    on_error: OnError = "retry"
    backoff_schedule_seconds: list[int] = Field(default_factory=lambda: [60, 300, 1800])
    shadow: bool = True
    questions_dir: str = "classifiers"
    baskets: BasketSwitches = Field(default_factory=BasketSwitches)
    leak_gate: LeakGateSettings = Field(default_factory=LeakGateSettings)


class RepoBasketSwitches(BaseModel):
    """Per-repo basket switches: an absent key follows the global one. Typed
    without ``| None`` so an explicit ``null`` fails instead of reading as
    "off" (same convention as ``RepoLlmOverride``)."""

    model_config = ConfigDict(extra="forbid")

    abuse_triage: bool = None  # type: ignore[assignment]
    leak_gate: bool = None  # type: ignore[assignment]
    category_suggestion: bool = None  # type: ignore[assignment]
    comment_intent: bool = None  # type: ignore[assignment]
    check_effectiveness: bool = None  # type: ignore[assignment]
    ci_failure: bool = None  # type: ignore[assignment]
    report_quality: bool = None  # type: ignore[assignment]


class RepoClassifierOverride(BaseModel):
    """``repos[].classifier``: any key of the global block, merged by
    presence (``model_fields_set``), like ``repos[].llm``."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = None  # type: ignore[assignment]
    provider: str = None  # type: ignore[assignment]
    model: str = None  # type: ignore[assignment]
    base_url: str = None  # type: ignore[assignment]
    request_timeout_seconds: int = Field(default=None, ge=1)  # type: ignore[assignment]
    max_retries: int = Field(default=None, ge=0)  # type: ignore[assignment]
    on_error: OnError = None  # type: ignore[assignment]
    backoff_schedule_seconds: list[int] = None  # type: ignore[assignment]
    shadow: bool = None  # type: ignore[assignment]
    questions_dir: str = None  # type: ignore[assignment]
    baskets: RepoBasketSwitches = None  # type: ignore[assignment]
    # Replaces the global block as a whole when present.
    leak_gate: LeakGateSettings = None  # type: ignore[assignment]


class ClassifierProfile(BaseModel):
    """The classifier config resolved for one repo. ``baskets`` holds only
    the baskets that run: empty when the classifier is off."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    base_url: str
    request_timeout_seconds: int
    max_retries: int
    on_error: OnError
    backoff_schedule_seconds: tuple[int, ...]
    shadow: bool
    questions_dir: str
    baskets: frozenset[str]
    internal_terms: tuple[str, ...] = ()
    api_key: str


def resolve_profile(
    global_block: ClassifierSettings,
    override: RepoClassifierOverride | None,
    api_key: str,
) -> ClassifierProfile:
    fields = override.model_fields_set if override is not None else set()

    def pick(name: str):
        return getattr(override, name) if name in fields else getattr(global_block, name)

    basket_override = override.baskets if "baskets" in fields and override is not None else None
    basket_fields = basket_override.model_fields_set if basket_override is not None else set()
    switched_on = {
        name
        for name in BASKETS
        if (
            getattr(basket_override, name)
            if name in basket_fields
            else getattr(global_block.baskets, name)
        )
    }
    return ClassifierProfile(
        provider=pick("provider"),
        model=pick("model"),
        base_url=pick("base_url"),
        request_timeout_seconds=pick("request_timeout_seconds"),
        max_retries=pick("max_retries"),
        on_error=pick("on_error"),
        backoff_schedule_seconds=tuple(pick("backoff_schedule_seconds")),
        shadow=pick("shadow"),
        questions_dir=pick("questions_dir"),
        baskets=frozenset(switched_on) if pick("enabled") else frozenset(),
        internal_terms=tuple(t.strip() for t in pick("leak_gate").internal_terms if t.strip()),
        api_key=api_key,
    )
