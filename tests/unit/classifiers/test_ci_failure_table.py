"""classifiers/tables/ci_failure.py and classifiers/ci_failure.yaml."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.actions import Action
from issue_agent.classifiers.bands import Bands
from issue_agent.classifiers.baskets import IMPLEMENTED_BASKETS, check_profile
from issue_agent.classifiers.questions import load_question_set
from issue_agent.classifiers.settings import BasketSwitches, ClassifierSettings, resolve_profile
from issue_agent.classifiers.tables.ci_failure import CODE, INFRA, NAME, SPEC, build_state, table
from issue_agent.core.models import CICheck, CIFailureLog
from tests.fakes.fake_classifier import noul


@pytest.mark.parametrize(
    ("infra", "code", "action"),
    [
        (0.98, 0.02, Action.HOLD),
        (0.98, 0.5, Action.PROCEED),
        (0.98, 0.99, Action.PROCEED),
        (0.5, 0.02, Action.PROCEED),
        (0.01, 0.99, Action.PROCEED),
        (0.01, 0.01, Action.PROCEED),
    ],
)
def test_only_a_clear_infra_failure_skips_the_fix(infra, code, action) -> None:
    assert table({INFRA: noul(infra), CODE: noul(code)}, Bands()) is action


def test_the_basket_is_registered_and_follows_on_error() -> None:
    assert IMPLEMENTED_BASKETS[NAME] is SPEC
    assert SPEC.on_failure is None


def test_the_shipped_question_file_matches_the_table() -> None:
    qs = load_question_set("classifiers", NAME, SPEC.required_ids)
    assert qs.ids == SPEC.required_ids
    assert all(q.type == "noul" and q.criteria for q in qs.questions)
    check_profile(
        resolve_profile(
            ClassifierSettings(enabled=True, baskets=BasketSwitches(ci_failure=True)), None, "k"
        )
    )


def test_state_lists_each_failed_check_without_empty_fields() -> None:
    failed = [
        CICheck(name="unit", conclusion="failure", summary="2 failed"),
        CICheck(name="lint", conclusion="failure", summary=" "),
    ]
    logs = [
        CIFailureLog(check_name="unit", excerpt="E assert 1 == 2"),
        CIFailureLog(check_name="lint"),
    ]
    assert build_state(failed, logs) == {
        "failed_checks": [
            {"name": "unit", "summary": "2 failed", "log_tail": "E assert 1 == 2"},
            {"name": "lint"},
        ]
    }
