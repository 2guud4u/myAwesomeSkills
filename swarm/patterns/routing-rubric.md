# Multi-Agent Routing Tie-Breaker Rubric

Consult this file **only** when 2+ multi-agent gates (Gates 1–6 in [`SKILL.md`](../SKILL.md)) match simultaneously. Score **only the matching topologies** from the 6 observable signals (clamp final score to `0–10`).

| Gate | Topology | +3 Strong Signal | +2 Supporting Signal | +2 Supporting Signal | Guardrail Bonus / Penalty |
| --- | --- | --- | --- | --- | --- |
| **1** | **Hypothesis–Experiment** | `uncertainty == cause_unknown` | Non-destructive repro/probe available | Flaky, perf, or multi-cause symptom | `+3` evidence spans multiple modules/logs; `-4` root cause already proven |
| **2** | **Tournament / Council** | `uncertainty == approach_uncertain` (2–3 distinct options) | Objective hard gates / rubric definable (Tournament) OR subjective options / explicit council request / no isolation (Council) | `task.isolation.enabled` (Tournament) | `+3` high-leverage/hard-to-reverse architecture choice; `-4` approach already specified. Tournament keeps `verify_candidate_patch`, hard gates, `MIN_MARGIN`, Tier 2 selection, and Phase 5 live recheck; Council is for subjective options with no automatic winner and never applies a patch |
| **3** | **Phased Backlog** | `horizon == multi_ctx` & $\ge 4$ milestones | `coupling == phased_dag` | Needs fresh-context checkpoints + replanning | `+3` high context-anxiety / one-shotting risk; `-5` fits 1 context window |
| **4** | **Fan-Out & Join** | `coupling == disjoint` & $\ge 2$ slices | Read-only discovery/audit OR disjoint write paths | Parallel wall-clock or breadth payoff | `+3` zero shared mutable state (or locked contracts); `-5` high cross-slice coupling |
| **5** | **Gated Pipeline** | `risk_tier in {cross_cutting_risk, tier2}` | Multi-file feature/refactor needing discovery + plan | Security, auth, or public-API blast radius | `+3` fits 1 delivery cycle; `-3` $\ge 4$ dependent milestones (prefer Gate 3) |
| **6** | **Maker–Checker** | 1 bounded deliverable needing fresh QA | `oracle in {deterministic, partial}` | Escalated from Gate 0 cascade | `+3` high self-eval risk (UI or complex logic); `-3` $\ge 3$ disjoint slices |

## Decision Rule

Let $S_1 \ge S_2$ be the top two scores among matching gates and $\Delta = S_1 - S_2$:
- **$\Delta \ge 2$ (and $S_1 \ge 6$):** Auto-pick the top topology silently with a 1-line routing disclosure.
- **$\Delta < 2$ (or $S_1 < 6$):** Call fail-closed `ask` with **at most 2 options** (recommended default first, stating compute/architectural trade-offs and defaulting to `abort` or the narrower topology on cancel/timeout).
