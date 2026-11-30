---
name: estimate
description: "Estimate the delivery time of a LeadOps feature, from the request to the last commit and the push to production or opening of the PR, with every step, correction loop and developer review included. Use at step 1 of a Lane FACTORY feature, after each slice, or when the developer runs /estimate or asks how long a feature will take."
argument-hint: "[feature]"
---

# Delivery time estimate

Read-only on the code: estimating writes no product code and launches no agent. Answer in French.

Arguments: `$ARGUMENTS`. No feature given: the feature of the current branch. No BOM yet: estimate
from the request, with a provisional list of slices, and say so.

## What is counted

From the feature request to its **last commit, then push to production or opening of the PR**.

| Phase | Steps |
|---|---|
| Framing | reading the request, contract, triage, questions and answers |
| Each slice | tests written; tests reviewed; test corrections; implementation; cross-cutting review; code reviewed; code corrections and new review |
| Delivery | final run, commit, push or PR, deployment configuration when the BOM lists some |

## Method

1. Read the BOM (slices, units, edges, status) and `.claude/estimates/log.md`.
2. For each remaining step, take its time in minutes: the median of this log when it holds at
   least 3 measures of that step, otherwise the default below.
3. Agent time of a slice is its **critical path**, not the sum: units that can run in parallel
   count once, a role takes one unit at a time, a `needs` edge serializes.
4. Loops: one test correction and one code correction per slice.
5. Time needed = agent time + developer review time, over the remaining steps. The developer's
   availability and the waiting between two steps are **not** part of it.

### Defaults (minutes)

| Step | Who | Time |
|---|---|---|
| Contract and triage of the feature | agents | 30 |
| Triage answers | developer | 30 |
| Tests of a slice | agents | 10 |
| Tests review | developer | 20 |
| Test corrections, then review | agents + developer | 10 + 10 |
| One build unit | agents | 5 |
| Cross-cutting review | agents | 10 |
| Code review | developer | 40 |
| Code corrections, then review | agents + developer | 10 + 20 |
| Commit, push or PR | agents + developer | 10 + 10 |

## Output

Exactly this, and nothing else (no date, no range, no table, no method):

```text
Temps nécessaire pour livrer <feature> : environ <X> h
(agents : <A> h, tes revues : <B> h)
```

Round to the half hour, so that the two parts add up to the total. The detail is given only if
the developer asks for it.

At `gate.triage` and `gate.code`, add the same two lines, dated, to the BOM's Estimate section;
never change an earlier one. On demand, only answer.

## Time log

`.claude/estimates/log.md`, one line per step, appended by the orchestrator when the step ends:

`| feature | slice | step | who | start | end | minutes | loop |`

- Times come from `date -Is`; `who` is `agents` or `developer`; `loop` is 0 for the first pass.
- Developer steps: start when the artifact is presented, end when the developer answers. This is
  **waiting plus reading**. Reading time alone is known only if the developer states it: write
  it in `minutes`, otherwise write `?` and do not use the line to calibrate reading.
- A step whose start was not recorded is written with `?`, never invented.
