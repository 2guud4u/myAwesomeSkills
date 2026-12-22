# Pattern: Phased Backlog (Long-Horizon Multi-Milestone)

Interactive multi-milestone orchestration for builds or repo-wide phased migrations with **4+ dependent milestones exceeding one context window**. Combines upfront contracts (run `contracts.md` artifact), a machine-readable `BACKLOG_SCHEMA` plan whose initial milestones become **board rows in the shared `SwarmRun`** (controller-owned state transitions on `board.json` — no parallel mutable status file), fresh-context workers per milestone, deterministic oracle + fresh reviewer gates, and a Magentic-One dual-ledger outer-loop **Replanner** on stalls.

## Stage 0: Initializer / Planner (run artifacts)

Before entering the controller loop:
1. Inspect the repository and lock shared architecture, types, error conventions, and invariants in the run's `contracts.md` artifact.
2. Write the backlog plan (conforming to `BACKLOG_SCHEMA`) with dependency-ordered milestones and explicit per-milestone deterministic `verify_cmds`. Its initial milestones are registered as board rows via `run.plan(milestone_id, title, owner=milestone_id, owned_paths=..., depends_on=...)` — the logical owner of each row is the milestone ID. Persist the plan itself as the run's `backlog-plan.json` artifact (evidence), not as mutable status.
3. Initialize the run's `progress.md` artifact (Task + Progress Ledger: baseline smoke check, key invariants, completed milestone checkpoints, open risks).
4. **Upfront Tier 2 gate (enforced in controller):** if `len(milestones) > 8`, `breaking_changes` is non-empty, or `irreversible == true`, pause via fail-closed `ask` before running milestone 1.

**Done when:** the run's `contracts.md`, `backlog-plan.json`, and `progress.md` exist, board rows mirror the milestones, and any upfront Tier 2 gate is approved.

## Stage 1: Controller-Owned Milestone Loop + Outer-Loop Replanner (`eval`, Python)

- **Controller-owned state transitions:** ONLY `run.finish(...)` mutates milestone status (`pending → in_progress → verified`, `in_progress → pending` for admitted retries, `→ blocked` / `→ cancelled`) on the run's `board.json`. Workers never flip their own status; progress summaries derive from the board, not a second mutable checklist.
- **Fresh-context worker per milestone:** hard context reset defeats context anxiety and drift; each worker reads the run's `contracts.md`, `progress.md`, and ONLY its assigned milestone entry.
- **Oracle-first + fresh skeptical reviewer:** controller verifies non-zero `repo_state_hash()` delta, runs `run_oracle_checks(m["verify_cmds"])` in `eval`, and then runs a fresh `reviewer` (`MILESTONE_VERDICT_SCHEMA`, tracked, no write claims) before flipping the row to `verified` and appending a clean checkpoint to `progress.md`.
- **Dual-ledger outer-loop Replanner:** if a milestone stalls (`stall_count >= 2` OR zero working-tree state delta), invoke a fresh Replanner (`REPLAN_SCHEMA`, tracked) once (`MAX_REPLANS = 1`) to split or re-sequence remaining unverified milestones while preserving every `verified` milestone verbatim. Replacement only touches unverified work: validate the complete replacement graph **including preserved verified IDs**, retain earlier attempts' evidence on retained IDs, and mark explicitly superseded rows `cancelled` with reason `superseded` (retained, excluded from required completion). If stalling recurs after replanning, mark the milestone `blocked` and escalate via fail-closed Tier 2 `ask`.

### Controller (definitions, `eval` Python)

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session before invoking; worker, verifier, and replanner deadlines are enforced via `run_bounded`.

```python
import html
import json
import time

MAX_AUTONOMOUS_MILESTONES = 8
MAX_STALLS_PER_MILESTONE = 2
MAX_REPLANS = 1
MAX_TOTAL_STEPS = 24
MAX_SECONDS = 1800

BACKLOG_SCHEMA = {
    "type": "object",
    "required": ["scope_summary", "breaking_changes", "irreversible", "verify_baseline", "milestones"],
    "additionalProperties": False,
    "properties": {
        "scope_summary": {"type": "string"},
        "breaking_changes": {"type": "array", "items": {"type": "string"}},
        "irreversible": {"type": "boolean"},
        "verify_baseline": {"type": "string"},
        "milestones": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["id", "title", "depends_on", "owned_paths", "acceptance_criteria", "verify_cmds"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "owned_paths": {"type": "array", "items": {"type": "string"}},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                    "verify_cmds": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}

MILESTONE_VERDICT_SCHEMA = {
    "type": "object",
    "required": ["status", "summary", "checks_run", "blocking_defects"],
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["pass", "fail"]},
        "summary": {"type": "string"},
        "checks_run": {"type": "array", "items": {"type": "string"}},
        "blocking_defects": {"type": "array", "items": {"type": "string"}},
    },
}

REPLAN_SCHEMA = {
    "type": "object",
    "required": ["rationale", "updated_milestones"],
    "additionalProperties": False,
    "properties": {
        "rationale": {"type": "string"},
        "updated_milestones": BACKLOG_SCHEMA["properties"]["milestones"],
    },
}

# Assumes parse_json, run_bounded, wait_wave, repo_state_hash, run_oracle_checks,
# validate_backlog_dag, next_ready_row, and ask_decision from eval-helpers.md
# are loaded.
def append_progress(run, note: str) -> None:
    try:
        prev = str(read(run.uri("progress.md")))
    except Exception:
        prev = "# Progress Ledger\n"
    write(run.uri("progress.md"), prev.rstrip() + "\n\n" + note.strip() + "\n")

async def run_phased_backlog(
    run,
    backlog: dict,
    repo_root: str = ".",
    max_seconds: int = MAX_SECONDS,
    max_total_steps: int = MAX_TOTAL_STEPS,
) -> dict:
    milestones = json.loads(json.dumps(backlog["milestones"]))
    validate_backlog_dag(milestones)
    write(run.uri("backlog-plan.json"), json.dumps(backlog, indent=2))
    for m in milestones:
        run.plan(m["id"], m["title"], m["id"],
                 owned_paths=m.get("owned_paths") or (),
                 depends_on=m.get("depends_on") or ())
    claims = [(m["id"], m["owned_paths"]) for m in milestones if m.get("owned_paths")]
    if claims:
        validate_writer_claims(claims, root=repo_root)

    # 1. Upfront Tier 2 scope/budget gate
    tier2_reasons: list[str] = []
    if len(milestones) > MAX_AUTONOMOUS_MILESTONES:
        tier2_reasons.append(f"milestone_count={len(milestones)}>{MAX_AUTONOMOUS_MILESTONES}")
    if backlog.get("breaking_changes"):
        tier2_reasons.append("breaking_changes")
    if backlog.get("irreversible"):
        tier2_reasons.append("irreversible_scope")

    if tier2_reasons:
        reasons_esc = html.escape(", ".join(tier2_reasons))
        scope_esc = html.escape(backlog.get("scope_summary", ""))
        form_html = f"""<form>
          <p><strong>Action:</strong> Approve multi-milestone phased backlog execution (<code>{reasons_esc}</code>)</p>
          <p><strong>Risk:</strong> Executing {len(milestones)} dependent milestones carries elevated token budget or breaking/irreversible repo impact.</p>
          <p><strong>Summary:</strong> {scope_esc}</p>
          <p><strong>Evidence:</strong> <code>{run.uri('board.json')}</code> and <code>{run.uri('contracts.md')}</code></p>
          <fieldset>
            <legend>Approve phased execution?</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort before editing the repo (recommended until reviewed)</label>
            <label><input type="radio" name="decision" value="approve"> Approve backlog and begin milestone execution</label>
          </fieldset>
        </form>"""
        decision = await ask_decision(form_html, {"abort", "approve"}, default="abort")
        if decision != "approve":
            return {"outcome": "aborted", "stop_reason": "tier2_backlog_denied",
                    "replans": 0, "verified": []}

    deadline = time.monotonic() + max_seconds
    stall_counts: dict[str, int] = {}
    last_failure: dict[str, str] = {}
    replans = 0
    steps = 0
    stop_reason = "max_total_steps_exhausted"

    def board() -> dict:
        return {"rows": list(run._rows.values())}

    def active(m) -> dict:
        return run._get(m["id"])

    while steps < max_total_steps:
        pending = [r for r in run._rows.values() if r["status"] == "pending"]
        required = [r for r in run._rows.values()
                    if not (r["status"] == "cancelled" and r.get("reason") == "superseded")]
        if not pending:
            if required and all(r["status"] == "verified" for r in required):
                verified_ids = [r["id"] for r in required]
                append_progress(run, f"## All {len(verified_ids)} required milestones verified")
                return {"outcome": "completed", "verified": verified_ids,
                        "replans": replans, "steps": steps}
            stop_reason = "incomplete_non_pending_milestones"
            break

        ready = next_ready_row(board())
        if ready is None:
            stop_reason = "dependency_deadlock"
            break

        steps += 1
        mid = ready["id"]
        m = next((x for x in milestones if x["id"] == mid), None)
        if m is None:
            stop_reason = f"missing_milestone_plan: {mid}"
            break
        run.finish(mid, "in_progress", reason="")
        run._get(mid)["attempts"] = steps
        prev_hash = repo_state_hash()

        prior_note = f"\nPrevious attempt failure to resolve:\n{last_failure[mid]}\n" if mid in last_failure else ""
        worker_prompt = (
            f"Swarm run {run.run_id}, milestone {mid} — {m['title']}:\n"
            f"Read {run.uri('contracts.md')} and {run.uri('progress.md')} first. "
            f"Implement ONLY this milestone within owned_paths={m['owned_paths']}. "
            f"Acceptance criteria: {m['acceptance_criteria']}. "
            f"Run baseline smoke check `{backlog['verify_baseline']}` and milestone checks {m['verify_cmds']}. "
            "Do NOT edit the run board (controller owns status transitions). Do not delegate. "
            "Leave working tree clean and ready for checkpointing."
            + prior_note
        )
        try:
            worker_h = run.spawn(mid, worker_prompt, agent="task")
            run_bounded(worker_h, deadline)
        except TimeoutError:
            run.finish(mid, "pending", reason="wall_clock_timeout")
            stop_reason = "wall_clock_timeout"
            break
        except Exception as exc:
            run.finish(mid, "pending", reason=f"worker_failed: {exc}")
            stop_reason = "worker_failed"
            break

        curr_hash = repo_state_hash()
        failed_reason = None
        zero_delta = curr_hash == prev_hash

        if zero_delta:
            failed_reason = "Zero working-tree state delta after worker run."
        else:
            oracle = run_oracle_checks(m["verify_cmds"]) if m["verify_cmds"] else {
                "passed": True, "checks_run": [], "failures": []}
            if m["verify_cmds"] and not oracle["passed"]:
                failed_reason = json.dumps(oracle["failures"], indent=2)
            else:
                ver_prompt = (
                    f"Verify milestone {mid} ({m['title']}) for run {run.run_id}: read "
                    f"{run.uri('contracts.md')} and inspect the repo diff skeptically. "
                    f"Controller deterministic checks already passed: {oracle['checks_run']}. "
                    f"Check every acceptance criterion: {m['acceptance_criteria']}. "
                    "Record any additional verification commands you run in checks_run. "
                    "Require directly observed file/command evidence; never pass on plausibility alone. "
                    "Do not edit files. Return strict MilestoneVerdict JSON."
                )
                try:
                    ver_h = run.spawn(mid, ver_prompt, agent="reviewer",
                                      schema=MILESTONE_VERDICT_SCHEMA, schema_mode="strict")
                    verdict = parse_json(run_bounded(ver_h, deadline))
                except TimeoutError:
                    run.finish(mid, "pending", reason="wall_clock_timeout")
                    stop_reason = "wall_clock_timeout"
                    break

                combined_checks = oracle["checks_run"] + [
                    c for c in verdict["checks_run"] if c not in oracle["checks_run"]
                ]
                if verdict["status"] == "pass" and not verdict["blocking_defects"] and combined_checks:
                    run.finish(mid, "verified",
                               evidence=[run.uri("progress.md"),
                                         f"checks: {combined_checks}"],
                               reason="")
                    stall_counts.pop(mid, None)
                    last_failure.pop(mid, None)
                    append_progress(
                        run,
                        f"## Milestone `{mid}` verified ({curr_hash[:10]})\n"
                        f"- **Title:** {m['title']}\n"
                        f"- **Checks:** {combined_checks}\n"
                        f"- **Summary:** {verdict['summary']}"
                    )
                    continue
                if verdict["status"] == "pass" and not combined_checks:
                    failed_reason = "Verifier returned pass with zero checks executed"
                else:
                    failed_reason = "; ".join(verdict["blocking_defects"]) or verdict["summary"] or "Verifier failed milestone"
        # Milestone attempt did not pass — return to pending and check stall/replan threshold
        run.finish(mid, "pending", reason=failed_reason or "Milestone failed")
        last_failure[mid] = failed_reason or "Milestone failed"
        stall_counts[mid] = MAX_STALLS_PER_MILESTONE if zero_delta else (stall_counts.get(mid, 0) + 1)

        if stall_counts[mid] >= MAX_STALLS_PER_MILESTONE:
            if replans < MAX_REPLANS:
                unverified = [r for r in run._rows.values()
                              if r["status"] not in {"verified"} and
                              not (r["status"] == "cancelled" and r.get("reason") == "superseded")]
                replan_prompt = (
                    f"Outer-loop Replanner for run {run.run_id}: Milestone {mid} stalled "
                    f"({last_failure[mid][:600]}). "
                    f"Read {run.uri('contracts.md')}, {run.uri('progress.md')}, and "
                    f"{run.uri('backlog-plan.json')}. "
                    "Split or re-sequence ONLY the remaining non-verified milestones into smaller concrete steps "
                    "with deterministic verify_cmds. Preserve all verified milestone dependencies verbatim. "
                    "Return strict Replan JSON."
                )
                try:
                    run.plan("replan-1", "Re-sequence remaining milestones", "task",
                             owned_paths=(), depends_on=())
                    run.finish("replan-1", "in_progress", reason="")
                    replan_h = run.spawn("replan-1", replan_prompt,
                                         schema=REPLAN_SCHEMA, schema_mode="strict")
                    replan = parse_json(run_bounded(replan_h, deadline))
                    run.finish("replan-1", "verified",
                               evidence=[run.uri("backlog-plan.json")], reason="")
                except TimeoutError:
                    stop_reason = "wall_clock_timeout"
                    break
                except Exception:
                    run.finish("replan-1", "blocked", reason="replan_failed")
                    stop_reason = "replan_failed"
                    break

                verified_rows = [r for r in run._rows.values() if r["status"] == "verified"]
                verified_ids = {r["id"] for r in verified_rows}
                new_pending = []
                for item in replan["updated_milestones"]:
                    if item["id"] in verified_ids:
                        continue
                    new_pending.append(dict(item))
                if not new_pending:
                    run.finish(mid, "blocked", reason="empty_replan")
                    stop_reason = "empty_replan"
                    break

                # Validate the complete replacement graph INCLUDING preserved
                # verified IDs; superseded rows are retained as cancelled.
                candidate_ids = {r["id"] for r in verified_rows} | {i["id"] for i in new_pending}
                graph = [
                    {"id": r["id"], "depends_on": r.get("depends_on") or []}
                    for r in verified_rows
                ] + [
                    {"id": i["id"], "depends_on": [d for d in (i.get("depends_on") or [])
                                                   if d not in verified_ids]}
                    for i in new_pending
                ]
                for i in new_pending:
                    for d in i.get("depends_on") or []:
                        if d not in candidate_ids:
                            run.finish(mid, "blocked", reason="invalid_replan_dag")
                            stop_reason = "invalid_replan_dag"
                            break
                    else:
                        continue
                    break
                else:
                    try:
                        validate_backlog_dag(graph)
                    except ValueError:
                        run.finish(mid, "blocked", reason="invalid_replan_dag")
                        stop_reason = "invalid_replan_dag"
                        break

                # Replace ONLY unverified work; preserve verified rows and
                # their evidence verbatim; supersede the rest explicitly.
                for r in list(run._rows.values()):
                    if r["status"] == "verified":
                        continue
                    if r["status"] in {"pending", "in_progress"}:
                        run._rows[r["id"]]["status"] = "cancelled"
                        run._rows[r["id"]]["reason"] = "superseded"
                milestones = [m for m in milestones if m["id"] in verified_ids] + new_pending
                for i in new_pending:
                    row = run._rows.get(i["id"])
                    if row is None:
                        run.plan(i["id"], i.get("title", i["id"]), i["id"],
                                 owned_paths=i.get("owned_paths") or (),
                                 depends_on=[d for d in (i.get("depends_on") or [])
                                             if d not in verified_ids])
                    else:
                        row["goal"] = i.get("title", row["goal"])
                        row["depends_on"] = [d for d in (i.get("depends_on") or [])
                                             if d not in verified_ids]
                        row["status"] = "pending"
                        row["reason"] = ""
                run._sync_board()
                write(run.uri("backlog-plan.json"), json.dumps(
                    {**backlog, "milestones": milestones}, indent=2))
                replans += 1
                stall_counts.clear()
                last_failure.clear()
                append_progress(
                    run,
                    f"## Outer-Loop Replan #{replans} (triggered by `{mid}`)\n"
                    f"- **Rationale:** {replan['rationale']}\n"
                    f"- **Remaining milestones:** {[i['id'] for i in new_pending]}"
                )
                continue

            run.finish(mid, "blocked", reason="stall_after_replan")
            stop_reason = "stall_after_replan"
            break

    required = [r for r in run._rows.values()
                if not (r["status"] == "cancelled" and r.get("reason") == "superseded")]
    verified_ids = [r["id"] for r in run._rows.values() if r["status"] == "verified"]
    reason_esc = html.escape(stop_reason)
    form_html = f"""<form>
      <p><strong>Action:</strong> Resolve halted Phased Backlog run (<code>{reason_esc}</code>)</p>
      <p><strong>Risk:</strong> {len(verified_ids)} of {len(required)} required milestones verified; remaining milestones are stalled, blocked, or out of budget.</p>
      <p><strong>Evidence:</strong> <code>{run.uri('board.json')}</code> and <code>{run.uri('progress.md')}</code></p>
      <fieldset>
        <legend>How should the phased build proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Abort and inspect board/progress manually (recommended)</label>
        <label><input type="radio" name="decision" value="accept_partial"> Keep verified milestones as a partial checkpoint and stop</label>
      </fieldset>
    </form>"""
    decision = await ask_decision(form_html, {"abort", "accept_partial"}, default="abort")
    return {
        "outcome": decision,
        "stop_reason": stop_reason,
        "verified": verified_ids,
        "replans": replans,
        "steps": steps,
    }
```

## Stage 2: End-to-End Integration Verification

Once `result["outcome"] == "completed"` (same run):
1. Run `run_oracle_checks([backlog["verify_baseline"]])` (plus full repo integration/test suite) on the settled working tree.
2. For security-sensitive or public-API builds, run Stage 4 of [`gated-pipeline.md`](gated-pipeline.md) **once** in the same run before any Tier 2 release action.

## Top-Level Invocation (`py`)

```py
# Prerequisite: run.uri("contracts.md") written; BACKLOG (BACKLOG_SCHEMA),
# BACKLOG_REPO_ROOT, and ORACLE_COMMANDS passed as arguments.
with SwarmRun("<task summary>", topology="phased-backlog") as run:
    write(run.uri("contracts.md"), CONTRACTS_TEXT)
    write(run.uri("progress.md"), "# Progress Ledger\n")
    result = await run_phased_backlog(run, BACKLOG, repo_root=BACKLOG_REPO_ROOT)
    if result["outcome"] == "completed":
        final = run_oracle_checks([BACKLOG["verify_baseline"]])
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

## Completion Criterion

- Every required milestone row on the run's board reached controller-assigned `status == "verified"` (superseded rows excluded) and final integration verification passed, **or**
- The human explicitly resolved an upfront or stall Tier 2 `ask` gate with the board and progress artifacts preserved.