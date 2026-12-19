"""Question files: ``<questions_dir>/<basket>.yaml``.

A fork tunes a basket's wording here without touching code. The basket's
truth table reads answers by ``id``, so the loader fails when a question the
table needs is missing: a deleted question must never read as "clear".

File shape::

    version: 1                                  # logged with each verdict
    bands: {clear_below: 0.2, flagged_at: 0.8}  # optional
    questions:
      - id: is_promotional                      # 1-64 of [A-Za-z0-9_.-]
        type: noul                              # noul | choice | score
        instructions: Is `issue` advertising a product, service or website?
        criteria: {"true": ..., "false": ...}   # optional for noul
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from issue_agent.classifiers.bands import DEFAULT_CLEAR_BELOW, DEFAULT_FLAGGED_AT, Bands
from issue_agent.classifiers.base import Question

if TYPE_CHECKING:
    from collections.abc import Iterable

# The repository root: src/issue_agent/classifiers/questions.py -> parents[3].
REPO_ROOT = Path(__file__).resolve().parents[3]

_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_FILE_KEYS = {"version", "bands", "questions"}
_QUESTION_KEYS = {"id", "type", "instructions", "criteria"}
_MAX_CHOICE_OPTIONS = 255
_MAX_SCORE_LEVELS = 10


class QuestionFileError(ValueError):
    pass


@dataclass(frozen=True)
class QuestionSet:
    basket: str
    version: int
    bands: Bands
    questions: tuple[Question, ...]

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(q.id for q in self.questions)


def questions_path(questions_dir: str, basket: str) -> Path:
    base = Path(questions_dir)
    if not base.is_absolute():
        base = REPO_ROOT / base
    return base / f"{basket}.yaml"


def load_question_set(
    questions_dir: str, basket: str, required_ids: Iterable[str] = ()
) -> QuestionSet:
    path = questions_path(questions_dir, basket)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise QuestionFileError(f"{path}: cannot read the question file ({exc})") from exc
    except yaml.YAMLError as exc:
        raise QuestionFileError(f"{path}: not valid YAML ({exc})") from exc
    return parse_question_set(raw, basket, required_ids, source=str(path))


def parse_question_set(
    raw: Any, basket: str, required_ids: Iterable[str] = (), *, source: str = "<question file>"
) -> QuestionSet:
    def fail(message: str) -> QuestionFileError:
        return QuestionFileError(f"{source}: {message}")

    if not isinstance(raw, dict):
        raise fail("must be a mapping with `version` and `questions`")
    unknown = sorted(set(raw) - _FILE_KEYS)
    if unknown:
        raise fail(f"unknown keys {unknown}")

    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise fail("`version` must be an integer >= 1")

    bands_raw = raw.get("bands") or {}
    if not isinstance(bands_raw, dict) or set(bands_raw) - {"clear_below", "flagged_at"}:
        raise fail("`bands` takes only `clear_below` and `flagged_at`")
    try:
        bands = Bands(
            clear_below=float(bands_raw.get("clear_below", DEFAULT_CLEAR_BELOW)),
            flagged_at=float(bands_raw.get("flagged_at", DEFAULT_FLAGGED_AT)),
        )
    except (TypeError, ValueError) as exc:
        raise fail(str(exc)) from exc

    items = raw.get("questions")
    if not isinstance(items, list) or not items:
        raise fail("`questions` must be a non-empty list")

    questions: list[Question] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        question = _parse_question(item, index, fail)
        if question.id in seen:
            raise fail(f"question id {question.id!r} appears twice")
        seen.add(question.id)
        questions.append(question)

    missing = sorted(set(required_ids) - seen)
    if missing:
        raise fail(f"the {basket} truth table needs questions {missing}")

    return QuestionSet(basket=basket, version=version, bands=bands, questions=tuple(questions))


def _parse_question(item: Any, index: int, fail) -> Question:
    if not isinstance(item, dict):
        raise fail(f"question #{index + 1} must be a mapping")
    unknown = sorted(set(item) - _QUESTION_KEYS)
    if unknown:
        raise fail(f"question #{index + 1}: unknown keys {unknown}")

    qid = item.get("id")
    if not isinstance(qid, str) or not _ID_RE.match(qid):
        raise fail(f"question #{index + 1}: `id` must be 1-64 characters of [A-Za-z0-9_.-]")
    qtype = item.get("type")
    if qtype not in ("noul", "choice", "score"):
        raise fail(f"question {qid!r}: `type` must be noul, choice or score")
    instructions = item.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise fail(f"question {qid!r}: `instructions` must be non-empty text")

    criteria = item.get("criteria")
    if qtype == "noul":
        if criteria is not None and (
            not isinstance(criteria, dict)
            or not criteria
            or set(criteria) - {"true", "false"}
            or not all(isinstance(v, str) and v.strip() for v in criteria.values())
        ):
            raise fail(f"question {qid!r}: noul `criteria` takes text under `true` / `false`")
        parsed = dict(criteria) if criteria else None
    elif qtype == "choice":
        if (
            not isinstance(criteria, dict)
            or not 1 <= len(criteria) <= _MAX_CHOICE_OPTIONS
            or not all(isinstance(k, str) and k for k in criteria)
            or not all(v is None or isinstance(v, str) for v in criteria.values())
        ):
            raise fail(
                f"question {qid!r}: choice `criteria` maps 1-{_MAX_CHOICE_OPTIONS} "
                "options to a description (or null)"
            )
        parsed = dict(criteria)
    else:
        if (
            not isinstance(criteria, list)
            or not 1 <= len(criteria) <= _MAX_SCORE_LEVELS
            or not all(isinstance(v, str) and v.strip() for v in criteria)
        ):
            raise fail(
                f"question {qid!r}: score `criteria` lists 1-{_MAX_SCORE_LEVELS} "
                "levels, lowest first"
            )
        parsed = tuple(criteria)

    return Question(id=qid, type=qtype, instructions=instructions.strip(), criteria=parsed)
