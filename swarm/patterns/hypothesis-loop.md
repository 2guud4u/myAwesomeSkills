# Pattern: Hypothesis–Experiment Loop

Iterative root-cause investigation for hard bugs, flaky failures, or performance regressions: read-only Theorist proposes falsifiable probes, Runner executes non-destructive experiments under a `repo_state_hash()` mutation guard, an independent Verifier grades raw evidence (so the Runner never self-grades), and evidence accumulates in `local://evidence.md`.

## Stage 0: Baseline & Repro (`scout` + Lead)

Before entering the loop, establish a baseline in `local://evidence.md`:
- Spawn `scout` to map suspect code paths, logs, configs, and existing test harnesses.
- Capture the exact symptom, environment facts (secrets redacted as `<REDACTED>`), and the minimal reproducing command.

**Done when:** `local://evidence.md` contains the concrete symptom, suspect paths, and a runnable baseline command (or explicit note that building the repro is round 1's probe).

## Stages 1–2: Theorist → Runner → Independent Verifier Loop (`eval`, Python)

- **Theorist** (`scout`, fresh context every round): reads `local://evidence.md`, proposes one falsifiable hypothesis with explicit `prediction_if_true` / `prediction_if_false` and a single non-destructive `probe_command`.
- **Dual safety guard (code-enforced):**
  1. Regex pre-check (`is_unsafe_probe`) escalates destructive/mutating/external commands via Tier 2 `ask` before Runner dispatch.
  2. Post-probe `repo_state_hash()` check compares `before` vs. `after` around every Runner execution; any unexpected working-tree mutation halts immediately and escalates via Tier 2 `ask` (`unexpected_probe_mutation`).
- **Runner** (`task`): executes ONLY the approved probe, writes redacted raw output to `local://probe-r<r>.txt`, and returns `RUN_RESULT_SCHEMA` (observed exit code, concise excerpt, artifact path — **no `outcome` field**).
- **Independent Verifier** (`scout`, fresh context separate from Runner): grades the Runner's raw output strictly against `prediction_if_true` / `prediction_if_false` and returns `GRADE_SCHEMA`.
- **Anti-handwaving check:** `status == "root_cause_confirmed"` is accepted only when `local://evidence.md` already holds at least one independently graded `"confirmed"` experiment.

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; wall-clock budgeting is enforced per subagent via `run_bounded`.

```python
import hashlib
import html
import json
import re
import time

MAX_ROUNDS = 5
MAX_SECONDS = 600
MAX_CONSECUTIVE_INCONCLUSIVE = 2

UNSAFE_PATTERNS = [
    r"\brm\s+-[a-zA-Z]*[rRf]",
    r"\bgit\s+(push|reset\s+--hard|clean\s+(?:[^\n]*--force|-[a-zA-Z]*f)|checkout\s+--|restore\b)",
    r"(?i)\b(DROP|TRUNCATE|DELETE\s+FROM)\b",
    r"\bkubectl\s+(delete|apply|patch)\b",
    r"\bcurl\b[^\n]*((?i:-X\s*(POST|PUT|PATCH|DELETE)\b)|(?:\s|^)(?:-d|--data(?:-[a-z]+)?|-F|--form)(?:\b|=))",
    r"\b(ssh|scp|rsync|mv)\b",
    r"(?:^|[^0-9])>{1,2}\s*[^&\s]",
    r"\bdd\b",
    r"\bsudo\b",
]

HYPOTHESIS_SCHEMA = {
    "type": "object",
    "required": [
        "status", "hypothesis_id", "claim",
        "prediction_if_true", "prediction_if_false",
        "probe_command", "root_cause_summary",
    ],
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["test_hypothesis", "root_cause_confirmed", "blocked"]},
        "hypothesis_id": {"type": "string"},
        "claim": {"type": "string"},
        "prediction_if_true": {"type": "string"},
        "prediction_if_false": {"type": "string"},
        "probe_command": {"type": "string"},
        "root_cause_summary": {"type": "string"},
    },
}

RUN_RESULT_SCHEMA = {
    "type": "object",
    "required": ["hypothesis_id", "command_executed", "exit_code", "output_excerpt", "artifact_path"],
    "additionalProperties": False,
    "properties": {
        "hypothesis_id": {"type": "string"},
        "command_executed": {"type": "string"},
        "exit_code": {"type": "integer"},
        "output_excerpt": {"type": "string"},
        "artifact_path": {"type": "string"},
    },
}

GRADE_SCHEMA = {
    "type": "object",
    "required": ["outcome", "rationale", "evidence_cited"],
    "additionalProperties": False,
    "properties": {
        "outcome": {"type": "string", "enum": ["confirmed", "refuted", "inconclusive"]},
        "rationale": {"type": "string"},
        "evidence_cited": {"type": "string"},
    },
}

# Assumes parse_json, run_bounded, repo_state_hash, and ask_decision from eval-helpers.md are loaded.
def is_unsafe_probe(cmd: str) -> str | None:
    for pat in UNSAFE_PATTERNS:
        if re.search(pat, cmd):
            return pat
    return None

async def run_hypothesis_loop(max_rounds: int = MAX_ROUNDS, max_seconds: int = MAX_SECONDS) -> dict:
    deadline = time.monotonic() + max_seconds
    seen_probes = set()
    confirmed_count = 0
    inconclusive_streak = 0
    stop_reason = "max_rounds_exhausted"

    for r in range(1, max_rounds + 1):
        theorist_prompt = (
            f"Round {r}: Read local://evidence.md. Propose the single highest-value falsifiable hypothesis "
            "not yet tested, with concrete prediction_if_true, prediction_if_false, and a single bounded, "
            "non-destructive probe_command. Set status='root_cause_confirmed' only if existing recorded "
            "evidence already proves the root cause conclusively."
        )
        try:
            hyp_h = agent(
                theorist_prompt,
                agent="scout",
                label=f"theorist-r{r}",
                schema=HYPOTHESIS_SCHEMA,
                schema_mode="strict",
            )
            hyp = parse_json(run_bounded(hyp_h, deadline))
        except TimeoutError:
            stop_reason = "wall_clock_timeout"
            break

        if hyp["status"] == "root_cause_confirmed":
            if confirmed_count > 0:
                return {"outcome": "confirmed", "round": r, "root_cause": hyp["root_cause_summary"]}
            if not hyp["probe_command"].strip():
                stop_reason = "unverified_root_cause_claim"
                break

        if hyp["status"] == "blocked" or not hyp["probe_command"].strip():
            stop_reason = f"theorist_blocked: {hyp['claim']}"
            break

        probe_fp = hashlib.sha256(
            f"{hyp['claim'].strip().lower()}||{hyp['probe_command'].strip()}".encode()
        ).hexdigest()
        if probe_fp in seen_probes:
            stop_reason = "stall_duplicate_probe"
            break
        seen_probes.add(probe_fp)

        unsafe_match = is_unsafe_probe(hyp["probe_command"])
        if unsafe_match:
            cmd_esc = html.escape(hyp["probe_command"])
            pat_esc = html.escape(unsafe_match)
            hid_esc = html.escape(hyp["hypothesis_id"])
            form_html = f"""<form>
              <p><strong>Action:</strong> Approve flagged probe command: <code>{cmd_esc}</code></p>
              <p><strong>Risk:</strong> Matched safety rule <code>{pat_esc}</code> during hypothesis <code>{hid_esc}</code>.</p>
              <p><strong>Evidence:</strong> <code>local://evidence.md</code></p>
              <fieldset>
                <legend>Allow this probe?</legend>
                <label><input type="radio" name="decision" value="deny" checked> Deny probe and halt loop (recommended)</label>
                <label><input type="radio" name="decision" value="allow"> Allow this probe once</label>
              </fieldset>
            </form>"""
            decision = await ask_decision(form_html, {"deny", "allow"}, default="deny")
            if decision != "allow":
                return {"outcome": "abort", "stop_reason": "unsafe_probe_denied", "round": r}

        probe_artifact = f"local://probe-r{r}.txt"
        runner_prompt = (
            f"Execute ONLY this single non-destructive probe for hypothesis {hyp['hypothesis_id']}:\n"
            f"Command: {hyp['probe_command']}\n"
            f"Do NOT modify repo files. Redact any secrets as <REDACTED>, save full raw output to "
            f"{probe_artifact}, and return strict RunResult JSON with ONLY observed exit_code, "
            "concise output_excerpt, and artifact_path (do not judge or classify hypothesis outcome)."
        )
        before_hash = repo_state_hash()
        runner_timed_out = False
        try:
            run_h = agent(
                runner_prompt,
                label=f"runner-r{r}",
                schema=RUN_RESULT_SCHEMA,
                schema_mode="strict",
            )
            run_res = parse_json(run_bounded(run_h, deadline))
        except TimeoutError:
            runner_timed_out = True
        after_hash = repo_state_hash()

        if after_hash != before_hash:
            stop_reason = "unexpected_probe_mutation"
            break
        if runner_timed_out:
            stop_reason = "wall_clock_timeout"
            break

        verifier_prompt = (
            f"Round {r} independent grading: Read local://evidence.md and {run_res['artifact_path']}.\n"
            f"Hypothesis {hyp['hypothesis_id']}: {hyp['claim']}\n"
            f"Prediction if true: {hyp['prediction_if_true']}\n"
            f"Prediction if false: {hyp['prediction_if_false']}\n"
            f"Observed command: {run_res['command_executed']} (exit_code={run_res['exit_code']})\n"
            f"Excerpt: {run_res['output_excerpt'][:600]}\n"
            "Grade skeptically: return outcome='confirmed' ONLY when directly observed output satisfies "
            "prediction_if_true and excludes prediction_if_false; return 'refuted' if it matches "
            "prediction_if_false; otherwise return 'inconclusive'. Return strict Grade JSON."
        )
        try:
            grade_h = agent(
                verifier_prompt,
                agent="scout",
                label=f"verifier-r{r}",
                schema=GRADE_SCHEMA,
                schema_mode="strict",
            )
            grade = parse_json(run_bounded(grade_h, deadline))
        except TimeoutError:
            stop_reason = "wall_clock_timeout"
            break

        prev = read("local://evidence.md")
        entry = (
            f"\n\n## Round {r} — {hyp['hypothesis_id']} ({grade['outcome']})\n"
            f"- **Claim:** {hyp['claim']}\n"
            f"- **Command:** `{run_res['command_executed']}` (exit `{run_res['exit_code']}`)\n"
            f"- **Raw Artifact:** `{run_res['artifact_path']}`\n"
            f"- **Excerpt:** {run_res['output_excerpt'][:300]}\n"
            f"- **Independent Grade Rationale:** {grade['rationale']} (cited: {grade['evidence_cited']})\n"
        )
        write("local://evidence.md", prev + entry)

        if grade["outcome"] == "confirmed":
            confirmed_count += 1
            inconclusive_streak = 0
        elif grade["outcome"] == "inconclusive":
            inconclusive_streak += 1
            if inconclusive_streak >= MAX_CONSECUTIVE_INCONCLUSIVE:
                stop_reason = "stall_inconclusive_streak"
                break
        else:
            inconclusive_streak = 0

    if confirmed_count > 0 and stop_reason == "max_rounds_exhausted":
        synth_prompt = (
            "Final synthesis: Read local://evidence.md. At least one experiment was independently confirmed. "
            "If the recorded evidence conclusively proves the root cause, set status='root_cause_confirmed' "
            "with a concise root_cause_summary; otherwise set status='blocked' and explain what remains unproven."
        )
        try:
            synth_h = agent(
                synth_prompt,
                agent="scout",
                label="theorist-final",
                schema=HYPOTHESIS_SCHEMA,
                schema_mode="strict",
            )
            synth = parse_json(run_bounded(synth_h, deadline))
            if synth["status"] == "root_cause_confirmed":
                return {"outcome": "confirmed", "round": max_rounds, "root_cause": synth["root_cause_summary"]}
            stop_reason = f"final_synthesis_unconfirmed: {synth['claim']}"
        except TimeoutError:
            stop_reason = "wall_clock_timeout"

    reason_esc = html.escape(stop_reason)
    risk_text = (
        "A supposedly read-only Runner probe mutated the working tree (repo_state_hash changed); inspect `git status` and `git diff` immediately."
        if stop_reason == "unexpected_probe_mutation"
        else f"Root cause remains unconfirmed after {max_rounds} max rounds or breaker trip (confirmed_experiments={confirmed_count})."
    )
    form_html = f"""<form>
      <p><strong>Action:</strong> Resolve halted investigation (<code>{reason_esc}</code>)</p>
      <p><strong>Risk:</strong> {risk_text}</p>
      <p><strong>Evidence:</strong> <code>local://evidence.md</code></p>
      <fieldset>
        <legend>How should the investigation proceed?</legend>
        <label><input type="radio" name="decision" value="abort" checked> Stop and review evidence/working tree manually (recommended)</label>
        <label><input type="radio" name="decision" value="continue"> User will inspect/reset state and add guidance for a new run</label>
      </fieldset>
    </form>"""
    decision = await ask_decision(form_html, {"abort", "continue"}, default="abort")
    return {"outcome": decision, "stop_reason": stop_reason, "confirmed_count": confirmed_count}

# Prerequisite: write("local://evidence.md", ...) baseline first.
result = await run_hypothesis_loop()
print(json.dumps(result, indent=2))
```

## Stage 3: Optional Fix Handoff

Once `outcome == "confirmed"`:
- Single-file, low-risk fix → implement the fix + regression test directly with one agent.
- Multi-file or high-risk fix → write the confirmed root cause, fix requirements, and regression test command into `local://spec.md` and run [`maker-checker.md`](maker-checker.md).

## Completion Criterion

- Root cause is empirically confirmed with an independently graded `"confirmed"` experiment recorded in `local://evidence.md` and zero unexpected repo mutations (plus verified fix if requested), **or**
- The human resolves the Tier 2 `ask` escalation with `local://evidence.md` intact.
