# Pattern: Fan-Out & Join

Split work into independent slices, execute workers in parallel with bounded retry, and synthesize through a single Integrator. Supports two modes: **Contract-Locked Write Slices** (2–5 slices) and **Read-Only Partitioned Discovery** (isolated read-only scouts).

## Phase 1: Contracts & Slice Plan (`local://contracts.md` + `local://slices.json`)

1. **For parallel write slices (`mode = "write"`):** write `local://contracts.md` FIRST locking every shared interface, type, error format, and naming convention so parallel writers cannot make conflicting implicit decisions. Cap parallel write slices at **2–5** (coordination overhead scales super-linearly beyond 4–5 writers).
2. **For Read-Only Partitioned Discovery (`mode = "read_only_discovery"`):** partition large repos, logs, or doc corpora into disjoint read-only scopes; each `scout` worker writes isolated findings to `local://discovery-<id>.md` (avoiding mutable shared-board contamination) before Integrator synthesis.
3. Write `local://slices.json` conforming to `SLICE_PLAN_SCHEMA` and validate it in the controller before spawning any worker.

**Done when:** `validate_slice_plan(plan)` passes (write mode: 2–5 slices, zero `owned_paths` overlap including parent/child paths, non-empty `local://contracts.md`; discovery mode: 2+ read-only slices with distinct `local://discovery-<id>.md` outputs).

## Phase 2: Parallel Dispatch

Select the dispatch primitive by batch size:

- **2–5 write slices / 2–8 read-only slices (default):** use tracked `agent()` handles in `eval` with `wait_wave(..., raise_errors=False)` and a single retry for failed slices.
  - Read-only discovery/audits: pass `agent="scout"` (or `"reviewer"` / `"security-reviewer"`).
  - Concurrent code edits: set `isolated=True` (requires `task.isolation.enabled`) so parallel worktrees stay clean; omit `isolated` when worktrees are disabled and paths are strictly disjoint with no shared lockfiles/build artifacts.
- **9+ uniform read-only items:** use `workpool(agent="scout", name="fanout", context="Read local://slices.json", fresh_agents=True)`. Call `pool.push(*items)` with the full batch before the first drain (the first full drain closes the pool; a later wave requires a new pool), then leave `eval` and call the `wait` tool.

### Tracked Batch Controller (`eval`, Python)

Load [`eval-helpers.md`](eval-helpers.md) once in the Python `eval` session; wave deadlines are enforced via `wait_wave`.

```python
import html
import json
import posixpath
from pathlib import PurePosixPath

MIN_SLICES = 2
MAX_WRITE_SLICES = 5
WAVE_TIMEOUT = 300

SLICE_PLAN_SCHEMA = {
    "type": "object",
    "required": ["mode", "contracts_artifact", "slices"],
    "additionalProperties": False,
    "properties": {
        "mode": {"type": "string", "enum": ["write", "read_only_discovery"]},
        "contracts_artifact": {"type": "string"},
        "slices": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "required": ["id", "owned_paths", "goal", "output_artifact", "verify_cmd"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "agent": {"type": "string"},
                    "isolated": {"type": "boolean"},
                    "owned_paths": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "goal": {"type": "string"},
                    "output_artifact": {"type": "string"},
                    "verify_cmd": {"type": "string"},
                },
            },
        },
    },
}

SLICE_RESULT_SCHEMA = {
    "type": "object",
    "required": ["relevant", "artifact", "assumptions", "checks_run"],
    "additionalProperties": False,
    "properties": {
        "relevant": {"type": "boolean"},
        "artifact": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "checks_run": {"type": "array", "items": {"type": "string"}},
    },
}

SLICE_PLAN = {
    "mode": "write",  # or "read_only_discovery"
    "contracts_artifact": "local://contracts.md",
    "slices": [
        # Populate from local://slices.json:
        # {"id": "api", "agent": "task", "isolated": True, "owned_paths": ["src/api"],
        #  "goal": "...", "output_artifact": "local://slice-api.md", "verify_cmd": "pytest tests/api"},
    ],
}

def _paths_overlap(a: str, b: str) -> bool:
    na = posixpath.normpath(a.strip().replace("\\", "/") or ".")
    nb = posixpath.normpath(b.strip().replace("\\", "/") or ".")
    pa = PurePosixPath(na)
    pb = PurePosixPath(nb)
    return pa == pb or pa in pb.parents or pb in pa.parents

def validate_slice_plan(plan: dict) -> None:
    mode = plan.get("mode")
    if mode not in {"write", "read_only_discovery"}:
        raise ValueError(f"Unsupported fan-out mode: {mode!r}")
    slices = plan.get("slices") or []
    if len(slices) < MIN_SLICES:
        raise ValueError(f"Fan-out requires at least {MIN_SLICES} slices, got {len(slices)}")

    seen_ids: set[str] = set()
    seen_artifacts: set[str] = set()
    for s in slices:
        sid = s.get("id", "").strip()
        if not sid or sid in seen_ids:
            raise ValueError(f"Duplicate or empty slice id: {sid!r}")
        seen_ids.add(sid)
        art = s.get("output_artifact", "").strip()
        if not art or art in seen_artifacts:
            raise ValueError(f"Duplicate or empty output_artifact for slice {sid!r}")
        seen_artifacts.add(art)
        if not s.get("owned_paths"):
            raise ValueError(f"Slice {sid!r} must declare non-empty owned_paths")

    if mode == "write":
        if len(slices) > MAX_WRITE_SLICES:
            raise ValueError(
                f"Write fan-out capped at {MAX_WRITE_SLICES} slices (got {len(slices)}); "
                "use phased-backlog.md for larger builds."
            )
        contracts_path = (plan.get("contracts_artifact") or "").strip()
        if not contracts_path:
            raise ValueError("Write fan-out requires contracts_artifact (local://contracts.md)")
        try:
            contracts_text = str(read(contracts_path)).strip()
        except Exception as exc:
            raise ValueError(f"Missing upfront contract artifact {contracts_path!r}") from exc
        if not contracts_text:
            raise ValueError(f"Contract artifact {contracts_path!r} is empty")

        claimed: list[tuple[str, str]] = []
        for s in slices:
            for p in s["owned_paths"]:
                for other_sid, other_p in claimed:
                    if other_sid != s["id"] and _paths_overlap(p, other_p):
                        raise ValueError(
                            f"Overlapping owned_paths between {s['id']!r} ({p}) and {other_sid!r} ({other_p})"
                        )
                claimed.append((s["id"], p))

def build_slice_prompt(s: dict, plan: dict) -> str:
    if plan["mode"] == "read_only_discovery":
        return (
            f"Read-only discovery slice '{s['id']}': inspect ONLY {s['owned_paths']}. "
            f"Goal: {s['goal']}. Do not edit repo files. Write isolated structured findings "
            f"with file:line citations to {s['output_artifact']} (or set relevant=false if nothing matches). "
            "Return strict SliceResult JSON (relevant, artifact, assumptions, checks_run)."
        )
    return (
        f"Write slice '{s['id']}': read {plan['contracts_artifact']} first and adhere strictly to all "
        f"shared interfaces. Edit ONLY {s['owned_paths']}. Goal: {s['goal']}. "
        + (f"Run slice check `{s['verify_cmd']}`. " if s.get("verify_cmd") else "")
        + f"Write concise summary and verification output to {s['output_artifact']}. "
        "Return strict SliceResult JSON (relevant, artifact, assumptions, checks_run)."
    )

def spawn_slice(s: dict, plan: dict, attempt: int):
    kwargs = {
        "label": f"slice-{s['id']}-a{attempt}",
        "schema": SLICE_RESULT_SCHEMA,
        "schema_mode": "strict",
    }
    default_agent = "scout" if plan["mode"] == "read_only_discovery" else "task"
    kwargs["agent"] = s.get("agent") or default_agent
    if plan["mode"] == "write" and s.get("isolated") is not None:
        kwargs["isolated"] = s["isolated"]
    return agent(build_slice_prompt(s, plan), **kwargs)

# Assumes parse_json, wait_wave, and ask_decision from eval-helpers.md are loaded.
def run_wave(slices: list[dict], plan: dict, attempt: int):
    handles = [spawn_slice(s, plan, attempt) for s in slices]
    return wait_wave(handles, timeout=WAVE_TIMEOUT, raise_errors=False)

def _record_slice_result(s: dict, raw_res, status_ok: str) -> dict:
    parsed = parse_json(raw_res)
    return {
        "status": "skipped_irrelevant" if not parsed["relevant"] else status_ok,
        "relevant": bool(parsed["relevant"]),
        "artifact": parsed["artifact"] or s["output_artifact"],
        "assumptions": parsed["assumptions"],
        "checks_run": parsed["checks_run"],
    }

async def run_fanout(plan: dict) -> dict:
    validate_slice_plan(plan)
    slices = plan["slices"]
    write("local://slices.json", json.dumps(plan, indent=2))

    first_pass = run_wave(slices, plan, attempt=1)
    results = {}
    failed = []

    for s, res in zip(slices, first_pass):
        if isinstance(res, Exception):
            failed.append(s)
            continue
        try:
            results[s["id"]] = _record_slice_result(s, res, "ok")
        except (ValueError, KeyError, json.JSONDecodeError):
            failed.append(s)

    if failed:
        retry_pass = run_wave(failed, plan, attempt=2)
        for s, res in zip(failed, retry_pass):
            if isinstance(res, Exception):
                results[s["id"]] = {"status": "failed", "error": str(res)}
                continue
            try:
                results[s["id"]] = _record_slice_result(s, res, "ok_after_retry")
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                results[s["id"]] = {"status": "failed", "error": f"Invalid slice JSON: {exc}"}
    write("local://join-manifest.md", json.dumps(results, indent=2))
    still_failed = [sid for sid, r in results.items() if r["status"] == "failed"]

    if still_failed:
        failed_esc = html.escape(", ".join(still_failed))
        form_html = f"""<form>
          <p><strong>Action:</strong> Handle failed fan-out slices after 1 retry: <code>{failed_esc}</code></p>
          <p><strong>Risk:</strong> Integration will be incomplete without the failed slices.</p>
          <p><strong>Evidence:</strong> <code>local://join-manifest.md</code></p>
          <fieldset>
            <legend>How should the join proceed?</legend>
            <label><input type="radio" name="decision" value="abort" checked> Abort join and inspect failed slices (recommended)</label>
            <label><input type="radio" name="decision" value="partial"> Synthesize completed slices only and flag gaps</label>
          </fieldset>
        </form>"""
        decision = await ask_decision(form_html, {"abort", "partial"}, default="abort")
        if decision != "partial":
            return {"outcome": "aborted", "failed_slices": still_failed, "results": results}
        return {"outcome": "partial", "failed_slices": still_failed, "results": results}

    return {"outcome": "ok", "failed_slices": [], "results": results}

result = await run_fanout(SLICE_PLAN)
print(json.dumps(result, indent=2))
```

## Phase 3: Integrator Join

When `result["outcome"] in {"ok", "partial"}`, spawn one fresh **Integrator** (`task` for write slices; lead synthesis or `scout` for read-only discovery) pointing at `local://slices.json`, `local://join-manifest.md`, and every slice artifact (`local://slice-<id>.md` or `local://discovery-<id>.md`):
- **Write slices:** reconcile against `local://contracts.md`, run the full cross-slice test/build command in `eval`, and verify zero merge or interface conflicts.
- **Read-Only Partitioned Discovery:** fast-skip slices with `relevant: false`, deduplicate findings across relevant `local://discovery-<id>.md` artifacts, and write the unified report to `local://report.md` (or target output path) with slice citations.

## Completion Criterion

- `validate_slice_plan(plan)` passed before dispatch,
- Every slice reached `ok` / `ok_after_retry` / `skipped_irrelevant` (or the user explicitly approved `partial` via Tier 2 `ask`),
- The Integrator reconciled every artifact in `local://join-manifest.md`, and
- Combined cross-slice verification passed (write mode) or unified synthesis is written (read-only discovery mode).
