"""Secret guard: what the harness is about to publish must not hold a
credential (opt-in, ``pr.secret_scan``).

The agent's shell has no secrets in its environment, but it reads files and
runs code from an untrusted issue's repo, and a planted instruction can ask
it to copy whatever credential it can reach into a file or into its report.
Once pushed to a public repo or posted as a PR body, a credential is out for
good. So before the push, the branch's diff and the agent's report are
scanned. Any hit stops the publish (fail closed): nothing is pushed and the
issue gets a fixed message, never the matched text.

Two kinds of match: well-known token shapes, and the exact values of this
service's own secrets (the LLM key and every provider instance's secret
fields). Findings name the rule, never the value.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from issue_agent.config import Settings

_PATTERNS: dict[str, re.Pattern[str]] = {
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "github_fine_grained_pat": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    "anthropic_key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "openai_key": re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}"),
    "aws_access_key_id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "fly_token": re.compile(r"\b(?:fo1_[A-Za-z0-9_-]{20,}|FlyV1 fm\d_[A-Za-z0-9_+/=-]{20,})"),
    "slack_token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
}

# Shorter values are too likely to occur by chance (and no real secret of
# ours is this short).
_MIN_KNOWN_SECRET_LENGTH = 12


def known_secret_values(settings: Settings) -> list[str]:
    """This service's own secret values: the LLM key, the classifier key and
    each provider instance's ``secret_fields`` (paths excluded: a path isn't
    the secret)."""
    values = [settings.llm_api_key, settings.classifier_api_key]
    for provider in settings.providers.values():
        for name in getattr(provider, "secret_fields", ()):
            if name.endswith("_path"):
                continue
            value = getattr(provider, name, "")
            if isinstance(value, str):
                values.append(value)
    return [v.strip() for v in values if v and len(v.strip()) >= _MIN_KNOWN_SECRET_LENGTH]


def find_secrets(text: str, known_secrets: Iterable[str] = ()) -> list[str]:
    """Names of the rules ``text`` trips, sorted and without duplicates —
    never the matched value."""
    if not text:
        return []
    found = {name for name, pattern in _PATTERNS.items() if pattern.search(text)}
    if any(secret in text for secret in known_secrets):
        found.add("service_secret")
    return sorted(found)
