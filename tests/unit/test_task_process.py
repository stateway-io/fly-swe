"""runner/task_process.py: one FIX/DIAGNOSE task in its own interpreter (#48)."""

from __future__ import annotations

import signal
from unittest.mock import MagicMock, patch

import pytest
from pydantic_settings import SettingsConfigDict

from issue_agent.config import Settings
from issue_agent.policy.label_router import LabelAction
from issue_agent.providers.registry import ProviderRegistry
from issue_agent.queue.models import Task, TriggerKind
from issue_agent.queue.store import SQLiteStore
from issue_agent.runner import task_process
from tests.fakes.fake_provider import FakeProvider
from tests.helpers.factories import make_author, make_issue, make_trigger_event
from tests.helpers.settings import github_providers


class SettingsNoEnv(Settings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
        yaml_file=None,
    )


def _make_settings(**overrides) -> Settings:
    defaults = dict(PROVIDERS=github_providers(), LLM_API_KEY="k")
    defaults.update(overrides)
    return SettingsNoEnv(**defaults)


def _insert_running_task(store: SQLiteStore) -> Task:
    store.insert_task(
        Task(
            delivery_id="delivery-1",
            repo="stateway-io/stateway-issues",
            issue_number=42,
            trigger_kind=TriggerKind.ISSUE_OPENED,
            trigger_json=make_trigger_event(
                issue=make_issue(number=42, labels=["bug"]),
                actor=make_author(login="testuser"),
            ).model_dump_json(),
            target_repo="stateway-io/stateway-agent-fixtures",
        )
    )
    task = store.fetch_next()
    assert task is not None
    return task


@pytest.fixture
def store() -> SQLiteStore:
    s = SQLiteStore(":memory:")
    s.init()
    return s


@pytest.fixture
def registry() -> ProviderRegistry:
    return ProviderRegistry({"github": FakeProvider("github", secret="s")})


class TestRun:
    @patch("issue_agent.runner.executor.run_task")
    def test_fix_goes_to_the_executor(
        self, mock_run_task: MagicMock, store: SQLiteStore, registry: ProviderRegistry
    ) -> None:
        task = _insert_running_task(store)
        settings = _make_settings()

        code = task_process.run(
            task.id, LabelAction.FIX, settings=settings, store=store, registry=registry
        )

        assert code == task_process.EXIT_OK
        mock_run_task.assert_called_once()
        args, _ = mock_run_task.call_args
        assert args[0] is store
        assert args[1].id == task.id
        assert args[2] is settings
        assert args[3] is registry.get("github")

    @patch("issue_agent.runner.executor.run_task")
    @patch("issue_agent.runner.diagnose.run_diagnosis")
    def test_diagnose_goes_to_run_diagnosis_never_to_fix(
        self,
        mock_run_diagnosis: MagicMock,
        mock_run_task: MagicMock,
        store: SQLiteStore,
        registry: ProviderRegistry,
    ) -> None:
        task = _insert_running_task(store)

        code = task_process.run(
            task.id,
            LabelAction.DIAGNOSE,
            settings=_make_settings(),
            store=store,
            registry=registry,
        )

        assert code == task_process.EXIT_OK
        mock_run_diagnosis.assert_called_once()
        assert mock_run_diagnosis.call_args.args[1].id == task.id
        mock_run_task.assert_not_called()

    @patch("issue_agent.runner.executor.run_task")
    def test_unknown_task_exits_3_without_running_anything(
        self, mock_run_task: MagicMock, store: SQLiteStore, registry: ProviderRegistry
    ) -> None:
        code = task_process.run(
            "no-such-task",
            LabelAction.FIX,
            settings=_make_settings(),
            store=store,
            registry=registry,
        )

        assert code == task_process.EXIT_TASK_NOT_FOUND
        mock_run_task.assert_not_called()

    @patch("issue_agent.runner.executor.run_task", side_effect=RuntimeError("boom"))
    def test_a_runner_exception_propagates(
        self, _mock: MagicMock, store: SQLiteStore, registry: ProviderRegistry
    ) -> None:
        """Uncaught, so the interpreter exits 1 with the traceback on stderr,
        which the worker turns into a failed task."""
        task = _insert_running_task(store)
        with pytest.raises(RuntimeError, match="boom"):
            task_process.run(
                task.id,
                LabelAction.FIX,
                settings=_make_settings(),
                store=store,
                registry=registry,
            )


class TestMain:
    @pytest.mark.parametrize(
        "argv",
        [[], ["task-id"], ["task-id", "triage_only"], ["task-id", "fix", "extra"]],
    )
    def test_bad_arguments_exit_2(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert task_process.main(argv) == task_process.EXIT_USAGE
        assert "usage:" in capsys.readouterr().err

    def test_runs_the_task_with_its_own_store_and_ignores_sigterm(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, _keep_test_process_dumpable
    ) -> None:
        settings = _make_settings(DATA_DIR=str(tmp_path))
        db = SQLiteStore(str(tmp_path / "issue_agent.db"))
        db.init()
        task = _insert_running_task(db)
        db.close()

        handlers: dict[int, object] = {}
        monkeypatch.setattr(
            task_process.signal, "signal", lambda sig, h: handlers.__setitem__(sig, h)
        )
        monkeypatch.setattr(task_process, "get_settings", lambda: settings)
        monkeypatch.setattr(task_process, "setup_logging", lambda *a, **k: None)
        registry = ProviderRegistry({"github": FakeProvider("github", secret="s")})
        monkeypatch.setattr(
            task_process.ProviderRegistry, "from_settings", classmethod(lambda cls, s: registry)
        )
        seen: list[tuple[str, LabelAction, str]] = []

        def _fake_run(task_id, action, *, settings, store, registry):
            seen.append((task_id, action, store.get_task(task_id).status.value))
            return task_process.EXIT_OK

        monkeypatch.setattr(task_process, "run", _fake_run)

        assert task_process.main([task.id, "diagnose"]) == task_process.EXIT_OK
        assert seen == [(task.id, LabelAction.DIAGNOSE, "running")]
        assert handlers == {signal.SIGTERM: signal.SIG_IGN, signal.SIGINT: signal.SIG_IGN}
        # It is the parent of the agent's commands: its environ must be unreadable.
        assert _keep_test_process_dumpable[:1] == [(4, 0)]
