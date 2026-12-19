"""policy/trust.py — the opt-in trust gate: whose text may drive the agent."""

from __future__ import annotations

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.core.models import TriggerKind
from issue_agent.policy.trust import actor_trusted
from tests.helpers.factories import make_author, make_comment, make_issue, make_trigger_event
from tests.helpers.settings import github_providers


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", yaml_file=None)


def _settings(**overrides) -> Settings:
    fields = dict(
        PROVIDERS=github_providers(app_id="1", app_private_key="k", webhook_secret="s"),
        LLM_API_KEY="k",
        REPO_ROUTES=[{"issues": "o/issues", "target": "o/target"}],
        POLICY_TRUST_GATE_ENABLED=True,
    )
    fields.update(overrides)
    return SettingsNoEnv(**fields)


def _never_asked(login: str):
    raise AssertionError(f"author_permission({login!r}) should not be called")


def _opened_by(association: str, login: str = "reporter"):
    author = make_author(login=login, association=association)
    return make_trigger_event(issue=make_issue(author=author), actor=make_author(login=login))


def _labeled_by(login: str):
    return make_trigger_event(
        TriggerKind.LABEL_ADDED,
        issue=make_issue(author=make_author(login="reporter", association="none")),
        actor=make_author(login=login, association="unknown"),
        added_label="bug",
    )


class TestGateOff:
    def test_anyone_is_trusted_by_default(self) -> None:
        settings = _settings(POLICY_TRUST_GATE_ENABLED=False)
        assert settings.policy_trust_gate_enabled is False
        assert actor_trusted(_opened_by("none"), settings, _never_asked) == (True, "reporter")


class TestIssueOpened:
    @pytest.mark.parametrize("association", ["owner", "member", "collaborator"])
    def test_a_maintainer_opening_an_issue_is_trusted(self, association: str) -> None:
        assert actor_trusted(_opened_by(association), _settings(), _never_asked)[0] is True

    @pytest.mark.parametrize("association", ["none", "contributor"])
    def test_an_outsider_opening_an_issue_is_not(self, association: str) -> None:
        assert actor_trusted(_opened_by(association), _settings(), _never_asked) == (
            False,
            "reporter",
        )

    def test_trusted_associations_are_configurable_and_case_insensitive(self) -> None:
        settings = _settings(POLICY_TRUST_GATE_TRUSTED_ASSOCIATIONS=["Owner"])
        assert actor_trusted(_opened_by("owner"), settings, _never_asked)[0] is True
        assert actor_trusted(_opened_by("member"), settings, _never_asked)[0] is False

    def test_an_unknown_association_is_looked_up(self) -> None:
        asked: list[str] = []

        def _perm(login: str):
            asked.append(login)
            return "collaborator"

        assert actor_trusted(_opened_by("unknown"), _settings(), _perm)[0] is True
        assert asked == ["reporter"]


class TestLabelAdded:
    """A ``sender`` carries no association: the forge is asked."""

    def test_a_maintainer_labeling_an_outsiders_issue_is_trusted(self) -> None:
        trigger = _labeled_by("maintainer")
        assert actor_trusted(trigger, _settings(), lambda login: "collaborator") == (
            True,
            "maintainer",
        )

    def test_an_issue_form_auto_label_is_the_outsider_labeling(self) -> None:
        """An issue form's labels arrive as ``labeled`` events whose sender is
        the person who opened the issue."""
        assert actor_trusted(_labeled_by("reporter"), _settings(), lambda login: "none")[0] is False

    def test_a_failing_lookup_fails_closed(self) -> None:
        def _boom(login: str):
            raise RuntimeError("API down")

        assert actor_trusted(_labeled_by("maintainer"), _settings(), _boom)[0] is False

    def test_an_unknown_answer_is_untrusted(self) -> None:
        assert actor_trusted(_labeled_by("x"), _settings(), lambda login: "unknown")[0] is False


class TestCommentCommand:
    def _comment_by(self, login: str, association: str):
        return make_trigger_event(
            TriggerKind.COMMENT_ADDED,
            issue=make_issue(author=make_author(login=login, association="none")),
            trigger_comment=make_comment(author=make_author(login=login, association=association)),
        )

    def test_the_comment_authors_association_decides(self) -> None:
        assert actor_trusted(self._comment_by("m", "member"), _settings(), _never_asked)[0] is True

    def test_an_outsider_issue_author_commenting_is_not_trusted(self) -> None:
        """``comments.author_filter.allow_issue_author`` lets the comment in;
        the gate still refuses to run on it."""
        trigger = self._comment_by("reporter", "none")
        assert actor_trusted(trigger, _settings(), _never_asked)[0] is False

    def test_the_agents_own_comment_is_never_trusted(self) -> None:
        trigger = make_trigger_event(
            TriggerKind.COMMENT_ADDED,
            trigger_comment=make_comment(
                author=make_author(login="bot[bot]", association="owner", is_self=True)
            ),
        )
        assert actor_trusted(trigger, _settings(), _never_asked)[0] is False


class TestAllowlists:
    @pytest.mark.parametrize(
        "overrides",
        [
            {"ALLOWED_AUTHORS": "someone, Reporter"},
            {"COMMENTS_AUTHOR_FILTER_ALLOWLIST": ["REPORTER"]},
        ],
    )
    def test_an_allowlisted_login_is_trusted(self, overrides) -> None:
        settings = _settings(**overrides)
        assert actor_trusted(_opened_by("none"), settings, _never_asked)[0] is True

    def test_an_empty_login_is_not(self) -> None:
        trigger = make_trigger_event(
            issue=make_issue(author=make_author(login="")), actor=make_author(login="")
        )
        assert actor_trusted(trigger, _settings(), _never_asked) == (False, "")


def test_a_ci_failure_follow_up_is_trusted() -> None:
    """The harness's own follow-up on a PR an earlier, trusted run opened."""
    trigger = make_trigger_event(
        TriggerKind.CI_FAILED, actor=make_author(login="bot[bot]", is_self=True)
    )
    assert actor_trusted(trigger, _settings(), _never_asked)[0] is True


class TestIsTrustedActorWithTheGateOff:
    """The trust rule alone, used by the classifier's abuse_triage basket
    even when `policy.trust_gate` is off."""

    def test_the_gate_switch_does_not_matter(self) -> None:
        from issue_agent.policy.trust import is_trusted_actor

        settings = _settings(POLICY_TRUST_GATE_ENABLED=False)
        assert is_trusted_actor(_opened_by("member"), settings, _never_asked) == (True, "reporter")
        assert is_trusted_actor(_opened_by("none"), settings, _never_asked) == (False, "reporter")
        # ...while the gate itself lets everyone through.
        assert actor_trusted(_opened_by("none"), settings, _never_asked) == (True, "reporter")

    def test_an_unknown_association_is_looked_up(self) -> None:
        from issue_agent.policy.trust import is_trusted_actor

        settings = _settings(POLICY_TRUST_GATE_ENABLED=False)
        trigger = _opened_by("unknown", login="maintainer")
        assert is_trusted_actor(trigger, settings, lambda _l: "collaborator")[0] is True
