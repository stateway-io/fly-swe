"""config.RepoRoute.visibility and public_thread_about_private_code."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from issue_agent.config import RepoRoute


@pytest.mark.parametrize(
    ("visibility", "expected"),
    [
        ({}, True),  # unknown counts as the risky case
        ({"issues": "public", "target": "private"}, True),
        ({"issues": "public"}, True),  # target unknown
        ({"target": "private"}, True),  # issues unknown
        ({"issues": "private"}, False),
        ({"issues": "private", "target": "private"}, False),
        ({"issues": "public", "target": "public"}, False),
    ],
)
def test_split_routes(visibility: dict, expected: bool) -> None:
    route = RepoRoute(issues="o/issues", target="o/code", visibility=visibility)
    assert route.public_thread_about_private_code is expected


@pytest.mark.parametrize(
    ("visibility", "expected"),
    [({}, True), ({"issues": "public"}, False), ({"issues": "private"}, False)],
)
def test_one_repo_for_both_has_one_visibility(visibility: dict, expected: bool) -> None:
    route = RepoRoute(issues="o/app", visibility=visibility)
    assert route.public_thread_about_private_code is expected


def test_visibility_rejects_unknown_values_and_keys() -> None:
    with pytest.raises(ValidationError):
        RepoRoute(issues="o/a", visibility={"issues": "internal"})
    with pytest.raises(ValidationError):
        RepoRoute(issues="o/a", visibility={"code": "private"})
