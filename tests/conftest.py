import os

# `import litellm` calls `dotenv.load_dotenv()` unless LITELLM_MODE is set to
# something other than "DEV", and find_dotenv walks up from litellm's install
# dir. With the venv inside the repo that finds the developer's real `.env`,
# so its PROVIDERS__* secrets land in os.environ and leak into every Settings
# built by a later test. Must run before any test module imports litellm.
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")

# The worker runs fix/diagnose tasks in a child interpreter by default
# (`worker.isolate_tasks`, issue #48). Tests patch the runner in this process,
# which a child would never see, so they run tasks inline unless a test asks
# for isolation explicitly (ISOLATE_TASKS=True in its Settings).
os.environ.setdefault("ISOLATE_TASKS", "false")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _keep_test_process_dumpable(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The service's entry points clear their dumpable flag
    (``issue_agent.hardening``). Called from a test, that would clear it on
    the pytest process itself, for the rest of the session. The syscall is
    recorded instead; ``tests/unit/test_hardening.py`` runs the real one in
    a child process."""
    from issue_agent import hardening

    calls: list[tuple[int, int]] = []

    def _record(option: int, arg: int = 0) -> int:
        calls.append((option, arg))
        return 0 if option == hardening.PR_SET_DUMPABLE else 1

    monkeypatch.setattr(hardening, "_prctl", _record)
    return calls
