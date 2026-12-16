"""The function-calling check through its real child interpreter — opt-in.

The child imports LiteLLM (seconds, and possibly a fetch of the remote model
cost map), so this lives in e2e rather than in the unit suite, which stubs the
child (``tests/helpers/function_calling.py``).

    E2E_FUNCTION_CALLING=1 uv run pytest tests/e2e/test_function_calling_child.py -v
"""

from __future__ import annotations

import os
import sys

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.webhook.function_calling import FunctionCallingCheck
from tests.helpers.settings import github_providers

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("E2E_FUNCTION_CALLING") != "1",
        reason="opt-in: set E2E_FUNCTION_CALLING=1 (spawns a real LiteLLM child)",
    ),
]


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
        yaml_file=None,
    )


def test_real_child_answers_without_importing_llm_support_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #45: LiteLLM is loaded (and paid for) in the child, not in this
    process."""
    monkeypatch.delitem(sys.modules, "issue_agent.runner.llm_support", raising=False)
    settings = SettingsNoEnv(
        PROVIDERS=github_providers(), LLM_API_KEY="sk-test", LLM_MODEL="bogus/model"
    )
    check = FunctionCallingCheck(settings)
    check.run()
    assert check.result.startswith("warning: bogus/model:")
    assert "issue_agent.runner.llm_support" not in sys.modules
