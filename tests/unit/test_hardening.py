"""``issue_agent.hardening``: the service's processes clear their dumpable
flag, so a command the agent runs (same Unix user) can't read their
``/proc/<pid>/environ``."""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from issue_agent import hardening, launch

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")

# A child interpreter that optionally clears its flag, then has a shell it
# starts (as the agent's commands are started) read the child's environment.
_PROBE = textwrap.dedent(
    """
    import subprocess, sys
    from issue_agent.hardening import is_dumpable, make_undumpable
    if sys.argv[1] == "harden":
        assert make_undumpable() is True
        assert is_dumpable() is False
    else:
        assert is_dumpable() is True
    r = subprocess.run(
        ["sh", "-c", "cat /proc/$PPID/environ"], capture_output=True
    )
    sys.stdout.write("LEAKED" if b"PROBE_SECRET=s3cr3t" in r.stdout else "DENIED")
    """
)


def _probe(mode: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, mode],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "PROBE_SECRET": "s3cr3t", "PYTHONPATH": ":".join(sys.path)},
        check=True,
    )
    return result.stdout


@linux_only
class TestRealPrctl:
    def test_a_dumpable_parent_leaks_its_environment_to_a_child_shell(self) -> None:
        assert _probe("plain") == "LEAKED"

    def test_an_undumpable_parent_does_not(self) -> None:
        assert _probe("harden") == "DENIED"


class TestMakeUndumpable:
    def test_clears_the_flag_through_prctl(self, _keep_test_process_dumpable) -> None:
        if not sys.platform.startswith("linux"):
            pytest.skip("prctl is Linux-only")
        assert hardening.make_undumpable() is True
        assert _keep_test_process_dumpable == [(hardening.PR_SET_DUMPABLE, 0)]

    def test_off_linux_is_a_no_op(self, monkeypatch, _keep_test_process_dumpable) -> None:
        monkeypatch.setattr(hardening.sys, "platform", "darwin")
        assert hardening.make_undumpable() is False
        assert hardening.is_dumpable() is None
        assert _keep_test_process_dumpable == []

    @pytest.mark.parametrize("exc", [OSError, AttributeError])
    def test_a_failing_prctl_does_not_stop_the_service(self, monkeypatch, exc) -> None:
        def _boom(*a, **k):
            raise exc

        monkeypatch.setattr(hardening.sys, "platform", "linux")
        monkeypatch.setattr(hardening, "_prctl", _boom)
        assert hardening.make_undumpable() is False
        assert hardening.is_dumpable() is None

    def test_a_nonzero_return_reports_failure(self, monkeypatch) -> None:
        monkeypatch.setattr(hardening.sys, "platform", "linux")
        monkeypatch.setattr(hardening, "_prctl", lambda *a: -1)
        assert hardening.make_undumpable() is False


class TestLaunch:
    def test_clears_the_flag_before_starting_honcho(
        self, monkeypatch, _keep_test_process_dumpable
    ) -> None:
        import honcho.command

        monkeypatch.setattr(hardening.sys, "platform", "linux")
        started: list[list[str]] = []

        def _honcho(argv):
            started.append(argv)
            assert _keep_test_process_dumpable == [(hardening.PR_SET_DUMPABLE, 0)] * len(started)

        monkeypatch.setattr(honcho.command, "main", _honcho)
        launch.main()
        launch.main(["start", "web"])
        assert started == [["start"], ["start", "web"]]


def test_procfile_execs_so_no_shell_keeps_the_environment() -> None:
    """honcho runs each line through ``sh -c``; ``exec`` replaces the shell,
    which would otherwise stay alive, dumpable, holding every secret."""
    from pathlib import Path

    procfile = Path(__file__).resolve().parents[2] / "Procfile"
    for line in procfile.read_text().splitlines():
        if line.strip():
            _, command = line.split(":", 1)
            assert command.strip().startswith("exec "), line


def test_dockerfile_starts_through_the_launcher() -> None:
    from pathlib import Path

    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
    assert 'CMD ["python", "-m", "issue_agent.launch"]' in dockerfile.read_text()
