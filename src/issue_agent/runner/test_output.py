"""What of a failed test run may be posted on an issue.

The harness's post-push test command prints whatever the target repo's
test suite prints: tracebacks, source lines, fixtures, absolute paths on
the worker. All of it goes to the agent for the retry
(``executor._build_test_failure_resume_summary``) and to the task log; an
issue comment gets only this summary, which keeps what a human needs to
follow the retry (counts, which tests failed, a timeout) and leaves out
the code (issue #22).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_FAILURES = 20
_MAX_LINE_CHARS = 200

# Appended by `executor._run_test_command`.
_TIMEOUT = re.compile(r"\[test command timed out after (\d+)s\]")
_RUN_ERROR = "[error running test command:"

# pytest's "short test summary info": `FAILED path::test - reason`. Only the
# id is kept; the reason is the assertion message and may hold data.
_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) (\S+)")
_PYTEST_COUNTS = re.compile(
    r"^=+ (.*\b(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b.*?) =+$"
)
# `pytest -q` ends on the same line without the `=` border.
_PYTEST_Q_COUNTS = re.compile(r"^(\d+ (?:failed|passed|errors?)\b.* in \d+(?:\.\d+)?s\b.*)$")
# Jest / Vitest.
_JEST_FILE = re.compile(r"^\s*FAIL\s+(\S+)")
_JEST_TEST = re.compile(r"^\s*[✕×]\s+(.+?)(?:\s+\(\d+(?:\.\d+)?\s*m?s\))?$")
_JEST_COUNTS = re.compile(r"^\s*Tests:\s+(.+\d.*)$")
# go test.
_GO_FAILURE = re.compile(r"^\s*--- FAIL: (\S+)")

# An absolute path (two or more segments): only its last segment is shown,
# so the worker's layout (`/data/workspaces/<task-id>/...`) never is.
_ABS_PATH = re.compile(r"(?<![\w.~:/])/(?:[\w.@+-]+/)+([\w.@+-]+)")


@dataclass(frozen=True)
class TestOutputSummary:
    __test__ = False  # not a pytest test class, despite its name

    failures: list[str] = field(default_factory=list)
    omitted_failures: int = 0
    counts: str | None = None
    timeout_seconds: int | None = None
    run_error: bool = False

    @property
    def empty(self) -> bool:
        return not (self.failures or self.counts or self.timeout_seconds or self.run_error)


def redact_paths(text: str) -> str:
    return _ABS_PATH.sub(r"…/\1", text)


def _clean(text: str) -> str:
    text = redact_paths(text.strip()).replace("`", "'")
    if len(text) > _MAX_LINE_CHARS:
        text = text[: _MAX_LINE_CHARS - 1] + "…"
    return text


def summarize_test_output(output: str) -> TestOutputSummary:
    """Counts, failing test ids and a timeout from a test run's output —
    never its tracebacks or source lines. Empty when nothing is
    recognized; the caller must not fall back to the raw output."""
    failures: list[str] = []
    counts: str | None = None
    timeout_seconds: int | None = None

    for line in output.splitlines():
        if match := _TIMEOUT.search(line):
            timeout_seconds = int(match.group(1))
            continue
        if match := _PYTEST_COUNTS.match(line) or _PYTEST_Q_COUNTS.match(line):
            counts = match.group(1)
            continue
        if match := _JEST_COUNTS.match(line):
            counts = match.group(1)
            continue
        for pattern in (_PYTEST_FAILURE, _GO_FAILURE, _JEST_FILE, _JEST_TEST):
            if match := pattern.match(line):
                failures.append(_clean(match.group(1)))
                break

    unique = list(dict.fromkeys(f for f in failures if f))
    return TestOutputSummary(
        failures=unique[:MAX_FAILURES],
        omitted_failures=max(0, len(unique) - MAX_FAILURES),
        counts=_clean(counts) if counts else None,
        timeout_seconds=timeout_seconds,
        run_error=output.lstrip().startswith(_RUN_ERROR),
    )


def render_test_summary(summary: TestOutputSummary) -> str:
    """Markdown for an issue comment."""
    lines: list[str] = []
    if summary.run_error:
        lines.append("Result: the test command could not be run.")
    elif summary.timeout_seconds is not None:
        lines.append(f"Result: timed out after {summary.timeout_seconds}s.")
    if summary.counts:
        lines.append(f"Counts: {summary.counts}")
    if summary.failures:
        lines.append("")
        lines.append("Failing tests:")
        lines.extend(f"- `{name}`" for name in summary.failures)
        if summary.omitted_failures:
            lines.append(f"- … and {summary.omitted_failures} more")
    if summary.empty:
        lines.append("No test summary could be extracted from the output.")
    lines.append("")
    lines.append(
        "The full output was handed to the agent for the retry and is kept in "
        "the task log; it is not posted here because it can show the "
        "repository's code."
    )
    return "\n".join(lines)
