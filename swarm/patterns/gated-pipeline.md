# Pattern: Gated Delivery Pipeline

Multi-stage delivery for cross-cutting features or refactors: discovery → risk- & ambiguity-gated plan → build (fan-out / maker–checker / phased backlog) → parallel review & security gate (with real oracle + reviewer re-verification) → final verification.

All stages run inside **one** `SwarmRun` (see `SKILL.md` Step 3). Load [`eval-helpers.md`](eval-helpers.md) once; every worker goes through `run.spawn` and every artifact through `run.uri`. No child gate or a passed individual milestone marks the whole run complete — only the Stage 5 final checks do. An explicit `override` is always reported as an override, never as a clean pass.

## Stage 1: Discovery (`scout`, tracked)

Register a tracked discovery row and spawn one read-only `scout` subagent through the run to map the codebase into the run's `context.md` artifact:
- Affected modules, public interfaces, and call sites
- Existing conventions, schemas, and error-handling patterns
- Exact lint, typecheck, and test commands from the repo

```python
async def run_stage1_discovery(run, timeout: int = 300) -> dict:
    """Tracked read-only discovery. The scout returns findings in its result;
    the controller stores them at the assigned artifact."""
    import time
    run.plan("discovery", "Map codebase for gated delivery", "scout",
             owned_paths=(), depends_on=())
    run.finish("discovery", "in_progress", reason="")
    deadline = time.monotonic() + timeout
    prompt = (
        f"Swarm run {run.run_id} discovery: map the codebase for this delivery. "
        "Inspect ONLY; do not edit repo files, do not delegate. Report affected "
        "modules, public interfaces, call sites, conventions, and the exact lint/"
        "typecheck/test commands. Return your findings as markdown text."
    )
    h = run.spawn("discovery", prompt, agent="scout")
    try:
        text = run_bounded(h, deadline)
    except TimeoutError:
        run.finish("discovery", "blocked", reason="discovery_timeout")
        return {"outcome": "blocked", "reason": "discovery_timeout"}
    except Exception as exc:
        run.finish("discovery", "blocked", reason=f"discovery_failed: {exc}")
        return {"outcome": "blocked", "reason": "discovery_failed"}
    write(run.uri("context.md"), str(text))
    run.finish("discovery", "verified", evidence=[run.uri("context.md")], reason="")
    return {"outcome": "ok", "context": run.uri("context.md")}
```

**Done when:** the `discovery` row is `verified` and the run's `context.md` names every affected file, public contract, and verification command.

## Stage 2: Architecture Plan & Conditional Tier 2 Gate

Produce the run's `plan.md` (directly or via a planning `task` subagent tracked on the board with `schema=PLAN_RISK_SCHEMA, schema_mode="strict"`) containing file-level edits, acceptance criteria, rollback notes, risk classification, and any `blocking_ambiguities`. If the plan spans $\ge 4$ dependent milestones exceeding 1 context window, redirect to [`phased-backlog.md`](phased-backlog.md) **within the same run** instead of running a single monolithic Stage 3 build loop.

### Stage 2 gate (definitions, `eval` Python)

```python
import html
import json

PLAN_RISK_SCHEMA = {
    "type": "object",
    "required": ["tier", "breaking_changes", "migration_required", "blocking_ambiguities", "summary"],
    "additionalProperties": False,
    "properties": {
        "tier": {"type": "integer", "enum": [0, 1, 2]},
        "breaking_changes": {"type": "array", "items": {"type": "string"}},
        "migration_required": {"type": "boolean"},
        "blocking_ambiguities": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

# Assumes parse_json and ask_decision from eval-helpers.md are loaded.
async def run_stage2_plan_gate(run, plan_risk: dict | str) -> dict:
    """Gate BEFORE any edit. Blocked plans never reach Stage 3."""
    plan_risk = parse_json(plan_risk)
    triggers: list[str] = []
    if int(plan_risk["tier"]) >= 2:
        triggers.append("tier2_risk")
    if plan_risk.get("breaking_changes"):
        triggers.append("breaking_changes")
    if plan_risk.get("migration_required"):
        triggers.append("migration_required")
    if plan_risk.get("blocking_ambiguities"):
        triggers.append("blocking_ambiguities")

    if not triggers:
        return {"outcome": "approved", "escalated": False, "triggers": []}

    trigger_esc = html.escape(", ".join(triggers))
    summary_esc = html.escape(plan_risk.get("summary", ""))
    ambig_items = "".join(
        f"<li>{html.escape(a)}</li>" for a in plan_risk.get("blocking_ambiguities", [])
    )
    ambig_html = f"<p><strong>Blocking ambiguities:</strong></p><ul>{ambig_items}</ul>" if ambig_items else ""
    form_html = f"""<form>
      <p><strong>Action:</strong> Approve Stage 2 architecture plan before implementation (<code>{trigger_esc}</code>)</p>
      <p><strong>Risk:</strong> Proceeding without sign-off risks breaking public contracts, unapproved migrations, or building on unresolved specification ambiguities.</p>
      <p><strong>Summary:</strong> {summary_esc}</p>
      {ambig_html}
      <p><strong>Evidence:</strong> <code>{run.uri('plan.md')}</code> and <code>{run.uri('context.md')}</code></p>
      <fieldset>
        <legend>How should Stage 2 proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Abort delivery until risks/ambiguities are resolved (recommended)</label>
        <label><input type="radio" name="decision" value="revise"> Revise plan after clarifying requirements</label>
        <label><input type="radio" name="decision" value="approve"> Approve plan and proceed to Stage 3 build</label>
      </fieldset>
    </form>"""
    decision = await ask_decision(form_html, {"abort", "revise", "approve"}, default="abort")
    return {
        "outcome": "approved" if decision == "approve" else decision,
        "escalated": True,
        "triggers": triggers,
    }
```

**Done when:** `run_stage2_plan_gate(run, plan_risk)` returns `outcome == "approved"`.

## Stage 3: Build & Verify (route by shape, same run, same verification contract)

Copy the Verification Contract (acceptance criteria and exact oracle commands) from the run's `plan.md` and `context.md` into the run's `spec.md` artifact. Then route:

- **2–5 independent write lanes with a locked contract:** [`fanout-join.md`](fanout-join.md) `run_fanout` + `integrate_join` in this same run; verify the integrated result with `verify_delivery` from [`maker-checker.md`](maker-checker.md).
- **One coupled deliverable:** [`maker-checker.md`](maker-checker.md) `run_maker_checker(run, task_id, ...)` until its deterministic oracle and fresh Verifier both pass.
- **4+ dependent milestones beyond one context:** [`phased-backlog.md`](phased-backlog.md) `run_phased_backlog(run, ...)`; its rows are board rows in this run.

**Done when:** the chosen builder exits passed/verified for the build task(s) in this run.

## Stage 4: Parallel Quality & Security Gate (`eval`, Python)

Run fresh `reviewer` and `security-reviewer` subagents in parallel on the full diff — both tracked as board rows with no production write claims — with at most **1** bounded remediation pass followed by **real deterministic oracle checks (`run_oracle_checks`) AND fresh `reviewer` + `security-reviewer` re-verification** on the edited tree (never prompt-only confirmation). Their verdicts aggregate into the `gates` row before it is declared verified.

### Stage 4 controller (definitions, `eval` Python)

```python
import html
import json
import time

GATE_SCHEMA = {
    "type": "object",
    "required": ["status", "summary", "blocking_findings"],
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["pass", "block"]},
        "summary": {"type": "string"},
        "blocking_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "location", "issue", "fix_hint"],
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "high", "medium"]},
                    "location": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix_hint": {"type": "string"},
                },
            },
        },
    },
}

# Assumes parse_json, run_bounded, wait_wave, repo_state_hash, run_oracle_checks,
# and ask_decision from eval-helpers.md are loaded.
def run_gates(run, attempt: int = 1, timeout: int = 240):
    """Fresh security + review gate pair on the full diff; tracked, read-only."""
    run.plan(f"gates-a{attempt}", f"Stage 4 gate attempt {attempt}", "reviewer",
             owned_paths=(), depends_on=())
    run.finish(f"gates-a{attempt}", "in_progress", reason="")
    sec_h = run.spawn(f"gates-a{attempt}",
        f"Swarm run {run.run_id}: Read {run.uri('plan.md')} and inspect the full repo "
        "diff skeptically. Audit auth, injection, secret hygiene, data boundaries, and "
        "privilege checks. Cite directly observed file:line evidence. Do not edit files. "
        "Return strict Gate JSON.",
        agent="security-reviewer", schema=GATE_SCHEMA, schema_mode="strict")
    rev_h = run.spawn(f"gates-a{attempt}",
        f"Swarm run {run.run_id}: Read {run.uri('plan.md')} and {run.uri('context.md')}, "
        "then inspect the full repo diff skeptically. Audit spec fidelity, edge cases, "
        "error handling, and maintainability with observed evidence. Do not edit files. "
        "Return strict Gate JSON.",
        agent="reviewer", schema=GATE_SCHEMA, schema_mode="strict")
    sec_raw, rev_raw = wait_wave([sec_h, rev_h], timeout=timeout, raise_errors=True)
    gates = {"security": parse_json(sec_raw), "review": parse_json(rev_raw)}
    failed = any(v["status"] == "block" or v["blocking_findings"] for v in gates.values())
    write(run.uri(f"gate-verdict-a{attempt}.json"), json.dumps(gates, indent=2))
    verdict_uri = run.uri(f"gate-verdict-a{attempt}.json")
    run.finish(f"gates-a{attempt}", "verified" if not failed else "blocked",
               evidence=[verdict_uri],
               reason="" if not failed else "gate_blocking_findings")
    return gates

async def run_stage4_gates(run, oracle_cmds: list[str], timeout: int = 240) -> dict:
    gates = None
    oracle_recheck = None
    blocked = []
    timeout_reason = None

    try:
        gates = run_gates(run, attempt=1, timeout=timeout)
        blocked = [k for k, v in gates.items() if v["status"] == "block" or v["blocking_findings"]]

        if blocked:
            write(run.uri("gate-defects.json"), json.dumps(gates, indent=2))
            pre_rem_hash = repo_state_hash()
            run.plan("gate-remediation", "Fix Stage 4 blocking findings", "task",
                     owned_paths=(), depends_on=())
            run.finish("gate-remediation", "in_progress", reason="")
            rem_h = run.spawn("gate-remediation",
                f"Swarm run {run.run_id}: Read {run.uri('gate-defects.json')} and fix every "
                "blocking finding cleanly within the planned scope. "
                f"Run checks from {run.uri('context.md')} before finishing. Do not delegate.",
                agent="task")
            run_bounded(rem_h, time.monotonic() + timeout)
            post_rem_hash = repo_state_hash()

            if post_rem_hash == pre_rem_hash:
                blocked = ["remediation_zero_state_delta"]
                run.finish("gate-remediation", "blocked", reason="zero_state_delta")
            else:
                run.finish("gate-remediation", "verified",
                           evidence=[run.uri("gate-defects.json")], reason="")
                oracle_recheck = (
                    run_oracle_checks(oracle_cmds)
                    if oracle_cmds
                    else {"passed": True, "checks_run": [], "failures": []}
                )
                if oracle_cmds and not oracle_recheck["passed"]:
                    blocked = ["oracle_recheck_failed"]
                else:
                    gates = run_gates(run, attempt=2, timeout=timeout)
                    blocked = [k for k, v in gates.items()
                               if v["status"] == "block" or v["blocking_findings"]]
    except TimeoutError as exc:
        timeout_reason = str(exc) or "Stage 4 gate or remediation timed out"
        if not blocked:
            blocked = ["timeout"]

    if blocked or timeout_reason:
        if gates is not None or oracle_recheck is not None:
            write(
                run.uri("gate-defects.json"),
                json.dumps({"gates": gates, "oracle_recheck": oracle_recheck,
                            "blocked": blocked}, indent=2),
            )
        issue_esc = html.escape(timeout_reason if timeout_reason else ", ".join(blocked))
        evidence_ptr = (
            f"<code>{run.uri('gate-defects.json')}</code>"
            if (gates is not None or oracle_recheck is not None)
            else f"<code>{run.uri('plan.md')}</code> (gate timed out before producing findings)"
        )
        form_html = f"""<form>
          <p><strong>Action:</strong> Resolve Stage 4 gate blocker: <code>{issue_esc}</code></p>
          <p><strong>Risk:</strong> Security, review, or deterministic oracle checks remain unresolved (or timed out) after 1 remediation pass.</p>
          <p><strong>Evidence:</strong> {evidence_ptr}</p>
          <fieldset>
            <legend>Choose next step</legend>
            <label><input type="radio" name="decision" value="abort" checked> Stop delivery for manual remediation (recommended)</label>
            <label><input type="radio" name="decision" value="override"> Acknowledge risk and proceed to final verification</label>
          </fieldset>
        </form>"""
        decision = await ask_decision(form_html, {"abort", "override"}, default="abort")
        if decision != "override":
            return {
                "outcome": "aborted",
                "gates": gates,
                "oracle_recheck": oracle_recheck,
                "blocked": blocked,
                "timeout": timeout_reason,
            }
        return {
            "outcome": "overridden",
            "gates": gates,
            "oracle_recheck": oracle_recheck,
            "blocked": blocked,
            "timeout": timeout_reason,
        }

    return {"outcome": "passed", "gates": gates, "oracle_recheck": oracle_recheck,
            "blocked": []}
```

## Stage 5: Final Verification & Delivery

1. Run `run_oracle_checks(STAGE4_ORACLE_COMMANDS)` on the settled working tree — the final scoped checks are mandatory; no child gate or passed milestone substitutes for them.
2. Summarize changed files, commands verified, and any Tier 2 release steps (`git push`, PR merge, deploy) — gating each external action behind `ask`. Report an `overridden` Stage 4 outcome explicitly as an override, never as a clean pass.

## Top-Level Invocation (`py`)

```py
# Prerequisite: shared eval-helpers.md, fanout-join/maker-checker definitions
# loaded. PLAN_RISK, BUILD_* arguments passed in, not kernel globals.
with SwarmRun("<task summary>", topology="gated-pipeline") as run:
    await run_stage1_discovery(run)
    gate = await run_stage2_plan_gate(run, PLAN_RISK)
    if gate["outcome"] == "approved":
        write(run.uri("spec.md"), SPEC_TEXT)
        build = await BUILD_FN(run, BUILD_ARGS)          # Stage 3 route
        if build.get("outcome") in {"passed", "ok", "completed"}:
            stage4 = await run_stage4_gates(run, ORACLE_COMMANDS)
            if stage4["outcome"] in {"passed", "overridden"}:
                final = run_oracle_checks(ORACLE_COMMANDS)
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

## Completion Criterion

- Stages 1–5 completed in order (including `blocking_ambiguities` check in Stage 2),
- Both Stage 4 gates and deterministic oracle re-check passed (or explicitly overridden via Tier 2 `ask`, reported as an override), and
- Final verification commands passed on the settled working tree.