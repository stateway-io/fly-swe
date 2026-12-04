"""Summary of a failed test run for an issue comment (issue #22)."""

from __future__ import annotations

from issue_agent.runner.test_output import (
    MAX_FAILURES,
    TestOutputSummary,
    redact_paths,
    render_test_summary,
    summarize_test_output,
)

# The tail of the output posted on issue #22, abridged.
_PYTEST_22 = """\
        if skip_check_and_raise or _time() > endtime:
>           raise TimeoutExpired(
                    self.args, orig_timeout,
                    output=b''.join(stdout_seq) if stdout_seq else None,
                    stderr=b''.join(stderr_seq) if stderr_seq else None)
E           subprocess.TimeoutExpired: Command '['/data/workspaces/9a91/stateway-io/fly-swe/.venv/bin/python', '-c', 'import dotenv']' timed out after 120 seconds

/usr/local/lib/python3.12/subprocess.py:1253: TimeoutExpired
_____________ test_root_conftest_stops_litellm_from_loading_dotenv _____________

    def test_root_conftest_stops_litellm_from_loading_dotenv() -> None:
>       assert _load_dotenv_calls(setup="import tests.conftest") == 0

tests/unit/test_hermetic_env.py:44:
=============================== warnings summary ===============================
tests/integration/test_webhook_to_worker.py::TestNoLabels::test_flow
  /data/workspaces/9a91/stateway-io/fly-swe/src/issue_agent/providers/github/auth.py:21: DeprecationWarning: deprecated
    self._integration = GithubIntegration(

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ============================
FAILED tests/unit/test_hermetic_env.py::test_litellm_loads_dotenv_by_default - subprocess.TimeoutExpired: Command '['/data/x/python']' timed out
FAILED tests/unit/test_hermetic_env.py::test_root_conftest_stops_litellm_from_loading_dotenv
ERROR tests/unit/test_db.py::test_conn - RuntimeError: password=hunter2
====== 2 failed, 2183 passed, 12 skipped, 3 warnings in 785.52s (0:13:05) ======
"""


class TestSummarizePytest:
    def test_keeps_failing_ids_and_counts(self) -> None:
        summary = summarize_test_output(_PYTEST_22)
        assert summary.failures == [
            "tests/unit/test_hermetic_env.py::test_litellm_loads_dotenv_by_default",
            "tests/unit/test_hermetic_env.py::test_root_conftest_stops_litellm_from_loading_dotenv",
            "tests/unit/test_db.py::test_conn",
        ]
        assert (
            summary.counts == "2 failed, 2183 passed, 12 skipped, 3 warnings in 785.52s (0:13:05)"
        )
        assert summary.timeout_seconds is None
        assert not summary.run_error

    def test_rendered_comment_holds_no_code_paths_or_reasons(self) -> None:
        text = render_test_summary(summarize_test_output(_PYTEST_22))
        assert "test_litellm_loads_dotenv_by_default" in text
        assert "2 failed, 2183 passed" in text
        for leaked in (
            "/data/workspaces",
            "raise TimeoutExpired",
            "def test_",
            "import dotenv",
            "hunter2",
            "DeprecationWarning",
            "<details>",
        ):
            assert leaked not in text

    def test_quiet_mode_counts_line(self) -> None:
        summary = summarize_test_output(
            "F.\nFAILED t.py::test_a - boom\n1 failed, 1 passed in 0.12s\n"
        )
        assert summary.counts == "1 failed, 1 passed in 0.12s"
        assert summary.failures == ["t.py::test_a"]


class TestSummarizeOtherRunners:
    def test_jest(self) -> None:
        output = (
            "FAIL src/sum.test.ts\n"
            "  sum\n"
            "    ✓ adds (2 ms)\n"
            "    ✕ subtracts (5 ms)\n"
            "  ● sum › subtracts\n"
            "    expect(received).toBe(expected)\n"
            "Tests:       1 failed, 1 passed, 2 total\n"
        )
        summary = summarize_test_output(output)
        assert summary.failures == ["src/sum.test.ts", "subtracts"]
        assert summary.counts == "1 failed, 1 passed, 2 total"

    def test_go(self) -> None:
        summary = summarize_test_output(
            "--- FAIL: TestSum (0.00s)\n    sum_test.go:9: got 3\nFAIL\n"
        )
        assert summary.failures == ["TestSum"]


class TestSummarizeEdgeCases:
    def test_timeout_marker(self) -> None:
        summary = summarize_test_output("collecting ...\n[test command timed out after 600s]")
        assert summary.timeout_seconds == 600
        assert "Result: timed out after 600s." in render_test_summary(summary)

    def test_run_error(self) -> None:
        summary = summarize_test_output("[error running test command: [Errno 2] /secret/path]")
        text = render_test_summary(summary)
        assert "could not be run" in text
        assert "/secret/path" not in text

    def test_unrecognized_output_never_falls_back_to_raw(self) -> None:
        summary = summarize_test_output("Traceback (most recent call last):\n  SECRET_LINE\n")
        assert summary.empty
        text = render_test_summary(summary)
        assert "No test summary could be extracted" in text
        assert "SECRET_LINE" not in text

    def test_failures_are_deduplicated_and_capped(self) -> None:
        lines = [f"FAILED t.py::test_{i}" for i in range(MAX_FAILURES + 5)]
        summary = summarize_test_output("\n".join(lines + lines))
        assert len(summary.failures) == MAX_FAILURES
        assert summary.omitted_failures == 5
        assert "- … and 5 more" in render_test_summary(summary)

    def test_long_and_backticked_ids_are_tamed(self) -> None:
        summary = summarize_test_output("FAILED t.py::test_x[`" + "a" * 300 + "]")
        (name,) = summary.failures
        assert "`" not in name
        assert len(name) == 200
        assert name.endswith("…")

    def test_empty_summary_property(self) -> None:
        assert TestOutputSummary().empty
        assert not TestOutputSummary(counts="1 failed").empty


class TestRedactPaths:
    def test_absolute_paths_keep_only_their_last_segment(self) -> None:
        assert redact_paths("at /data/workspaces/abc/repo/x.py:3") == "at …/x.py:3"

    def test_relative_paths_and_urls_are_kept(self) -> None:
        text = "tests/unit/a.py and https://example.com/a/b"
        assert redact_paths(text) == text
