# Pattern: Fan-Out & Join

Split work into independent slices, execute workers in parallel with bounded retry, and synthesize through a single Integrator. Supports two modes: **Contract-Locked Write Slices** (2–5 slices) and **Read-Only Partitioned Discovery** (isolated read-only scouts).

Every dispatch goes through the shared `SwarmRun` (see `SKILL.md` Step 3 and [`eval-helpers.md`](eval-helpers.md)). Load the shared definitions once, then invoke inside one run boundary. Nested stages take `run` as their first parameter and never close it.

## Phase 1: Contracts & Slice Plan (run artifacts `contracts.md` + `slices.json`)

1. **For parallel write slices (`mode = "write"`):** write the run's `contracts.md` artifact FIRST (`run.uri("contracts.md")`) locking every shared interface, type, error format, and naming convention so parallel writers cannot make conflicting implicit decisions. Cap parallel write slices at **2–5** (coordination overhead scales super-linearly beyond 4–5 writers).
2. **For Read-Only Partitioned Discovery (`mode = "read_only_discovery"`):** partition large repos, logs, or doc corpora into disjoint read-only scopes; each `scout` worker returns isolated structured findings in its strict result, and the controller stores them at the slice's assigned run artifact (`run.uri(f"discovery-{id}.md")`) — do not assume a scout can write files.
3. Write the run's `slices.json` artifact conforming to `SLICE_PLAN_SCHEMA` and validate it in the controller (via `validate_slice_plan(run, plan)`) before spawning any worker. Register one board row per slice via `run.plan(...)` with the slice's declared `owned_paths` as writer claims; read-only slices declare `owned_paths` as inspect scopes, not write claims.

**Done when:** `validate_slice_plan(run, plan)` passes (write mode: 2–5 slices, zero `owned_paths` conflict across the whole concurrent writer set including parent/child, alias, and escaping paths, non-empty run `contracts.md`; discovery mode: 2+ read-only slices with distinct output artifacts).

## Phase 2: Parallel Dispatch

Tracked waves only — every worker goes through `run.spawn` and every wait through `wait_wave`/`run_bounded`:

- **Write slices (2–5) and read-only batches (any size):** tracked waves of at most 8 handles per wave, dispatched in sequence, with one retry for failed slices. Read-only batches of 9+ slices are split into consecutive tracked waves of ≤8 (this replaces any untracked pool bypass).
  - Read-only discovery/audits: pass `agent="scout"` (or `"reviewer"` / `"security-reviewer"`).
  - Concurrent code edits: set `isolated=True` (requires `task.isolation.enabled`) so parallel worktrees stay clean; omit `isolated` when worktrees are disabled and paths are strictly disjoint with no shared lockfiles/build artifacts.
- Register the full wave's rows before launch; dispatch a row only after its dependencies verify.

### Tracked Batch Controller (definitions, `eval` Python)

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session before invoking. These are definitions — reading them never runs anything.

```python
import html
import json

MIN_SLICES = 2
MAX_WRITE_SLICES = 5
MAX_WAVE_SIZE = 8
WAVE_TIMEOUT = 300

SLICE_PLAN_SCHEMA = {
    "type": "object",
    "required": ["mode", "slices"],
    "additionalProperties": False,
    "properties": {
        "mode": {"type": "string", "enum": ["write", "read_only_discovery"]},
        "slices": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "required": ["id", "goal", "owned_paths", "verify_cmd"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "agent": {"type": "string"},
                    "isolated": {"type": "boolean"},
                    "owned_paths": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "goal": {"type": "string"},
                    "verify_cmd": {"type": "string"},
                },
            },
        },
    },
}

SLICE_RESULT_SCHEMA = {
    "type": "object",
    "required": ["relevant", "summary", "assumptions", "checks_run"],
    "additionalProperties": False,
    "properties": {
        "relevant": {"type": "boolean"},
        "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "checks_run": {"type": "array", "items": {"type": "string"}},
    },
}

def validate_slice_plan(run, plan: dict, repo_root: str = ".") -> None:
    """Validate the slice plan and preflight the whole concurrent writer set
    before the first launch. Write mode checks disjoint writer claims via the
    shared validate_writer_claims; discovery mode checks distinct outputs."""
    mode = plan.get("mode")
    if mode not in {"write", "read_only_discovery"}:
        raise ValueError(f"Unsupported fan-out mode: {mode!r}")
    slices = plan.get("slices") or []
    if len(slices) < MIN_SLICES:
        raise ValueError(f"Fan-out requires at least {MIN_SLICES} slices, got {len(slices)}")

    seen_ids: set[str] = set()
    for s in slices:
        sid = s.get("id", "").strip()
        if not sid or sid in seen_ids:
            raise ValueError(f"Duplicate or empty slice id: {sid!r}")
        seen_ids.add(sid)
        if not s.get("owned_paths"):
            raise ValueError(f"Slice {sid!r} must declare non-empty owned_paths")
        if not (s.get("goal") or "").strip():
            raise ValueError(f"Slice {sid!r} must declare a non-empty goal")

    if mode == "write":
        if len(slices) > MAX_WRITE_SLICES:
            raise ValueError(
                f"Write fan-out capped at {MAX_WRITE_SLICES} slices (got {len(slices)}); "
                "use phased-backlog.md for larger builds."
            )
        try:
            contracts_text = str(read(run.uri("contracts.md"))).strip()
        except Exception as exc:
            raise ValueError(f"Missing upfront contract artifact {run.uri('contracts.md')!r}") from exc
        if not contracts_text:
            raise ValueError(f"Contract artifact {run.uri('contracts.md')!r} is empty")
        validate_writer_claims([(s["id"], s["owned_paths"]) for s in slices], root=repo_root)

def slice_artifact(run, s: dict) -> str:
    return run.uri(f"slice-{s['id']}.md")

def build_slice_prompt(run, s: dict, plan: dict) -> str:
    artifact = slice_artifact(run, s)
    scope = "Inspect ONLY" if plan["mode"] == "read_only_discovery" else "Edit ONLY"
    base = (
        f"Swarm run {run.run_id}, slice '{s['id']}': {scope} {s['owned_paths']}. "
        f"Goal: {s['goal']}. Do not modify files outside your declared scope. "
        "Do not delegate to other agents or start background services. "
    )
    if plan["mode"] == "read_only_discovery":
        return (
            base
            + "Do not edit repo files and do not write artifacts; return your findings in the "
            "strict result (controller stores them). Cite file:line evidence in summary. "
            "Return strict SliceResult JSON (relevant, summary, assumptions, checks_run)."
        )
    contracts = run.uri("contracts.md")
    return (
        base
        + f"Read {contracts} first and adhere strictly to all shared interfaces. "
        + (f"Run slice check `{s['verify_cmd']}`. " if s.get("verify_cmd") else "")
        + f"Write concise summary and verification output to {artifact}. "
        "Return strict SliceResult JSON (relevant, summary, assumptions, checks_run)."
    )

def plan_slices(run, plan: dict) -> None:
    """Register every slice as a pending board row before launch, and persist
    the plan as run evidence."""
    write(run.uri("slices.json"), json.dumps(plan, indent=2))
    for s in plan["slices"]:
        run.plan(s["id"], s["goal"], s.get("agent") or "task",
                 owned_paths=s["owned_paths"], depends_on=())

def _waves(items: list, size: int = MAX_WAVE_SIZE):
    for i in range(0, len(items), size):
        yield items[i:i + size]

# Assumes parse_json, wait_wave, run_oracle_checks, and ask_decision from
# eval-helpers.md are loaded.
def _record_slice_result(run, s: dict, raw_res, status_ok: str) -> dict:
    """Parse the strict result; for write slices require the assigned evidence
    artifact to exist and correspond to the slice; for read-only slices the
    controller stores the returned findings itself."""
    parsed = parse_json(raw_res)
    if not parsed["relevant"]:
        return {
            "status": "skipped_irrelevant",
            "relevant": False,
            "artifact": None,
            "assumptions": parsed["assumptions"],
            "checks_run": parsed["checks_run"],
        }
    artifact = slice_artifact(run, s)
    if s.get("_mode", "write") == "write":
        try:
            text = str(read(artifact)).strip()
        except Exception:
            text = ""
        if not text:
            raise ValueError(f"Slice {s['id']!r} claimed relevance but {artifact} is missing/empty")
    else:
        write(artifact, parsed["summary"] or "(no summary)")
    return {
        "status": status_ok,
        "relevant": True,
        "artifact": artifact,
        "assumptions": parsed["assumptions"],
        "checks_run": parsed["checks_run"],
    }

def _spawn_wave(run, wave: list[dict], plan: dict, attempt: int) -> list:
    handles = []
    for s in wave:
        run.finish(s["id"], "in_progress", reason="")
        run._get(s["id"])["attempts"] = attempt
        kwargs = {"schema": SLICE_RESULT_SCHEMA, "schema_mode": "strict"}
        default_agent = "scout" if plan["mode"] == "read_only_discovery" else "task"
        kwargs["agent"] = s.get("agent") or default_agent
        if plan["mode"] == "write" and s.get("isolated") is not None:
            kwargs["isolated"] = s["isolated"]
        handles.append(run.spawn(s["id"], build_slice_prompt(run, s, plan), **kwargs))
    return handles

async def run_fanout(run, plan: dict, repo_root: str = ".",
                     max_seconds: int = 1800) -> dict:
    """Full fan-out: validate, plan, dispatch tracked waves (≤8 handles) with
    one retry for failed slices, record results on the board. Returns the
    join manifest."""
    import time
    validate_slice_plan(run, plan, repo_root=repo_root)
    plan = json.loads(json.dumps(plan))
    for s in plan["slices"]:
        s["_mode"] = plan["mode"]
    plan_slices(run, plan)

    deadline = time.monotonic() + max_seconds
    results: dict[str, dict] = {}
    batch = list(plan["slices"])
    attempt = 1
    while batch and attempt <= 2:
        if time.monotonic() > deadline:
            for s in batch:
                results.setdefault(s["id"], {"status": "failed",
                                             "error": "deadline_exhausted"})
            batch = []
            break
        next_batch = []
        for wave in _waves(batch):
            handles = _spawn_wave(run, wave, plan, attempt)
            raw_results = wait_wave(handles, timeout=WAVE_TIMEOUT, raise_errors=False)
            for s, res in zip(wave, raw_results):
                if isinstance(res, Exception):
                    next_batch.append(s)
                    continue
                try:
                    results[s["id"]] = _record_slice_result(
                        run, s, res, "ok" if attempt == 1 else "ok_after_retry")
                    ev = results[s["id"]]["artifact"] or run.uri("slices.json")
                    run.finish(s["id"], "verified", evidence=[ev], reason="")
                except (ValueError, KeyError, json.JSONDecodeError) as exc:
                    next_batch.append(s)
                    results[s["id"]] = {"status": "failed",
                                        "error": f"Invalid slice result: {exc}"}
        batch = next_batch
        attempt += 1

    still_failed = [sid for sid, r in results.items() if r["status"] == "failed"]
    manifest_uri = run.uri("join-manifest.json")
    write(manifest_uri, json.dumps({
        sid: {k: v for k, v in r.items() if k != "error"} | ({"error": r["error"]} if "error" in r else {})
        for sid, r in results.items()
    }, indent=2))

    if still_failed:
        failed_esc = html.escape(", ".join(still_failed))
        form_html = f"""<form>
          <p><strong>Action:</strong> Handle failed fan-out slices after 1 retry: <code>{failed_esc}</code></p>
          <p><strong>Risk:</strong> Integration will be incomplete without the failed slices.</p>
          <p><strong>Evidence:</strong> <code>{manifest_uri}</code></p>
          <fieldset>
            <legend>How should the join proceed?</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort join and inspect failed slices (recommended)</label>
            <label><input type="radio" name="decision" value="partial"> Synthesize completed slices only and flag gaps</label>
          </fieldset>
        </form>"""
        decision = await ask_decision(form_html, {"abort", "partial"}, default="abort")
        if decision != "partial":
            return {"outcome": "aborted", "failed_slices": still_failed,
                    "results": results, "manifest": manifest_uri}
        return {"outcome": "partial", "failed_slices": still_failed,
                "results": results, "manifest": manifest_uri}

    return {"outcome": "ok", "failed_slices": [], "results": results, "manifest": manifest_uri}
```

### Phase 3 Integration Controller (definitions, `eval` Python)

```python
JOIN_REVIEW_SCHEMA = {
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

async def integrate_join(run, result: dict, mode: str,
                         combined_check_cmds: list[str] | None = None,
                         timeout: int = 240) -> dict:
    """Phase 3 inside the SAME run: tracked join task, fresh reviewer verdict,
    scoped combined checks for write mode; lead-side dedup for discovery.
    `mode` is the fan-out plan mode ('write' or 'read_only_discovery')."""
    import time
    manifest = result["manifest"]
    results = result["results"]
    deadline = time.monotonic() + timeout
    deps = [sid for sid, r in results.items() if r.get("relevant")]
    run.plan("join", "Integrate fan-out slices and grade against contracts",
             "task", owned_paths=(), depends_on=deps)
    run.finish("join", "in_progress", reason="")

    if result.get("outcome") == "partial":
        gaps = result.get("failed_slices", [])
        report = ("# Join report (PARTIAL — explicit gaps)\n\n"
                  f"Missing slices: {', '.join(gaps)}\n\n"
                  "This synthesis is opt-in partial and is NOT a verified delivery.\n")
        write(run.uri("report.md"), report)
        run.finish("join", "blocked", evidence=[run.uri("report.md")],
                   reason=f"partial_synthesis_gaps: {gaps}")
        return {"outcome": "partial", "gaps": gaps}

    artifacts = [r["artifact"] for r in results.values() if r.get("artifact")]

    if mode == "read_only_discovery":
        findings = []
        for a in artifacts:
            try:
                findings.append(f"## {a}\n{read(a)}")
            except Exception:
                continue
        write(run.uri("report.md"),
              "# Unified discovery report\n\n" + "\n\n".join(findings) +
              "\n\nFindings deduplicated by the lead; no production files written.")
        run.finish("join", "verified", evidence=[run.uri("report.md")], reason="")
        return {"outcome": "ok", "report": run.uri("report.md")}

    integrator_prompt = (
        f"Swarm run {run.run_id} join: reconcile the fan-out slices listed below "
        f"against {run.uri('contracts.md')}; run the combined cross-slice checks "
        f"{combined_check_cmds or []} and fix merge/interface conflicts inside the "
        "slices' declared scope only. Do not delegate. Summarize what you integrated "
        "and the check output."
    )
    h = run.spawn("join", integrator_prompt, agent="task")
    try:
        run_bounded(h, deadline)
    except TimeoutError:
        run.finish("join", "blocked", reason="join_timeout")
        return {"outcome": "blocked", "reason": "join_timeout"}

    oracle = run_oracle_checks(combined_check_cmds or [])
    defects_uri = run.uri("join-defects.json")
    if not oracle["passed"]:
        write(defects_uri, json.dumps(oracle["failures"], indent=2))

    review_prompt = (
        f"Fresh skeptical review of the integrated fan-out result for run {run.run_id}. "
        f"Read {run.uri('contracts.md')}, {manifest}, and the slice artifacts; inspect the "
        "integrated tree. Controller combined checks already ran: "
        f"{oracle['checks_run']}. Require directly observed evidence for every pass claim. "
        "Return strict JoinReview JSON."
    )
    rh = run.spawn("join", review_prompt, agent="reviewer",
                   schema=JOIN_REVIEW_SCHEMA, schema_mode="strict")
    try:
        verdict = parse_json(run_bounded(rh, deadline))
    except TimeoutError:
        run.finish("join", "blocked", reason="join_review_timeout")
        return {"outcome": "blocked", "reason": "join_review_timeout"}

    if verdict["status"] == "pass" and not verdict["blocking_defects"] and \
       verdict["checks_run"] and oracle["passed"]:
        run.finish("join", "verified",
                   evidence=[manifest] if oracle["passed"] else [manifest, defects_uri],
                   reason="")
        return {"outcome": "ok", "verdict": verdict}
    run.finish("join", "blocked",
               evidence=[manifest], reason="join_review_failed")
    return {"outcome": "blocked", "verdict": verdict}
```

## Phase 3: Integrator Join (same run)

When `result["outcome"] in {"ok", "partial"}` **inside the same `with SwarmRun(...)` block**:

- **Write slices:** register a tracked `join` task (`run.plan("join", ...)`, depends on every slice row), spawn one fresh **Integrator** (`task`) via `run.spawn` pointing at the run's `slices.json`, `join-manifest.json`, and every slice artifact. The Integrator reconciles against the run's `contracts.md` artifact. Then the lead runs the full cross-slice test/build command in `eval` via `run_oracle_checks` and verifies zero merge or interface conflicts. Finally a **fresh `reviewer`** (tracked task, no write claims) grades the integrated result against the contracts; aggregate its verdict into the `join` row before `run.finish("join", "verified", ...)`.
- **Read-Only Partitioned Discovery:** fast-skip slices with `relevant: false`; the lead deduplicates the cited findings across relevant discovery artifacts, without writing production files or spawning a builder, and writes the unified report to the run's `report.md` artifact with slice citations. Opt-in `partial` synthesis must list explicit gaps and is never a verified delivery.

## Top-Level Invocation (`py`)

```py
# Prerequisite: shared eval-helpers.md definitions loaded. SLICE_PLAN, MODE,
# and (write mode) CONTRACTS_TEXT are passed as arguments, not kernel globals.
with SwarmRun("<task summary>", topology="fanout-join") as run:
    if MODE == "write":
        write(run.uri("contracts.md"), CONTRACTS_TEXT)
    result = await run_fanout(run, SLICE_PLAN)
    if result["outcome"] in {"ok", "partial"}:
        await integrate_join(run, result, MODE,
                             combined_check_cmds=COMBINED_CHECK_CMDS)  # Phase 3, same run
print(json.dumps(result, indent=2))
print(json.dumps(run.final_outcome, indent=2))
```

## Completion Criterion

- `validate_slice_plan(run, plan)` passed and the full writer set was preflighted before dispatch,
- Every slice reached `ok` / `ok_after_retry` / `skipped_irrelevant` (or the user explicitly approved `partial` via Tier 2 `ask`),
- The Integrator reconciled every artifact in the run's `join-manifest.json` (evidence only — status lives on the board), and
- Combined cross-slice verification passed with a fresh reviewer verdict (write mode) or unified synthesis with explicit gaps (read-only discovery mode).