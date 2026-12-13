# Model tiers — the single mapping

Cohort names model **tiers**, never concrete model IDs, in canonical artifacts, so the
canon stays IDE-agnostic and doesn't rot when a model generation ships. This file is the
**one place** the tier → concrete-model mapping is written down. When a new model
generation lands, update the tables here; `cohort lint` fails if the agent-tier table
below drifts from the renderer code, and if the orchestration table lists a tier that no
longer appears in the orchestration canon.

Two tier vocabularies exist, for two different jobs:

## Agent model tier (the `model:` schema field)

An agent declares `model: fast | default | top`. Each renderer owns the mapping to a
concrete model; the Claude renderer's is the source of truth (`cli/cohort/adapters/claude.py`,
`_MODEL_MAP`). `cohort lint` asserts this table equals that code.

| tier | Claude model |
|---|---|
| fast | haiku |
| top | opus |

(`default` is intentionally omitted from the renderer map: with no `model:` key, the
agent inherits the conversation's model — see DESIGN decision `[Q]`.)

## Orchestration routing tier (the `/crew` protocol)

`/crew` routes each task to the cheapest capable tier. These are richer than the
3-value agent field because routing a worker and *running* the fan-out are different
jobs — the coordinator has its own floor (see [Coordinator floor](#coordinator-floor)
below). The names below are the concrete models
as of the date this file was last updated; the orchestration canon (`crew.md`,
`model-orchestration.md`, `fable-mode.md`) references them, and `cohort lint` checks each
tier here still appears there.

| tier | model | role |
|---|---|---|
| fable | Fable | coordinator; architecture-critical, cross-cutting, ambiguous, or security-sensitive work |
| opus | Opus | complex implementation needing real design judgment |
| sonnet | Sonnet | well-scoped, conventional implementation |
| haiku | Haiku | mechanical work — renames, boilerplate, config, docs |

**In-flight cap:** a coordinator keeps at most **20** agents in flight at once, across
all tiers. This is the single source for that number; `cohort lint` fails if any
orchestration-canon file restates a *different* in-flight cap. It is a coordination
discipline the coordinator maintains, not a runtime limit the system enforces (Cohort
adds no scheduler — see DESIGN decision `[S]`); the lint only keeps the canon from
saying two different numbers.

**Per-manager cap:** in the federated (three-tier) mode, each **manager** — an ephemeral
sub-coordinator the Director delegates a task-group to — coordinates at most **5** agents
per manager at a time, so a Director with four managers stays within the 20 global cap.
This is likewise the single source for that number and lint-checked for drift. The
three-tier mode requires the platform to permit nested agents
(`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=2`, or Agent Teams for the top tier) — see
[`orchestration-patterns.md`](orchestration-patterns.md).
Where nesting is unavailable, the flat single-coordinator model (global cap only) is the
fallback, and the per-manager number simply doesn't apply.

**On a model-generation change:** edit the tables here and the renderer's `_MODEL_MAP`,
then run `cohort lint` — it enumerates every canonical file whose tier names need the
same sweep, so nothing is missed. (Fully abstracting the concrete names out of the
orchestration prose — so *no* sweep is ever needed — is a larger change tracked
separately; the concrete names are kept deliberately for now.) The coordinator floor
below is not lint-checked: sweep it by hand when the Sonnet generation moves.

## Coordinator floor

Which model may **run** a fan-out — `/crew`, `/scout`, `/audit`, `/brainstorm`, and a
federated manager — is a separate question from which tier a *worker* is routed to. The
default lowest model and effort a coordinator may run on is:

- **Model:** Sonnet **5.5** (or newer)
- **Effort:** **extra-high** (`xhigh`; set with `/effort xhigh`)

Fable (preferred) and Opus coordinate at whatever effort the session runs. Sonnet
coordinates **only at extra-high effort**; Sonnet at a lower effort, or Haiku at any
effort, is below the floor — the command says so and recommends `/effort xhigh` or
`/model opus` rather than coordinating from there. The floor governs the coordinator
and its managers only; the worker routing table above is unchanged. Like the in-flight
cap, it is coordinator discipline stated in prose, not a runtime gate (DESIGN `[S]`).
