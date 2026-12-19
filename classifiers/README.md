# Classifier question files

One `<basket>.yaml` per classifier basket (`classifier.baskets` in
`config.yaml.example`). A file holds what the basket **asks**: the questions,
their criteria and the certainty bands. What the harness **does** with the
answers is the basket's truth table, in code
(`src/issue_agent/classifiers/baskets.py`). Design and rationale:
[docs/research/typesafe-classifier.md](../docs/research/typesafe-classifier.md).

A fork can reword, add or drop questions here without changing code. The
loader checks each enabled basket's file at boot and fails when a question
its truth table reads is missing, so a deleted question never reads as
"clear".

```yaml
version: 1                                  # logged with every verdict
bands: {clear_below: 0.2, flagged_at: 0.8}  # optional; this is the default
questions:
  - id: is_promotional                      # 1-64 of [A-Za-z0-9_.-]
    type: noul                              # noul | choice | score
    instructions: "Is `issue` advertising a product, service or website?"
    criteria:                               # optional for a noul
      "true": It promotes something unrelated to the project.
      "false": It reports a problem with the project.
  - id: kind
    type: choice                            # criteria: option -> description
    instructions: "What does `issue` mainly ask for?"
    criteria: {bug_fix: A defect fixed., question: An answer, no change.}
  - id: hostility
    type: score                             # criteria: levels, lowest first
    instructions: "How hostile is the tone of `issue.body`?"
    criteria: [Neutral or polite., Annoyed., Insulting or mocking.]
```

Write each question as one judgment a person could make at a glance, refer
to the state by its path in backticks, and describe a noul's `false` as a
concrete situation. Wrap an instruction in quotes when it contains a `?`
inside a `{...}` mapping.

These files are guardrails: weakening one weakens its check. Changes go
through review like code.
