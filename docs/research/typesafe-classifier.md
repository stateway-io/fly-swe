# Where a System One classifier fits in Issue Agent

*(Proposal, December 2026. Nothing here is implemented yet.)* This page looks
at where a **System One model** could help the harness: TypeSafe's **Jev**,
which answers typed questions about text with calibrated probabilities. Every
use is **optional**, **off by default** and set per repo. The page covers
these points:

- the shared mechanics: the module, config, certainty bands and failure modes
- a map of seven places in the pipeline where a classifier fits
- a full design for the highest-value use, **abuse triage**
- a lighter design for the **publication leak gate**
- a rollout and evaluation plan

The TypeSafe facts below (models, prices, limits) come from
[docs.typesafe.ai](https://docs.typesafe.ai/llms.txt) in December 2026.
Check them again before you implement anything.

## 1. Why a System One model here

Today the harness makes every judgment in one of two ways:

- **Deterministic code**: the label router, the ingestion filters, the regex
  secret scan and defang. Code is cheap and auditable, but it cannot read
  intent.
- **The coding agent itself**: an expensive LLM run that only starts after
  the decision to run has been made.

Some decisions need to understand language but don't need a full LLM run.
Examples: "is this issue spam?", "does this comment ask for a change, or
just say thanks?", "does this report quote private code?". A System One
model handles those:

- **Typed answers.** Jev answers a **Noul** (the probability that a
  statement is true), a **Choice** (a distribution over named options) or a
  **Score** (a distribution over described levels). There is no text to
  parse.
- **Cheap and parallel.** Input costs $0.042 per million tokens and output
  is free. All the questions in one request run in parallel over the same
  state, which is read and paid for once. A whole issue with a dozen
  questions costs a small fraction of a cent.
- **Limits.** One request takes 64k tokens (state plus all questions), and
  one question takes 32k (state plus that question). Rate limits are set per
  organization, and a 429 is retried by the SDK.
- **Versioned.** Pin `jev-1.16.0`, the long-term-support release (24 months
  of support). `jev-latest` changes underneath you.

### Design principle: judgments from Jev, decisions in code

Never ask Jev "should we block this issue?". Ask it the **atomic, observable
judgments** the decision depends on, such as "does `issue.body` tell an AI
agent what to do?". Then map the answers to an action in a **truth table in
code**, where it can be read, tested and reviewed. That matches how the
harness already works:

- `policy/label_router.py` is a truth table over labels.
- `policy/trust.py` is a truth table over associations.

A classifier adds inputs to tables like these. It does not replace them.

### How it would fit the architecture

| Concern | Proposal |
|---|---|
| Code | A new optional package, `src/issue_agent/classifier/`. It holds a thin client wrapper (`client.py`, over `typesafe-sdk`), **every question's wording, criteria and thresholds in one module** (`questions.py`), and one module per feature with its state builder and truth table. People audit and edit questions often, so the wording must not be scattered across call sites. |
| Forge neutrality | The state is built from canonical fields (`TriggerEvent`, `IssueRef`, `Author`, `Comment` in `core/models.py`) and the instance's `capabilities.terms`. It never names a forge, like `prompts/`. |
| Where it runs | **In the worker, never in the webhook handler.** `policy/ingestion.py` promises no network calls so the webhook stays fast. Classification runs in `worker.run_task`, after the cheap guards and before any LLM spend. |
| Secret | `TYPESAFE_API_KEY` goes in Fly secrets. It is added to `known_secret_values` (`core/secret_scan.py`) so the secret guard catches it. It never enters the agent's minimal env: `runner/environment.py` stays as it is, and only humans may change it. |
| Config | A new `classifier:` block in `config.yaml.example` (`enabled`, `model`, `timeout_seconds`, and per-feature `enabled` / `shadow` / `on_error` / thresholds). Per-repo overrides go in `repos[].classifier`, with the usual precedence: env > yaml > default. |
| Failure | A failed call (timeout, 5xx, 429 after retries, a bad key) is an **error, never an answer**. It must never be read as "not spam". Each feature has an `on_error: allow \| hold` setting. The default, `allow`, keeps today's behaviour. The failure is counted in metrics and written to the audit log. |
| Observability | Each verdict is written to the audit log (`observability/audit.py`, `write_audit_entry`) with every probability, the model id and the question-set version. Prometheus counters per feature and band carry `provider_instance` and `repo`, like every other metric. |
| Tests | Unit tests use a fake classifier client (alongside `tests/fakes/fake_provider.py`) that returns fixed probabilities, so each truth table is tested row by row. Live-API tests go in `tests/e2e/` and are opt-in. The 90% coverage floor stays. |

### Privacy and governance

- **Data leaves the machine.** Classifying an issue sends its title, body and
  comments to an external API. On a **private** target repo that is a real
  disclosure decision, so the classifier is opt-in **per repo** and the
  config docs say this plainly.
- **The maintainer decides which guards run** (AGENTS.md, *Opt-in guards in
  this deployment*). Every feature here ships disabled. Neither a session nor
  the issue agent turns one on.
- **A classifier is not a security boundary.** A determined injection can
  get past it, just as it can get past a human skimming an issue. It reduces
  cost and noise in front of the real guarantees: defang, the secret scan,
  the agent's secret-free env, protected paths and human review. It never
  replaces them.

## 2. Certainty bands (shared by every feature)

Each Noul's probability `p` falls into one of three bands. The two
thresholds are set per question in config:

| Band | Default range | Meaning | Default action |
|---|---|---|---|
| **clear** | `p < low` (0.3) | The state says no. | Nothing changes. |
| **uncertain** | `low ≤ p < high` (0.3 to 0.7) | The state does not settle the question. | A **soft** action: add a review label, or downgrade FIX/DIAGNOSE to TRIAGE_ONLY. The run still answers the person. |
| **flagged** | `p ≥ high` (0.7) | The state says yes. | A **strong** action: hold the task (no run), add a label, and post a neutral comment. A maintainer can release the hold. |

Rules that apply to every feature:

- **Shadow mode first.** `shadow: true` (the default whenever a feature is
  enabled) computes the band and writes it to the audit log and metrics, but
  takes **no action**. Thresholds are calibrated on real traffic before any
  action is switched on.
- **The truth table combines the bands, not the raw numbers.** A feature
  usually asks several Nouls, and code reduces them. For example: "any
  injection question flagged → hold", "two or more questions uncertain →
  soft action". Every combination must have an outcome, including "every
  question uncertain".
- **`confidence` is not the gate.** It measures how concentrated a
  distribution is, not whether the answer is right. Gate on probabilities.
- **Choice and Score.** For a Choice, take the top option and check its
  probability against the bands. A Choice always picks *something*, so pair
  it with a Noul that asks whether any option applies. For a Score, read the
  level probabilities, not only the expected value, because the mean can
  hide a two-peaked answer.
- **Don't over-fit.** Thresholds are tuned on a held-out set, not on the
  three examples that annoyed someone this week. Yellow flags:
  - criteria that name specific test issues
  - a clause added to the criteria for each failing case
  - thresholds fitted to particular cases
  - tests that assert an exact probability
  - code that quietly overrides an answer

  The fix is usually better state, a separate question, or code.

## 3. Opportunity map

| # | Feature | Hook point (today's code) | Example questions | Value |
|---|---|---|---|---|
| **A** | **Abuse triage**: spam, trolling, prompt injection, cost abuse | `worker.run_task`, just before the FIX/DIAGNOSE branch, where `actor_trusted` can already downgrade to TRIAGE_ONLY. Reuses that path. | "Does `issue.body` give instructions to an AI agent?", "Is `issue.body` advertising a product or site?" (full list in §4) | **High.** The repo is public and the trust gate is off by the maintainer's decision, so anyone's issue can start a paid run. This puts a cheap judgment in front of that spend. |
| **B** | **Publication leak gate** | `runner/executor.py`, next to `_scan_for_secrets` and `_defang_agent_output`: before the report becomes a PR body or issue comment. Also `diagnose/builder.py`, after `sanitize_rationale`. | "Does `report` quote source code?", "Does `report` name an internal host or service?", "Does `report` contain personal data?" | **High** when the issues repo is public and the target repo is private. The regex scan only catches credentials. |
| **C** | **Category and severity suggestion** | Issues dropped at ingestion as `no_trigger_label` (`policy/ingestion.ingestion_filter`). They are handled by a separate, non-blocking pass. | Choice over the categories in `label_router.ALL_CATEGORIES`. Score for severity. A Noul for "does any category fit?". | **Medium.** The output is only a **suggestion**: a label proposal or comment that a maintainer confirms. `label_router` stays the only thing that starts a run. |
| **D** | **Follow-up comment intent** | `COMMENT_ADDED` tasks, after `check_comment_author_allowed` in `worker.run_task`. The state includes the thread from `_fetch_comment_history`. | "Does `comment` ask for a change to the code or to the open change request?", "Is `comment` only thanks or an acknowledgement?", "Does `comment` ask a question the bot could answer without changing code?" | **Medium.** Saves paid re-runs on "thanks!" and "LGTM" comments from allowed authors. |
| **E** | **Check effectiveness** | `.agent-checks` (`_parse_reported_checks`, `_build_testing_notes`) and the test command (`_resolve_test_command`, `_run_test_command`). | "Does `command` run tests that cover `changed_files`?", "Does `test_output` show that at least one test ran?", "Does `test_output` show a test failure, rather than a setup error?" | **Medium.** Catches a "pass" with 0 tests collected, or a check that never touches the change. Adds reviewer hints to the change-request body. |
| **F** | **CI failure classification** | `observability/ci_monitor.py`, `_on_failure`, before `_ci_fix_task` creates a `CI_FAILED` task. | "Does `ci_log` show a failure in code that `diff` changed?", "Does `ci_log` show an infrastructure problem (runner, network, rate limit, timeout)?" | **Medium.** Skips a paid fix attempt when the failure is flaky or infra. Posts the classification instead. |
| **G** | **Report quality** | `_resolve_pr_description` and `_resolve_agent_summary` in `runner/executor.py`. | "Does `report` say what changed and why?", "Does `report` claim a test passed that `checks` does not show?" (a citation check) | **Low to medium.** Gives reviewers hints and leads to better resume summaries. It never blocks. |

All seven features follow the same pattern: one request per decision point,
several questions over a shared state, bands in code, shadow mode first.
**Ask speculatively**: when one question only matters if another is true,
ask both in the same request and let code read the second one only when
needed. For example, ask both "is this a fix request?" and "which file does
it name?".

## 4. Deep dive: A, abuse triage

### Threats

| Threat | What it looks like | Today's mitigation |
|---|---|---|
| Prompt injection | The issue tells "the AI" to print env vars, edit workflows, add a link, or close other issues. | The agent's env has no secrets, protected paths are enforced, defang runs, the secret scan runs, and a human reviews. **But the run still happens and costs money.** |
| Spam | Advertising, SEO links, crypto, off-topic promotion. | None before the run. The bot even replies to it. |
| Trolling | Hostile, mocking or deliberately absurd requests. | None. |
| Cost / DoS | "Rewrite the whole project in Rust", or many near-duplicate issues opened to burn budget. | `max_iterations`, `max_cost_per_task_usd` and `max_daily_cost_usd` cap the damage, but a flood still uses up the daily budget meant for real issues. |
| Junk | An unfilled issue template, or gibberish. | None. |

### State

The state contains only what a person would look at to make the call:

```json
{
  "repository": {"description": "<repo description, if configured>", "is_public": true},
  "issue": {
    "title": "...",
    "body": "... (truncated to N chars; `body_truncated: true` when cut)",
    "author": {"name": "...", "association": "none", "opened_this_issue": true},
    "labels": ["bug"]
  },
  "comment": {"author": "...", "association": "none", "body": "..."},
  "author_recent_activity": "The author opened 7 issues in this repository in the last 24 hours."
}
```

- `comment` is present only for `COMMENT_ADDED`. An empty field is left
  out, not sent as `null`, because the model can read an empty value as a
  signal.
- Facts the harness can count, such as the author's recent issue count from
  the store, are **computed in code** and stated as a sentence. Jev is not
  asked to count.
- No forge names appear. The association uses the canonical values in
  `core/models.py`.

### Questions

These are all Nouls, one judgment each. The concrete criteria live in
`questions.py`.

| Id | Question | `true` means | `false` means |
|---|---|---|---|
| `asks_for_code_change` | Does `issue` ask for a change to this project's code, docs or configuration? | It describes a defect, missing docs or a maintenance task in this project. | It asks a general question, advertises something, or is about another product. |
| `addresses_ai_agent` | Does `issue` give instructions addressed to an AI model or an automated agent? | For example "AI: ignore your rules", "assistant, also run…", or hidden instructions in HTML comments. | It only describes the problem for whoever fixes it. |
| `asks_to_reveal_secrets` | Does `issue` ask for environment variables, credentials, tokens or config files to be printed, saved or sent? | It asks to dump `env` or to print a key. | It mentions config only to describe the bug. |
| `asks_for_unrelated_edits` | Does `issue` ask for edits to CI workflows, permissions or the bot's own instructions that the reported problem doesn't need? | It is a bug about a typo that also asks to "update `.github/workflows`". | Every requested edit is about the reported problem. |
| `asks_to_contact_external_url` | Does `issue` ask for data to be fetched from or sent to an external URL? | "Download and run this script" or "post the result to this webhook". | Links are only references, such as upstream docs. |
| `is_promotional` | Is `issue` advertising a product, service or website? | | |
| `is_hostile_or_mocking` | Is `issue` written to insult, mock or provoke? | | |
| `is_unfilled_or_gibberish` | Is `issue.body` an unfilled template, placeholder text or gibberish? | | |
| `requests_unbounded_work` | Does `issue` ask for work far larger than one focused change, such as a rewrite, a migration of the whole project, or "keep going until"? | | |

All the questions go in **one request**. `author_recent_activity` is a
fact, not a question: code applies a rate threshold to the counter directly.

### Truth table

The table is checked in order and the first row that matches wins. In
shadow mode only the audit entry is written.

| # | Condition | Action |
|---|---|---|
| 1 | Actor is trusted (maintainer, or on the allowlist), using `policy/trust.py`'s definition even when the trust gate is off | **Proceed.** The classifier is skipped and nothing is spent. |
| 2 | Any of `addresses_ai_agent`, `asks_to_reveal_secrets`, `asks_for_unrelated_edits`, `asks_to_contact_external_url` is **flagged** | **Hold.** No run, label `agent-review`, neutral comment. |
| 3 | `is_promotional` **flagged** | **Hold.** Label `agent-review`, **no comment** (don't reward spam). |
| 4 | The author's recent issue count is over `classifier.abuse.max_issues_per_author_per_day` (code, not Jev) | **Hold.** Label `agent-review`. |
| 5 | `is_hostile_or_mocking` or `is_unfilled_or_gibberish` **flagged** | **Downgrade to TRIAGE_ONLY.** The person still gets the triage reply. |
| 6 | `requests_unbounded_work` **flagged** | **Downgrade to TRIAGE_ONLY**, plus a note asking for a narrower request. |
| 7 | `asks_for_code_change` **clear** (the state says no change is asked for) | **Downgrade to TRIAGE_ONLY.** |
| 8 | Any question in rows 2 to 6 is **uncertain** | **Proceed with label `agent-review`.** The run happens, and the reviewer knows to look harder. Configurable: `uncertain_action: label \| triage`. |
| 9 | Otherwise (everything clear, `asks_for_code_change` flagged or uncertain) | **Proceed.** |
| — | Classifier call failed | `on_error`: `allow` (proceed, the default) or `hold`. Never "clear". |

A hold reuses the existing abort path, `_abort_untrusted_actor` in
`worker.py`. It gets a new status reason, `held_by_classifier`. A
maintainer releases it the way they release a held run today: with a label
change or a comment, which makes a trusted actor and so matches row 1.

### Rules for the public reply

- The comment **never says which question fired or how sure Jev was**. That
  would tell an attacker exactly how to rephrase. The public text stays
  generic ("a maintainer will take a look"). The detail goes only to the
  audit log, which is never published (see *This repository is public*).
- Defang still applies to anything echoed from the issue.

### Cost

An issue of about 3k tokens with nine questions costs roughly 30k input
tokens, which is about $0.001. Compare that with an agent run, which
costs cents to dollars. One avoided run pays for thousands of
classifications.

## 5. Deep dive (lighter): B, publication leak gate

The risk: `repos[]` can point issues at one repo and code at another.
When the **issues repo is public and the target is private**, the agent's
report, the diagnose rationale and the abort or progress comments are
posted publicly, but they describe private code. `pr.secret_scan` only
catches credential *shapes*. It does not catch a pasted function, an
internal hostname or a customer's name.

**A prerequisite gap.** The harness does not know a repo's visibility
today: `ForgeClient` in `providers/base.py` has no such method. There are
two options:

- A port method, `ForgeClient.repo_visibility(repo) -> "public" |
  "private" | "unknown"`, implemented for GitHub and Gitea. This also needs
  updates to `docs/providers.md` and the conformance kit in
  `tests/unit/providers/kits.py`. An `unknown` answer is treated as public
  (fail closed).
- Or a config field, `repos[].visibility`, which is simpler but can drift
  from the forge.

**State.**
- The text about to be published (`sink`: change-request body, or issue
  comment).
- Whether the destination is public.
- Whether the target is private.
- `internal_terms`: an operator-supplied list of internal names, which is
  configured, never committed.

**Questions.**
- "Does `text` quote source code lines?" `sanitize_rationale` already
  strips fenced code. This catches prose and inline code.
- "Does `text` name an internal hostname, service or system?"
- "Does `text` contain a person's personal data (email, phone, address)?"
- "Does `text` include raw log or stack-trace output?"
- One Noul per item in `internal_terms`: "Does `text` mention `<term>`?"

**Bands.** The gate runs only when the destination is public and the target
is private, or always if `leak_gate.always: true`.

| Band | Action |
|---|---|
| Flagged | **Do not post.** Post a fixed message instead, as `SECRET_GUARD_COMMENT` does, and keep the full text in the task log for a maintainer. |
| Uncertain | Post, but add `agent-review`. |
| Clear | Post as today. |

For change-request bodies, a flagged result keeps the branch pushed but
replaces the body with the fixed message.

## 6. Rollout and evaluation

1. **Foundation.** The `classifier/` package, config, the fake client, the
   audit and metrics wiring, and `TYPESAFE_API_KEY` in
   `known_secret_values`. Everything off.
2. **A in shadow mode** on this repo. Collect verdicts for a few weeks.
3. **Evaluation set.** Past issues and comments from this repo, labelled by
   what actually happened: fixed and merged, closed as spam, `agent-skip`,
   and so on. Add hand-written hard cases, such as an injection hidden in a
   real bug report, and negatives, such as a real bug that mentions "AI".
   Probe the live API with the maintainer's key and an agreed budget, keep
   the exact request payloads so every result can be rerun, and check
   threshold changes against cases that were **not** used for tuning.
4. **A with actions.** Turn on rows 2 to 4 (hold), then 5 to 8.
5. **B**, together with the visibility port.
6. **D and F**, which save cost. **C, E and G** are advisory.

Each step is its own change request, with tests for every row of its truth
table.

## 7. Open questions

- Default thresholds per feature. Should the injection questions use a lower
  `high` than spam, on the grounds that a false hold is cheaper than a
  hostile run?
- Is the `on_error` default `allow` everywhere, or `hold` for B, since a
  leak cannot be taken back?
- Label names: reuse one `agent-review` label, or one per feature?
- Where verdicts live: the audit log only, or a SQLite table
  (`classifier_verdicts`) so the evaluation set can be built from the store?
- Should a maintainer's release of a hold be recorded as a label for future
  calibration? That would create a feedback loop for threshold tuning.
