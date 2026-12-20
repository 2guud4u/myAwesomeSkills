---
name: swarm
description: Auto-routed multi-agent swarm orchestration: hypothesis debugging, competing-plan tournaments, phased multi-milestone backlogs, parallel fan-out slices, risk-gated pipelines, or maker-checker QA on complex tasks.
---

# Swarm Orchestration

Auto-select the narrowest valid topology from observable task signals, run agent-to-agent loops autonomously to a checkable finish, and interrupt the human only on genuine multi-agent ties or Tier 2 gates.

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
| **2** | `uncertainty == approach_uncertain` with 2–3 genuinely competing approaches worth isolated patch trials | **Tournament** | [`patterns/tournament.md`](patterns/tournament.md) |
| **3** | `horizon == multi_ctx` and (`coupling == phased_dag` or $\ge 4$ dependent milestones) | **Phased Backlog** | [`patterns/phased-backlog.md`](patterns/phased-backlog.md) |
| **4** | `coupling == disjoint` and $\ge 2$ slices (read-only audit/discovery, or 2–5 contract-locked write slices) | **Fan-Out & Join** | [`patterns/fanout-join.md`](patterns/fanout-join.md) |
| **5** | `risk_tier in {cross_cutting_risk, tier2}` needing discovery, risk-gated plan, and security/review gate | **Gated Pipeline** | [`patterns/gated-pipeline.md`](patterns/gated-pipeline.md) |
| **6** | Single deliverable needing adversarial fresh-context QA (or Gate 0 cascade) | **Maker–Checker** | [`patterns/maker-checker.md`](patterns/maker-checker.md) |

**Gate 0 Cascade Rule:** On borderline single-deliverable tasks, start Single Agent; silently escalate to **Maker–Checker** (recording failure context in `local://spec.md`) if deterministic checks fail twice or context passes ~50% window.

**Auto-Pick vs. `ask` Rule:**
- **Auto-pick silently** when Gate 0 matches, when a single Gate 1–6 matches, or when 2+ Gates 1–6 match and the top topology leads by $\Delta \ge 2$ (with $S_1 \ge 6$) on [`patterns/routing-rubric.md`](patterns/routing-rubric.md). Print a 1-line routing disclosure (`Topology: <Name> — Gate <N> (<key signals>)`) and load **only** that pattern file plus [`patterns/eval-helpers.md`](patterns/eval-helpers.md).
- **Never `ask`** between Single Agent and Maker–Checker (always run the Gate 0 Cascade).
- **Call `ask` only** on a genuine multi-agent tie ($\Delta < 2$ on [`patterns/routing-rubric.md`](patterns/routing-rubric.md)) with materially different compute/architectural trade-offs (max 2 options, fail-closed default), or an upfront Tier 2 budget/blast-radius trigger ($>8$ milestones or irreversible/breaking changes).

**Done when:** you either execute via Gate 0 Single Agent or disclose the selected gate/pattern and load only that pattern file plus `patterns/eval-helpers.md` (and `patterns/routing-rubric.md` only when 2+ Gates 1–6 overlapped).

## Shared Invariants

Every pattern inherits these five rules; enforce them in the orchestrator and keep worker prompts scoped to their task.

### 1. Pointer-First Handoffs & Shared Contracts
Write specs, contracts, plans, defects, backlogs, evidence logs, and scorecards to `local://<name>.md` (or `.json`) and pass paths plus 3–5 line summaries between agents. Lock shared interfaces in `local://contracts.md` before parallel write slices; surface `blocking_ambiguities` rather than guessing; redact secrets as `<REDACTED>`.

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
