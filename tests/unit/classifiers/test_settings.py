"""classifiers/settings.py and its wiring into config.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from pydantic_settings import SettingsConfigDict

from issue_agent.classifiers.settings import (
    BASKETS,
    BasketSwitches,
    ClassifierSettings,
    RepoClassifierOverride,
    resolve_profile,
)
from issue_agent.config import Settings, flatten_yaml_config

if TYPE_CHECKING:
    from pathlib import Path


class _SettingsIsolated(Settings):
    """No real .env or config.yaml: the production shape."""

    model_config = SettingsConfigDict(
        env_file=None,
        env_prefix="",
        extra="ignore",
        yaml_file=None,
        env_nested_delimiter="__",
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLASSIFIER_API_KEY", "CLASSIFIER__ENABLED", "CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)


def test_defaults_are_off_openrouter_jev_retry_and_shadow() -> None:
    block = ClassifierSettings()
    assert block.enabled is False
    assert block.provider == "openrouter"
    assert block.model == "typesafe/jev-1.16"
    assert block.on_error == "retry"
    assert block.shadow is True
    assert block.questions_dir == "classifiers"
    assert block.backoff_schedule_seconds == [60, 300, 1800]
    assert not any(getattr(block.baskets, name) for name in BASKETS)
    assert set(BasketSwitches.model_fields) == set(BASKETS)


def test_the_block_rejects_unknown_keys_and_an_api_key() -> None:
    with pytest.raises(ValidationError):
        ClassifierSettings.model_validate({"api_key": "secret"})
    with pytest.raises(ValidationError):
        ClassifierSettings.model_validate({"baskets": {"spam_filter": True}})
    with pytest.raises(ValidationError):
        ClassifierSettings.model_validate({"on_error": "panic"})


def test_profile_holds_only_enabled_baskets() -> None:
    block = ClassifierSettings(baskets=BasketSwitches(abuse_triage=True, leak_gate=True))
    assert resolve_profile(block, None, "k").baskets == frozenset()
    block = block.model_copy(update={"enabled": True})
    assert resolve_profile(block, None, "k").baskets == {"abuse_triage", "leak_gate"}


def test_repo_override_merges_by_presence() -> None:
    block = ClassifierSettings(
        enabled=True, shadow=True, baskets=BasketSwitches(abuse_triage=True, leak_gate=True)
    )
    override = RepoClassifierOverride.model_validate(
        {
            "shadow": False,
            "model": "typesafe/jev-1.14",
            "baskets": {"leak_gate": False, "ci_failure": True},
        }
    )
    profile = resolve_profile(block, override, "k")
    assert profile.shadow is False
    assert profile.model == "typesafe/jev-1.14"
    assert profile.on_error == "retry"
    assert profile.baskets == {"abuse_triage", "ci_failure"}


def test_repo_override_can_turn_the_classifier_off_or_on() -> None:
    on = ClassifierSettings(enabled=True, baskets=BasketSwitches(abuse_triage=True))
    off_here = RepoClassifierOverride.model_validate({"enabled": False})
    assert resolve_profile(on, off_here, "k").baskets == frozenset()
    off = ClassifierSettings(baskets=BasketSwitches(abuse_triage=True))
    on_here = RepoClassifierOverride.model_validate({"enabled": True})
    assert resolve_profile(off, on_here, "k").baskets == {"abuse_triage"}


def test_repo_override_rejects_null_and_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        RepoClassifierOverride.model_validate({"enabled": None})
    with pytest.raises(ValidationError):
        RepoClassifierOverride.model_validate({"baskets": {"abuse_triage": None}})
    with pytest.raises(ValidationError):
        RepoClassifierOverride.model_validate({"api_key": "x"})


def test_flatten_passes_the_block_through() -> None:
    raw = {"classifier": {"enabled": True, "baskets": {"abuse_triage": True}}}
    assert flatten_yaml_config(raw)["CLASSIFIER"] == raw["classifier"]
    assert flatten_yaml_config({"classifier": None})["CLASSIFIER"] == {}
    assert "CLASSIFIER" not in flatten_yaml_config({})


def test_settings_default_to_a_disabled_classifier_keyed_by_the_llm_key() -> None:
    s = _SettingsIsolated(LLM_API_KEY="sk-or-llm")
    profile = s.classifier_profile()
    assert profile.baskets == frozenset()
    assert profile.api_key == "sk-or-llm"


def test_classifier_api_key_wins_over_the_llm_key() -> None:
    s = _SettingsIsolated(LLM_API_KEY="sk-or-llm", CLASSIFIER_API_KEY="sk-or-classifier")
    assert s.classifier_profile().api_key == "sk-or-classifier"


def _yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    monkeypatch.setenv("CONFIG_FILE", str(path))


def test_yaml_block_and_repo_override_reach_the_profile(tmp_path, monkeypatch) -> None:
    _yaml(
        tmp_path,
        monkeypatch,
        """
providers:
  github: {type: github, app_id: 1}
classifier:
  model: typesafe/jev-1.14
  on_error: ignore
repos:
  - issues: owner/a
  - issues: owner/b
    classifier: {model: typesafe/jev-1.16, shadow: false}
""",
    )
    s = _SettingsIsolated(LLM_API_KEY="k")
    assert s.classifier.model == "typesafe/jev-1.14"
    a, b = s.repo_routes
    assert s.classifier_profile(a).model == "typesafe/jev-1.14"
    assert s.classifier_profile(b).model == "typesafe/jev-1.16"
    assert s.classifier_profile(b).shadow is False
    assert s.classifier_profile(b).on_error == "ignore"


def test_env_overrides_a_yaml_key(tmp_path, monkeypatch) -> None:
    _yaml(tmp_path, monkeypatch, "classifier:\n  model: typesafe/jev-1.14\n")
    monkeypatch.setenv("CLASSIFIER__SHADOW", "false")
    s = _SettingsIsolated(LLM_API_KEY="k")
    assert s.classifier.shadow is False
    assert s.classifier.model == "typesafe/jev-1.14"


def test_an_api_key_in_yaml_fails_boot(tmp_path, monkeypatch) -> None:
    _yaml(tmp_path, monkeypatch, "classifier:\n  api_key: sk-or-oops\n")
    with pytest.raises(ValidationError):
        _SettingsIsolated(LLM_API_KEY="k")


def test_enabling_an_unimplemented_basket_fails_boot(tmp_path, monkeypatch) -> None:
    _yaml(
        tmp_path, monkeypatch, "classifier:\n  enabled: true\n  baskets: {report_quality: true}\n"
    )
    with pytest.raises(
        ValidationError, match=r"classifier: classifier basket 'report_quality' is not implemented"
    ):
        _SettingsIsolated(LLM_API_KEY="k")


def test_a_bad_repo_override_names_the_repo(tmp_path, monkeypatch) -> None:
    _yaml(
        tmp_path,
        monkeypatch,
        """
providers:
  github: {type: github, app_id: 1}
repos:
  - issues: owner/a
    classifier: {provider: nope}
""",
    )
    with pytest.raises(ValidationError, match=r"repos\['owner/a'\]\.classifier: .*'nope'"):
        _SettingsIsolated(LLM_API_KEY="k")


def test_internal_terms_default_empty_and_are_stripped() -> None:
    assert resolve_profile(ClassifierSettings(), None, "k").internal_terms == ()
    block = ClassifierSettings.model_validate({"leak_gate": {"internal_terms": [" zephyr ", ""]}})
    assert resolve_profile(block, None, "k").internal_terms == ("zephyr",)
    with pytest.raises(ValidationError):
        ClassifierSettings.model_validate({"leak_gate": {"terms": ["x"]}})


def test_a_repo_leak_gate_block_replaces_the_global_one() -> None:
    block = ClassifierSettings.model_validate({"leak_gate": {"internal_terms": ["a"]}})
    override = RepoClassifierOverride.model_validate({"leak_gate": {"internal_terms": ["b"]}})
    assert resolve_profile(block, override, "k").internal_terms == ("b",)
    assert resolve_profile(block, RepoClassifierOverride(), "k").internal_terms == ("a",)
