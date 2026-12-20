# Pattern: Maker–Checker

Autonomous Executor ↔ deterministic oracle + fresh skeptical Verifier refinement loop until the deliverable passes strict verification or hits a hard ceiling.

## Artifacts & Roles

- `local://spec.md` — pre-build **Verification Contract**: requirements, scope, acceptance criteria, and exact deterministic oracle commands (written before round 1).
- `local://defects.md` — latest blocking defects from deterministic oracle checks or the Verifier (overwritten on each failed round).
- **Executor** (`task`): implements or fixes against `local://spec.md` and, from round 2 onward, `local://defects.md`.
- **Deterministic Oracle** (controller `run_oracle_checks`): executes `ORACLE_COMMANDS` in `eval` *before* spawning an LLM Verifier; failing checks short-circuit back to Executor with zero wasted Verifier calls.
- **Verifier** (`reviewer` for code/tests; `task` only if verification requires running a scratch harness): fresh context every round, skeptically audits repo state against `local://spec.md`, verifies directly observed evidence, and returns `VERDICT_SCHEMA`.

## Procedure

1. Write `local://spec.md` with a pre-build **Verification Contract** (checkable acceptance criteria + exact oracle commands) and populate `ORACLE_COMMANDS`.
2. Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session, then run the controller below (wall-clock budgeting is enforced per subagent via `run_bounded`).
3. Report the final passing `checks_run` and modified files — or follow the user's Tier 2 `ask` decision if escalated.

## Controller (`eval`, Python)

```python
import hashlib
import html
import json
import time

MAX_ITERS = 4
MAX_SECONDS = 600
ORACLE_COMMANDS: list[str] = [
    # Populate from local://spec.md Verification Contract, e.g.:
    # "pytest -q",
    # "ruff check .",
]

VERDICT_SCHEMA = {
    "type": "object",
    "required": ["status", "summary", "checks_run", "blocking_defects", "escalation_reason"],
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["pass", "fail", "needs_human"]},
        "summary": {"type": "string"},
        "checks_run": {"type": "array", "items": {"type": "string"}},
        "blocking_defects": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "location", "issue", "fix_hint"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "location": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix_hint": {"type": "string"},
                },
            },
        },
        "escalation_reason": {"type": "string"},
    },
}

def defect_fingerprint(defects: list[dict]) -> str:
    canonical = sorted(
        (d["location"].strip(), d["issue"].strip().lower()) for d in defects
    )
    return hashlib.sha256(json.dumps(canonical).encode()).hexdigest()

# Assumes parse_json, run_bounded, repo_state_hash, run_oracle_checks, and ask_decision
# from eval-helpers.md are loaded.
async def run_maker_checker(
    oracle_cmds: list[str] | None = None,
    max_iters: int = MAX_ITERS,
    max_seconds: int = MAX_SECONDS,
    start_round: int = 1,
    defects_written: bool | None = None,
):
    cmds = ORACLE_COMMANDS if oracle_cmds is None else oracle_cmds
    deadline = time.monotonic() + max_seconds
    seen_fps: set[str] = set()
    has_defects = (start_round > 1) if defects_written is None else defects_written
    last_round = start_round - 1
    last_verdict = None
    stop_reason = "max_iters_exhausted"

    for r in range(start_round, start_round + max_iters):
        last_round = r
        prev_state_hash = repo_state_hash()
        exec_prompt = (
            f"Round {r}: Read local://spec.md"
            + (" and fix every item in local://defects.md." if has_defects else " and implement the deliverable.")
            + " Run targeted local checks before finishing, then return a concise change summary."
        )
        try:
            exec_h = agent(exec_prompt, label=f"maker-r{r}")
            run_bounded(exec_h, deadline)
        except TimeoutError:
            stop_reason = "wall_clock_timeout"
            break

        state_hash = repo_state_hash()
        if state_hash == prev_state_hash:
            stop_reason = "zero_state_delta"
            break

        oracle = run_oracle_checks(cmds) if cmds else {"passed": True, "checks_run": [], "failures": []}
        if cmds and not oracle["passed"]:
            defects = [
                {
                    "id": f"oracle-r{r}-{idx}",
                    "location": fail["command"],
                    "issue": f"Exit {fail['exit_code']}: {fail['output'][-400:].strip() or 'command failed'}",
                    "fix_hint": f"Resolve the failure so `{fail['command']}` exits 0.",
                }
                for idx, fail in enumerate(oracle["failures"], 1)
            ]
            last_verdict = {
                "status": "fail",
                "summary": f"Deterministic oracle failed ({len(defects)} check(s)); skipped LLM reviewer.",
                "checks_run": oracle["checks_run"],
                "blocking_defects": defects,
                "escalation_reason": "",
            }
            fp = defect_fingerprint(defects)
            write("local://defects.md", json.dumps(defects, indent=2))
            has_defects = True
            if fp in seen_fps:
                stop_reason = "stall_repeat_defects"
                break
            seen_fps.add(fp)
            continue

        oracle_note = (
            f"Controller deterministic oracle already passed: {oracle['checks_run']}. "
            if oracle["checks_run"]
            else ""
        )
        ver_prompt = (
            f"Round {r}: Read local://spec.md's Verification Contract. {oracle_note}"
            "Grade skeptically (anti-leniency): inspect the current repo diff and files, run any remaining "
            "verification commands in local://spec.md, and require directly observed command or file evidence "
            "for every pass claim. Never pass on plausibility, partial coverage, or unverified claims. "
            "Set status='pass' only when every criterion passes, checks_run is non-empty, and blocking_defects is empty. "
            "Set status='needs_human' if a Tier 2 decision is required. Return strict Verdict JSON."
        )
        try:
            ver_h = agent(
                ver_prompt,
                agent="reviewer",
                label=f"checker-r{r}",
                schema=VERDICT_SCHEMA,
                schema_mode="strict",
            )
            verdict = parse_json(run_bounded(ver_h, deadline))
        except TimeoutError:
            stop_reason = "wall_clock_timeout"
            break

        last_verdict = verdict
        if verdict["status"] == "pass" and not verdict["blocking_defects"] and verdict["checks_run"]:
            return {"outcome": "passed", "round": r, "verdict": verdict}

        if verdict["status"] == "needs_human":
            stop_reason = f"verifier_escalation: {verdict['escalation_reason']}"
            break

        defects = list(verdict["blocking_defects"])
        if not defects:
            fallback_issue = (
                "No verification checks executed"
                if verdict["status"] == "pass" and not verdict["checks_run"]
                else (verdict["summary"].strip() or "Verifier failed without listing blocking defects")
            )
            defects = [{
                "id": f"fallback-r{r}",
                "location": "local://spec.md",
                "issue": fallback_issue,
                "fix_hint": "Run every verification command in local://spec.md and resolve the failure.",
            }]

        fp = defect_fingerprint(defects)
        write("local://defects.md", json.dumps(defects, indent=2))
        has_defects = True
        if fp in seen_fps:
            stop_reason = "stall_repeat_defects"
            break
        seen_fps.add(fp)

    # Tier 2 fail-closed gate on unresolved exit
    summary = html.escape(last_verdict["summary"] if last_verdict else "No verifier verdict recorded.")
    reason_esc = html.escape(stop_reason)
    risk_msg = (
        "Deliverable still has unresolved blocking defects."
        if has_defects
        else "Loop halted before verifier defects were recorded; working tree may be incomplete."
    )
    evidence_ptr = (
        "<code>local://defects.md</code> and <code>local://spec.md</code>"
        if has_defects
        else "<code>local://spec.md</code> (no defects file recorded yet)"
    )
    form_html = f"""<form>
      <p><strong>Action:</strong> Resolve halted Maker–Checker loop (<code>{reason_esc}</code>)</p>
      <p><strong>Risk:</strong> {risk_msg}</p>
      <p><strong>Evidence:</strong> {evidence_ptr}</p>
      <p><strong>Summary:</strong> {summary}</p>
      <fieldset>
        <legend>How should the swarm proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Abort and leave current state for manual review (recommended)</label>
        <label><input type="radio" name="decision" value="extend"> Run 2 additional rounds with fresh budget</label>
        <label><input type="radio" name="decision" value="accept_partial"> Accept partial progress and stop</label>
      </fieldset>
    </form>"""
    decision = await ask_decision(form_html, {"abort", "extend", "accept_partial"}, default="abort")
    if decision == "extend":
        return await run_maker_checker(
            oracle_cmds=cmds,
            max_iters=2,
            max_seconds=max_seconds,
            start_round=last_round + 1,
            defects_written=has_defects,
        )
    return {"outcome": decision, "stop_reason": stop_reason, "round": last_round, "verdict": last_verdict}

# Prerequisite: write("local://spec.md", ...) with Verification Contract first.
result = await run_maker_checker()
print(json.dumps(result, indent=2))
```

## Completion Criterion

- Deterministic oracle commands pass in `eval` AND fresh Verifier returns `status == "pass"` with `blocking_defects == []` and non-empty `checks_run`, **or**
- The human explicitly resolves the Tier 2 `ask` gate (`abort` / `accept_partial`).
