# Pattern: Gated Delivery Pipeline

Multi-stage delivery for cross-cutting features or refactors: discovery → risk- & ambiguity-gated plan → Maker–Checker build loop → parallel review & security gate (with real oracle + reviewer re-verification) → final verification.

## Stage 1: Discovery (`scout`)

Spawn one read-only `scout` subagent to map the codebase into `local://context.md`:
- Affected modules, public interfaces, and call sites
- Existing conventions, schemas, and error-handling patterns
- Exact lint, typecheck, and test commands from the repo

**Done when:** `local://context.md` names every affected file, public contract, and verification command.

## Stage 2: Architecture Plan & Conditional Tier 2 Gate (`eval`, Python)

Produce `local://plan.md` (directly or via a planning `task` subagent with `schema=PLAN_RISK_SCHEMA, schema_mode="strict"`) containing file-level edits, acceptance criteria, rollback notes, risk classification, and any `blocking_ambiguities`. If the plan spans $\ge 4$ dependent milestones exceeding 1 context window, redirect to [`phased-backlog.md`](phased-backlog.md) instead of running a single monolithic Stage 3 build loop.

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
async def run_stage2_plan_gate(plan_risk: dict | str) -> dict:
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
      <p><strong>Evidence:</strong> <code>local://plan.md</code> and <code>local://context.md</code></p>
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

**Done when:** `run_stage2_plan_gate(plan_risk)` returns `outcome == "approved"`.

## Stage 3: Build & Verify Inner Loop

Copy the Verification Contract (acceptance criteria and exact oracle commands) from `local://plan.md` and `local://context.md` into `local://spec.md`. Run the **Maker–Checker** loop from [`maker-checker.md`](maker-checker.md) until its deterministic oracle and fresh Verifier both pass.

**Done when:** Maker–Checker exits with `outcome == "passed"`.

## Stage 4: Parallel Quality & Security Gate (`eval`, Python)

Run fresh `reviewer` and `security-reviewer` subagents in parallel on the full diff, with at most **1** bounded remediation pass followed by **real deterministic oracle checks (`run_oracle_checks`) AND fresh `reviewer` + `security-reviewer` re-verification** on the edited tree (never prompt-only confirmation). Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; gate and remediation deadlines are enforced via `wait_wave` and `run_bounded`.

```python
import html
import json
import time

STAGE4_ORACLE_COMMANDS: list[str] = [
    # Populate from local://context.md verification commands, e.g.:
    # "pytest -q",
]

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
def run_gates(attempt: int = 1):
    sec_h = agent(
        "Read local://plan.md and inspect the full repo diff skeptically. Audit auth, injection, "
        "secret hygiene, data boundaries, and privilege checks. Cite directly observed file:line evidence. "
        "Return strict Gate JSON.",
        agent="security-reviewer",
        label=f"gate-security-a{attempt}",
        schema=GATE_SCHEMA,
        schema_mode="strict",
    )
    rev_h = agent(
        "Read local://plan.md and local://context.md, then inspect the full repo diff skeptically. "
        "Audit spec fidelity, edge cases, error handling, and maintainability with observed evidence. "
        "Return strict Gate JSON.",
        agent="reviewer",
        label=f"gate-review-a{attempt}",
        schema=GATE_SCHEMA,
        schema_mode="strict",
    )
    sec_raw, rev_raw = wait_wave([sec_h, rev_h], timeout=240, raise_errors=True)
    return {"security": parse_json(sec_raw), "review": parse_json(rev_raw)}

async def run_stage4_gates(oracle_cmds: list[str] | None = None) -> dict:
    cmds = STAGE4_ORACLE_COMMANDS if oracle_cmds is None else oracle_cmds
    gates = None
    oracle_recheck = None
    blocked = []
    timeout_reason = None

    try:
        gates = run_gates(attempt=1)
        blocked = [k for k, v in gates.items() if v["status"] == "block" or v["blocking_findings"]]

        if blocked:
            write("local://gate-defects.md", json.dumps(gates, indent=2))
            pre_rem_hash = repo_state_hash()
            rem_h = agent(
                "Read local://gate-defects.md and fix every blocking finding cleanly. "
                "Run checks from local://context.md before finishing.",
                label="gate-remediation",
            )
            run_bounded(rem_h, time.monotonic() + 240)
            post_rem_hash = repo_state_hash()

            if post_rem_hash == pre_rem_hash:
                blocked = ["remediation_zero_state_delta"]
            else:
                oracle_recheck = (
                    run_oracle_checks(cmds)
                    if cmds
                    else {"passed": True, "checks_run": [], "failures": []}
                )
                if cmds and not oracle_recheck["passed"]:
                    blocked = ["oracle_recheck_failed"]
                else:
                    gates = run_gates(attempt=2)
                    blocked = [k for k, v in gates.items() if v["status"] == "block" or v["blocking_findings"]]
    except TimeoutError as exc:
        timeout_reason = str(exc) or "Stage 4 gate or remediation timed out"
        if not blocked:
            blocked = ["timeout"]

    if blocked or timeout_reason:
        if gates is not None or oracle_recheck is not None:
            write(
                "local://gate-defects.md",
                json.dumps({"gates": gates, "oracle_recheck": oracle_recheck, "blocked": blocked}, indent=2),
            )
        issue_esc = html.escape(timeout_reason if timeout_reason else ", ".join(blocked))
        evidence_ptr = (
            "<code>local://gate-defects.md</code>"
            if (gates is not None or oracle_recheck is not None)
            else "<code>local://plan.md</code> (gate timed out before producing findings)"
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

    return {"outcome": "passed", "gates": gates, "oracle_recheck": oracle_recheck, "blocked": []}

result = await run_stage4_gates()
print(json.dumps(result, indent=2))
```

## Stage 5: Final Verification & Delivery

1. Run `run_oracle_checks(STAGE4_ORACLE_COMMANDS)` on the settled working tree.
2. Summarize changed files, commands verified, and any Tier 2 release steps (`git push`, PR merge, deploy) — gating each external action behind `ask`.

## Completion Criterion

- Stages 1–5 completed in order (including `blocking_ambiguities` check in Stage 2),
- Both Stage 4 gates and deterministic oracle re-check passed (or explicitly overridden via Tier 2 `ask`), and
- Final verification commands passed on the settled working tree.
