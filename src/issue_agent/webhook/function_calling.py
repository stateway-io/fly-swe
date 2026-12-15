"""The advisory function-calling check, run off the web process's boot path.

Answering it needs LiteLLM, and importing LiteLLM costs seconds (several on a
shared 1-vCPU Machine) and ~260 MB of RSS (issue #45) — memory the importing
process then holds for its whole lifetime, since the module and its model cost
map stay in ``sys.modules``. The check is informational only (it never flips
readiness), so nothing needs its answer before the app serves: it runs once in
a background thread and ``/readyz`` reports ``pending`` until it is done.

The LiteLLM-dependent part runs in a short-lived *child interpreter*
(``python -m issue_agent.webhook.function_calling``), so that ~260 MB is
allocated in the child and returned to the OS when it exits — the web process
never imports LiteLLM at all, keeping its idle RSS close to its import
footprint. ``issue_agent.runner.llm_support`` is imported only inside the
child, never at module level, so importing the web app stays LiteLLM-free.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any

from issue_agent.logging import get_logger

if TYPE_CHECKING:
    from issue_agent.config import Settings

logger = get_logger(__name__)

PENDING = "pending"

# The child prints its answer on one line with this prefix: LiteLLM itself
# prints banners (e.g. "Provider List: https://docs.litellm.ai/docs/providers")
# to stdout, so "all of stdout is the answer" is not a stable contract.
RESULT_PREFIX = "function-calling-check-result: "

# The child imports LiteLLM (seconds on a shared 1-vCPU Machine) and asks it
# about every distinct model. Generous, but finite, so a wedged child degrades
# to a warning instead of leaving the check "pending" forever.
CHECK_TIMEOUT_SECONDS = 600


class FunctionCallingCheck:
    """Checks every distinct model this deployment might run — the global
    default plus any repo's ``llm.model`` override (``Settings.llm_profile``),
    so a repo pinned to a model without function-calling support isn't hidden
    behind a healthy global default.

    The models never change without a restart, so the answer is computed
    once and cached.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._result: str | None = None
        self._lock = threading.Lock()

    @property
    def result(self) -> str:
        """``ok``, ``warning: ...``, or ``pending`` while the check runs."""
        with self._lock:
            return self._result if self._result is not None else PENDING

    def start(self) -> threading.Thread:
        """Run the check in a daemon thread and return it."""
        thread = threading.Thread(target=self.run, name="function-calling-check", daemon=True)
        thread.start()
        return thread

    def run(self) -> None:
        try:
            result = self._check()
        except Exception as exc:  # advisory: never let it take the app down
            logger.warning("llm_function_calling_check_failed", error=str(exc))
            result = f"warning: could not check function-calling support ({exc})"
        with self._lock:
            self._result = result

    def _model_requests(self) -> list[list[str]]:
        """``[model, explicit_provider]`` pairs: the global default first,
        then each repo override's — each distinct model once, in the order
        it is first configured."""
        profiles = [self._settings.llm_profile(None)] + [
            self._settings.llm_profile(route) for route in self._settings.repo_routes
        ]
        requests: list[list[str]] = []
        seen: set[str] = set()
        for profile in profiles:
            if profile.model in seen:
                continue
            seen.add(profile.model)
            requests.append([profile.model, profile.provider or ""])
        return requests

    def _run_child(self, requests: list[list[str]]) -> list[dict[str, Any]]:
        """Run the LiteLLM-dependent checks in a child interpreter and return
        one ``{"model", "provider", "warning"}`` entry per request. The child
        holds the ~260 MB of LiteLLM's import and exits, so none of it lands
        in this process."""
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "issue_agent.webhook.function_calling",
                "--check",
                json.dumps(requests),
            ],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            tail = (proc.stderr.strip() or proc.stdout.strip())[-500:]
            raise RuntimeError(f"child exited with {proc.returncode}: {tail}")
        for line in proc.stdout.splitlines():
            if line.startswith(RESULT_PREFIX):
                return json.loads(line.removeprefix(RESULT_PREFIX))
        raise RuntimeError("child finished without printing a result")

    def _check(self) -> str:
        results = self._run_child(self._model_requests())
        warnings: list[str] = []
        for entry in results:
            warning = entry.get("warning")
            if not warning:
                continue
            model = entry["model"]
            provider = entry.get("provider") or "(derived)"
            logger.warning(
                "llm_function_calling_unsupported",
                model=model,
                provider=provider,
                detail=warning,
            )
            warnings.append(f"{model}: {warning}")
        return f"warning: {'; '.join(warnings)}" if warnings else "ok"


def _check_requests(requests: list[list[str]]) -> list[dict[str, Any]]:
    """The child's half: LiteLLM is imported here, in the child interpreter
    only. One result entry per ``[model, explicit_provider]`` request, in
    order, with the provider resolved the way the task runner resolves it."""
    from issue_agent.runner import llm_support

    results: list[dict[str, Any]] = []
    for model, explicit_provider in requests:
        provider = llm_support.resolve_provider(model, explicit_provider)
        results.append(
            {
                "model": model,
                "provider": provider,
                "warning": llm_support.check_function_calling(model, provider),
            }
        )
    return results


def main() -> int:
    """CLI entry of the child interpreter:
    ``python -m issue_agent.webhook.function_calling --check <json requests>``.
    Prints the results as one ``RESULT_PREFIX``-prefixed JSON line on
    stdout."""
    if len(sys.argv) != 3 or sys.argv[1] != "--check":
        print(
            "usage: python -m issue_agent.webhook.function_calling"
            " --check <json: [[model, provider], ...]>",
            file=sys.stderr,
        )
        return 2
    print(RESULT_PREFIX + json.dumps(_check_requests(json.loads(sys.argv[2]))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
