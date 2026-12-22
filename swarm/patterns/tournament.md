# Pattern: Competing Plans — Tournament & Council

Two Gate 2 branches, chosen by whether objective executable checks and isolation exist:

- **Tournament** (below): competing approaches with objective executable checks and isolated trials. Run 2–3 distinct approaches in parallel isolated worktrees, verify hard gates **in the controller** on disposable worktrees, blind and randomize candidate labels for a fresh Judge, and apply only a clear controller-verified winner (or escalate close ties via Tier 2 `ask`). Rejected candidates are evaluated alternatives, not failed deliverables; a valid selection alone is not a completed implementation.
- **Council** (last section): competing subjective options with no automatic winner, explicit council requests, or design-only comparisons where isolation is unavailable. Read-only proposals from `scout` agents, blinded anonymous votes from three fresh `reviewer` judges, lead synthesis. **Never apply a council proposal as a patch.** On a design-and-deliver task, use the selected synthesis as the design input to the build step; decision-only prompts stop after synthesis.

All solver/judge handles run through the same `SwarmRun` tracking (see `SKILL.md` Step 3): every worker is a tracked board row spawned via `run.spawn`, every artifact through `run.uri`.

## Phase 1: Rubric & Candidate Briefs (run `rubric.md` artifact)

1. Define 2–3 genuinely distinct approaches (`A`, `B`, optionally `C`) — different architectures, algorithms, or seam choices rather than minor wording variants.
2. Write the run's `rubric.md` artifact (`run.uri("rubric.md")`) specifying:
   - **Hard gates:** exact build, test, or benchmark commands (mirrored in `HARD_GATE_COMMANDS` so the controller runs them deterministically).
   - **Rubric dimensions (1–5 each):** e.g., Correctness, Simplicity, Maintainability, Performance, plus `MIN_MARGIN = 0.5`.
   - **Patch artifact rule:** each candidate runs `git add -N . && git diff` to export its complete diff (tracked edits plus new files) to the run's `patch-<id>.diff` artifact, because `AgentHandle` exposes no `.patch_path` attribute when `apply=False, merge=False`.

*Prerequisite:* `isolated=True` requires `task.isolation.enabled`. If worktree isolation is unavailable, run read-only design prototypes into the run's `patch-<id>.md` artifacts instead of editing the live tree — or route to the Council branch, which needs no isolation.

## Phase 2–4: Parallel Solvers, Controller Gate Check, Blind Judge & Gated Apply (`eval`, Python)

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; solver and judge deadlines are enforced via `wait_wave` and `run_bounded`, and every handle is registered on the run board via `run.spawn`.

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
    # Populate from the run's rubric.md hard gates, e.g.:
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
def verify_candidate_patch(run, cid: str, hard_gate_cmds: list[str]) -> dict:
    try:
        patch_text = str(read(run.uri(f"patch-{cid}.diff")))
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
    run,
    candidates: dict[str, str] | None = None,
    hard_gate_cmds: list[str] | None = None,
) -> dict:
    candidates = CANDIDATES if candidates is None else candidates
    gate_cmds = HARD_GATE_COMMANDS if hard_gate_cmds is None else hard_gate_cmds

    # 1. Parallel isolated solvers (changes stay unapplied in patch mode),
    #    each tracked as a board row through the run.
    handles = {}
    for cid, brief in candidates.items():
        run.plan(f"solver-{cid}", f"Candidate {cid} isolated trial", "task",
                 owned_paths=(), depends_on=())
        run.finish(f"solver-{cid}", "in_progress", reason="")
        prompt = (
            f"Swarm run {run.run_id}, Candidate {cid}: Read {run.uri('rubric.md')}. "
            f"Implement ONLY this approach in your isolated worktree:\n"
            f"{brief}\n"
            f"Run every hard gate command from {run.uri('rubric.md')}. Export your full diff with "
            f"`git add -N . && git diff` to {run.uri(f'patch-{cid}.diff')}, then return Candidate JSON. "
            "Do not delegate."
        )
        handles[cid] = run.spawn(
            f"solver-{cid}",
            prompt,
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
        # Rejected candidates are evaluated alternatives, not failed deliverables.
        if isinstance(res, Exception):
            run.finish(f"solver-{cid}", "cancelled", reason="solver_failed")
            continue
        try:
            viable[cid] = parse_json(res)
            run.finish(f"solver-{cid}", "verified",
                       evidence=[run.uri(f"patch-{cid}.diff")], reason="")
        except (ValueError, json.JSONDecodeError):
            run.finish(f"solver-{cid}", "cancelled", reason="invalid_candidate_result")
    if not viable:
        return {"outcome": "aborted", "chosen": None, "clear_win": False, "reason": "all_candidates_failed"}

    # 2. Controller-verified hard gates in disposable worktrees (never trust self-reports)
    verified = {cid: verify_candidate_patch(run, cid, gate_cmds) for cid in viable}

    # 3. Randomize and blind candidate labels before handing to Judge
    real_to_blind, blind_to_real = blind_candidates(list(viable.keys()))
    blinded_payload = {}
    for cid, meta in viable.items():
        label = real_to_blind[cid]
        try:
            diff_text = str(read(run.uri(f"patch-{cid}.diff")))
        except Exception:
            diff_text = ""
        write(run.uri(f"blinded-{label}.diff"), diff_text)
        blinded_payload[label] = {
            "patch_artifact": run.uri(f"blinded-{label}.diff"),
            "summary": meta["summary"],
            "risks": meta["risks"],
            "controller_verified_gates": verified[cid],
        }
    write(run.uri("tournament-blinded.json"), json.dumps(blinded_payload, indent=2))

    # 4. Fresh blind skeptical Judge (tracked; blinded payload carries no
    #    role/model/worker IDs, original labels, or identity maps)
    run.plan("judge", "Blind tournament judge", "reviewer",
             owned_paths=(), depends_on=[f"solver-{c}" for c in viable])
    run.finish("judge", "in_progress", reason="")
    judge_prompt = (
        f"Read {run.uri('rubric.md')} and {run.uri('tournament-blinded.json')}, plus each "
        "blinded diff artifact listed in the blinded payload. Trust ONLY "
        "controller_verified_gates for hard_gates_passed; disqualify any candidate whose "
        "controller_verified_gates.hard_gates_passed is false. Score every candidate "
        "skeptically against the rubric. Set winner='tie' if no candidate passes "
        "controller-verified hard gates or top passing scores are within margin. Set "
        "tier2_impact=true if the leading patch breaks public contracts, requires a "
        "migration, or has destructive side effects. Do not edit files."
    )
    try:
        judge_h = run.spawn(
            "judge",
            judge_prompt,
            agent="reviewer",
            schema=SCORECARD_SCHEMA,
            schema_mode="strict",
        )
        blind_scorecard = parse_json(run_bounded(judge_h, time.monotonic() + JUDGE_TIMEOUT))
        run.finish("judge", "verified", evidence=[run.uri("tournament-blinded.json")], reason="")
    except TimeoutError:
        run.finish("judge", "blocked", reason="judge_timeout")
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
    write(run.uri("scorecard.json"), json.dumps(scorecard, indent=2))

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
          <p><strong>Evidence:</strong> <code>{run.uri('scorecard.json')}</code> and the run's <code>patch-&lt;id&gt;.diff</code> artifacts</p>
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
```

## Phase 5: Apply & Re-Verify Winner (same run)

When `chosen` is set — only after the isolated writers have settled — register a tracked `apply` row and apply the run's `patch-<chosen>.diff` artifact to the main worktree (`git apply`, or a single tracked `task` agent through `run.spawn`), then re-run `run_oracle_checks(HARD_GATE_COMMANDS)` on the live tree and record the **actual** live recheck results on the board row. A valid selection alone is not a completed implementation; rejected candidates remain evaluated alternatives.

### Top-Level Invocation (`py`)

```py
# Prerequisite: run.uri("rubric.md") written; CANDIDATES and
# HARD_GATE_COMMANDS passed as arguments, not kernel globals.
with SwarmRun("<task summary>", topology="tournament") as run:
    write(run.uri("rubric.md"), RUBRIC_TEXT)
    result = await run_tournament(run, candidates=CANDIDATES,
                                  hard_gate_cmds=HARD_GATE_COMMANDS)
    if result.get("chosen"):
        # Phase 5, same run: tracked apply row, git apply of the run's patch
        # artifact (isolated writers already settled), live recheck on board.
        chosen = result["chosen"]
        run.plan("apply", f"Apply chosen patch {chosen}", "task",
                 owned_paths=(), depends_on=())
        run.finish("apply", "in_progress", reason="")
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".diff", delete=False) as fh:
            fh.write(str(read(run.uri(f"patch-{chosen}.diff"))))
            patch_path = fh.name
        try:
            sh(f"git apply {shlex.quote(patch_path)}")
            live = run_oracle_checks(HARD_GATE_COMMANDS)
        finally:
            os.remove(patch_path)
        run.finish("apply", "verified" if live["passed"] else "blocked",
                   evidence=[f"live: {live}"],
                   reason="" if live["passed"] else "live_recheck_failed")
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

## Completion Criterion

- Either the controller-verified winning patch applies cleanly and passes every hard gate in the main worktree with recorded live recheck results, **or**
- The user selects `abort` at the Tier 2 `ask` gate with the run's `scorecard.json` preserved.

---

## Council Branch (subjective options, no isolation required)

Use for competing subjective options with no automatic winner, explicit council requests, or design-only comparisons where isolation is unavailable. Explicit council requests take priority over the inline Gate 0 fast path; any required risk approval still precedes writes. Three independent read-only proposals (correctness, simplicity, operational tradeoffs) via configured `scout` agents; the controller supplies only anonymized content under randomized labels and the original question/rubric to three fresh `reviewer` judges — never role/model/worker IDs, board pointers, original labels, or identity maps. Two matching non-tie votes select a winner; otherwise fail-closed choice among proposals or abort. A choice by humans is not a jury win. **Never apply a council proposal as a patch**; no git/worktree, repo edits, or external orchestrator commands in this path. Call it a role-based council unless distinct models are actually evidenced.

### Council Controller (definitions, `eval` Python)

```python
import html
import json
import random
import time

PROPOSAL_SCHEMA = {
    "type": "object",
    "required": ["proposal", "tradeoffs", "evidence"],
    "additionalProperties": False,
    "properties": {
        "proposal": {"type": "string", "minLength": 1},
        "tradeoffs": {"type": "string", "minLength": 1},
        "evidence": {"type": "string", "minLength": 1},
    },
}

COUNCIL_VOTE_SCHEMA = {
    "type": "object",
    "required": ["winner", "reason", "weakness"],
    "additionalProperties": False,
    "properties": {
        "winner": {"type": "string"},
        "reason": {"type": "string"},
        "weakness": {"type": "string"},
    },
}

COUNCIL_ANGLES = {
    "correctness": "Prioritize correctness and robustness above all.",
    "simplicity": "Prioritize the simplest design that meets the question.",
    "operational": "Prioritize operational tradeoffs: cost, migration, and maintenance.",
}

# Assumes parse_json, wait_wave, run_bounded, and ask_decision from
# eval-helpers.md are loaded.
async def run_council(run, question: str, rubric: str) -> dict:
    """Three blinded read-only proposals judged by three fresh reviewers.
    Read-only end to end: no repo edits, no patch application."""
    # 1. Three independent read-only proposals via configured scouts.
    proposals: dict[str, dict] = {}
    for angle, guidance in COUNCIL_ANGLES.items():
        run.plan(f"proposal-{angle}", f"Council proposal: {angle}", "scout",
                 owned_paths=(), depends_on=())
        run.finish(f"proposal-{angle}", "in_progress", reason="")
        prompt = (
            f"Swarm run {run.run_id} council proposal ({angle}). {guidance}\n"
            f"Question: {question}\n"
            f"Rubric: {rubric}\n"
            "Read-only: inspect as needed, do not edit files or delegate. "
            "Return strict Proposal JSON with non-empty proposal, tradeoffs, "
            "and evidence string fields."
        )
        try:
            h = run.spawn(f"proposal-{angle}", prompt, agent="scout",
                          schema=PROPOSAL_SCHEMA, schema_mode="strict")
            proposals[angle] = parse_json(run_bounded(h, time.monotonic() + SOLVER_TIMEOUT))
            run.finish(f"proposal-{angle}", "verified",
                       evidence=[run.uri(f"proposal-{angle}.json")], reason="")
            write(run.uri(f"proposal-{angle}.json"),
                  json.dumps(proposals[angle], indent=2))
        except TimeoutError:
            run.finish(f"proposal-{angle}", "blocked", reason="wall_clock_timeout")
            return {"outcome": "blocked", "reason": "proposal_timeout", "angle": angle}
        except Exception:
            # Bounded recovery: one fresh attempt for a failed read-only worker.
            run.finish(f"proposal-{angle}", "pending", reason="proposal_retry")
            try:
                run.finish(f"proposal-{angle}", "in_progress", reason="")
                h = run.spawn(f"proposal-{angle}", prompt, agent="scout",
                              schema=PROPOSAL_SCHEMA, schema_mode="strict")
                proposals[angle] = parse_json(run_bounded(h, time.monotonic() + SOLVER_TIMEOUT))
                run.finish(f"proposal-{angle}", "verified",
                           evidence=[run.uri(f"proposal-{angle}.json")], reason="")
                write(run.uri(f"proposal-{angle}.json"),
                      json.dumps(proposals[angle], indent=2))
            except Exception:
                run.finish(f"proposal-{angle}", "blocked", reason="proposal_invalid")
                return {"outcome": "blocked", "reason": "missing_or_invalid_proposal",
                        "angle": angle}
    if len(proposals) != len(COUNCIL_ANGLES):
        return {"outcome": "blocked", "reason": "missing_or_invalid_proposal"}

    # 2. Anonymized content under randomized labels; judges see ONLY the
    #    blinded payload and the original question/rubric.
    angles = list(proposals.keys())
    shuffled = random.sample(angles, len(angles))
    label_to_angle = {f"Proposal-{i}": angle for i, angle in enumerate(shuffled, 1)}
    blinded = {
        label: {k: proposals[angle][k] for k in ("proposal", "tradeoffs", "evidence")}
        for label, angle in label_to_angle.items()
    }
    write(run.uri("council-blinded.json"), json.dumps(blinded, indent=2))

    # 3. Three fresh reviewer judges, strict votes.
    votes: list[dict] = []
    for j in range(1, 4):
        run.plan(f"judge-{j}", f"Council judge {j}", "reviewer",
                 owned_paths=(), depends_on=())
        run.finish(f"judge-{j}", "in_progress", reason="")
        judge_prompt = (
            f"You are an anonymous council judge for swarm run {run.run_id}. "
            f"Question: {question}\nRubric: {rubric}\n"
            f"Read {run.uri('council-blinded.json')} and judge ONLY the blinded "
            "proposals. You have no knowledge of who wrote them. Set winner to one "
            "of the proposal labels, or 'tie' if none is clearly best. Return "
            "strict CouncilVote JSON with non-empty winner, reason, weakness."
        )
        allowed_labels = set(label_to_angle.keys()) | {"tie"}
        try:
            h = run.spawn(f"judge-{j}", judge_prompt, agent="reviewer",
                          schema=COUNCIL_VOTE_SCHEMA, schema_mode="strict")
            vote = parse_json(run_bounded(h, time.monotonic() + JUDGE_TIMEOUT))
            if vote["winner"] not in allowed_labels or not vote["reason"].strip() \
               or not vote["weakness"].strip():
                raise ValueError("invalid vote")
            votes.append(vote)
            run.finish(f"judge-{j}", "verified",
                       evidence=[run.uri("council-blinded.json")], reason="")
        except Exception:
            run.finish(f"judge-{j}", "blocked", reason="judge_invalid")
            return {"outcome": "blocked", "reason": "missing_or_invalid_vote", "judge": j}
    if len(votes) != 3:
        return {"outcome": "blocked", "reason": "missing_or_invalid_vote"}

    # 4. Tally: two matching non-tie votes select; otherwise fail-closed.
    tally: dict[str, int] = {}
    for v in votes:
        tally[v["winner"]] = tally.get(v["winner"], 0) + 1
    write(run.uri("council-tally.json"), json.dumps(tally, indent=2))
    winners = [label for label, n in tally.items() if n >= 2 and label != "tie"]
    if len(winners) == 1:
        chosen_angle = label_to_angle[winners[0]]
        chosen = proposals[chosen_angle]
        mode = "majority"
    elif winners:
        # Multiple labels reached 2+ votes with 3 judges: impossible; abort.
        return {"outcome": "blocked", "reason": "conflicting_majority", "tally": tally}
    else:
        # Split vote / all ties: fail-closed human choice among proposals or abort.
        options = "\n".join(
            f'<label><input type="radio" name="decision" value="{html.escape(label)}"> '
            f'{html.escape(label)}: {html.escape(proposals[label_to_angle[label]]["proposal"][:120])}</label>'
            for label in label_to_angle
        )
        form_html = f"""<form>
          <p><strong>Action:</strong> Council vote split or tied (tally: {html.escape(json.dumps(tally))})</p>
          <p><strong>Risk:</strong> No jury winner; a human choice is NOT a jury win and will be reported as such.</p>
          <p><strong>Evidence:</strong> <code>{run.uri('council-tally.json')}</code> and <code>{run.uri('council-blinded.json')}</code></p>
          <fieldset>
            <legend>Choose a proposal or abort</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort synthesis (recommended)</label>
            {options}
          </fieldset>
        </form>"""
        pick = await ask_decision(form_html, {"abort"} | set(label_to_angle.keys()),
                                  default="abort")
        if pick == "abort":
            return {"outcome": "blocked", "reason": "council_tie_denied", "tally": tally}
        chosen_angle = label_to_angle[pick]
        chosen = proposals[chosen_angle]
        mode = "human_choice_not_jury_win"

    synthesis = (
        f"# Council synthesis ({mode})\n\n"
        f"**Question:** {question}\n\n"
        f"**Chosen proposal ({chosen_angle}):**\n{chosen['proposal']}\n\n"
        f"**Tradeoffs:** {chosen['tradeoffs']}\n\n"
        f"**Evidence:** {chosen['evidence']}\n\n"
        "**Objections and alternatives:**\n"
        + "\n".join(f"- Judge {j}: weakness — {v['weakness']}"
                    for j, v in enumerate(votes, 1))
        + "\n\nRole-based council; never apply this proposal as a patch. "
          "On a design-and-deliver task, use this synthesis as the design input "
          "to the build step in the same run."
    )
    write(run.uri("synthesis.md"), synthesis)
    run.plan("council-synthesis", "Synthesize council outcome", "task",
             owned_paths=(), depends_on=())
    run.finish("council-synthesis", "in_progress", reason="")
    run.finish("council-synthesis", "verified",
               evidence=[run.uri("synthesis.md")], reason="")
    return {"outcome": "synthesized", "mode": mode, "chosen": chosen_angle,
            "tally": tally, "synthesis": run.uri("synthesis.md")}
```

### Council Top-Level Invocation (`py`)

```py
# Prerequisite: shared eval-helpers.md definitions loaded. QUESTION and
# RUBRIC passed as arguments. Decision-only prompts stop after synthesis;
# design-and-deliver tasks feed the synthesis into the build step in the
# SAME run (e.g. run_maker_checker / run_fanout with the synthesis as design
# input). Any required risk approval precedes writes.
with SwarmRun("<task summary>", topology="council") as run:
    result = await run_council(run, question=QUESTION, rubric=RUBRIC)
    if result["outcome"] == "synthesized" and FIX_REQUESTED:
        # Design-and-deliver: synthesis is the design input, same run.
        pass  # route to the build pattern with result["synthesis"] as input
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

### Council Completion Criterion

- Three valid proposals and three valid blinded votes, a two-vote majority winner (reported as a role-based jury result), or an explicit fail-closed tie resolution — with the synthesis (or explicit block) written to the run's `synthesis.md` artifact, **no project writes, no patch application**, and no run-owned agents remaining.
