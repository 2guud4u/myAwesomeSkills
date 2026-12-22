# Pattern: Maker–Checker

Autonomous Executor ↔ deterministic oracle + fresh skeptical Verifier refinement loop until the deliverable passes strict verification or hits a hard ceiling.

## Artifacts & Roles (all run-scoped via `run.uri`)

- `spec.md` — pre-build **Verification Contract**: requirements, scope, acceptance criteria, and exact deterministic oracle commands (written before round 1).
- `defects.md` — latest blocking defects from deterministic oracle checks or the Verifier (overwritten on each failed round).
- **Executor** (`task`): implements or fixes against the run's `spec.md` and, from round 2 onward, `defects.md`.
- **Deterministic Oracle** (controller `run_oracle_checks`): executes only the lead-approved scoped commands in `eval` *before* spawning an LLM Verifier; failing checks short-circuit back to Executor with zero wasted Verifier calls. Never execute arbitrary commands returned by worker results.
- **Verifier** (`reviewer` for code/tests; `task` only if verification requires running a scratch harness): fresh context every round, skeptically audits repo state against `spec.md`, verifies directly observed evidence, and returns `VERDICT_SCHEMA`.

The deliverable is one board row (`task_id`) planned via `run.plan(task_id, goal, owner, owned_paths=...)`; scopes and the logical owner come from the planned task. Every worker goes through `run.spawn`; the row only reaches `verified` with actual verification evidence.

## Procedure

1. Plan the deliverable row and write the run's `spec.md` artifact with a pre-build **Verification Contract** (checkable acceptance criteria + exact oracle commands).
2. Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session, then inside `with SwarmRun(...) as run:` run the controller below (wall-clock budgeting is enforced per subagent via `run_bounded`).
3. Report the final passing `checks_run` and modified files — or follow the user's Tier 2 `ask` decision if escalated.

## Controller (definitions, `eval` Python)

```python
import hashlib
import html
import json
import time

MAX_ITERS = 4
MAX_SECONDS = 600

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

# Assumes parse_json, run_bounded, repo_state_hash, run_oracle_checks, and
# ask_decision from eval-helpers.md are loaded.
async def verify_delivery(run, task_id: str, oracle_cmds: list[str], round_no: int,
                          deadline: float, prev_state_hash: str | None = None) -> dict:
    """Verification-only half of Maker–Checker: deterministic oracle first,
    then a fresh skeptical reviewer. Reusable by fan-out to verify
    already-built work without starting another maker. Returns
    {"status": "pass"|"fail"|"escalate"|"timeout", ...}. Failing checks never
    reach the reviewer."""
    prev_state_hash = repo_state_hash() if prev_state_hash is None else prev_state_hash
    oracle = run_oracle_checks(oracle_cmds) if oracle_cmds else {
        "passed": True, "checks_run": [], "failures": []}
    if oracle_cmds and not oracle["passed"]:
        defects = [
            {
                "id": f"oracle-r{round_no}-{idx}",
                "location": fail["command"],
                "issue": f"Exit {fail['exit_code']}: {fail['output'][-400:].strip() or 'command failed'}",
                "fix_hint": f"Resolve the failure so `{fail['command']}` exits 0.",
            }
            for idx, fail in enumerate(oracle["failures"], 1)
        ]
        write(run.uri("defects.md"), json.dumps(defects, indent=2))
        return {
            "status": "fail",
            "reason": "oracle_failed",
            "defects": defects,
            "checks_run": oracle["checks_run"],
            "state_hash": repo_state_hash(),
            "prev_state_hash": prev_state_hash,
        }

    oracle_note = (
        f"Controller deterministic oracle already passed: {oracle['checks_run']}. "
        if oracle["checks_run"] else ""
    )
    ver_prompt = (
        f"Round {round_no}: Read {run.uri('spec.md')}'s Verification Contract. {oracle_note}"
        "Grade skeptically (anti-leniency): inspect the current repo diff and files, run any remaining "
        "verification commands in the spec, and require directly observed command or file evidence "
        "for every pass claim. Never pass on plausibility, partial coverage, or unverified claims. "
        "Do not edit production files. Set status='pass' only when every criterion passes, "
        "checks_run is non-empty, and blocking_defects is empty. "
        "Set status='needs_human' if a Tier 2 decision is required. Return strict Verdict JSON."
    )
    try:
        ver_h = run.spawn(task_id, ver_prompt, agent="reviewer",
                          label=f"checker-r{round_no}",
                          schema=VERDICT_SCHEMA, schema_mode="strict")
        verdict = parse_json(run_bounded(ver_h, deadline))
    except TimeoutError:
        return {"status": "timeout", "reason": "wall_clock_timeout"}
    except Exception as exc:
        return {"status": "timeout", "reason": f"verifier_error: {exc}"}

    if verdict["status"] == "pass" and not verdict["blocking_defects"] and verdict["checks_run"]:
        return {
            "status": "pass",
            "verdict": verdict,
            "checks_run": oracle["checks_run"] + verdict["checks_run"],
            "state_hash": repo_state_hash(),
            "prev_state_hash": prev_state_hash,
        }
    if verdict["status"] == "needs_human":
        return {"status": "escalate", "verdict": verdict,
                "reason": f"verifier_escalation: {verdict['escalation_reason']}"}

    defects = list(verdict["blocking_defects"])
    if not defects:
        fallback_issue = (
            "No verification checks executed"
            if verdict["status"] == "pass" and not verdict["checks_run"]
            else (verdict["summary"].strip() or "Verifier failed without listing blocking defects")
        )
        defects = [{
            "id": f"fallback-r{round_no}",
            "location": run.uri("spec.md"),
            "issue": fallback_issue,
            "fix_hint": "Run every verification command in the spec and resolve the failure.",
        }]
    write(run.uri("defects.md"), json.dumps(defects, indent=2))
    return {
        "status": "fail",
        "reason": "verifier_failed",
        "defects": defects,
        "verdict": verdict,
        "checks_run": oracle["checks_run"],
        "state_hash": repo_state_hash(),
        "prev_state_hash": prev_state_hash,
    }

# Assumes verify_delivery above and eval-helpers definitions are loaded.
async def run_maker_checker(
    run,
    task_id: str,
    *,
    oracle_cmds: list[str],
    max_iters: int = MAX_ITERS,
    max_seconds: int = MAX_SECONDS,
    start_round: int = 1,
    defects_written: bool | None = None,
) -> dict:
    row = run._get(task_id)
    deadline = time.monotonic() + max_seconds
    seen_fps: set[str] = set()
    has_defects = (start_round > 1) if defects_written is None else defects_written
    last_round = start_round - 1
    last_verdict = None
    stop_reason = "max_iters_exhausted"

    for r in range(start_round, start_round + max_iters):
        last_round = r
        run.finish(task_id, "in_progress", reason="")
        run._get(task_id)["attempts"] = r

        exec_prompt = (
            f"Round {r}: Read {run.uri('spec.md')}"
            + (f" and fix every item in {run.uri('defects.md')}." if has_defects
               else " and implement the deliverable.")
            + f" Edit ONLY {row['owned_paths']}. Run targeted local checks before finishing, "
            "do not delegate, then return a concise change summary."
        )
        prev_state_hash = repo_state_hash()
        try:
            maker_h = run.spawn(task_id, exec_prompt, agent="task")
        except Exception:
            stop_reason = "spawn_failed"
            break
        settled = wait_wave([maker_h],
                            timeout=max(1.0, deadline - time.monotonic()),
                            raise_errors=False)
        if isinstance(settled[0], Exception):
            stop_reason = "maker_failed"
            break

        curr_state_hash = repo_state_hash()
        if curr_state_hash == prev_state_hash:
            stop_reason = "zero_state_delta"
            break

        verify = await verify_delivery(run, task_id, oracle_cmds, r, deadline,
                                       prev_state_hash=prev_state_hash)
        if verify["status"] == "timeout":
            stop_reason = verify["reason"]
            break
        if verify["status"] == "escalate":
            last_verdict = verify["verdict"]
            stop_reason = verify["reason"]
            break
        if verify["status"] == "pass":
            last_verdict = verify["verdict"]
            run.finish(task_id, "verified",
                       evidence=[run.uri("spec.md"),
                                 f"checks: {verify['checks_run']}"],
                       reason="")
            return {"outcome": "passed", "round": r, "verdict": last_verdict,
                    "checks_run": verify["checks_run"]}

        last_verdict = verify.get("verdict")
        defects = verify["defects"]
        has_defects = True
        fp = defect_fingerprint(defects)
        if fp in seen_fps:
            stop_reason = "stall_repeat_defects"
            break
        seen_fps.add(fp)
        # Failed attempt: keep the row in_progress for the next round under
        # the SAME original owner (one lane, never two attempts at once).
        run._get(task_id)["reason"] = f"round_{r}_failed: {verify['reason']}"

    # Tier 2 fail-closed gate on unresolved exit
    summary = html.escape(last_verdict["summary"] if last_verdict else "No verifier verdict recorded.")
    reason_esc = html.escape(stop_reason)
    risk_msg = (
        "Deliverable still has unresolved blocking defects."
        if has_defects
        else "Loop halted before verifier defects were recorded; working tree may be incomplete."
    )
    evidence_ptr = (
        f"<code>{run.uri('defects.md')}</code> and <code>{run.uri('spec.md')}</code>"
        if has_defects
        else f"<code>{run.uri('spec.md')}</code> (no defects file recorded yet)"
    )
    form_html = f"""<form>
      <p><strong>Action:</strong> Resolve halted Maker–Checker loop (<code>{reason_esc}</code>)</p>
      <p><strong>Risk:</strong> {risk_msg}</p>
      <p><strong>Evidence:</strong> {evidence_ptr}</p>
      <p><strong>Summary:</strong> {summary}</p>
      <fieldset>
        <legend>How should the swarm proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Abort and leave current state for manual review (recommended)</label>
        <label><input type="radio" name="decision" value="accept_partial"> Accept partial progress and stop</label>
      </fieldset>
    </form>"""
    decision = await ask_decision(form_html, {"abort", "accept_partial"}, default="abort")
    if decision == "abort":
        run.finish(task_id, "blocked", reason=stop_reason)
    else:
        run.finish(task_id, "blocked", reason=f"accept_partial_after: {stop_reason}")
    return {"outcome": decision, "stop_reason": stop_reason, "round": last_round,
            "verdict": last_verdict}
```

> Bounded extension: an `extend` decision previously re-entered the loop with fresh budget. Under the run boundary, retries stack no further than the shared recovery rules allow: one fresh attempt for failed, settled work within the existing stage deadline. Exhausted-budget exits stay fail-closed (`abort` / `accept_partial` only; no unattended extension).

## Shared Integration Defects (recovery rule)

When fan-out work fails a scoped combined check: persist the failure as actionable defects, retry only the implicated lanes under their original owner (same board row, one retry limit), and route a defect that spans lanes to the designated integration owner **after** the other writers settle. No unowned edits; ambiguous scope blocks instead of parallel fixes. Use `verify_delivery(run, ...)` to re-verify repaired work without starting another maker.

## Top-Level Invocation (`py`)

```py
# Prerequisite: run.plan(task_id, goal, owner, owned_paths=...) and
# write(run.uri("spec.md"), SPEC_TEXT) with the Verification Contract.
with SwarmRun("<task summary>", topology="maker-checker") as run:
    run.plan("deliverable", GOAL, "task", owned_paths=OWNED_PATHS)
    write(run.uri("spec.md"), SPEC_TEXT)
    result = await run_maker_checker(run, "deliverable", oracle_cmds=ORACLE_COMMANDS)
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

## Completion Criterion

- Deterministic oracle commands pass in `eval` AND fresh Verifier returns `status == "pass"` with `blocking_defects == []` and non-empty `checks_run`, **or**
- The human explicitly resolves the Tier 2 `ask` gate (`abort` / `accept_partial`). Unresolved work is never `verified`.