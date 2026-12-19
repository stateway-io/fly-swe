"""The one entry point the harness calls: ``ClassifierService.decide``.

A basket is a question file plus a truth table. ``decide`` asks the
basket's questions, bands the answers, runs the table and returns a
``BasketDecision`` whose ``action`` the hook maps onto a path the harness
already has. The verdict is logged (``classifier_verdict``) and stored
nowhere else.

Shadow mode logs the verdict and returns ``PROCEED``. A failed call returns
the action ``on_error`` names — ``RETRY``, ``FAIL`` or ``PROCEED`` for
``ignore`` — unless the basket fails closed (``BasketSpec.on_failure``).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from issue_agent.classifiers.base import ClassifierError
from issue_agent.classifiers.questions import QuestionSet, load_question_set
from issue_agent.classifiers.registry import BUILTIN_CLASSIFIER_TYPES, build_classifier
from issue_agent.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from issue_agent.classifiers.bands import Bands
    from issue_agent.classifiers.base import Answer, ClassifierPlugin
    from issue_agent.classifiers.settings import ClassifierProfile

logger = get_logger(__name__)


class Action(StrEnum):
    PROCEED = "proceed"
    TRIAGE_ONLY = "triage_only"
    HOLD = "hold"
    WITHHOLD = "withhold"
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


# Baskets with a truth table in code. Enabling one that is not here fails
# at boot (``check_profile``). Each rollout step adds its basket.
IMPLEMENTED_BASKETS: dict[str, BasketSpec] = {}

_ON_ERROR_ACTIONS = {"retry": Action.RETRY, "fail": Action.FAIL, "ignore": Action.PROCEED}


@dataclass(frozen=True)
class BasketDecision:
    """``action`` is what the hook does. ``ran`` is False when the basket is
    off for the repo. ``verdict_action`` is what the table said, even in
    shadow mode; None when nothing was answered."""

    basket: str
    action: Action
    ran: bool
    shadow: bool = False
    verdict_action: Action | None = None
    error: str | None = None


def check_profile(
    profile: ClassifierProfile, specs: Mapping[str, BasketSpec] | None = None
) -> None:
    """Boot-time validation of one resolved profile; raises ValueError."""
    specs = IMPLEMENTED_BASKETS if specs is None else specs
    if profile.provider not in BUILTIN_CLASSIFIER_TYPES:
        raise ValueError(
            f"classifier.provider {profile.provider!r} is not one of "
            f"{sorted(BUILTIN_CLASSIFIER_TYPES)}"
        )
    for basket in sorted(profile.baskets):
        spec = specs.get(basket)
        if spec is None:
            raise ValueError(f"classifier basket {basket!r} is not implemented yet")
        load_question_set(profile.questions_dir, basket, spec.required_ids)
    if profile.baskets and not profile.api_key:
        raise ValueError("the classifier is enabled but has no API key")
    if profile.on_error == "retry" and profile.baskets and not profile.backoff_schedule_seconds:
        raise ValueError("classifier.on_error is retry but backoff_schedule_seconds is empty")


class ClassifierService:
    """Injected (``worker.main()``), never a global. Caches one plugin per
    distinct profile and one question set per file."""

    def __init__(
        self,
        profile_for: Callable[[Any], ClassifierProfile],
        *,
        specs: Mapping[str, BasketSpec] | None = None,
        plugin_factory: Callable[[ClassifierProfile], ClassifierPlugin] = build_classifier,
    ) -> None:
        self._profile_for = profile_for
        self._specs = IMPLEMENTED_BASKETS if specs is None else specs
        self._plugin_factory = plugin_factory
        self._plugins: dict[ClassifierProfile, ClassifierPlugin] = {}
        self._question_sets: dict[tuple[str, str], QuestionSet] = {}

    def enabled(self, basket: str, route: Any = None) -> bool:
        return basket in self._profile_for(route).baskets

    def decide(
        self, basket: str, state: Mapping[str, Any], *, route: Any = None, **log_context: Any
    ) -> BasketDecision:
        profile = self._profile_for(route)
        if basket not in profile.baskets:
            return BasketDecision(basket=basket, action=Action.PROCEED, ran=False)
        spec = self._specs[basket]
        questions = self._questions(profile, spec)
        log = logger.bind(
            basket=basket,
            classifier=profile.provider,
            question_set_version=questions.version,
            shadow=profile.shadow,
            **log_context,
        )

        try:
            verdict = self._plugin(profile).ask(state, questions.questions)
        except ClassifierError as exc:
            action = spec.on_failure or _ON_ERROR_ACTIONS[profile.on_error]
            log.warning(
                "classifier_error",
                model=profile.model,
                error=str(exc),
                on_error=profile.on_error,
                action=action.value,
            )
            return BasketDecision(
                basket=basket,
                action=Action.PROCEED if profile.shadow else action,
                ran=True,
                shadow=profile.shadow,
                error=str(exc),
            )

        verdict_action = spec.table(verdict.answers, questions.bands)
        log.info(
            "classifier_verdict",
            model=verdict.model,
            answers={
                qid: _answer_log(answer, questions.bands) for qid, answer in verdict.answers.items()
            },
            action=verdict_action.value,
            input_tokens=verdict.usage.input_tokens,
            cost=verdict.usage.cost,
        )
        return BasketDecision(
            basket=basket,
            action=Action.PROCEED if profile.shadow else verdict_action,
            ran=True,
            shadow=profile.shadow,
            verdict_action=verdict_action,
        )

    def _plugin(self, profile: ClassifierProfile) -> ClassifierPlugin:
        plugin = self._plugins.get(profile)
        if plugin is None:
            plugin = self._plugins[profile] = self._plugin_factory(profile)
        return plugin

    def _questions(self, profile: ClassifierProfile, spec: BasketSpec) -> QuestionSet:
        key = (profile.questions_dir, spec.name)
        questions = self._question_sets.get(key)
        if questions is None:
            questions = self._question_sets[key] = load_question_set(
                profile.questions_dir, spec.name, spec.required_ids
            )
        return questions


def _answer_log(answer: Answer, bands: Bands) -> dict[str, Any]:
    band = bands.of_answer(answer)
    entry: dict[str, Any] = {"type": answer.type}
    if band is not None:
        entry["band"] = band.value
    if answer.noul is not None:
        entry["p"] = round(answer.noul, 4)
    if answer.choice is not None:
        entry["choice"] = answer.choice
    if answer.score is not None:
        entry["score"] = round(answer.score, 4)
    if answer.probabilities:
        entry["probabilities"] = {k: round(v, 4) for k, v in answer.probabilities.items()}
    return entry
