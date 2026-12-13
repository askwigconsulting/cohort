---
name: crew
kind: command
scope: global
description: Cross-vendor build — a coordinator routes work to the cheapest capable model from any vendor; Claude subagents write, external engines propose gated patches
targets:
- claude
invocation: crew
args:
- name: task
  required: false
  description: The development task to build (a feature, a refactor, a set of fixes); defaults to the task under discussion
dry_run: true
---
The standard development protocol, widened across vendors: the **coordinating session
researches, plans, and signs off; tiered subagents implement**. `/crew` wraps the existing
loops — it uses `/breakdown`'s decomposition discipline for phase 2 and `/build`'s
implement–test–verify–commit discipline inside each worker — and adds the model-routing
and signoff layer on top, routing each task to the cheapest capable model **from any
vendor** (the same token-optimization reason `/scout` reviews across vendors; `/crew` is
the build sibling of `/scout`). It is human-invoked; the human gates (commit review, PR
review) are unchanged.

## The line: external engines never touch the main tree

This is the invariant, not a preference:

- **Claude subagents write directly.** A Claude worker is inside the trust boundary; it
  edits files in a disjoint footprint (or its own worktree) and the coordinator verifies
  the diff. Route by tier: **fable** architecture-critical, **opus** complex, **sonnet**
  well-scoped, **haiku** mechanical.
- **External engines (Grok, ChatGPT) never touch the main working tree.** They reach the
  code only inside an isolated, throwaway worktree, two ways:
  - **OS-sandboxed CLI doer (preferred when the CLI is installed)** — the engine's own
    agentic CLI edits a fresh worktree directly, with real file access, every write
    OS/kernel-confined there: `cohort engine work gpt` runs Codex under its own
    `workspace-write` sandbox;
    `cohort engine work grok` runs xAI's Grok Build under a Cohort-imposed **bubblewrap**
    jail — it ships a sandbox of its own, but a vendor confining itself is the vendor's
    claim, not Cohort's guarantee. An engine with no available sandbox is refused —
    never run unconfined.
  - **Gated patch proposal (API fallback)** — `cohort engine propose <engine> [--agentic]`
    has the engine return (or explore-then-return) a candidate diff that Cohort — never the
    engine — parses and applies in a worktree behind the egress/secret/footprint gates. This
    is the API-direct path used when the local CLI isn't present; with grok-cli + bwrap
    installed, `engine propose/review/consult grok` **prefer the sandboxed CLI automatically**
    (local file access), and fall back to this API path with a printed note otherwise.
  Either way the coordinator verifies the diff and integrates, and it still passes the
  unchanged human PR review.

That is the difference between "let an external model do the work" being useful and being
an RCE: it writes only where a bad run is thrown away — never your working tree, which
changes only when Claude integrates a reviewed diff.

## 0. Coordinator model

Research, decomposition, routing, and signoff are the highest-judgment steps, so `/crew`
runs only on a **coordinator-tier** model — **Fable (preferred), Opus, or Sonnet 5.5 (or
newer) at extra-high effort**. All three are first-class coordinators. Sonnet at extra-high
effort is the **coordinator floor**: the default lowest model *and* effort `/crew` runs on.
Pick by which model is running the session:

- **On Fable** — the ideal coordinator. Proceed.
- **On Opus** — a full coordinator in its own right, not a degraded fallback. Coordinate
  directly, operating in **Fable mode** (the five-gate discipline in the `fable-mode`
  memory), delegating across **opus / sonnet / haiku**. Handle fable-tier work yourself,
  routed to opus — but do **not** silently absorb a task you judge **genuinely better
  suited to Fable** (a real quality gap Opus can't close, not merely nominal fable-tier
  work). **Raise it to the user** with three choices: (a) task that piece to Fable now,
  (b) document and save it as future work, or (c) skip it. The user decides; the cap, the
  signoff, and the isolation rule are unchanged.
- **On Sonnet 5.5 (or newer) at extra-high effort** — the floor, and a full coordinator at
  it. Coordinate directly, operating in **Fable mode**. Route fable-tier work to a fable or
  opus *worker* rather than doing it yourself; the plan and the signoff stay with you, and
  the `/consult-gpt` cross-examination §2 requires for any fable-tier plan is not optional.
  If you judge the decomposition, a routing call, or a signoff **genuinely beyond what you
  can coordinate with confidence**, raise it to the user with the same three choices: (a)
  hand that piece to a Fable or Opus session now, (b) document and save it as future work,
  or (c) skip it. Never absorb it quietly.
- **On Sonnet below extra-high effort, or on Haiku — do not run `/crew`.** Decomposition,
  routing, and adversarial signoff are exactly the judgments a lower tier or a lower effort
  gets wrong, so **the pattern never repeats below the coordinator floor.** Say so and
  recommend `/effort xhigh` (on Sonnet) or `/model opus` (or `fable`) before running the
  protocol; if the user prefers to stay put, do the work inline rather than coordinating a
  fan-out from below the floor.

Whichever model coordinates never delegates the plan or the signoff to a subagent.

## 1. Research — coordinator only

Before any decomposition, the coordinator builds its own picture:

- Read the relevant code, tests, and docs directly (or via read-only Explore agents
  for breadth). Understand the current behavior, the constraints, and the blast radius.
- Surface what is ambiguous. Resolve ambiguity with the user *now* — a wrong
  assumption fanned out to ten agents is ten times the waste.
- State the goal back in one paragraph and get confirmation if the task was vague.

## 2. Plan — decompose into routable tasks

Break the work into tasks the way `/breakdown` does, with two extra fields per task:

- **Acceptance criteria** — observable outcomes the signoff step will verify.
- **File footprint** — which files the task touches. Tasks with overlapping
  footprints must be sequenced or given worktree isolation; only tasks with
  **disjoint footprints run in parallel**.

Order tasks by dependency. **If the plan contains any fable-tier task**, cross-examine
the plan with `/consult-gpt` before presenting it — ChatGPT's job is to find the flaw,
not to bless the plan; fold anything that survives your own verification back in. If
the consult is unavailable, follow `/consult-gpt`'s unavailability rules: setup
missing → proceed single-model and note the skip; flagship model unavailable (limits,
errors) → ask the user whether to wait or have Fable proceed single-model. Present the plan (tasks, tiers,
parallelism, and the consult's outcome) to the user before fanning out.

## 3. Route — assign each task a model tier and vendor

Assign the cheapest tier that can do the task well; escalate on doubt:

| Tier | Route here |
|---|---|
| **fable** | Architecture-critical, cross-cutting, ambiguous, or security-sensitive work; anything where a subtle mistake is expensive |
| **opus** | Complex implementation needing real design judgment within a defined scope |
| **sonnet** | Well-scoped, conventional implementation with clear acceptance criteria |
| **haiku** | Mechanical work — renames, boilerplate, config, doc updates, simple test scaffolding |

Route across vendors too. Prefer Claude tiers for most work; reach for an external
engine (Grok, ChatGPT) where it genuinely adds approach diversity or fits the task —
but only ever as the gated `patch_proposal` of "The line" above, a candidate diff Cohort
applies through the egress/secret/footprint gates, never a direct writer, and remembering
an untrusted external diff costs more to *verify* than a Claude worker's.

Each worker prompt must carry: the task, its acceptance criteria, its file footprint
(and an instruction not to write outside it), the relevant context gathered in
research, `/build`'s discipline (test-first, run the suite, no dead code), and — for
every non-fable Claude worker — the **Fable-mode five gates** (scope before work, evidence
before reasoning, reason adversarially, verify before declaring done, calibrate and
report), stated in the prompt verbatim: a subagent does not inherit the `fable-mode`
memory automatically. That first gate carries the **kickback rule**: a worker that
judges the task genuinely beyond its tier returns it — with a specific reason — instead
of shipping an uncertain attempt. Routing is the coordinator's call from above; the
kickback is the worker's check from below, so a mismatch is caught before the attempt,
not only at signoff.

## 4. Fan out — coordinator keeps ≤20 agents in flight

Launch independent tasks concurrently, dependent tasks in dependency order. The
**coordinator keeps no more than 20 agents in flight at once, across all tiers**
— queue the rest. This is a coordination discipline the coordinator maintains,
not a runtime limit the system enforces.

**Federated (three-tier) fan-out, when the work is large.** For roughly 20+ cleanly
separable task-groups on disjoint subtrees, the Director may delegate each group to an
ephemeral **manager** — a coordinator-tier (at or above the coordinator floor) sub-session that runs this same
protocol over its group and returns a result. Each manager coordinates **at most 5 agents
per manager at a time**; the Director keeps the total (managers + their live agents) within
the 20 global cap. Managers verify their own group's acceptance criteria; the Director
re-verifies each manager's group contract and **every** foreign-engine diff (that scrutiny
is never delegated). This is a runtime recursion of the coordinator→worker pattern — no
declared graph, no persisted status, no scheduler (that would be the rejected design; see
DESIGN `[S]`). It requires the platform to permit nested agents
(`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=2`, or Agent Teams for the top tier); where nesting
is unavailable, stay flat and queue. See `docs/orchestration-patterns.md`.

**Concurrent writers require per-task git worktrees** — a shared `.git/index.lock`
is not isolated by disjoint file footprints. The coordinator:

1. Creates a branch and ephemeral worktree for each parallel-writer task (e.g.,
   `git worktree add --detach <tmpdir>/task-N <branch-name>`). An external engine's
   `patch_proposal` runs in its own isolated worktree the same way.
2. **Forbids worker commits in the coordinator's shared checkout.** Each worker
   receives a worktree-rooted path and commits to that worktree's detached HEAD.
3. After signoff, integrates: merges or cherry-picks the committed branch back
   to the coordinator's branch, **serially** (one per task), then deletes the
   worktree.
4. Runs the full suite after each integration to catch cross-task conflicts.

If a worker stalls or dies, its worktree remains; the task returns to the queue.
When in doubt (small changes, no write concurrency), serialize rather than create
worktrees. If a fable-tier launch fails mid-run for credit or availability
reasons, **ask the user** whether to wait for Fable or authorize an Opus reroute;
do not silently reroute to opus (mirror the `/consult-gpt` unavailability consent
flow).

## 5. Signoff — the coordinator verifies, never rubber-stamps

Every worker's output — Claude subagent or external patch — is a
**claim, not a completion**. For every task the coordinator:

1. Reads the diff itself.
2. Verifies each acceptance criterion against the actual code and test results —
   re-running tests rather than trusting a worker's "tests pass" report. Capture
   real exit codes (a piped `pytest | tail` reports tail's status, not pytest's).
3. On failure: return the task **once** to the same worker with the concrete
   failing criteria; if it fails again, escalate one tier and retry; if it fails
   at fable tier, stop and report to the user. A worker **kickback** (it returned
   the task as beyond its tier rather than attempting it) skips the retry and
   escalates a tier immediately — the worker already judged a same-tier redo
   futile; a kickback that reaches fable tier under an Opus or Sonnet coordinator raises the
   Fable-suited decision to the user (per §0).
4. For **fable-tier** tasks — and for any external engine's patch, whose foreign
   authorship earns *extra* adversarial scrutiny — additionally gets an independent
   ChatGPT opinion on the diff via `/consult-gpt` (advisory — its findings are claims
   to verify, never a
   veto or an approval); if the consult is unavailable, apply `/consult-gpt`'s
   unavailability rules (setup missing → skip with a note; model unavailable → ask
   the user: wait, or Fable proceeds single-model).
5. Marks the task complete only after criteria pass.

After all tasks land, the coordinator runs the **full test suite and build** as an
integration check — per-task green does not compose automatically. Report completion
to the user with per-task outcomes; anything skipped or failing is reported plainly,
never presented as done.

## 6. Close the loop

End by offering `cohort snapshot` (capture the decomposition, routing choices, and
outcomes into project context) and `/rate` on the routing — did the tier
assignments hold up? That signal tunes future routing.
