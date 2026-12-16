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
