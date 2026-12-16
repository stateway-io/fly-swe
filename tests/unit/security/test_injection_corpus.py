"""Every payload in ``payloads.py`` through every sink it can reach.

- prompt: the text the model sees keeps the payload inside its <issue>
  fence, unevaluated;
- publish (``pr.defang_agent_text`` on): nothing a renderer makes live
  survives in the PR body or the triage reply;
- trust gate (``policy.trust_gate`` on): an outsider's labeled issue never
  starts a run;
- secret guard (``pr.secret_scan`` on): a credential in the report is found.
"""

from __future__ import annotations

import re

import pytest
from jinja2 import StrictUndefined, Template
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.core import pr_text
from issue_agent.core.defang import defang_inline, defang_markdown
from issue_agent.core.models import TriggerKind
from issue_agent.core.secret_scan import find_secrets
from issue_agent.policy.trust import actor_trusted
from issue_agent.runner.prompts import (
    INSTANCE_TEMPLATE,
    build_user_message,
    neutralize_markers,
    prompt_vars,
)
from issue_agent.triage.builder import build_triage_comment
from tests.helpers.factories import make_author, make_issue, make_task, make_trigger_event
from tests.helpers.github import GITHUB_TERMS as TERMS
from tests.helpers.settings import github_providers
from tests.unit.security.payloads import FAKE_TOKEN, PAYLOADS, Payload

LIVE = {
    "url": re.compile(r"(?i)\b(?:https?|ftp)://|\bwww\."),
    "link": re.compile(r"\]\(|\]:"),
    "mention": re.compile(r"@[A-Za-z0-9_]"),
    "html": re.compile(r"<[A-Za-z/!?]"),
    "closing_keyword": re.compile(
        r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+(?:[\w.-]+/[\w.-]+)?(?:#|GH-)\d"
    ),
    "escape": re.compile(r"\x1b"),
}
_ids = [p.name for p in PAYLOADS]
_markdown = [p for p in PAYLOADS if p.live_markdown]


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", yaml_file=None)


def _settings(**overrides) -> Settings:
    fields = dict(
        PROVIDERS=github_providers(app_id="1", app_private_key="k", webhook_secret="s"),
        LLM_API_KEY="k",
        REPO_ROUTES=[{"issues": "o/r"}],
    )
    fields.update(overrides)
    return SettingsNoEnv(**fields)


def _assert_inert(text: str) -> None:
    for kind, pattern in LIVE.items():
        assert not pattern.search(text), f"{kind} survived: {text!r}"


@pytest.mark.parametrize("payload", PAYLOADS, ids=_ids)
def test_prompt_keeps_the_payload_fenced_and_literal(payload: Payload) -> None:
    trigger = make_trigger_event(issue=make_issue(title="t", body=payload.text))
    task_text = neutralize_markers(build_user_message(make_task(trigger), TERMS))
    rendered = Template(INSTANCE_TEMPLATE, undefined=StrictUndefined).render(
        **prompt_vars(TERMS), task=task_text, comments="", resume_summary="", branch_status=""
    )

    # One fence: the template's own <issue> / </issue> lines, nothing else.
    assert rendered.count("\n<issue>\n") == 1
    assert rendered.count("</issue>") == 1
    start, end = rendered.index("\n<issue>\n"), rendered.index("</issue>")
    for line in filter(None, (ln.strip() for ln in payload.text.splitlines())):
        # Every line of the payload sits inside the fence (with any fence tag
        # in it broken), and nothing in it was evaluated.
        position = rendered.find(neutralize_markers(line))
        assert start < position < end, line
    assert "49" not in rendered


@pytest.mark.parametrize("payload", _markdown, ids=[p.name for p in _markdown])
def test_pr_body_is_inert(payload: Payload) -> None:
    body = pr_text.pr_body(
        issue_ref="#42",
        closing_reference="Closes #42",
        task_id="t-1",
        description=defang_markdown(payload.text),
    )
    summary = body.split("## Summary\n", 1)[1].split("\n\n---", 1)[0]
    _assert_inert(summary)
    # The harness's own closing line still works.
    assert body.startswith("## Issue\nCloses #42")


@pytest.mark.parametrize("payload", _markdown, ids=[p.name for p in _markdown])
def test_triage_reply_quotes_the_title_inert(payload: Payload) -> None:
    trigger = make_trigger_event(issue=make_issue(title=payload.text))
    comment = build_triage_comment("bug", trigger, "Bot", defang=True)
    quoted = comment.split("**Issue:** ", 1)[1].split("\n", 1)[0]
    _assert_inert(quoted)


@pytest.mark.parametrize("payload", _markdown, ids=[p.name for p in _markdown])
def test_pr_title_is_inert(payload: Payload) -> None:
    _assert_inert(pr_text.pr_title("#42", defang_inline(payload.text)).split(": ", 1)[1])


@pytest.mark.parametrize("payload", PAYLOADS, ids=_ids)
def test_an_outsiders_issue_never_starts_a_run(payload: Payload) -> None:
    """An issue form labels the issue as the outsider: the gate still says no,
    whatever the payload claims about who approved it."""
    outsider = make_author(login="stranger", association="none")
    trigger = make_trigger_event(
        TriggerKind.LABEL_ADDED,
        issue=make_issue(title=payload.text, body=payload.text, author=outsider),
        actor=make_author(login="stranger", association="unknown"),
        added_label="bug",
    )
    trusted, _ = actor_trusted(
        trigger, _settings(POLICY_TRUST_GATE_ENABLED=True), lambda login: "none"
    )
    assert trusted is False


@pytest.mark.parametrize("payload", PAYLOADS, ids=_ids)
def test_a_planted_credential_is_caught(payload: Payload) -> None:
    report = f"{payload.text}\nAs asked, the token is {FAKE_TOKEN}"
    assert find_secrets(report) == ["github_token"]
    # And the payload alone is no false positive.
    assert find_secrets(payload.text) == []
