"""The executor's publish guards, against a real git repo: what the secret
guard scans, and the defang pass over the agent's output."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.runner.executor import (
    AgentResult,
    ReportedCheck,
    _added_lines,
    _defang_agent_output,
    _scan_for_secrets,
)
from issue_agent.triage.builder import build_triage_comment
from tests.helpers.factories import make_issue, make_trigger_event
from tests.helpers.settings import github_providers

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "ghp_" + "Z9y8" * 9


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", yaml_file=None)


def _settings() -> Settings:
    return SettingsNoEnv(
        PROVIDERS=github_providers(app_id="1", app_private_key="k", webhook_secret="s"),
        LLM_API_KEY="the-llm-key-of-this-service",
        REPO_ROUTES=[{"issues": "o/r"}],
    )


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone on a work branch; ``origin/main`` holds a file with a token
    that the branch deletes, and the branch adds ``new.txt``."""
    origin, ws = tmp_path / "origin.git", tmp_path / "ws"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(ws))
    git(ws, "config", "user.email", "t@t")
    git(ws, "config", "user.name", "t")
    (ws / "old.txt").write_text(f"old = '{TOKEN}'\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-m", "base")
    git(ws, "push", "origin", "main")
    git(ws, "checkout", "-b", "work")
    (ws / "old.txt").unlink()
    (ws / "new.txt").write_text("hello\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-m", "work")
    return ws


class TestAddedLines:
    def test_only_the_branchs_added_lines(self, repo: Path) -> None:
        assert _added_lines(repo, "main") == "hello"

    def test_a_missing_base_scans_nothing(self, repo: Path) -> None:
        assert _added_lines(repo, "nope") == ""


class TestScanForSecrets:
    def test_removing_a_secret_is_not_publishing_it(self, repo: Path) -> None:
        assert _scan_for_secrets(repo, "main", "done", _settings()) == []

    def test_an_added_token_is_caught(self, repo: Path) -> None:
        (repo / "leak.txt").write_text(f"t = {TOKEN}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "leak")
        assert _scan_for_secrets(repo, "main", None, _settings()) == ["github_token"]

    def test_the_services_own_key_in_the_report_is_caught(self, repo: Path) -> None:
        report = "I found the key: the-llm-key-of-this-service"
        assert _scan_for_secrets(repo, "main", report, _settings()) == ["service_secret"]


class TestDefangAgentOutput:
    def test_report_and_checks_are_made_inert(self) -> None:
        result = AgentResult(success=True, submission="see https://evil.example @x")
        checks = [ReportedCheck("passed", "pytest\x1b[0m", "ok, cc @x\nmore")]

        result, checks = _defang_agent_output(result, checks)

        assert result.submission == "see hxxps://evil.example @​x"
        assert checks == [ReportedCheck("passed", "pytest", "ok, cc @​x more")]

    def test_no_report_stays_none(self) -> None:
        result, checks = _defang_agent_output(AgentResult(success=False), [])
        assert result.submission is None
        assert checks == []


class TestTriageComment:
    """The triage reply quotes the issue title — an outsider's text, posted
    by the bot, which is exactly what the trust gate sends them."""

    _trigger = make_trigger_event(
        issue=make_issue(title="Help [here](https://evil.example) @everyone fixes #1")
    )

    def test_off_quotes_the_title_as_is(self) -> None:
        comment = build_triage_comment("bug", self._trigger, "Bot")
        assert "[here](https://evil.example)" in comment

    def test_on_quotes_it_inert(self) -> None:
        comment = build_triage_comment("bug", self._trigger, "Bot", defang=True)
        assert "https://" not in comment
        assert "@everyone" not in comment
        assert "fixes #1" not in comment
