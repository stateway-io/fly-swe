"""classifiers/questions.py — loading and validating question files."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from issue_agent.classifiers.bands import Bands
from issue_agent.classifiers.questions import (
    REPO_ROOT,
    QuestionFileError,
    load_question_set,
    parse_question_set,
    questions_path,
)

if TYPE_CHECKING:
    from pathlib import Path

VALID = """
version: 2
bands: {clear_below: 0.1, flagged_at: 0.9}
questions:
  - id: is_promotional
    type: noul
    instructions: "  Is `issue` advertising a product?  "
    criteria:
      "true": It links a shop.
      "false": It reports a bug.
  - id: bare
    type: noul
    instructions: Is it?
  - id: team
    type: choice
    instructions: Which team?
    criteria: {billing: Money., ops: null}
  - id: urgency
    type: score
    instructions: How urgent?
    criteria: [Later, Soon, Now]
"""


def _write(tmp_path: Path, basket: str, text: str) -> str:
    (tmp_path / f"{basket}.yaml").write_text(text)
    return str(tmp_path)


def test_a_valid_file_loads(tmp_path: Path) -> None:
    qs = load_question_set(_write(tmp_path, "abuse_triage", VALID), "abuse_triage", {"bare"})
    assert qs.basket == "abuse_triage"
    assert qs.version == 2
    assert qs.bands == Bands(clear_below=0.1, flagged_at=0.9)
    assert qs.ids == {"is_promotional", "bare", "team", "urgency"}
    first, bare, team, urgency = qs.questions
    assert first.instructions == "Is `issue` advertising a product?"
    assert first.criteria == {"true": "It links a shop.", "false": "It reports a bug."}
    assert bare.criteria is None
    assert team.criteria == {"billing": "Money.", "ops": None}
    assert urgency.criteria == ("Later", "Soon", "Now")


def test_bands_default_to_pareto(tmp_path: Path) -> None:
    text = "version: 1\nquestions:\n  - {id: q, type: noul, instructions: 'Is it?'}\n"
    assert load_question_set(_write(tmp_path, "b", text), "b").bands == Bands()


def test_a_question_the_table_needs_must_exist(tmp_path: Path) -> None:
    with pytest.raises(
        QuestionFileError, match=r"the abuse_triage truth table needs questions \['gone'\]"
    ):
        load_question_set(_write(tmp_path, "abuse_triage", VALID), "abuse_triage", {"bare", "gone"})


def test_missing_file_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(QuestionFileError, match="cannot read"):
        load_question_set(str(tmp_path), "nope")
    with pytest.raises(QuestionFileError, match="not valid YAML"):
        load_question_set(_write(tmp_path, "b", "questions: [\n"), "b")


def test_relative_dirs_resolve_from_the_repo_root(tmp_path: Path) -> None:
    assert questions_path("classifiers", "x") == REPO_ROOT / "classifiers" / "x.yaml"
    assert questions_path(str(tmp_path), "x") == tmp_path / "x.yaml"
    assert (REPO_ROOT / "pyproject.toml").is_file()


Q = {"id": "q", "type": "noul", "instructions": "Is it?"}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "must be a mapping"),
        ({"version": 1, "questions": [Q], "extra": 1}, "unknown keys"),
        ({"questions": [Q]}, "`version`"),
        ({"version": True, "questions": [Q]}, "`version`"),
        ({"version": 0, "questions": [Q]}, "`version`"),
        ({"version": 1, "bands": {"low": 0.2}, "questions": [Q]}, "`bands` takes only"),
        ({"version": 1, "bands": [0.2], "questions": [Q]}, "`bands` takes only"),
        ({"version": 1, "bands": {"clear_below": 0.9}, "questions": [Q]}, "bands need"),
        ({"version": 1, "bands": {"clear_below": "x"}, "questions": [Q]}, "could not convert"),
        ({"version": 1, "questions": []}, "non-empty list"),
        ({"version": 1, "questions": ["q"]}, "must be a mapping"),
        ({"version": 1, "questions": [{**Q, "weight": 2}]}, "unknown keys"),
        ({"version": 1, "questions": [{**Q, "id": "has space"}]}, "`id`"),
        ({"version": 1, "questions": [{**Q, "id": "x" * 65}]}, "`id`"),
        ({"version": 1, "questions": [{**Q, "type": "box"}]}, "`type`"),
        ({"version": 1, "questions": [{**Q, "instructions": " "}]}, "`instructions`"),
        ({"version": 1, "questions": [Q, Q]}, "appears twice"),
        ({"version": 1, "questions": [{**Q, "criteria": {"maybe": "x"}}]}, "noul `criteria`"),
        ({"version": 1, "questions": [{**Q, "criteria": {"true": ""}}]}, "noul `criteria`"),
        ({"version": 1, "questions": [{**Q, "criteria": ["a"]}]}, "noul `criteria`"),
        ({"version": 1, "questions": [{**Q, "type": "choice"}]}, "choice `criteria`"),
        (
            {"version": 1, "questions": [{**Q, "type": "choice", "criteria": {}}]},
            "choice `criteria`",
        ),
        (
            {"version": 1, "questions": [{**Q, "type": "choice", "criteria": {"a": 3}}]},
            "choice `criteria`",
        ),
        ({"version": 1, "questions": [{**Q, "type": "score", "criteria": []}]}, "score `criteria`"),
        (
            {"version": 1, "questions": [{**Q, "type": "score", "criteria": ["x"] * 11}]},
            "score `criteria`",
        ),
        (
            {"version": 1, "questions": [{**Q, "type": "score", "criteria": {"a": "b"}}]},
            "score `criteria`",
        ),
    ],
)
def test_invalid_files_are_rejected(raw, message: str) -> None:
    with pytest.raises(QuestionFileError, match=message):
        parse_question_set(raw, "b")
