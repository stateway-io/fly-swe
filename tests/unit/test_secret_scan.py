"""core/secret_scan.py — the fail-closed credential check before a publish."""

from __future__ import annotations

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.core.secret_scan import find_secrets, known_secret_values
from tests.helpers.settings import github_providers

# Built at runtime so no scanner flags this file itself.
GH = "ghp_" + "a1B2" * 9
SAMPLES = {
    "github_token": f"token = '{GH}'",
    "github_fine_grained_pat": "github_pat_" + "A" * 30,
    "anthropic_key": "sk-ant-" + "x" * 40,
    "openai_key": "sk-proj-" + "y" * 40,
    "aws_access_key_id": "AKIA" + "ABCDEFGHIJKLMNOP",
    "private_key": "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE",
    "fly_token": "fo1_" + "z" * 30,
    "slack_token": "xoxb-" + "1" * 20,
    "google_api_key": "AIza" + "B" * 35,
}


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", yaml_file=None)


@pytest.mark.parametrize(("rule", "text"), SAMPLES.items())
def test_each_known_shape_is_found(rule: str, text: str) -> None:
    assert find_secrets(f"prefix\n{text}\nsuffix") == [rule]


def test_findings_are_sorted_unique_rule_names() -> None:
    text = f"{GH} {GH} " + SAMPLES["aws_access_key_id"]
    assert find_secrets(text) == ["aws_access_key_id", "github_token"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Fixed the parser; see sk-learn docs and task-ghp-123.",
        "AKIA is a prefix AWS uses",
        "-----BEGIN PUBLIC KEY-----",
    ],
)
def test_ordinary_text_passes(text: str) -> None:
    assert find_secrets(text) == []


def test_the_services_own_secret_values_are_found() -> None:
    assert find_secrets("x = 'my-very-own-llm-key'", ["my-very-own-llm-key"]) == ["service_secret"]


def test_known_secret_values_come_from_settings() -> None:
    settings = SettingsNoEnv(
        PROVIDERS={
            **github_providers(
                app_id="1", app_private_key="pem-value-long-enough", webhook_secret="s"
            ),
            "forge": {"type": "gitea", "host": "https://g.example", "token": "gitea-token-123456"},
        },
        LLM_API_KEY="llm-key-0123456789",
        REPO_ROUTES=[{"issues": "o/r", "provider": "github"}],
    )
    values = known_secret_values(settings)
    # The short webhook secret is skipped: it would match by chance.
    assert sorted(values) == sorted(
        ["llm-key-0123456789", "pem-value-long-enough", "gitea-token-123456"]
    )


def test_the_classifier_key_is_a_known_secret() -> None:
    settings = SettingsNoEnv(
        LLM_API_KEY="llm-key-0123456789", CLASSIFIER_API_KEY="classifier-key-0123456789"
    )
    assert "classifier-key-0123456789" in known_secret_values(settings)
