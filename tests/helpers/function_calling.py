"""A stand-in for the function-calling check's child interpreter.

The real child imports LiteLLM (seconds, and ~260 MB in the process that
imports it — issue #45); unit tests replace it with this in-process fake.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from issue_agent.webhook.function_calling import FunctionCallingCheck

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest


def stub_function_calling_child(
    monkeypatch: pytest.MonkeyPatch,
    warning_for: Callable[[str], str | None] | str | None = None,
) -> None:
    """Make ``FunctionCallingCheck`` answer without a child: one entry per
    requested model, with ``warning_for(model)`` (or the fixed value) as its
    warning."""

    def _fake_run_child(
        self: FunctionCallingCheck, requests: list[list[str]]
    ) -> list[dict[str, Any]]:
        return [
            {
                "model": model,
                "provider": provider or "stub",
                "warning": warning_for(model) if callable(warning_for) else warning_for,
            }
            for model, provider in requests
        ]

    monkeypatch.setattr(FunctionCallingCheck, "_run_child", _fake_run_child)
