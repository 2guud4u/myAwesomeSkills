# Pattern: Competing Plans / Tournament

Run 2–3 distinct approaches in parallel isolated worktrees, verify hard gates **in the controller** on disposable worktrees, blind and randomize candidate labels for a fresh Judge, and apply only a clear controller-verified winner (or escalate close ties via Tier 2 `ask`).

## Phase 1: Rubric & Candidate Briefs (`local://rubric.md`)

1. Define 2–3 genuinely distinct approaches (`A`, `B`, optionally `C`) — different architectures, algorithms, or seam choices rather than minor wording variants.
2. Write `local://rubric.md` specifying:
   - **Hard gates:** exact build, test, or benchmark commands (mirrored in `HARD_GATE_COMMANDS` so the controller runs them deterministically).
   - **Rubric dimensions (1–5 each):** e.g., Correctness, Simplicity, Maintainability, Performance, plus `MIN_MARGIN = 0.5`.
   - **Patch artifact rule:** each candidate runs `git add -N . && git diff` to export its complete diff (tracked edits plus new files) to `local://patch-<id>.diff`, because `AgentHandle` exposes no `.patch_path` attribute when `apply=False, merge=False`.

*Prerequisite:* `isolated=True` requires `task.isolation.enabled`. If worktree isolation is unavailable, run read-only design prototypes into `local://patch-<id>.md` instead of editing the live tree.

## Phase 2–4: Parallel Solvers, Controller Gate Check, Blind Judge & Gated Apply (`eval`, Python)

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; solver and judge deadlines are enforced via `wait_wave` and `run_bounded`.

```python
import html
import json
import os
import random
import shlex
import shutil
import tempfile
import time

CANDIDATES = {
    "A": "Approach A: ...",
    "B": "Approach B: ...",
    # "C": "Approach C: ...",
}
HARD_GATE_COMMANDS: list[str] = [
    # Populate from local://rubric.md hard gates, e.g.:
    # "pytest -q",
]
MIN_MARGIN = 0.5
SOLVER_TIMEOUT = 420
JUDGE_TIMEOUT = 180

CANDIDATE_SCHEMA = {
    "type": "object",
    "required": ["candidate", "patch_artifact", "checks_run", "summary", "risks"],
    "additionalProperties": False,
    "properties": {
        "candidate": {"type": "string"},
        "patch_artifact": {"type": "string"},
        "checks_run": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
        "risks": {"type": "array", "items": {"type": "string"}},
    },
}

SCORECARD_SCHEMA = {
    "type": "object",
    "required": ["scores", "winner", "margin", "tier2_impact", "rationale"],
    "additionalProperties": False,
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["candidate", "hard_gates_passed", "total_score", "strengths", "risks"],
                "additionalProperties": False,
                "properties": {
                    "candidate": {"type": "string"},
                    "hard_gates_passed": {"type": "boolean"},
                    "total_score": {"type": "number"},
                    "strengths": {"type": "array", "items": {"type": "string"}},
                    "risks": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "winner": {"type": "string", "enum": ["Candidate-1", "Candidate-2", "Candidate-3", "tie"]},
        "margin": {"type": "number"},
        "tier2_impact": {"type": "boolean"},
        "rationale": {"type": "string"},
    },
}

# Assumes parse_json, run_bounded, wait_wave, run_oracle_checks, and ask_decision
# from eval-helpers.md are loaded.
def verify_candidate_patch(cid: str, hard_gate_cmds: list[str]) -> dict:
    try:
        patch_text = str(read(f"local://patch-{cid}.diff"))
    except Exception:
        patch_text = ""
    if not patch_text.strip():
        return {
            "patch_nonempty": False,
            "apply_ok": False,
            "hard_gates_passed": False,
            "checks_run": [],
            "failures": [{"command": "patch_read", "exit_code": 1, "output": "Patch artifact missing or empty"}],
        }

    tmp_dir = tempfile.mkdtemp(prefix=f"tournament-{cid}-")
    wt_dir = os.path.join(tmp_dir, "wt")
    patch_file = os.path.join(tmp_dir, "candidate.diff")
    wt_created = False
    try:
        with open(patch_file, "w", encoding="utf-8") as fh:
            fh.write(patch_text if patch_text.endswith("\n") else patch_text + "\n")
        sh(f"git worktree add --detach {shlex.quote(wt_dir)} HEAD")
        wt_created = True
        sh(f"git -C {shlex.quote(wt_dir)} apply --check {shlex.quote(patch_file)}")
        sh(f"git -C {shlex.quote(wt_dir)} apply {shlex.quote(patch_file)}")
        oracle = (
            run_oracle_checks(hard_gate_cmds, cwd=wt_dir)
            if hard_gate_cmds
            else {"passed": True, "checks_run": [], "failures": []}
        )
        return {
            "patch_nonempty": True,
            "apply_ok": True,
            "hard_gates_passed": bool(oracle["passed"]),
            "checks_run": oracle["checks_run"],
            "failures": oracle["failures"],
        }
    except Exception as exc:
        rc = getattr(exc, "exit_code", None)
        return {
            "patch_nonempty": True,
            "apply_ok": False,
            "hard_gates_passed": False,
            "checks_run": [],
            "failures": [{
                "command": "git apply",
                "exit_code": int(rc) if rc is not None else 1,
                "output": str(getattr(exc, "output", str(exc)))[-1500:],
            }],
        }
    finally:
        if wt_created:
            try:
                sh(f"git worktree remove --force {shlex.quote(wt_dir)}")
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)

def blind_candidates(cids: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    shuffled = random.sample(cids, len(cids))
    real_to_blind = {cid: f"Candidate-{idx}" for idx, cid in enumerate(shuffled, 1)}
    blind_to_real = {label: cid for cid, label in real_to_blind.items()}
    return real_to_blind, blind_to_real

async def run_tournament(
    candidates: dict[str, str] = CANDIDATES,
    hard_gate_cmds: list[str] | None = None,
) -> dict:
    gate_cmds = HARD_GATE_COMMANDS if hard_gate_cmds is None else hard_gate_cmds

    # 1. Parallel isolated solvers (changes stay unapplied in patch mode)
    handles = {}
    for cid, brief in candidates.items():
        prompt = (
            f"Candidate {cid}: Read local://rubric.md. Implement ONLY this approach in your isolated worktree:\n"
            f"{brief}\n"
            f"Run every hard gate command from local://rubric.md. Export your full diff with "
            f"`git add -N . && git diff` to local://patch-{cid}.diff, then return Candidate JSON."
        )
        handles[cid] = agent(
            prompt,
            label=f"solver-{cid}",
            isolated=True,
            apply=False,
            merge=False,
            schema=CANDIDATE_SCHEMA,
            schema_mode="strict",
        )

    cids = list(handles.keys())
    raw_results = wait_wave([handles[c] for c in cids], timeout=SOLVER_TIMEOUT, raise_errors=False)
    viable = {}
    for cid, res in zip(cids, raw_results):
        if isinstance(res, Exception):
            continue
        try:
            viable[cid] = parse_json(res)
        except (ValueError, json.JSONDecodeError):
            continue
    if not viable:
        return {"outcome": "aborted", "chosen": None, "clear_win": False, "reason": "all_candidates_failed"}

    # 2. Controller-verified hard gates in disposable worktrees (never trust self-reports)
    verified = {cid: verify_candidate_patch(cid, gate_cmds) for cid in viable}

    # 3. Randomize and blind candidate labels before handing to Judge
    real_to_blind, blind_to_real = blind_candidates(list(viable.keys()))
    blinded_payload = {}
    for cid, meta in viable.items():
        label = real_to_blind[cid]
        try:
            diff_text = str(read(f"local://patch-{cid}.diff"))
        except Exception:
            diff_text = ""
        write(f"local://blinded-{label}.diff", diff_text)
        blinded_payload[label] = {
            "patch_artifact": f"local://blinded-{label}.diff",
            "summary": meta["summary"],
            "risks": meta["risks"],
            "controller_verified_gates": verified[cid],
        }
    write("local://tournament-blinded.json", json.dumps(blinded_payload, indent=2))

    # 4. Fresh blind skeptical Judge
    judge_prompt = (
        "Read local://rubric.md and local://tournament-blinded.json, plus each blinded diff "
        "(local://blinded-Candidate-*.diff). Trust ONLY controller_verified_gates for hard_gates_passed; "
        "disqualify any candidate whose controller_verified_gates.hard_gates_passed is false. "
        "Score every candidate skeptically against the rubric. Set winner='tie' if no candidate passes "
        "controller-verified hard gates or top passing scores are within margin. Set tier2_impact=true "
        "if the leading patch breaks public contracts, requires a migration, or has destructive side effects."
    )
    try:
        judge_h = agent(
            judge_prompt,
            agent="reviewer",
            label="tournament-judge",
            schema=SCORECARD_SCHEMA,
            schema_mode="strict",
        )
        blind_scorecard = parse_json(run_bounded(judge_h, time.monotonic() + JUDGE_TIMEOUT))
    except TimeoutError:
        return {
            "outcome": "aborted",
            "chosen": None,
            "clear_win": False,
            "reason": "judge_timeout",
            "computed_margin": 0.0,
            "scorecard": None,
        }

    # 5. Unmap blinded labels back to real solver IDs and enforce controller gate authority
    unmapped_scores = []
    for entry in blind_scorecard["scores"]:
        real_id = blind_to_real.get(entry["candidate"])
        if not real_id or real_id not in verified:
            continue
        unmapped_scores.append({
            **entry,
            "candidate": real_id,
            "blind_label": entry["candidate"],
            "hard_gates_passed": bool(verified[real_id]["hard_gates_passed"]),
        })

    raw_winner = blind_scorecard["winner"]
    winner = blind_to_real.get(raw_winner, "tie") if raw_winner != "tie" else "tie"
    scorecard = {
        **blind_scorecard,
        "winner": winner,
        "scores": unmapped_scores,
        "label_map": blind_to_real,
        "controller_verified": verified,
    }
    write("local://scorecard.json", json.dumps(scorecard, indent=2))

    passing_scores = [
        s for s in unmapped_scores
        if s["hard_gates_passed"] and verified[s["candidate"]]["patch_nonempty"] and verified[s["candidate"]]["apply_ok"]
    ]
    ranked_passing = sorted(passing_scores, key=lambda s: float(s["total_score"]), reverse=True)
    computed_margin = (
        round(float(ranked_passing[0]["total_score"]) - float(ranked_passing[1]["total_score"]), 6)
        if len(ranked_passing) >= 2
        else 0.0
    )
    winner_entry = ranked_passing[0] if ranked_passing and ranked_passing[0]["candidate"] == winner else None
    patch_ok_ids = {
        cid for cid, v in verified.items()
        if v["patch_nonempty"] and v["apply_ok"] and v["hard_gates_passed"]
    }
    winner_patch_ok = winner_entry is not None and winner in patch_ok_ids

    clear_win = (
        len(ranked_passing) >= 2
        and winner_entry is not None
        and computed_margin >= MIN_MARGIN
        and not scorecard["tier2_impact"]
        and winner_patch_ok
    )

    if not ranked_passing:
        return {
            "outcome": "aborted",
            "chosen": None,
            "clear_win": False,
            "reason": "no_candidate_passed_hard_gates",
            "computed_margin": computed_margin,
            "scorecard": scorecard,
        }

    no_win_reason = (
        "sole_passing_survivor"
        if len(ranked_passing) == 1
        else "close_margin_or_tier2_or_disqualified_winner"
    )

    chosen = winner if clear_win else None
    if not clear_win:
        options = "\n".join(
            f'<label><input type="radio" name="decision" value="{html.escape(s["candidate"])}"> '
            f'Apply {html.escape(s["candidate"])} (score {float(s["total_score"])}, controller_hard_gates=True)</label>'
            for s in ranked_passing
            if s["candidate"] in patch_ok_ids
        )
        rationale_esc = html.escape(scorecard["rationale"])
        reason_esc = html.escape(no_win_reason)
        form_html = f"""<form>
          <p><strong>Action:</strong> Select controller-verified tournament patch to apply (<code>{reason_esc}</code>, computed_margin={computed_margin}, tier2_impact={bool(scorecard["tier2_impact"])})</p>
          <p><strong>Risk:</strong> Applying a tied, sole-survivor, or Tier 2 patch mutates the live working tree and may introduce regressions or breaking changes.</p>
          <p><strong>Rationale:</strong> {rationale_esc}</p>
          <p><strong>Evidence:</strong> <code>local://scorecard.json</code> and <code>local://patch-&lt;id&gt;.diff</code></p>
          <fieldset>
            <legend>Choose winning candidate</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort without applying any patch (recommended)</label>
            {options}
          </fieldset>
        </form>"""
        pick = await ask_decision(form_html, {"abort"} | patch_ok_ids, default="abort")
        chosen = pick if pick in patch_ok_ids else None

    return {
        "outcome": "selected" if chosen else "aborted",
        "chosen": chosen,
        "clear_win": clear_win,
        "reason": "clear_win" if clear_win else no_win_reason,
        "computed_margin": computed_margin,
        "scorecard": scorecard,
    }

result = await run_tournament()
print(json.dumps(result, indent=2))
```

## Phase 5: Apply & Re-Verify Winner

When `chosen` is set, apply `local://patch-<chosen>.diff` to the main worktree (`git apply` or a single `task` agent) and re-run `run_oracle_checks(HARD_GATE_COMMANDS)` on the live tree to confirm clean integration.

## Completion Criterion

- Either the controller-verified winning patch applies cleanly and passes every hard gate in the main worktree, **or**
- The user selects `abort` at the Tier 2 `ask` gate with `local://scorecard.json` preserved.
