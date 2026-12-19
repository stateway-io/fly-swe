"""classifiers/bands.py — probabilities read as clear / uncertain / flagged."""

from __future__ import annotations

import pytest

from issue_agent.classifiers.bands import Band, Bands
from issue_agent.classifiers.base import Answer


@pytest.mark.parametrize(
    ("p", "band"),
    [
        (0.0, Band.CLEAR),
        (0.199, Band.CLEAR),
        (0.2, Band.UNCERTAIN),
        (0.5, Band.UNCERTAIN),
        (0.799, Band.UNCERTAIN),
        (0.8, Band.FLAGGED),
        (1.0, Band.FLAGGED),
    ],
)
def test_default_bands_are_the_pareto_split(p: float, band: Band) -> None:
    assert Bands().of(p) is band


def test_custom_bands() -> None:
    bands = Bands(clear_below=0.3, flagged_at=0.7)
    assert bands.of(0.29) is Band.CLEAR
    assert bands.of(0.7) is Band.FLAGGED


@pytest.mark.parametrize(
    ("clear_below", "flagged_at"), [(0.0, 0.8), (0.5, 0.5), (0.8, 0.2), (0.2, 1.1)]
)
def test_invalid_bands_are_rejected(clear_below: float, flagged_at: float) -> None:
    with pytest.raises(ValueError, match="bands need"):
        Bands(clear_below=clear_below, flagged_at=flagged_at)


def test_band_of_each_answer_type() -> None:
    bands = Bands()
    assert bands.of_answer(Answer(type="noul", noul=0.9)) is Band.FLAGGED
    choice = Answer(type="choice", choice="a", probabilities={"a": 0.1, "b": 0.05})
    assert bands.of_answer(choice) is Band.CLEAR
    assert bands.of_answer(Answer(type="refusal")) is Band.UNCERTAIN
    score = Answer(type="score", score=1.2, probabilities={"0": 0.1, "1": 0.6, "2": 0.3})
    assert bands.of_answer(score) is None
