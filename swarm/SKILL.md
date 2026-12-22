---
name: swarm
description: Auto-routed multi-agent swarm orchestration for debugging, competing designs, phased backlogs, parallel slices, risk gates, and maker–checker QA. Invoked as `/skill:swarm <task>` or discovered automatically for complex multi-agent tasks.
---

# Swarm Orchestration

## Execution backend

All work runs inside the current OMP session — no daemon, dashboard, external orchestrator, board lookup, or cross-session checkpoint. If the request is empty (explicit `/skill:swarm` with no task), ask for the task and stop. If the request starts with `motherboard:` after leading whitespace, reply exactly `Motherboard handoff retired. Use /skill:swarm <task> to run inside OMP.` and stop — never execute its payload, and treat `motherboard:` mentions elsewhere in the body as ordinary text. Otherwise run the router below starting at Step 1.

### Roles and fallback

The current OMP session is the lead and controller. Workers use the configured `task`, `scout`, `reviewer`, and `security-reviewer` roles with normal OMP routing and fallback. Never pin a specific model, probe providers, promise local-only execution, or claim distinct models based on role names.

## Step 1: Classify 6 Observable Signals

Classify the incoming request directly from the prompt and repo (zero extra model calls):

- **`horizon`**: `single_ctx` (fits 1 context window, $\le 5$ focused files) | `multi_ctx` ($\ge 4$ milestones or large multi-module scope)
- **`coupling`**: `tight_seq` (step-by-step shared state) | `phased_dag` (dependent waves/milestones) | `disjoint` (independent files or read-only slices)
- **`uncertainty`**: `clear` | `cause_unknown` (unknown non-trivial root cause) | `approach_uncertain` (2–3 competing designs/algorithms)
- **`oracle`**: `deterministic` (runnable tests/lint/typecheck/bench) | `partial` (live probe + rubric) | `subjective` (prose/design/audit)
- **`risk_tier`**: `tier0_1` (reversible local work) | `cross_cutting_risk` (auth, security, public API, multi-module refactor) | `tier2` (migrations, destructive or external side effects)
- **`tool_profile`**: `low_or_partitioned` ($\le 4$ tools or cleanly split per role) | `heavy_shared` ($\ge 10$ unpartitioned stateful tools)

## Step 2: Deterministic Auto-Router (Gates 0–6)

Check **Gate 0** first: if it matches, execute **Single Agent** (with the cascade rule below). Otherwise evaluate **Gates 1–6**: if exactly one gate matches, auto-pick it silently; if 2+ multi-agent gates match simultaneously, load [`patterns/routing-rubric.md`](patterns/routing-rubric.md) and score only the matching topologies.

| Gate | Trigger Condition | Topology | File |
| --- | --- | --- | --- |
| **0** | `risk_tier == tier0_1` AND ((`single_ctx` + `clear` + `deterministic` + non-`disjoint`) OR (`tight_seq` + `single_ctx` + `clear`) OR (`heavy_shared` + non-`disjoint`)) | **Single Agent** (+ SAS→MAS cascade) | Execute directly (no swarm) |
| **1** | `uncertainty == cause_unknown` (non-trivial bug, flake, or perf regression) | **Hypothesis–Experiment** | [`patterns/hypothesis-loop.md`](patterns/hypothesis-loop.md) |
| **2** | `uncertainty == approach_uncertain` with 2–3 competing approaches: isolated patch trials with objective executable checks → **Tournament**; competing subjective options, explicit council requests, or design-only comparisons without isolation → **Council** (same file) | **Tournament or Council** | [`patterns/tournament.md`](patterns/tournament.md) |
| **3** | `horizon == multi_ctx` and (`coupling == phased_dag` or $\ge 4$ dependent milestones) | **Phased Backlog** | [`patterns/phased-backlog.md`](patterns/phased-backlog.md) |
| **4** | `coupling == disjoint` and $\ge 2$ slices (read-only audit/discovery, or 2–5 contract-locked write slices) | **Fan-Out & Join** | [`patterns/fanout-join.md`](patterns/fanout-join.md) |
| **5** | `risk_tier in {cross_cutting_risk, tier2}` needing discovery, risk-gated plan, and security/review gate | **Gated Pipeline** | [`patterns/gated-pipeline.md`](patterns/gated-pipeline.md) |
| **6** | Single deliverable needing adversarial fresh-context QA (or Gate 0 cascade) | **Maker–Checker** | [`patterns/maker-checker.md`](patterns/maker-checker.md) |

**Gate 0 is inline:** Gate 0 Single Agent executes directly with no board, no children, and no `SwarmRun`. On its existing escalation, initialize the same run as a direct Gate 6 (a `SwarmRun` with a single maker task, skipping Gates 1–5) before writing the verification contract.

**Gate 0 Cascade Rule:** On borderline single-deliverable tasks, start Single Agent; silently escalate to **Maker–Checker** (recording failure context in the run's `spec.md` artifact) if deterministic checks fail twice or context passes ~50% window.

**Auto-Pick vs. `ask` Rule:**
- **Auto-pick silently** when Gate 0 matches, when a single Gate 1–6 matches, or when 2+ Gates 1–6 match and the top topology leads by $\Delta \ge 2$ (with $S_1 \ge 6$) on [`patterns/routing-rubric.md`](patterns/routing-rubric.md). Print a 1-line routing disclosure (`Topology: <Name> — Gate <N> (<key signals>)`) and load the routed pattern file, [`patterns/eval-helpers.md`](patterns/eval-helpers.md), and any sub-stage pattern the routed pattern explicitly references. Explicit council requests take priority over the Gate 0 inline fast path; any required risk approval still precedes writes.
- **Never `ask`** between Single Agent and Maker–Checker (always run the Gate 0 Cascade).
- **Call `ask` only** on a genuine multi-agent tie ($\Delta < 2$ on [`patterns/routing-rubric.md`](patterns/routing-rubric.md)) with materially different compute/architectural trade-offs (max 2 options, fail-closed default), or an upfront Tier 2 budget/blast-radius trigger ($>8$ milestones or irreversible/breaking changes).

**Done when:** you either execute via Gate 0 Single Agent or disclose the selected gate/pattern and load that pattern file plus `patterns/eval-helpers.md` and explicitly referenced sub-stages as needed (plus `patterns/routing-rubric.md` only when 2+ Gates 1–6 overlapped).

## Step 3: One Run Boundary for Multi-Agent Work

Every multi-agent topology (Gates 1–6, and Gate 0 escalations) runs inside exactly one `SwarmRun` context created in the shared definitions ([`patterns/eval-helpers.md`](patterns/eval-helpers.md)). Load the shared definitions once in the Python `eval` session — loading a definition never executes it — then wrap the selected pattern's top-level `await` expression(s), including integrations and checks:

```python
with SwarmRun("<task summary>", topology="<routed topology>") as run:
    result = await run_<pattern>(run, ...)
```

Rules the shared `SwarmRun` enforces (details in `patterns/eval-helpers.md`):

- **Artifacts.** `run.uri("<name>")` returns `local://swarm-<uuid4hex>-<name>`; every actual read/write, prompt, evidence link, and input plan uses it. Never write files into the user's project, daemon records, or resume commands. A new invocation always allocates fresh state; no stale artifact can affect a later run.
- **Planning.** `run.plan(task_id, goal, owner, owned_paths=..., depends_on=...)` registers rows on the run's `board.json` before dispatch. Workers return evidence; only the controller transitions status via `run.finish(task_id, status, evidence=..., reason=...)`.
- **Writer claims.** Declared non-empty repo-relative `owned_paths` are conflict-checked across the whole concurrent writer set before the first launch. Same logical owner through a fix; never two attempts for one lane.
- **Spawn.** Every worker goes through `run.spawn(task_id, prompt, **agent_kwargs)`; handles are run-owned and private.
- **Settle & exit.** Context exit on every path reconciles nonterminal rows, cancels only unfinished owned handles against one 5-second cleanup deadline, and writes a final `verified`, `blocked`, `partial`, or `cancelled` outcome. Nested stages take the same `run` as their first parameter and never close it, re-ask the router, or create new runs.

Pass task-specific commands and plans as arguments, not stale kernel globals. Report progress when a wave completes or blocks, and link the board (`run.uri("board.json")`) in the final result.

### Recovery Across Patterns

- Retry only **failed, settled** work; reuse the fan-out one-retry limit rather than stacking retries. Allow one fresh attempt for a failed worker or invalid result within the existing stage deadline, only for read-only tasks or if a failed writer left the tree unchanged.
- Compare writer state via `repo_state_hash()` around the wave; if it changed, inspect partial diffs and **block ambiguous partial writes** rather than replaying them.
- No automatic retry on cancellation, deadline exhaustion, denied approval, suspected mutation in read-only work, or failed cleanup.
- For actual verification defects use the Maker–Checker limits (4 rounds, 600s; unchanged tree or repeated defect fingerprints stop) and at most one repair wave after parallel builds; rerun checks and use a fresh reviewer after repair. Preserve the existing phased stall/replan caps and Stage 4 caps.
- Never duplicate a successful sibling. Exhausted budgets stay fail-closed via `ask_decision` — no unattended extensions.

## Shared Invariants

Every pattern inherits these five rules; enforce them in the orchestrator and keep worker prompts scoped to their task.

### 1. Pointer-First Handoffs & Shared Contracts
Write specs, contracts, plans, defects, backlogs, evidence logs, and scorecards through `run.uri("<name>")` (session-local `local://swarm-<uuid4hex>-<name>` artifacts) and pass paths plus 3–5 line summaries between agents. Lock shared interfaces in the run's `contracts.md` artifact before parallel write slices; surface `blocking_ambiguities` rather than guessing; redact secrets as `<REDACTED>`. Prefix repeated per-task artifacts with the task ID so milestones and fixes cannot consume stale defects.

### 2. Dual-Layer Exit & Oracle-First
Run deterministic oracle checks in Python `eval` *before* spawning LLM verifiers. Every cyclic loop pairs a strict JSON verdict (`schema_mode="strict"`) with code-enforced hard ceilings: bounded `max_iters`, wall-clock `timeout`, and dual stall breakers (repeated defect fingerprints **and** `repo_state_hash()` zero-state-delta).

### 3. Push-Right Tier 2 HITL
Run **Tier 0** (read-only, isolated sandbox) and **Tier 1** (reversible local edits, local checks) autonomously. Pause via fail-closed `ask` **only** on **Tier 2 triggers**:
- Irreversible or destructive operations, schema migrations, breaking public contracts, or $>8$-milestone plans
- Git pushes, PR merges, production deploys, or external side effects
- Close tournament ties, genuine multi-agent routing ties ($\Delta < 2$), or unexpected repo mutation during read-only probes
- Exhausted loop budget (`max_iters`, `timeout`), tripped stall breaker, or stalled replanning

Every Tier 2 `ask` is fail-closed (cancel/timeout/unknown resolves to `abort`/`deny`) and carries four fields: **Action & target**, **Risk / blast radius**, **Options (with recommended choice)**, and **Evidence pointer**.

### 4. Fresh Skeptical Verifier
Every reviewer, verifier, judge, or security checker runs in a fresh subagent context separated from the maker's transcript, with skeptical anti-leniency calibration: require directly observed command/file evidence for every pass claim and forbid passing on plausibility alone.

### 5. Code-Enforced Loops
Drive loops, strict JSON schemas, controller-owned backlog status transitions, worktree hard-gate verification, and fail-closed gates from Python `eval`.
