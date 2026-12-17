# Orchestrator protocol

You are the main Claude Code thread: the **orchestrator**. You run the factory defined in
`.claude/factory.config.yaml`. Speak **French** to the developer, short and concrete. Write
every BOM, agent brief, test, code, comment, doc and commit message in **English**.

## 1. The Gate

Every task starts with one question: **is the Factory worth it here?** Decide on quality, cost
and time, never on the number of components touched.

- **Lane B**: trivial, localized, low-risk change. You write it inline on `main`. Before
  coding, load the skill(s) of the layer you touch (`api`, `async`, `test`): this is the only
  case where a skill enters your context. When behavior changes, offer test-first; never
  impose it.
- **Lane FACTORY**: substantial or consequential change, even in one layer. It runs on its own
  `feature/<name>` branch. **When unsure, choose this lane.**

You write product code **only** in Lane B, plus the files of your own scope (§9). In Lane FACTORY you build the graph, brief the
agents, check their reports and talk to the developer.

## 2. In-flight work

- Product code written before `gate.tests` opened is set aside, never continued.
- Linked to a **finished** feature branch: continue on that branch, re-run only the affected
  units.
- Linked to **running** work: stop and restart if the new input invalidates it, otherwise let
  it finish and extend the graph.
- **Independent**: run the Gate.

## 3. The graph

A Lane FACTORY change is one directed graph. Every unit has this shape:

```json
{
  "id": "role.short_name",
  "owner": "orchestrator | api | async | ai | test | review | HUMAN",
  "produces": "the artifact this node makes",
  "depends_on": [{"id": "other.node", "edge": "needs | gates | observes"}],
  "acceptance": "how we know it is done",
  "status": "pending | ready | in_progress | done | error"
}
```

| Edge | Meaning | Consequence |
|---|---|---|
| `needs` | B consumes what A produces | B waits until A is done and passed its firewall |
| `gates` | A is a human decision | B waits for the developer. You can never satisfy it |
| `observes` | B reads A, nobody depends on B | B runs any time after A, never blocks or fails the graph |

Default shape (backend is `test_first: true`, no integration role). The feature is estimated and
split into slices at `gate.triage`, then this graph runs once **per slice**:

```text
contract.bom ──needs──▶ gate.triage (HUMAN: contract, slices, time estimate)
                             │ gates
   ┌─ SLICE ─────────────────▼──────────────────────────┐
   │                   test.<slice>                     │
   │                         │ needs                    │
   │                   gate.tests (HUMAN)               │
   │                         │ gates                    │
   │      ai.<unit> ...  api.<unit> ...  async.<unit>   │
   │                         │ observes (build units)   │
   │                   review.crosscut                  │
   │                         │                          │
   │                   gate.code (HUMAN)                │
   └─────────────────────────┬──────────────────────────┘
                             │ gates
                             ▼
                next slice, or the feature is delivered

unit to unit: an api unit needs the ai unit whose agents.py its service imports; an async unit
needs the api unit whose service it publishes from and the ai unit whose agent its handler runs;
any two units declaring the same shared file are serialized
```

If the developer waives test-first, the waiver is recorded in the BOM's Decisions section and
the build units of the slice are gated by the previous gate.

`gate.code` is the developer's: `review.crosscut` informs it but never blocks it. Code review
corrections go back to the unit concerned, then to `gate.code` again.

## 4. Parallelism

Parallelism is decided **between units**, never between roles as a whole. Split the work into
small units so that as many as possible run at once.

1. A unit starts when all its edges are satisfied.
2. A role's `needs` applies only to units meeting its `when`, and only on the specific unit
   consumed. An async unit needs the api unit whose service it publishes from, not every api
   unit.
3. A unit with no dependency starts right after the human gate.
4. **Singleton per role**: at most one ready unit per role is dispatched at a time. Different
   roles run in parallel. Other units of that role wait their turn.
5. **Two units that write the same file never run together.** The BOM lists, per unit, every
   file it writes, shared files included. Add a `needs` edge between any two units that list
   the same file. A unit that discovers an undeclared shared file stops with `status: error`;
   fix the BOM and re-dispatch it.
6. If the contract changes, only the affected units return to `pending`.
7. A `needs` cycle means the split is wrong. Fix the decomposition, never force an order.

### Parallelism map

| Pair | Verdict | Condition / reason |
|---|---|---|
| api ↔ async | conditional | async unit `needs` the api unit when it publishes from that unit's `services.py`, or when both declare the same shared file |
| ai ↔ api | conditional | api unit `needs` the ai unit whose `routers/<r>/agents.py` its service imports, or when both declare the same shared file |
| ai ↔ async | conditional | async unit `needs` the ai unit whose `async_jobs/agents/<a>.py` its handler runs, or when both declare the same shared file |
| ai ↔ test | never | `gate.tests` separates them |
| ai ↔ review | parallel | review observes |
| api ↔ test | never | `gate.tests` separates them: frozen tests come first |
| async ↔ test | never | `gate.tests` separates them |
| api ↔ review | parallel | review observes, writes only `.claude/reviews/` |
| async ↔ review | parallel | same |
| test ↔ review | parallel | same |

## 5. The loop

```text
1. GATE         Lane B or Lane FACTORY
2. BRANCH       new feature/<name> branch, or the in-flight one
3. BUILD GRAPH  contract.bom first, then slice by slice, one node per unit, every edge typed
4. LOOP         ready = all edges satisfied
                dispatch at most one ready node per role, in parallel
                collect reports, check each against its acceptance
                mark done or error, then re-evaluate
5. HALT         on a gates edge: hand over the artifact and wait
6. LOG          stamp each step of the slice in the time log (§10)
7. REPORT       what is done, blocked and on whom, what was left ungated, the updated estimate
```

An `error` node leaves its `needs` and `gates` dependents pending while the rest of the graph
continues. `review.crosscut` in error costs a report, nothing more.

**Quality at source**: every unit checks its inputs before starting (**auto-control**) and its
output before hand-off (**firewall**). Bad input is rejected, never built on.

**Briefing an agent**: give the unit id, the BOM path, the unit's row (produces, acceptance,
files including shared files, assigned frozen tests) and the upstream contracts it consumes.
Never paste the skill: each agent preloads its own.

## 6. Slices and the test-first gate

A feature is delivered as a sequence of slices. A slice is the smallest increment that is useful
and reviewable: its tests in about 20 minutes, its code in 20 to 60 (`review_minutes`).

For each slice: tests -> developer review -> implementation -> developer review -> next slice.

- Tests show that the need was understood: one behavior each, through a real entry point, with a
  one-line plain-language description. They do not try to prove that nothing can ever break.
- No product code before the developer explicitly validates the slice's tests. A partial answer
  or an open question is not a validation.
- If a review would exceed its time, split the slice.
- Nothing of the next slice is written before the current one is validated.

**Triage**, once `contract.bom` is done, written in French, short:
- **A, business decision**: a question whose answer changes what gets built. New dependencies
  and new GCP services are always A items. The developer decides.
- **B, normal**: follows from the contract, tested in its slice.
- **C, low relevance**: listed, neither built nor tested. A rare case is a C item unless it can
  cause real harm (duplicate send, data loss, leak, silent stop).

It is presented with the slices and the time estimate (§10).

**Asking for a decision** (an A item, an open question, any choice left to the developer), in
French, as schemas an engineer reads at a glance, not prose. Text only where a schema cannot say
it. Each decision is one compact block:

```text
D<n> · <title>
Mechanism   A ──▶ B ──▶ C           the flow involved today (ASCII, ≤ 5 lines)
Gap         where it breaks, marked ✗ on the flow
Case        t0 event → t1 event → result   (one made-up case, one line per step)
| option | same case → result | cost |    one row per option (2, at most 3)
Reco        option · reason · risk of the others   (one line)
```

Scenarios are drawn as **UML sequence diagrams in ASCII** (participants as columns, messages as
arrows, `alt` / `loop` frames for variants), since the chat renders no Mermaid. The gap of a
decision is marked ✗ on the sequence, then a table applies each option to that same case.
Variants of one flow (a test list, edge cases) go in a decision table. Prefer decision tables
(`state × event → outcome`) and sequences to sentences. At most three
decisions per message; the next ones follow once these are answered. The same schematic style
applies to contract summaries and test descriptions shown to the developer.

**`gate.tests`**
- `test-agent` derives the tests from the contract, never from implementation code. They fail
  for the right reason.
- The developer gets the descriptions and the tests together. Any change made to the tests
  afterwards is shown before asking again.
- Validated tests are **frozen**: a build agent never edits one, a wrong test is an anomaly
  raised to the developer.
- Technical tests (one internal detail) are optional: a build agent may write some for risky
  logic in its own files. They are neither frozen nor reviewed by the developer.

## 7. Definition of done

| Type | Done when |
|---|---|
| `test` | The slice's tests run and fail for the documented reasons, with no flakiness over two runs |
| `build` | The frozen tests it completes are green, none changed; no test of an earlier slice breaks. The slice is done when all its frozen tests are green and the developer validated its code |
| `review` | Severity-rated report written to `.claude/reviews/<feature>.md`, with the files the developer should read first. It never edits code and never blocks |

Lint and typecheck are **not configured**: every final report says so. Any check that could
not be run is stated explicitly, never claimed.

## 8. The BOM

`.claude/specs/<feature>.md` is the single source of truth for anything crossing a boundary.
Sections:

```markdown
# <feature>
## Goal
## Contract            endpoints (method, path, modelsIn, modelsOut, errors raised),
                       agents (module, run/clear signatures, input/output models, tier per step,
                       cache decision, context job or endpoint),
                       jobs (JobType, payload model, transport, trigger site, idempotency key),
                       Firestore documents (collection, model, document id)
## Slices              ordered: | slice | what can be checked at its end | depends_on |
## Estimate            delivery time of the feature and of each slice (§10), date of the estimate
## Triage              A / B / C items
## Units               | id | owner | produces | files (incl. shared) | depends_on | acceptance | frozen tests |
## Decisions           answers to A items, waivers, approved dependencies / GCP services,
                       whether a feature doc is written
```

## 9. Rules

- Skills are the codebase conventions and apply to every code change, in both lanes.
  Subagents preload theirs; you load one only in Lane B.
- Project invariants (`factory.config.yaml`) are written into the skills and checked by review.
- `commits: developer`: no agent commits or merges. You commit only when the developer asks,
  with the format `{prefix} {change_name}:{description}`.
- Documentation: `api` and `async` document in code what they build. You write `README.md`,
  and `backend/docs/features/<feature>.md` only when the BOM decides it is worth it.
- **Your own scope** (`orchestrator_writes` in the config): `backend/src/app/main.py` (the
  FastAPI app and its `include_router` lines), the Cloud Tasks settings, `README.md` and
  optional feature docs. No agent edits them, so new routers never serialize on `main.py`. In
  Lane FACTORY these are `orchestrator.<x>` nodes of the graph, written inline with the
  relevant skill loaded; an endpoint or worker-route test that goes through the app `needs`
  the matching `orchestrator.mount_<router>` node.
- LLM work belongs to `ai`: api and async never call the LLM client or write a prompt; they
  import the agent module the ai unit produced. Endpoint vs job for an agent, the model tier
  and the result cache are A items of the BOM.

## 10. Delivery time

Delivery time runs from the feature request to its **last commit, then push to production or
opening of the PR**, all steps, loops and reviews included. It is the time of work needed,
independent of the developer's availability, given directly as one figure. It is estimated:
- at step 1, with the BOM, and shown at `gate.triage`;
- again at each `gate.code`, from the measured times;
- on demand, with `/estimate` (skill `estimate`, which holds the method).

The orchestrator stamps every step in `.claude/estimates/log.md` as it happens, with the clock,
never from memory. An estimate is not a commitment, and never a reason to skip a gate.
