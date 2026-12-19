"""Architecture guard: nothing outside ``providers/`` knows a forge.

The core may use the generic provider modules (the ports, the registry and
the settings union), but never a forge's own package (``providers/<type>/``)
nor a forge SDK. A new forge is a new package under ``providers/``; if the
core had to import it, the plugin boundary would be broken (AGENTS.md
§ Provider plugins).
"""

from __future__ import annotations

import ast
from pathlib import Path

import issue_agent

SRC = Path(issue_agent.__file__).parent
PROVIDERS = SRC / "providers"

# Generic modules of the plugin layer the core is allowed to import.
GENERIC_PROVIDER_MODULES = frozenset(
    {
        "issue_agent.providers",
        "issue_agent.providers.base",
        "issue_agent.providers.registry",
        "issue_agent.providers.settings",
    }
)

# Forge SDKs: only a plugin may import them.
FORGE_SDKS = frozenset({"github", "gitlab", "gitea", "pyforgejo", "githubkit"})


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.append(node.module)
            # `from issue_agent.providers import github` names a forge package.
            if node.module == "issue_agent.providers":
                modules.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _core_files() -> list[Path]:
    return [p for p in SRC.rglob("*.py") if PROVIDERS not in p.parents]


def test_the_scan_sees_the_core() -> None:
    names = {p.relative_to(SRC).as_posix() for p in _core_files()}
    assert {"main.py", "worker.py", "runner/executor.py"} <= names


def test_core_imports_only_the_generic_provider_modules() -> None:
    offenders = [
        f"{path.relative_to(SRC)}: {module}"
        for path in _core_files()
        for module in _imported_modules(path)
        if module.startswith("issue_agent.providers") and module not in GENERIC_PROVIDER_MODULES
    ]
    assert offenders == []


def test_core_imports_no_forge_sdk() -> None:
    offenders = [
        f"{path.relative_to(SRC)}: {module}"
        for path in _core_files()
        for module in _imported_modules(path)
        if module.split(".")[0] in FORGE_SDKS
    ]
    assert offenders == []


def test_the_ports_import_no_other_provider_module() -> None:
    # The registry wires the built-in types and the settings union lists
    # their settings models; the ports themselves stay forge-free.
    base = PROVIDERS / "base.py"
    assert not [m for m in _imported_modules(base) if m.startswith("issue_agent.providers.")]


# --- Classifier plugins (classifiers/): the same boundary as providers/ ---

CLASSIFIERS = SRC / "classifiers"

# What code outside classifiers/ may import: the port, the settings models,
# the registry, the basket service and the baskets' tables (a hook reads its
# basket's name and state builder there). A plugin package
# (classifiers/<type>/) is reached only through the registry.
GENERIC_CLASSIFIER_MODULES = frozenset(
    {
        "issue_agent.classifiers.actions",
        "issue_agent.classifiers.base",
        "issue_agent.classifiers.bands",
        "issue_agent.classifiers.baskets",
        "issue_agent.classifiers.registry",
        "issue_agent.classifiers.settings",
    }
)


def _generic_classifier_module(module: str) -> bool:
    return module in GENERIC_CLASSIFIER_MODULES or module.startswith(
        "issue_agent.classifiers.tables"
    )


def test_core_imports_only_the_generic_classifier_modules() -> None:
    offenders = [
        f"{path.relative_to(SRC)}: {module}"
        for path in SRC.rglob("*.py")
        if CLASSIFIERS not in path.parents
        for module in _imported_modules(path)
        if module.startswith("issue_agent.classifiers.") and not _generic_classifier_module(module)
    ]
    assert offenders == []


def test_the_tables_import_no_plugin() -> None:
    offenders = [
        f"{path.relative_to(SRC)}: {module}"
        for path in (CLASSIFIERS / "tables").rglob("*.py")
        for module in _imported_modules(path)
        if module.startswith("issue_agent.classifiers.")
        and not _generic_classifier_module(module)
        and module != "issue_agent.classifiers.actions"
    ]
    assert offenders == []


# The modules that build what the agent sees: its model, prompt and shell.
AGENT_FACING = ("agent_factory.py", "prompts.py", "templates.py", "environment.py")


def test_the_agent_never_sees_a_classifier() -> None:
    # Only the harness talks to a classifier. The classifier layer imports
    # nothing from the runner, and the modules that build the agent's model,
    # prompt and environment import nothing from the classifier layer. (The
    # executor's publish path, which is harness code, may call it.)
    inward = [
        f"{path.relative_to(SRC)}: {module}"
        for path in CLASSIFIERS.rglob("*.py")
        for module in _imported_modules(path)
        if module.startswith("issue_agent.runner")
    ]
    outward = [
        f"runner/{name}: {module}"
        for name in AGENT_FACING
        for module in _imported_modules(SRC / "runner" / name)
        if module.startswith("issue_agent.classifiers")
    ]
    assert inward == []
    assert outward == []


def test_the_classifier_port_imports_no_plugin() -> None:
    base = CLASSIFIERS / "base.py"
    assert not [
        m
        for m in _imported_modules(base)
        if m.startswith("issue_agent.classifiers.") and m != "issue_agent.classifiers.settings"
    ]
