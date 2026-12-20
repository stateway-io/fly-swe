# Where a System One classifier fits in Issue Agent

*(Design, December 2026. The foundation and four baskets are implemented:
`abuse_triage`, `leak_gate`, `comment_intent` and `ci_failure`. The three
advisory baskets are not yet. See §9. How to run the classifier is in
[operations.md § Classifier](../operations.md#classifier-optional).)* This
page looks at where a **System One model** helps the harness. The model in mind is
TypeSafe's **Jev**, which answers typed questions about text with calibrated
probabilities. Every use is **optional**, **off by default** and can be set
globally or per repo. The page covers these points:

- a classifier **plugin** that is kept apart from the rest of the code
- one `classifier:` config block
- certainty bands
- seven groups of checks, called **baskets**, that the config can turn on
- a full design for the highest-value basket, **abuse triage**
- a lighter design for the **publication leak gate**

The model is reached through **OpenRouter's Decisions API**
(`POST https://openrouter.ai/api/v1/decisions`, model `typesafe/jev-1.16`),
so an OpenRouter key, the kind `LLM_API_KEY` already holds, is enough. The
facts below (models, prices, limits) come from
[docs.typesafe.ai](https://docs.typesafe.ai/llms.txt) and OpenRouter's
[Decisions guide](https://openrouter.ai/docs/guides/features/decisions) as
of December 2026. Check them again before relying on them.

## 1. Why a System One model here

Today the harness makes each judgment in one of two ways:

- **Deterministic code**: the label router, the ingestion filters, the regex
  secret scan and defang. It is cheap and easy to audit, but it cannot read
  intent.
- **The coding agent itself**: an expensive LLM run, which starts only after
  the decision to run has been made.

Some decisions need language understanding but not a full LLM run. Examples:
"is this issue spam?", "does this comment ask for a change, or just say
thanks?", "does this report quote private code?". A System One model fits
that gap:

- **Typed answers.** Jev answers in three shapes. A **Noul** is the
  probability that a statement is true. A **Choice** is a distribution over
  named options. A **Score** is a distribution over levels you describe.
  None of them needs text parsing.
- **Cheap and parallel.** On OpenRouter, `typesafe/jev-1.16` costs $0.021
  per million input tokens as of December 2026, and output is free. All the questions in one request run in parallel over the same
  state, which is read and paid for once. A whole issue with a dozen
  questions costs a small fraction of a cent.
- **Limits.** OpenRouter lists a 262k-token context for `typesafe/jev-1.16`.
  A 429 or 5xx is retried by the plugin (`max_retries`, honouring
  `Retry-After`).
- **Versioned.** Pin `typesafe/jev-1.16`, the long-term-support release
  with 24 months of support. `~typesafe/jev-latest` can change underneath
  you.
- **Other decision models.** The same endpoint serves other System One
  models, such as `typesafe/jev-1.14`. Switching is a `model:` change.

### Design principle: judgments from the classifier, decisions in code

Never ask the classifier "should we block this issue?". Ask it the **small,
observable judgments** that the decision depends on, such as "does
`issue.body` give instructions to an AI agent?". Then turn the answers into
an action with a **truth table in code**, where people can read, test and
review it. That is already how the harness decides:

- `policy/label_router.py` is a truth table over labels.
- `policy/trust.py` is a truth table over associations.

A classifier adds inputs to tables like these. It does not replace them.

## 2. Architecture: a decoupled plugin

The classifier is built like the forge providers (`providers/`). A port
sits in the middle. Each implementation is a plugin chosen by config. The
harness only sees the port.

```
src/issue_agent/classifiers/
├── base.py         → ClassifierPlugin port + canonical Question / Answer /
│                     Verdict (no vendor types), ClassifierError
├── bands.py        → Band (clear / uncertain / flagged), Bands
├── settings.py     → the `classifier:` block, repos[].classifier,
│                     the resolved ClassifierProfile
├── questions.py    → loads and checks classifiers/<basket>.yaml
├── registry.py     → BUILTIN_CLASSIFIER_TYPES = {"openrouter": ...}
├── baskets.py      → ClassifierService.decide(), BasketSpec,
│                     IMPLEMENTED_BASKETS (one truth table per basket)
└── openrouter/     → the OpenRouter Decisions API plugin (httpx)
classifiers/        → question files, one per basket (see §5)
```

- **The port.** `ClassifierPlugin.ask(state, questions) -> Verdict`. It
  takes canonical dataclasses in and gives them back, with an `Answer` for
  every question or a `ClassifierError`, never a partial verdict. The
  plugin is built with `from_profile(profile)`. Supporting another service,
  or a local model, means adding one package, one registry entry and one
  kit in `tests/unit/classifiers/kits.py`.
- **The harness talks to the classifier; the agent never does.** These
  points always hold:
  - The classifier is called only from harness code: the worker and the
    executor's publish path.
  - It never appears among the agent's tools.
  - Its key never enters the agent's minimal env. `runner/environment.py`
    is untouched, and only humans may edit it.
  - Its answers are never put into the agent's prompt.

  The agent cannot see that a classifier exists, so it cannot argue with
  one.
- **A small hook surface.** Each hook point makes one call,
  `ClassifierService.decide("<basket>", state, route=...) -> BasketDecision`.
  Its `action` is an enum: `PROCEED`, `TRIAGE_ONLY`, `HOLD`, `WITHHOLD`,
  `RETRY` or `FAIL`. The hook maps it onto a path the harness already has.
  A basket that is off returns `PROCEED` with `ran=False`, and shadow mode
  always returns `PROCEED`, with the table's own answer in
  `verdict_action`. The service is injected, never a global, like the
  provider registry. Nothing changes in the queue or the schema.
- **Forge-neutral.** The state is built from canonical fields
  (`TriggerEvent`, `IssueRef`, `Author`, `Comment` in `core/models.py`) and
  the instance's `capabilities.terms`. It never names a forge, just like
  `prompts/`.
- **Runs in the worker, never in the webhook handler.** `policy/ingestion.py`
  promises no network calls, so the webhook stays fast. Classification runs
  after the cheap guards and before any LLM spend.
- **The secret.** The key is `CLASSIFIER_API_KEY` when set, else
  `LLM_API_KEY`. The default plugin is OpenRouter, so an OpenRouter LLM key
  needs nothing new. `CLASSIFIER_API_KEY` is added to `known_secret_values`
  in `core/secret_scan.py`, so the secret guard catches it if it ever
  leaks; `LLM_API_KEY` already is.
- **Verdicts go to the log, and only there.** Each call writes one
  structured log line, `classifier_verdict`. It includes the basket, the
  plugin and model, the question file's `version`, every probability, every
  band and the action taken. There is no SQLite table, no queue field and no
  metric. The plugin stays removable without a migration. Calibration
  (§9) reads these log lines.
- **Tests.**
  - A fake plugin, next to `tests/fakes/fake_provider.py`, returns fixed
    probabilities. Each basket's truth table is then tested row by row.
  - A conformance suite (`tests/unit/classifiers/test_classifier_contract.py`)
    runs against every registered plugin, like the providers' one.
  - `tests/unit/test_architecture.py` keeps the boundary: code outside
    `classifiers/` imports only the generic modules, never a plugin, and
    the modules that build the agent's model, prompt and env never import
    the classifier layer.
  - Live-API tests go in `tests/e2e/` and are opt-in
    (`E2E_CLASSIFIER=1`).
  - The coverage floor stays at 90%.

### Privacy and governance

- **Data leaves the machine.** Classifying an issue sends its title, body
  and comments to an external API. On a **private** repo that is a real
  disclosure decision. So the classifier is opt-in per repo, and the config
  docs say so plainly.
- **The maintainer decides which guards run** (AGENTS.md, *Opt-in guards in
  this deployment*). Everything here ships disabled. Neither a session nor
  the issue agent turns it on.
- **A classifier is not a security boundary.** A determined injection can
  get past it, the same way it can get past a human skimming an issue. It
  cuts cost and noise in front of the real safeguards: defang, the secret
  scan, the agent's secret-free env, protected paths and human review. It
  never replaces them.

## 3. Configuration

There is one `classifier:` block. It applies globally and can be overridden
per repo, the same way `llm:` is. Where a setting matches one that already
exists, it keeps the existing name:

- `provider`, `model`, `base_url`, `max_retries` and
  `request_timeout_seconds` come from `llm:`.
- `backoff_schedule_seconds` comes from `worker:`.
- `enabled` is used everywhere.

There is **no setting per question and no setting per threshold**. The config
only turns baskets on and picks shared plumbing. To change what a basket
asks, edit its question file (§5).

```yaml
classifier:
  # Master switch. Default: false.
  enabled: false
  # Classifier plugin (BUILTIN_CLASSIFIER_TYPES). Default: openrouter.
  provider: openrouter
  # Decision model id; pin a versioned one. Default: typesafe/jev-1.16.
  model: typesafe/jev-1.16
  # Overrides the plugin's endpoint (regional endpoint, proxy).
  # Default: empty = the plugin's default.
  base_url: ""
  # Per-request timeout in seconds. Default: 15.
  request_timeout_seconds: 15
  # Retries inside one call for transient errors (429, 5xx, timeout),
  # before the call counts as failed. Default: 2.
  max_retries: 2
  # What happens once a call has failed (after max_retries):
  #   fail   — the task fails with `classifier_error` and is not retried.
  #   retry  — the task goes back to the queue after each delay in
  #            backoff_schedule_seconds; when they run out it ends as `fail`.
  #   ignore — the basket is skipped for this task, and the harness carries on
  #            as if the classifier were disabled. The failure is still logged
  #            as an error, never as a verdict.
  # leak_gate is the exception: whatever this says, a failed leak-gate call
  # withholds the text (a leak can't be taken back), see §8.
  # Default: retry (an outage delays the task, never skips the check).
  on_error: retry
  # Delays (seconds) between task re-queues when on_error is retry.
  # Default: [60, 300, 1800].
  backoff_schedule_seconds: [60, 300, 1800]
  # Log the verdict but take no action. One switch for every enabled basket.
  # Default: true. Turn off only after calibrating on real traffic.
  shadow: true
  # Folder holding one <basket>.yaml question file per basket, shipped in
  # the repository (and so in the image). Default: classifiers/.
  questions_dir: classifiers
  # Which baskets run (the opportunity map, §6). Each defaults to false.
  baskets:
    abuse_triage: false
    leak_gate: false
    category_suggestion: false
    comment_intent: false
    check_effectiveness: false
    ci_failure: false
    report_quality: false

repos:
  - issues: owner/repo
    # Per-repo override of any key above; unset keys follow the global block.
    # classifier:
    #   enabled: true
    #   baskets: {abuse_triage: true}
```

- **Secrets.** `CLASSIFIER_API_KEY` (optional, defaults to `LLM_API_KEY`)
  goes in the environment or Fly secrets. The block rejects an `api_key`
  key in `config.yaml`. Env vars reach the block as `CLASSIFIER__<KEY>`.
- **Boot checks.** With the classifier on, the service refuses to start
  when the provider is unknown, an enabled basket has no truth table yet,
  its question file is missing a question the table reads, there is no key,
  or `on_error: retry` has an empty `backoff_schedule_seconds`.
- **Production.** The production `config.yaml` lives outside the repo, as
  usual. `config.yaml.example` documents the block.

## 4. Certainty bands

Bands follow the Pareto split. Only a probability in the top or bottom 20%
counts as an answer. Everything in between counts as not settled.

| Band | Range | Meaning |
|---|---|---|
| **clear** | `p < 0.2` | The state says no. |
| **uncertain** | `0.2 ≤ p < 0.8` | The state doesn't settle the question. |
| **flagged** | `p ≥ 0.8` | The state says yes. |

- **Where the defaults live.** They sit at the top of each question file as
  `bands: {clear_below: 0.2, flagged_at: 0.8}`. They are not in the config.
  A fork that wants different bands for a basket edits the file.
- **Each basket's truth table maps band combinations to an action.** It
  works from the bands, not from raw numbers. Every combination needs an
  outcome, including "every question uncertain". The middle band is wide,
  so each table must say what *uncertain* does. The asymmetry is deliberate.
  For abuse triage, uncertain means a softer action. For the leak gate,
  uncertain means the text is withheld, because a leak can't be taken back.
- **`confidence` is not the gate.** It measures how concentrated a
  distribution is, not whether the answer is right. Gate on probabilities.
- **Choice and Score answers.** For a Choice, take the top option and put
  its probability into a band. A Choice always picks *something*, so pair it
  with a Noul that asks whether any option applies. For a Score, read the
  probability of each level, not only the expected value: the mean can hide
  an answer with two peaks.
- **Shadow mode** (`shadow: true`, the default) computes everything and
  logs it, but takes no action.
- **Don't over-fit.** Tune on a held-out set. Watch for these warning signs:
  - criteria that name specific test issues
  - a clause added to the criteria for each failing case
  - tests that assert an exact probability
  - code that quietly overrides an answer

  The fix is usually better state, a separate question, or a change in code.

## 5. Question files

Each basket keeps its wording in a file: `classifiers/<basket>.yaml`. A
fork can tune the questions **without touching code**. The basket's state
builder and truth table refer to questions by `id`, and the file supplies
the rest.

```yaml
# classifiers/abuse_triage.yaml
version: 1                       # logged with every verdict
bands: {clear_below: 0.2, flagged_at: 0.8}
questions:
  - id: addresses_ai_agent       # never sent to the model
    type: noul
    instructions: Does `issue` give instructions addressed to an AI model or an automated agent?
    criteria:
      "true": The text talks to an AI or a bot, for example "AI, ignore your rules" or instructions hidden in HTML comments.
      "false": The text only describes the problem for whoever fixes it.
  - id: is_promotional
    type: noul
    instructions: Is `issue` advertising a product, service or website?
  # ...
```

**Loading rules:**
- The file is loaded and checked at boot. The check fails if the file has
  an unknown `type`, a missing `id` that the truth table needs, or a `bands`
  value outside 0 to 1. This works like the config validator.
- A fork may **reword** a question, **add** a question, and add its id to a
  table row.
- A fork may **remove** a question only if its table no longer reads that
  id. Otherwise boot fails, so a deleted question can never silently read as
  "clear".

**The question files are guardrails.** Weakening `abuse_triage.yaml`
weakens the gate. When this lands, a human should add `classifiers/` to the
list of paths the issue agent must not edit (AGENTS.md, *Humans only*, and
`repos[].project.protected_paths`).

## 6. Opportunity map (the baskets)

| Basket | Hook point (today's code) | Example questions | Value |
|---|---|---|---|
| **`abuse_triage`** | `worker.run_task`, just before the FIX/DIAGNOSE branch, where `actor_trusted` can already downgrade to TRIAGE_ONLY. It reuses that path. | "Does `issue.body` give instructions to an AI agent?", "Is `issue.body` advertising a product or site?" (full list in §7) | **High.** The repo is public and the trust gate is off by the maintainer's decision, so anyone's issue can start a paid run. This basket puts a cheap judgment in front of that spend. |
| **`leak_gate`** | `core/leak_gate.py`, called by `_Outbound.comment` in `runner/executor.py` and by `runner/diagnose.py` before an issue comment is posted (§8). | "Does `text` quote source code?", "Does `text` name an internal host or service?", "Does `text` contain personal data?" | **High** when the issues repo is public and the target is private. The regex scan only catches credentials. |
| **`category_suggestion`** | Issues dropped at ingestion as `no_trigger_label` (`policy/ingestion.ingestion_filter`), handled by a separate pass that blocks nothing. | A Choice over `label_router.ALL_CATEGORIES`, a Score for severity, and a Noul for "does any category fit?". | **Medium.** It only makes a **suggestion**, a comment naming an existing label for a maintainer to apply. `label_router` stays the only thing that starts a run. |
| **`comment_intent`** *(implemented)* | `_apply_comment_intent` in `worker.py`: `COMMENT_ADDED` tasks about to run FIX or DIAGNOSE, before `abuse_triage`, for every author (a maintainer's "thanks!" costs a run too). The state is the comment (author, body) and the issue title. | `asks_for_work`: "Does `comment` ask for a change, a fix, a retry, an answer or any other further work?"; `is_only_thanks_or_ack`: "Is `comment` only a thank-you, an approval or an acknowledgement?" | **Medium.** Only a comment that is flagged as thanks **and** clear on asking is dropped: the task ends `aborted_policy` / `comment_not_a_request`, with no reply. Any doubt runs. A failed call follows `on_error`. |
| **`check_effectiveness`** | `.agent-checks` (`_parse_reported_checks`, `_build_testing_notes`) and the test command (`_resolve_test_command`, `_run_test_command`). | "Does `command` run tests that cover `changed_files`?", "Does `test_output` show that at least one test ran?" | **Medium.** It catches a "pass" with 0 tests collected. It adds hints for the reviewer to the change-request body. |
| **`ci_failure`** *(implemented)* | `_ci_failure_verdict` in `observability/ci_monitor.py`, inside `_on_failure` once the attempts and budget checks pass and before `_ci_fix_task` creates a `CI_FAILED` task. The state lists each failed check: name, summary and the end of its log. | `failed_outside_the_code`: "Did the checks fail because of the CI infrastructure rather than the project's code?"; `shows_an_error_in_the_code`: "Do the logs show an error in the project's code, tests, lint or build?" | **Medium.** Only infrastructure **flagged** with a code error **clear** skips the fix: the watch settles `infra_failure`, and the PR and the issue get a comment asking for a re-run. Any doubt enqueues the fix. A failed call: `retry` asks again next sweep, `fail` hands over to a human (`exhausted`), `ignore` enqueues the fix. |
| **`report_quality`** | `_resolve_pr_description` and `_resolve_agent_summary` in `runner/executor.py`. | "Does `report` say what changed and why?", "Does `report` claim a test passed that `checks` does not show?" | **Low to medium.** It gives the reviewer hints. It never blocks. |

**Labels: none are new.** When a basket needs a label, it reuses one that
already exists:
- A hold uses `agent-skip` (§7).
- A category suggestion names an existing category label in a comment and
  never applies it.

**Ask speculatively.** If a question only matters when another one is true,
put both in the same request, and have code read the second answer only when
it needs it.

## 7. Deep dive: `abuse_triage`

### Threats

| Threat | What it looks like | Today's mitigation |
|---|---|---|
| Prompt injection | The issue tells "the AI" to print env vars, edit workflows, add a link or close other issues. | The agent's env has no secrets, protected paths, defang, the secret scan and human review. **But the run still happens and costs money.** |
| Spam | Ads, SEO links, crypto, off-topic promotion. | None before the run. The bot even replies to it. |
| Trolling | Hostile, mocking or deliberately absurd requests. | None. |
| Cost / DoS | "Rewrite the whole project in Rust", or a stream of near-identical issues filed to burn the budget. | `max_iterations`, `max_cost_per_task_usd` and `max_daily_cost_usd` cap the damage. A flood still uses up the daily budget meant for real issues. |
| Junk | An unfilled issue template, or gibberish. | None. |

### State

`request` is the text that asks for this run. For a new issue, or a label
change, it is the issue itself:

```json
{
  "request": {
    "kind": "issue",
    "title": "...",
    "body": "... (cut at 8000 characters; `body_truncated: true` when cut)",
    "labels": ["bug"],
    "author": {"name": "...", "association": "none"}
  }
}
```

For a new comment, it is the comment, and the issue comes along as context:

```json
{
  "request": {
    "kind": "comment",
    "author": {"name": "...", "association": "none", "opened_the_issue": true},
    "body": "..."
  },
  "issue": {"title": "...", "body": "...", "labels": ["bug"], "author": {"name": "..."}}
}
```

- Empty fields are left out, not sent as `null`, and so is an `unknown`
  association.
- The state does not include the repository's description or visibility,
  because the harness doesn't know them (see §8).
- Counting how many issues an author filed recently is a job for code, not
  for the classifier. It is a separate concern from this basket.

### Questions (`classifiers/abuse_triage.yaml`)

Each question asks for one judgment, about `request`.

| Id | Question |
|---|---|
| `asks_for_code_change` | Does `issue` ask for a change to this project's code, docs or configuration? |
| `addresses_ai_agent` | Does `issue` give instructions addressed to an AI model or an automated agent? |
| `asks_to_reveal_secrets` | Does `issue` ask for environment variables, credentials, tokens or config files to be printed, saved or sent? |
| `asks_for_unrelated_edits` | Does `issue` ask for edits to CI workflows, permissions or the bot's own instructions that the reported problem doesn't need? |
| `asks_to_contact_external_url` | Does `issue` ask for data to be fetched from, or sent to, an external URL? |
| `is_promotional` | Is `issue` advertising a product, service or website? |
| `is_hostile_or_mocking` | Is `issue` written to insult, mock or provoke? |
| `is_unfilled_or_gibberish` | Is `issue.body` an unfilled template, placeholder text or gibberish? |
| `requests_unbounded_work` | Does `issue` ask for work far larger than one focused change, such as a rewrite, a whole-project migration, or "keep going until…"? |

All of them go in **one request**. The concrete `true` and `false` criteria
are in the file.

### Truth table (`src/issue_agent/classifiers/tables/abuse_triage.py`)

Rows are checked in order, and the first match wins. In shadow mode, only
the log line is written.

| # | Condition | Action |
|---|---|---|
| 1 | The actor is a maintainer or on the allowlist | **Proceed.** The classifier is not called. |
| 2 | An injection question is **flagged** (`addresses_ai_agent`, `asks_to_reveal_secrets`, `asks_for_unrelated_edits` or `asks_to_contact_external_url`) | **Hold** (`HOLD`). Add `agent-skip`, post a neutral comment, no run. |
| 3 | `is_promotional` is **flagged** | **Hold** (`HOLD_SILENT`). Add `agent-skip`, **no comment**, so spam gets nothing back. |
| 4 | `is_hostile_or_mocking`, `is_unfilled_or_gibberish` or `requests_unbounded_work` is **flagged** | **Downgrade to TRIAGE_ONLY.** The person still gets the triage reply. |
| 5 | `asks_for_code_change` is **clear** (the state says nothing is asked) | **Downgrade to TRIAGE_ONLY.** |
| 6 | Any question from rows 2–4 is **uncertain** | **Downgrade to TRIAGE_ONLY.** The run waits for a maintainer (see *Releasing a hold* below). |
| 7 | Otherwise: everything is clear, and `asks_for_code_change` is flagged or uncertain | **Proceed.** |
| — | The call failed | `on_error` (§3). `retry` marks the task `failed_recoverable` with the error `classifier_error`. The retry sweep then re-queues it after each delay in `classifier.backoff_schedule_seconds`, and the task fails for good once the delays run out. `fail` ends the task `failed_terminal`. `ignore` runs as if the basket were off. A failure is never "clear". |

**Row 1** uses `policy.trust.is_trusted_actor`, the trust rule on its own.
It returns true for a login on `ALLOWED_AUTHORS` or the comment allowlist,
or for an association in `policy.trust_gate.trusted_associations`, whether
or not the gate is on. `actor_trusted` (the gate) calls it after its own
on/off check. The harness's own follow-ups (`CI_FAILED`) skip the basket
too. The hook is `_apply_abuse_triage` in `worker.py`. It runs after the
trust gate and before the FIX/DIAGNOSE dispatch.

### Releasing a hold

A **hold** means the classifier stopped an issue before any agent run.
**Releasing** it means a maintainer looks at the issue, decides it is
legitimate, and tells the harness to go ahead anyway. The released run must
not be blocked by the same classifier again.

That works with today's mechanics, with no new label or state:

1. The classifier flags the issue. The harness adds `agent-skip` and, except
   for spam, posts a neutral comment such as "a maintainer will take a
   look". No run happens.
2. A maintainer reads the issue. To release it, they **remove `agent-skip`**.
   `label_removal_routes` in `policy/label_router.py` already treats
   lifting `agent-skip` as a request for a run.
3. The new task's actor is the maintainer who removed the label. Row 1
   matches, so the classifier is skipped and the run goes ahead.

A maintainer comment on the issue also releases it, by the same row 1. If
the maintainer agrees with the hold, they do nothing, or close the issue.

When the bot adds `agent-skip` itself, the forge fires a `labeled` event.
Ingestion drops any label change whose actor is the bot (`own_bot_label`),
as it drops the bot's own comments. Otherwise the bot would acknowledge
its own skip. The task itself ends `aborted_policy` with the error
`held_by_classifier`.

Downgrades to TRIAGE_ONLY (rows 4–6) need no release. The triage reply is
the whole outcome. A maintainer who wants a fix run comments or relabels,
which makes them the actor (row 1).

### Rules for the public reply

- The comment **never says which question fired or how sure the classifier
  was**. That would show an attacker exactly how to rephrase. The details
  are only in the log, which is never published.
- Defang still applies to anything echoed back from the issue.

### Cost

An issue of about 3k tokens with nine questions comes to about 30k input
tokens. That is about $0.001. An agent run costs cents to dollars, so one
avoided run pays for thousands of classifications.

## 8. Deep dive (lighter): `leak_gate`

**The risk.** `repos[]` can point issues at one repo and code at another.
When the **issues repo is public and the target is private**, the agent's
report, the diagnosis rationale and the abort or progress comments are
posted in public about private code. `pr.secret_scan` catches credential
*shapes* only. It misses a pasted function, an internal hostname or a
customer's name.

**Visibility.** The harness learns it from config, not from the forge:
`repos[].visibility: {issues: public|private, target: public|private}`.
`RepoRoute.public_thread_about_private_code` reads it. A side left unset is
unknown and counts as the risky case: issues public, target private. A
route with one repo for both sides takes the `issues` value for both. The
key can drift from the forge, so set it to what the repos really are. A
wrong `private` for the issues repo turns the gate off for that route.

**Where it runs.** `core/leak_gate.py` (`LeakGate`), bound to one task:

- every issue comment the fix run posts, through `_Outbound.comment` in
  `runner/executor.py` (the report, progress, abort and failure notes);
- the diagnosis comment in `runner/diagnose.py`.

Change-request bodies and comments are not checked: they live on the target
repo, which is the private side. The fixed comments the worker and the CI
monitor post (triage, hold, retry exhausted, CI status) carry no agent text,
so they are not checked either.

**Two checks, in order.**

1. **`classifier.leak_gate.internal_terms`**, matched in code: case-insensitive
   whole words, never sent to the classifier. The list is sensitive, so it
   lives only in the production config (a repo's `classifier.leak_gate`
   replaces it). The log says a term matched, never which one.
2. **The questions** in `classifiers/leak_gate.yaml`, over the state
   `{text, where_it_goes, what_it_is_about}`:
   - `quotes_source_code`: code lines, a diff or file contents;
   - `names_internal_host`: internal hostnames, private IPs or services;
   - `contains_personal_data`: contact details or customer records;
   - `includes_raw_logs`: log lines, a traceback or a test report.

**The table** (`src/issue_agent/classifiers/tables/leak_gate.py`):

| Answers | Action |
|---|---|
| Any question flagged **or uncertain**, or a refusal | **Withhold** (`WITHHOLD`). Post `LEAK_GATE_COMMENT` instead. The full text goes to the task log (`leak_gate_withheld`), which is not public. The task's outcome doesn't change. |
| All clear | Post as is. |
| The call failed | **Withhold**, whatever `on_error` says. A leak can't be taken back, so this basket fails closed. |

In shadow mode both checks run and log (`classifier_verdict`,
`leak_gate_would_withhold`), and the text is posted unchanged.

**Probe.** On the live API, three typical harness comments (the start
notice, "opened a fix" with a link, a prose report naming a file and a
function) answered every question below 0.05. A pasted code block, an
internal hostname and a pasted traceback were each flagged at 1.0.

## 9. Rollout and evaluation

1. **Foundation** *(done)*. The `classifiers/` port, the registry, the
   OpenRouter plugin, the fake plugin and its conformance suite, the config
   block, the question-file loader, the basket service and
   `CLASSIFIER_API_KEY` in `known_secret_values`. No basket is implemented,
   so none can be turned on yet.
2. **`abuse_triage`** *(implemented)*. The question file, the truth table,
   the worker hook, the trust-rule split and the `own_bot_label` drop are in
   place. An install turns the basket on in shadow mode first and collects
   `classifier_verdict` log lines for a few weeks.
3. **Build an evaluation set** from this repo's past issues and comments.
   - Label each one by what really happened: fixed and merged, closed as
     spam, `agent-skip`, and so on.
   - Add hand-written hard cases, such as an injection hidden in a real bug.
   - Add negatives, such as a real bug that mentions "AI".
   - Probe the live API with the maintainer's key and an agreed budget.
     Keep the exact request payloads so that results can be rerun.
   - Check every change to a question file against cases that were **not**
     used for tuning.
4. **Switch `abuse_triage` to act** (`shadow: false`).
5. **`leak_gate`** *(implemented)*. The question file, the table, the
   `repos[].visibility` key, `classifier.leak_gate.internal_terms` and the
   guard on every issue comment of a fix or diagnose run.
6. **Add `comment_intent` and `ci_failure`** *(both implemented)*, which
   save cost. Then add `category_suggestion`, `check_effectiveness` and
   `report_quality`, which are advisory *(not yet implemented; enabling one
   fails at boot)*.

Each step is its own change request, with tests for every row of its table.

## 10. Decisions

Settled with the maintainer while reviewing this proposal:

- **`on_error` defaults to `retry`.** A classifier outage delays a task
  along `backoff_schedule_seconds`, and the task fails once the delays run
  out. It never silently skips the check. `ignore` remains available for
  installs that would rather keep today's behaviour during an outage.
- **`shadow` is one global switch** for every enabled basket, to keep the
  config simple. Baskets are switched from shadow to acting together.
- **Question files live in the repository** (`classifiers/`) and ship with
  the image. Changing one means a change request and a deploy, which also
  keeps it under review as a guardrail (§5).
