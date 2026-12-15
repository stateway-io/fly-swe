from __future__ import annotations

import json
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.webhook import function_calling
from issue_agent.webhook.function_calling import (
    PENDING,
    RESULT_PREFIX,
    FunctionCallingCheck,
)
from tests.helpers.settings import github_providers

_LITELLM_FREE_TESTS = (
    "issue_agent.runner.llm_support (and so LiteLLM) is not imported in the web process (issue #45)"
)


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
        yaml_file=None,
    )


def _make_settings(**overrides) -> Settings:
    defaults = dict(PROVIDERS=github_providers(), LLM_API_KEY="sk-test")
    defaults.update(overrides)
    return SettingsNoEnv(**defaults)


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    log = MagicMock()
    monkeypatch.setattr(function_calling, "logger", log)
    return log


def _warned_models(log: MagicMock) -> list[str]:
    return [
        c.kwargs["model"]
        for c in log.warning.call_args_list
        if c.args[:1] == ("llm_function_calling_unsupported",)
    ]


def _stub_child(monkeypatch: pytest.MonkeyPatch, warning_for: Any = None) -> None:
    """Replace the child interpreter with an in-process fake, the way the
    check used to work before LiteLLM moved out of the web process."""

    def _fake_run_child(self: FunctionCallingCheck, requests: list[list[str]]):
        return [
            {
                "model": model,
                "provider": provider or "stub",
                "warning": warning_for(model) if callable(warning_for) else warning_for,
            }
            for model, provider in requests
        ]

    monkeypatch.setattr(FunctionCallingCheck, "_run_child", _fake_run_child)


class TestFunctionCallingCheck:
    def test_pending_until_run(self) -> None:
        assert FunctionCallingCheck(_make_settings()).result == PENDING

    def test_ok_when_every_model_supports_tools(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        _stub_child(monkeypatch)
        check = FunctionCallingCheck(_make_settings())
        check.run()
        assert check.result == "ok"
        assert _warned_models(fake_logger) == []

    def test_warns_only_for_the_model_without_tools(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        """A repo's `llm.model` override is checked even when the global
        default is healthy, and each distinct model is checked once."""
        _stub_child(
            monkeypatch,
            warning_for=lambda model: "no tools" if model == "repo/model-without-tools" else None,
        )
        settings = _make_settings(
            LLM_MODEL="global/model",
            REPO_ROUTES=[
                {"issues": "owner/a", "llm": {"model": "repo/model-without-tools"}},
                {"issues": "owner/b", "llm": {"model": "repo/model-without-tools"}},
                {"issues": "owner/c"},
            ],
        )
        check = FunctionCallingCheck(settings)
        check.run()
        assert check._model_requests() == [
            ["global/model", ""],
            ["repo/model-without-tools", ""],
        ]
        assert check.result == "warning: repo/model-without-tools: no tools"
        assert _warned_models(fake_logger) == ["repo/model-without-tools"]

    def test_a_crash_becomes_a_warning_not_an_exception(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        def _boom(self: FunctionCallingCheck, requests: list[list[str]]):
            raise RuntimeError("litellm exploded")

        monkeypatch.setattr(FunctionCallingCheck, "_run_child", _boom)
        check = FunctionCallingCheck(_make_settings())
        check.run()
        assert check.result.startswith("warning: could not check")
        assert "litellm exploded" in check.result
        fake_logger.warning.assert_any_call(
            "llm_function_calling_check_failed", error="litellm exploded"
        )

    def test_start_runs_the_check_in_a_daemon_thread(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        _stub_child(monkeypatch)
        check = FunctionCallingCheck(_make_settings())
        thread = check.start()
        assert thread.daemon
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert check.result == "ok"


class TestCheckRunsOutsideTheWebProcess:
    """Issue #45: importing LiteLLM costs ~260 MB of RSS that the web process
    then holds forever (the module stays in ``sys.modules``). The check must
    run in a child interpreter, so that memory is returned when it exits.

    The assertion tracks ``issue_agent.runner.llm_support`` (the module that
    imports LiteLLM), not ``litellm`` itself: other unit tests legitimately
    import LiteLLM into the pytest process, and LiteLLM's own background
    model-cost-map refresh thread re-imports ``litellm`` into ``sys.modules``
    afterwards, which would make a bare ``litellm`` assertion racy.
    """

    @pytest.fixture(autouse=True)
    def _llm_support_not_imported_yet(self) -> None:
        # Other unit tests import LiteLLM into the pytest process; the point
        # here is what *this check* imports, so start from a clean slate.
        sys.modules.pop("issue_agent.runner.llm_support", None)

    def test_check_spawns_a_child_interpreter(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        commands: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            commands.append(cmd)
            assert kwargs.get("timeout") == function_calling.CHECK_TIMEOUT_SECONDS
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "LiteLLM banner noise\n"
                    + RESULT_PREFIX
                    + json.dumps([{"model": "m", "provider": "p", "warning": None}])
                    + "\n"
                ),
                stderr="",
            )

        monkeypatch.setattr(function_calling.subprocess, "run", _fake_run)
        check = FunctionCallingCheck(_make_settings())
        check.run()
        assert check.result == "ok"
        assert len(commands) == 1
        assert commands[0][1:4] == [
            "-m",
            "issue_agent.webhook.function_calling",
            "--check",
        ]
        assert json.loads(commands[0][4]) == check._model_requests()
        assert "issue_agent.runner.llm_support" not in sys.modules, _LITELLM_FREE_TESTS

    def test_a_failing_child_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
    ) -> None:
        def _fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="Traceback ...\nlitellm exploded"
            )

        monkeypatch.setattr(function_calling.subprocess, "run", _fake_run)
        check = FunctionCallingCheck(_make_settings())
        check.run()
        assert check.result.startswith("warning: could not check")
        assert "litellm exploded" in check.result
        assert "issue_agent.runner.llm_support" not in sys.modules, _LITELLM_FREE_TESTS

    def test_real_child_answers_without_importing_llm_support_here(
        self, fake_logger: MagicMock
    ) -> None:
        """End to end through the real child interpreter: LiteLLM is loaded
        (and paid for) there, not in this process."""
        settings = _make_settings(LLM_MODEL="bogus/model")
        check = FunctionCallingCheck(settings)
        check.run()
        assert check.result.startswith("warning: bogus/model:")
        assert "issue_agent.runner.llm_support" not in sys.modules, _LITELLM_FREE_TESTS


class TestChildCli:
    """``python -m issue_agent.webhook.function_calling --check <json>``."""

    def test_prints_one_prefixed_json_line(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(
            "issue_agent.runner.llm_support.resolve_provider", lambda model, provider: "stub"
        )
        monkeypatch.setattr(
            "issue_agent.runner.llm_support.check_function_calling",
            lambda model, provider: "no tools" if model == "stub/no-tools" else None,
        )
        argv = [
            "python -m issue_agent.webhook.function_calling",
            "--check",
            json.dumps([["stub/no-tools", "stub"], ["stub/with-tools", ""]]),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert function_calling.main() == 0
        out = capsys.readouterr().out
        assert out.count("\n") == 1
        results = json.loads(out.removeprefix(RESULT_PREFIX))
        assert results == [
            {"model": "stub/no-tools", "provider": "stub", "warning": "no tools"},
            {"model": "stub/with-tools", "provider": "stub", "warning": None},
        ]

    def test_rejects_a_missing_payload(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["python -m issue_agent.webhook.function_calling"])
        assert function_calling.main() == 2
        assert "usage:" in capsys.readouterr().err
