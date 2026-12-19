"""Classifier types. A new service is one package under ``classifiers/`` and
one entry here (plus a kit in ``tests/unit/classifiers/kits.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from issue_agent.classifiers.openrouter.plugin import OpenRouterClassifier

if TYPE_CHECKING:
    from issue_agent.classifiers.base import ClassifierPlugin
    from issue_agent.classifiers.settings import ClassifierProfile

BUILTIN_CLASSIFIER_TYPES: dict[str, type[ClassifierPlugin]] = {
    OpenRouterClassifier.type: OpenRouterClassifier,
}


def build_classifier(profile: ClassifierProfile) -> ClassifierPlugin:
    try:
        plugin_type = BUILTIN_CLASSIFIER_TYPES[profile.provider]
    except KeyError:
        raise ValueError(f"unknown classifier provider {profile.provider!r}") from None
    return plugin_type.from_profile(profile)
