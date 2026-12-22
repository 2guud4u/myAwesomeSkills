# Shared `eval` Controller Helpers

Load these helpers once at the top of any Python `eval` controller session (persistent across cells). Cell timeout counts only local Python work and excludes `agent()`/`wait()` waits, so enforce wall-clock budgets on subagents via `run_bounded(...)` and `wait_wave(...)`.

Definitions only: reading this file never runs anything. Load these definitions *before* invoking an outer run, then invoke pattern code inside `with SwarmRun(...) as run:` (see `SKILL.md` Step 3). Pass task-specific commands and plans as arguments, never stale kernel globals.

```python
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import time
import uuid
from pathlib import PurePosixPath

def parse_json(raw) -> dict:
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object, got {type(data).__name__}")
    return data

CLEANUP_DEADLINE_SECONDS = 5.0

def run_bounded(handle, deadline: float):
    """Wait for one handle against an absolute deadline. On expiry raise
    TimeoutError WITHOUT cancelling — settlement is cancel_and_settle's job,
    so no handle is ever cancelled outside the run's cleanup path."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Wall-clock budget exhausted")
    return handle.wait(timeout=remaining)

def wait_wave(handles: list, timeout: float, raise_errors: bool = False) -> list:
    """Wave barrier. On timeout returns one outcome per handle (cancelling
    unfinished ones) instead of leaving handles unsettled."""
    try:
        return wait(handles, timeout=timeout, raise_errors=raise_errors)
    except TimeoutError:
        outcomes = []
        for h in handles:
            if h.done():
                try:
                    outcomes.append(h.wait(timeout=1))
                except Exception as exc:
                    outcomes.append(exc)
            else:
                try:
                    h.cancel()
                except Exception:
                    pass
                outcomes.append(TimeoutError(f"{getattr(h, 'id', 'handle')} timed out"))
        if raise_errors:
            raise TimeoutError("Wave timed out before all handles completed")
        return outcomes

def cancel_and_settle(handles: list, deadline: float | None = None) -> dict:
    """Cancel every unfinished handle, then confirm settlement against ONE
    shared cleanup deadline. Attempts every cancellation even if one fails.
    Returns {"unsettled": [handle, ...], "errors": [(handle, exc), ...]}."""
    if deadline is None:
        deadline = time.monotonic() + CLEANUP_DEADLINE_SECONDS
    errors: list[tuple] = []
    for h in handles:
        if h.done():
            continue
        try:
            h.cancel()
        except Exception as exc:
            errors.append((h, exc))
    unsettled: list = []
    for h in handles:
        if h.done():
            continue
        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                h.wait(timeout=remaining)
            except Exception as exc:
                errors.append((h, exc))
        if not h.done():
            unsettled.append(h)
    return {"unsettled": unsettled, "errors": errors}

_NON_GIT_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}
_NON_GIT_MAX_BYTES = 5 * 1024 * 1024

def repo_state_hash(repo_dir: str = ".") -> str:
    q = shlex.quote(repo_dir)
    in_git = False
    try:
        in_git = (sh(f"git -C {q} rev-parse --is-inside-work-tree") or "").strip() == "true"
    except Exception:
        in_git = False

    h = hashlib.sha256()
    if in_git:
        try:
            head = (sh(f"git -C {q} rev-parse HEAD") or "").strip()
        except Exception:
            head = ""
        status = sh(f"git -C {q} status --porcelain -uall") or ""
        diff = sh(f"git -C {q} diff") or ""
        cached = sh(f"git -C {q} diff --cached") or ""
        untracked_raw = subprocess.run(
            ["git", "-C", repo_dir, "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            check=True,
        ).stdout
        for tag, text in (("HEAD", head), ("STATUS", status), ("DIFF", diff), ("CACHED", cached)):
            h.update(f"{tag}\0".encode("utf-8"))
            h.update(text.encode("utf-8", "surrogateescape"))
            h.update(b"\0")
        h.update(b"UNTRACKED\0")
        for raw_rel in sorted(p for p in untracked_raw.split(b"\x00") if p):
            rel = os.fsdecode(raw_rel)
            full = os.path.join(repo_dir, rel)
            h.update(raw_rel + b"\0")
            try:
                if os.path.islink(full):
                    h.update(b"L\0" + os.readlink(full).encode("utf-8", "surrogateescape"))
                elif os.path.isfile(full):
                    h.update(b"F\0")
                    with open(full, "rb") as fh:
                        while chunk := fh.read(65536):
                            h.update(chunk)
            except OSError as exc:
                h.update(f"ERR:{type(exc).__name__}".encode("utf-8"))
            h.update(b"\0")
        return h.hexdigest()

    h.update(b"NON-GIT\0")
    for root, dirnames, filenames in os.walk(repo_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _NON_GIT_SKIP_DIRS)
        for name in sorted(filenames):
            full = os.path.join(root, name)
            rel = os.path.relpath(full, repo_dir)
            h.update(rel.encode("utf-8", "surrogateescape") + b"\0")
            try:
                if os.path.islink(full):
                    h.update(b"L\0" + os.readlink(full).encode("utf-8", "surrogateescape"))
                else:
                    st = os.stat(full)
                    if st.st_size > _NON_GIT_MAX_BYTES:
                        h.update(f"BIG:{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
                    else:
                        h.update(b"F\0")
                        with open(full, "rb") as fh:
                            while chunk := fh.read(65536):
                                h.update(chunk)
            except OSError as exc:
                h.update(f"ERR:{type(exc).__name__}".encode("utf-8"))
            h.update(b"\0")
    return h.hexdigest()

VALID_ROW_STATUSES = {"pending", "in_progress", "verified", "blocked", "cancelled"}
_ROW_TRANSITIONS = {
    "pending": {"in_progress", "blocked", "cancelled"},
    "in_progress": {"verified", "pending", "blocked", "cancelled"},
}

_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

def validate_backlog_dag(rows: list[dict], id_key: str = "id", dep_key: str = "depends_on") -> None:
    """Shared DAG validation for the run board and every pattern that plans
    dependent work. Rejects empty, duplicate, self, unknown, and cyclic
    dependencies."""
    if not rows:
        raise ValueError("Plan must contain at least one row")
    all_ids: set[str] = set()
    for r in rows:
        rid = r.get(id_key)
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError(f"Row has empty or invalid id: {rid!r}")
        if rid in all_ids:
            raise ValueError(f"Duplicate row id: {rid!r}")
        all_ids.add(rid)
    in_degree: dict[str, int] = {r[id_key]: 0 for r in rows}
    dependents: dict[str, list[str]] = {r[id_key]: [] for r in rows}
    for r in rows:
        rid = r[id_key]
        seen_deps: set[str] = set()
        for dep in r.get(dep_key) or []:
            if dep not in all_ids:
                raise ValueError(f"Row {rid!r} depends on unknown row {dep!r}")
            if dep == rid:
                raise ValueError(f"Row {rid!r} depends on itself")
            if dep not in seen_deps:
                seen_deps.add(dep)
                in_degree[rid] += 1
                dependents[dep].append(rid)
    queue = [rid for rid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        curr = queue.pop()
        visited += 1
        for nxt in dependents[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited != len(all_ids):
        cycle_nodes = sorted(rid for rid, deg in in_degree.items() if deg > 0)
        raise ValueError(f"Cycle detected in dependencies: {cycle_nodes}")

def validate_status_transition(current: str, new_status: str) -> None:
    allowed = _ROW_TRANSITIONS.get(current, set())
    if new_status not in allowed:
        raise ValueError(f"Invalid status transition: {current!r} -> {new_status!r}")

def _norm_writer_path(p: str) -> str:
    """Normalize a declared repo-relative writer path; reject invalid claims."""
    raw = (p or "").strip()
    if not raw:
        raise ValueError("Writer claim must be non-empty")
    if any(ch in raw for ch in "*?[]\x00"):
        raise ValueError(f"Writer path contains wildcards or control chars: {raw!r}")
    flat = raw.replace("\\", "/")
    if posixpath.isabs(flat) or re.match(r"^[A-Za-z]:", flat):
        raise ValueError(f"Writer path must be repo-relative, got absolute: {raw!r}")
    norm = posixpath.normpath(flat)
    if norm in {".", "/", ""}:
        raise ValueError(f"Writer path must not claim the repo root: {raw!r}")
    if norm == ".." or norm.startswith("../"):
        raise ValueError(f"Writer path escapes the working root: {raw!r}")
    return norm

def paths_overlap(a: str, b: str, case_insensitive: bool = False) -> bool:
    na = _norm_writer_path(a)
    nb = _norm_writer_path(b)
    if case_insensitive:
        na, nb = na.lower(), nb.lower()
    pa, pb = PurePosixPath(na), PurePosixPath(nb)
    return pa == pb or pa in pb.parents or pb in pa.parents

def workspace_case_insensitive(root: str = ".") -> bool:
    probe = f".swarm_case_probe_{uuid.uuid4().hex}"
    try:
        os.mkdir(os.path.join(root, probe))
    except FileExistsError:
        return True
    except OSError:
        return False
    try:
        os.rmdir(os.path.join(root, probe))
        return False
    except OSError:
        return False

def _resolve_existing(path: str, root: str) -> str:
    """Resolve symlinks of the longest existing prefix against root and
    reject escapes. Returns the root-relative posix path of `path` with the
    existing prefix resolved through symlinks ('.' only when path is root)."""
    full = os.path.normpath(os.path.join(root, path))
    root_real = os.path.realpath(root)
    prefix, rest = full, []
    while not os.path.exists(prefix):
        head, tail = os.path.split(prefix)
        if head == prefix:
            break
        rest.insert(0, tail)
        prefix = head
    try:
        real_prefix = os.path.realpath(prefix)
    except OSError:
        real_prefix = prefix
    if os.path.commonpath([real_prefix, root_real]) != root_real:
        raise ValueError(f"Writer path resolves outside the working root: {path!r}")
    resolved = os.path.join(os.path.relpath(real_prefix, root_real), *rest) \
        if rest else os.path.relpath(real_prefix, root_real)
    resolved = posixpath.normpath(resolved.replace(os.sep, "/"))
    return resolved

def validate_writer_claims(claims: list, root: str = ".",
                           case_insensitive: bool | None = None) -> None:
    """Preflight the whole concurrent writer set before the first launch.
    claims: [(task_id, [repo-relative paths]), ...]. Equal, ancestor,
    descendant, alias, and escaping claims conflict. Two claims from the
    same task_id never conflict (one lane, one logical owner)."""
    if case_insensitive is None:
        case_insensitive = workspace_case_insensitive(root)
    resolved = []
    for task_id, paths in claims:
        if not paths:
            raise ValueError(f"Task {task_id!r} declares no owned_paths")
        for p in paths:
            norm = _norm_writer_path(p)
            rel = _resolve_existing(norm, root)
            if rel == ".":
                raise ValueError(f"Writer path claims the repo root: {p!r}")
            resolved.append((task_id, norm, rel))
    for i in range(len(resolved)):
        for j in range(i + 1, len(resolved)):
            tid_a, norm_a, rel_a = resolved[i]
            tid_b, norm_b, rel_b = resolved[j]
            if tid_a == tid_b:
                continue
            if paths_overlap(rel_a, rel_b, case_insensitive) or \
               paths_overlap(norm_a, norm_b, case_insensitive):
                raise ValueError(
                    f"Overlapping writer claims: {tid_a!r} ({norm_a!r}) vs "
                    f"{tid_b!r} ({norm_b!r})"
                )

def next_ready_row(board: dict) -> dict | None:
    """First pending row whose dependencies are all satisfied (verified, or
    cancelled with reason 'superseded'); superseded rows never block."""
    satisfied = {r["id"] for r in board["rows"]
                 if r["status"] == "verified" or
                 (r["status"] == "cancelled" and r.get("reason") == "superseded")}
    for r in board["rows"]:
        if r["status"] == "pending" and all(
            dep in satisfied for dep in (r.get("depends_on") or [])
        ):
            return r
    return None

def run_oracle_checks(
    commands: list[str],
    timeout: int = 120,
    cwd: str | None = None,
    stop_on_failure: bool = False,
) -> dict:
    checks_run: list[str] = []
    failures: list[dict] = []
    for raw_cmd in commands:
        cmd = raw_cmd.strip()
        if not cmd:
            continue
        exec_cmd = f"cd {shlex.quote(cwd)} && ( {cmd} )" if cwd else cmd
        checks_run.append(cmd)
        try:
            sh(exec_cmd, timeout=timeout)
        except Exception as exc:
            rc = getattr(exc, "exit_code", None)
            failures.append({
                "command": cmd,
                "exit_code": int(rc) if rc is not None else 1,
                "output": str(getattr(exc, "output", str(exc)))[-2000:],
            })
            if stop_on_failure:
                break
    return {
        "passed": len(failures) == 0,
        "checks_run": checks_run,
        "failures": failures,
    }

async def ask_decision(form_html: str, allowed: set[str], default: str = "abort") -> str:
    try:
        ans = await tool.ask({"html": form_html})
    except Exception:
        return default
    val = ans.get("decision") if isinstance(ans, dict) else None
    return val if val in allowed else default


class SwarmRun:
    """One run boundary around all multi-agent work (SKILL.md Step 3).

    Usage:

        with SwarmRun("<task summary>", topology="<gate name>") as run:
            result = await run_<pattern>(run, ...)

    - `run.uri(name)` -> `local://swarm-<uuid4hex>-<name>`: the ONLY way to
      name artifacts. Every actual read/write, prompt, evidence link, and
      input plan uses it. Fresh uuid per invocation: no shared state, no
      stale artifacts across runs.
    - `run.plan(...)` registers pending rows on the run's `board.json`
      before dispatch; `run.finish(...)` is the only status transition path.
      Workers return evidence, never edit status.
    - `run.spawn(task_id, prompt, **agent_kwargs)` routes every worker and
      owns the handle (private; label-suffixed with the run id).
    - Context exit on every path — including early returns and exceptions —
      reconciles nonterminal rows, cancels only unfinished owned handles
      against one 5-second cleanup deadline, and writes a final outcome
      (`verified` / `blocked` / `partial` / `cancelled`). The final outcome
      is returned by `run.final_outcome` and must be reported, never hidden.
      Interrupts propagate after cleanup. Cleanup is NOT promised after a
      process kill.
    """

    def __init__(self, task: str, topology: str = "swarm"):
        self.run_id = uuid.uuid4().hex
        self.task = str(task)
        self.topology = str(topology)
        self.final_outcome: dict | None = None
        self._board: dict | None = None
        self._rows: dict[str, dict] = {}
        self._handles: dict[str, list] = {}
        self._artifacts: dict[str, str] = {}
        self._closed = False
        self._pending_interrupt: BaseException | None = None

    # --- artifacts -----------------------------------------------------
    def uri(self, name: str) -> str:
        n = (name or "").strip()
        if not _ARTIFACT_NAME_RE.match(n):
            raise ValueError(f"Invalid artifact name: {name!r}")
        return f"local://swarm-{self.run_id}-{n}"

    def board_uri(self) -> str:
        return self.uri("board.json")

    # --- planning ------------------------------------------------------
    def plan(self, task_id: str, goal: str, owner: str, *,
             owned_paths=(), depends_on=()) -> dict:
        tid = (task_id or "").strip()
        if not tid:
            raise ValueError("Task id must be non-empty")
        if tid in self._rows:
            raise ValueError(f"Duplicate task id in run: {tid!r}")
        row = {
            "id": tid,
            "goal": str(goal),
            "owner": str(owner),
            "owned_paths": [str(p) for p in owned_paths],
            "depends_on": [str(d) for d in depends_on],
            "status": "pending",
            "attempts": 0,
            "evidence": [],
            "reason": "",
        }
        self._rows[tid] = row
        self._board = {"run_id": self.run_id, "task": self.task,
                       "topology": self.topology, "outcome": "in_progress",
                       "rows": list(self._rows.values())}
        validate_backlog_dag(list(self._rows.values()))
        write(self.board_uri(), json.dumps(self._board, indent=2))
        return row

    def _sync_board(self, outcome: str | None = None):
        if self._board is None:
            self._board = {"run_id": self.run_id, "task": self.task,
                           "topology": self.topology, "outcome": outcome or "in_progress",
                           "rows": list(self._rows.values())}
        self._board["rows"] = list(self._rows.values())
        if outcome is not None:
            self._board["outcome"] = outcome
        write(self.board_uri(), json.dumps(self._board, indent=2))

    def _get(self, task_id: str) -> dict:
        row = self._rows.get(task_id)
        if row is None:
            raise KeyError(f"Unknown task id: {task_id!r} (plan it first)")
        return row

    def finish(self, task_id: str, status: str, *,
               evidence=(), reason: str = "") -> dict:
        row = self._get(task_id)
        current = row["status"]
        if status == current == "in_progress":
            return row  # idempotent re-assert while already working
        if status == "verified":
            if current != "in_progress":
                raise ValueError(
                    f"Task {task_id!r}: verified requires in_progress "
                    f"(got {current!r}); accepted work must finish, not re-open")
            ev = [str(e) for e in evidence]
            if not ev:
                raise ValueError(f"Task {task_id!r}: verified requires evidence")
        else:
            validate_status_transition(current, status)
            if current == "in_progress" and status == "pending" and not reason:
                raise ValueError(f"Task {task_id!r}: retry (-> pending) requires a reason")
        row["status"] = status
        row["reason"] = str(reason)
        if evidence:
            row["evidence"] = [str(e) for e in evidence]
        self._sync_board()
        return row

    def progress(self) -> dict:
        rows = list(self._rows.values())
        counts = {s: sum(1 for r in rows if r["status"] == s) for s in sorted(VALID_ROW_STATUSES)}
        return {"run_id": self.run_id, "total": len(rows), "counts": counts,
                "board": self.board_uri()}

    # --- dispatch ------------------------------------------------------
    def spawn(self, task_id: str, prompt: str, **agent_kwargs):
        row = self._get(task_id)
        if row["status"] != "in_progress":
            raise ValueError(
                f"Task {task_id!r} is {row['status']!r}; only in_progress tasks dispatch")
        label = agent_kwargs.pop("label", None)
        suffix = f"{task_id}-a{row['attempts']}"
        agent_kwargs["label"] = f"{label}-{suffix}-r{self.run_id[:8]}" if label else f"swarm-{suffix}"
        handle = agent(prompt, **agent_kwargs)
        self._handles.setdefault(task_id, []).append(handle)
        return handle

    # --- lifecycle -----------------------------------------------------
    def _cleanup(self) -> dict:
        all_handles = [h for hs in self._handles.values() for h in hs]
        result = cancel_and_settle(all_handles)
        for tid, hs in self._handles.items():
            settled = [h for h in hs if h.done()]
            if settled:
                self._handles[tid] = settled
        return result

    def _reconcile(self) -> str:
        unsettled = any(not h.done() for hs in self._handles.values() for h in hs)
        if unsettled:
            for row in self._rows.values():
                if row["status"] in {"pending", "in_progress"}:
                    row["status"] = "blocked"
                    row["reason"] = "cleanup_unconfirmed"
            return "blocked"
        rows = list(self._rows.values())
        if not rows:
            return "cancelled"
        required = [r for r in rows
                    if not (r["status"] == "cancelled" and r.get("reason") == "superseded")]
        if required and all(r["status"] == "verified" for r in required):
            return "verified"
        if any(r["status"] == "verified" for r in rows):
            return "partial"
        return "blocked"

    def __enter__(self) -> "SwarmRun":
        self._sync_board("in_progress")
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._closed:
            return False
        self._closed = True
        if exc_type is not None and issubclass(exc_type, BaseException) \
                and not issubclass(exc_type, Exception):
            self._pending_interrupt = exc
        try:
            cleanup = self._cleanup()
        except Exception:
            cleanup = {"unsettled": [h for hs in self._handles.values()
                                     for h in hs if not h.done()], "errors": []}
        if cleanup["unsettled"]:
            ids = [str(getattr(h, "id", None) or getattr(h, "handle", "?"))
                   for h in cleanup["unsettled"]]
            outcome = "blocked"
            reason = "cleanup_unconfirmed"
            for row in self._rows.values():
                if row["status"] in {"pending", "in_progress"}:
                    row["status"] = "blocked"
                    row["reason"] = reason
            self._sync_board(outcome)
            self.final_outcome = {"outcome": outcome, "reason": reason,
                                  "unsettled_handles": ids}
            return False
        if exc_type is not None:
            # Exception exit: nonterminal rows are not settled deliverables.
            for row in self._rows.values():
                if row["status"] in {"pending", "in_progress"} and not row["reason"]:
                    row["status"] = "blocked"
                    row["reason"] = f"run_exited: {exc_type.__name__}"
        outcome = self._reconcile()
        self._sync_board(outcome)
        self.final_outcome = {"outcome": outcome,
                              "board": self.board_uri(),
                              "progress": self.progress()}
        if self._pending_interrupt is not None:
            raise self._pending_interrupt
        return False
```
