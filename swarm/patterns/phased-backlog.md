# Pattern: Phased Backlog (Long-Horizon Multi-Milestone)

Interactive multi-milestone orchestration for builds or repo-wide phased migrations with **4+ dependent milestones exceeding one context window**. Combines upfront contracts (`local://contracts.md`), machine-readable JSON backlog (`local://backlog.json`) with **controller-owned state transitions**, fresh-context workers per milestone, deterministic oracle + fresh reviewer gates, and a Magentic-One dual-ledger outer-loop **Replanner** on stalls.

## Stage 0: Initializer / Planner (`local://contracts.md` + `local://backlog.json` + `local://progress.md`)

Before entering the controller loop:
1. Inspect the repository and lock shared architecture, types, error conventions, and invariants in `local://contracts.md`.
2. Write `local://backlog.json` conforming to `BACKLOG_SCHEMA` with dependency-ordered milestones (`status = "pending"` for all initial milestones) and explicit per-milestone deterministic `verify_cmds`.
3. Initialize `local://progress.md` (Task + Progress Ledger: baseline smoke check, key invariants, completed milestone checkpoints, open risks).
4. **Upfront Tier 2 gate (enforced in controller):** if `len(milestones) > 8`, `breaking_changes` is non-empty, or `irreversible == true`, pause via fail-closed `ask` before running milestone 1.

**Done when:** `local://contracts.md`, `local://backlog.json`, and `local://progress.md` exist and any upfront Tier 2 gate is approved.

## Stage 1: Controller-Owned Milestone Loop + Outer-Loop Replanner (`eval`, Python)

- **Controller-owned state transitions:** ONLY the Python controller mutates milestone `status` (`pending → in_progress → verified`, `in_progress → pending`, or `→ blocked`) and writes `local://backlog.json`. Workers never flip their own status.
- **Fresh-context worker per milestone:** hard context reset defeats context anxiety and drift; each worker reads `local://contracts.md`, `local://progress.md`, and ONLY its assigned milestone entry.
- **Oracle-first + fresh skeptical reviewer:** controller verifies non-zero `repo_state_hash()` delta, runs `run_oracle_checks(m["verify_cmds"])` in `eval`, and then runs a fresh `reviewer` (`MILESTONE_VERDICT_SCHEMA`) before flipping `status = "verified"` and appending a clean checkpoint to `local://progress.md`.
- **Dual-ledger outer-loop Replanner:** if a milestone stalls (`stall_count >= 2` OR zero working-tree state delta), invoke a fresh Replanner (`REPLAN_SCHEMA`) once (`MAX_REPLANS = 1`) to split or re-sequence remaining unverified milestones while preserving every `"verified"` milestone verbatim. If stalling recurs after replanning, mark the milestone `"blocked"` and escalate via fail-closed Tier 2 `ask`.

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; worker, verifier, and replanner deadlines are enforced via `run_bounded`.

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
                "required": ["id", "title", "depends_on", "owned_paths", "acceptance_criteria", "verify_cmds", "status"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "owned_paths": {"type": "array", "items": {"type": "string"}},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                    "verify_cmds": {"type": "array", "items": {"type": "string"}},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "verified", "blocked"]},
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

# Assumes parse_json, run_bounded, repo_state_hash, run_oracle_checks, and ask_decision
# from eval-helpers.md are loaded.
VALID_MILESTONE_STATUSES = {"pending", "in_progress", "verified", "blocked"}

def validate_backlog_dag(milestones: list[dict]) -> None:
    if not milestones:
        raise ValueError("Backlog must contain at least one milestone")
    all_ids: set[str] = set()
    for m in milestones:
        mid = m.get("id")
        if not isinstance(mid, str) or not mid.strip():
            raise ValueError(f"Milestone has empty or invalid id: {mid!r}")
        if mid in all_ids:
            raise ValueError(f"Duplicate milestone id: {mid!r}")
        all_ids.add(mid)
        status = m.get("status")
        if status not in VALID_MILESTONE_STATUSES:
            raise ValueError(f"Invalid status for milestone {mid!r}: {status!r}")

    in_degree: dict[str, int] = {mid: 0 for mid in all_ids}
    dependents: dict[str, list[str]] = {mid: [] for mid in all_ids}
    for m in milestones:
        mid = m["id"]
        seen_deps: set[str] = set()
        for dep in m.get("depends_on", []):
            if dep not in all_ids:
                raise ValueError(f"Milestone {mid!r} depends on unknown milestone {dep!r}")
            if dep == mid:
                raise ValueError(f"Milestone {mid!r} depends on itself")
            if dep not in seen_deps:
                seen_deps.add(dep)
                in_degree[mid] += 1
                dependents[dep].append(mid)

    queue = [mid for mid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        curr = queue.pop()
        visited += 1
        for nxt in dependents[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited != len(all_ids):
        cycle_nodes = sorted(mid for mid, deg in in_degree.items() if deg > 0)
        raise ValueError(f"Cycle detected in backlog dependencies: {cycle_nodes}")

def transition_status(backlog: dict, mid: str, allowed_from: set[str], new_status: str) -> dict:
    for m in backlog["milestones"]:
        if m["id"] == mid:
            curr = m["status"]
            if curr not in allowed_from:
                raise ValueError(f"Invalid transition for {mid!r}: {curr!r} -> {new_status!r}")
            m["status"] = new_status
            write("local://backlog.json", json.dumps(backlog, indent=2))
            return m
    raise KeyError(f"Unknown milestone id: {mid!r}")

def next_ready_milestone(backlog: dict) -> dict | None:
    verified_ids = {m["id"] for m in backlog["milestones"] if m["status"] == "verified"}
    for m in backlog["milestones"]:
        if m["status"] == "pending" and all(dep in verified_ids for dep in m["depends_on"]):
            return m
    return None

def append_progress(note: str) -> None:
    try:
        prev = str(read("local://progress.md"))
    except Exception:
        prev = "# Progress Ledger\n"
    write("local://progress.md", prev.rstrip() + "\n\n" + note.strip() + "\n")

async def run_phased_backlog(
    backlog: dict | None = None,
    max_seconds: int = MAX_SECONDS,
    max_total_steps: int = MAX_TOTAL_STEPS,
) -> dict:
    state = parse_json(read("local://backlog.json")) if backlog is None else json.loads(json.dumps(backlog))
    validate_backlog_dag(state["milestones"])
    write("local://backlog.json", json.dumps(state, indent=2))

    # 1. Upfront Tier 2 scope/budget gate
    tier2_reasons: list[str] = []
    if len(state["milestones"]) > MAX_AUTONOMOUS_MILESTONES:
        tier2_reasons.append(f"milestone_count={len(state['milestones'])}>{MAX_AUTONOMOUS_MILESTONES}")
    if state.get("breaking_changes"):
        tier2_reasons.append("breaking_changes")
    if state.get("irreversible"):
        tier2_reasons.append("irreversible_scope")

    if tier2_reasons:
        reasons_esc = html.escape(", ".join(tier2_reasons))
        scope_esc = html.escape(state.get("scope_summary", ""))
        form_html = f"""<form>
          <p><strong>Action:</strong> Approve multi-milestone phased backlog execution (<code>{reasons_esc}</code>)</p>
          <p><strong>Risk:</strong> Executing {len(state['milestones'])} dependent milestones carries elevated token budget or breaking/irreversible repo impact.</p>
          <p><strong>Summary:</strong> {scope_esc}</p>
          <p><strong>Evidence:</strong> <code>local://backlog.json</code> and <code>local://contracts.md</code></p>
          <fieldset>
            <legend>Approve phased execution?</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort before editing the repo (recommended until reviewed)</label>
            <label><input type="radio" name="decision" value="approve"> Approve backlog and begin milestone execution</label>
          </fieldset>
        </form>"""
        decision = await ask_decision(form_html, {"abort", "approve"}, default="abort")
        if decision != "approve":
            return {"outcome": "aborted", "stop_reason": "tier2_backlog_denied", "replans": 0, "verified": []}

    deadline = time.monotonic() + max_seconds
    stall_counts: dict[str, int] = {}
    last_failure: dict[str, str] = {}
    replans = 0
    steps = 0
    stop_reason = "max_total_steps_exhausted"

    while steps < max_total_steps:
        pending = [m for m in state["milestones"] if m["status"] == "pending"]
        if not pending:
            verified_ids = [m["id"] for m in state["milestones"] if m["status"] == "verified"]
            if len(verified_ids) == len(state["milestones"]):
                return {"outcome": "completed", "verified": verified_ids, "replans": replans, "steps": steps}
            stop_reason = "incomplete_non_pending_milestones"
            break

        m = next_ready_milestone(state)
        if m is None:
            stop_reason = "dependency_deadlock"
            break

        steps += 1
        mid = m["id"]
        transition_status(state, mid, {"pending"}, "in_progress")
        prev_hash = repo_state_hash()

        prior_note = f"\nPrevious attempt failure to resolve:\n{last_failure[mid]}\n" if mid in last_failure else ""
        worker_prompt = (
            f"Milestone {mid} — {m['title']}:\n"
            "Read local://contracts.md and local://progress.md first. "
            f"Implement ONLY this milestone within owned_paths={m['owned_paths']}. "
            f"Acceptance criteria: {m['acceptance_criteria']}. "
            f"Run baseline smoke check `{state['verify_baseline']}` and milestone checks {m['verify_cmds']}. "
            "Do NOT edit local://backlog.json (controller owns status transitions). "
            "Leave working tree clean and ready for checkpointing."
            + prior_note
        )
        try:
            worker_h = agent(worker_prompt, label=f"milestone-{mid}-s{steps}")
            run_bounded(worker_h, deadline)
        except TimeoutError:
            transition_status(state, mid, {"in_progress"}, "pending")
            stop_reason = "wall_clock_timeout"
            break

        curr_hash = repo_state_hash()
        failed_reason = None
        zero_delta = curr_hash == prev_hash

        if zero_delta:
            failed_reason = "Zero working-tree state delta after worker run."
        else:
            oracle = run_oracle_checks(m["verify_cmds"]) if m["verify_cmds"] else {"passed": True, "checks_run": [], "failures": []}
            if m["verify_cmds"] and not oracle["passed"]:
                failed_reason = json.dumps(oracle["failures"], indent=2)
            else:
                ver_prompt = (
                    f"Verify milestone {mid} ({m['title']}): read local://contracts.md and inspect the repo diff skeptically. "
                    f"Controller deterministic checks already passed: {oracle['checks_run']}. "
                    f"Check every acceptance criterion: {m['acceptance_criteria']}. "
                    "Record any additional verification commands you run in checks_run. "
                    "Require directly observed file/command evidence; never pass on plausibility alone. "
                    "Do NOT edit local://backlog.json. Return strict MilestoneVerdict JSON."
                )
                try:
                    ver_h = agent(
                        ver_prompt,
                        agent="reviewer",
                        label=f"verify-{mid}-s{steps}",
                        schema=MILESTONE_VERDICT_SCHEMA,
                        schema_mode="strict",
                    )
                    verdict = parse_json(run_bounded(ver_h, deadline))
                except TimeoutError:
                    transition_status(state, mid, {"in_progress"}, "pending")
                    stop_reason = "wall_clock_timeout"
                    break

                combined_checks = oracle["checks_run"] + [
                    c for c in verdict["checks_run"] if c not in oracle["checks_run"]
                ]
                if verdict["status"] == "pass" and not verdict["blocking_defects"] and combined_checks:
                    transition_status(state, mid, {"in_progress"}, "verified")
                    stall_counts.pop(mid, None)
                    last_failure.pop(mid, None)
                    append_progress(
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
        # Milestone attempt did not pass — return status to pending and check stall/replan threshold
        transition_status(state, mid, {"in_progress"}, "pending")
        last_failure[mid] = failed_reason or "Milestone failed"
        stall_counts[mid] = MAX_STALLS_PER_MILESTONE if zero_delta else (stall_counts.get(mid, 0) + 1)

        if stall_counts[mid] >= MAX_STALLS_PER_MILESTONE:
            if replans < MAX_REPLANS:
                replan_prompt = (
                    f"Outer-loop Replanner: Milestone {mid} stalled ({last_failure[mid][:600]}). "
                    "Read local://contracts.md, local://progress.md, and local://backlog.json. "
                    "Split or re-sequence ONLY the remaining non-verified milestones into smaller concrete steps "
                    "with deterministic verify_cmds. Preserve all verified milestone dependencies. "
                    "Return strict Replan JSON."
                )
                try:
                    replan_h = agent(
                        replan_prompt,
                        label=f"replanner-{replans + 1}",
                        schema=REPLAN_SCHEMA,
                        schema_mode="strict",
                    )
                    replan = parse_json(run_bounded(replan_h, deadline))
                except TimeoutError:
                    stop_reason = "wall_clock_timeout"
                    break

                verified_ms = [item for item in state["milestones"] if item["status"] == "verified"]
                verified_ids = {item["id"] for item in verified_ms}
                new_pending = []
                for item in replan["updated_milestones"]:
                    if item["id"] in verified_ids:
                        continue
                    new_pending.append({**item, "status": "pending"})
                if not new_pending:
                    transition_status(state, mid, {"pending"}, "blocked")
                    stop_reason = "empty_replan"
                    break

                candidate_milestones = verified_ms + new_pending
                try:
                    validate_backlog_dag(candidate_milestones)
                except ValueError:
                    transition_status(state, mid, {"pending"}, "blocked")
                    stop_reason = "invalid_replan_dag"
                    break

                state["milestones"] = candidate_milestones
                write("local://backlog.json", json.dumps(state, indent=2))
                replans += 1
                stall_counts.clear()
                last_failure.clear()
                append_progress(
                    f"## Outer-Loop Replan #{replans} (triggered by `{mid}`)\n"
                    f"- **Rationale:** {replan['rationale']}\n"
                    f"- **Remaining milestones:** {[item['id'] for item in new_pending]}"
                )
                continue

            transition_status(state, mid, {"pending"}, "blocked")
            stop_reason = "stall_after_replan"
            break

    verified_ids = [m["id"] for m in state["milestones"] if m["status"] == "verified"]
    reason_esc = html.escape(stop_reason)
    form_html = f"""<form>
      <p><strong>Action:</strong> Resolve halted Phased Backlog run (<code>{reason_esc}</code>)</p>
      <p><strong>Risk:</strong> {len(verified_ids)} of {len(state['milestones'])} milestones verified; remaining milestones are stalled, blocked, or out of budget.</p>
      <p><strong>Evidence:</strong> <code>local://backlog.json</code> and <code>local://progress.md</code></p>
      <fieldset>
        <legend>How should the phased build proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Abort and inspect backlog/progress manually (recommended)</label>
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

# Prerequisite: write local://contracts.md, local://backlog.json, and local://progress.md first.
result = await run_phased_backlog()
print(json.dumps(result, indent=2))
```

## Stage 2: End-to-End Integration Verification

Once `result["outcome"] == "completed"`:
1. Run `run_oracle_checks([parse_json(read("local://backlog.json"))["verify_baseline"]])` (plus full repo integration/test suite) on the settled working tree.
2. For security-sensitive or public-API builds, run Stage 4 of [`gated-pipeline.md`](gated-pipeline.md) before any Tier 2 release action.

## Completion Criterion

- Every milestone in `local://backlog.json` reached controller-assigned `status == "verified"` and final integration verification passed, **or**
- The human explicitly resolved an upfront or stall Tier 2 `ask` gate with `local://backlog.json` and `local://progress.md` preserved.
