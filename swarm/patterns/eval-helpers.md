# Shared `eval` Controller Helpers

Load these helpers once at the top of any Python `eval` controller session (persistent across cells). Cell timeout counts only local Python work and excludes `agent()`/`wait()` waits, so enforce wall-clock budgets on subagents via `run_bounded(...)` and `wait_wave(...)`.

```python
import hashlib
import json
import os
import shlex
import subprocess
import time

def parse_json(raw) -> dict:
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object, got {type(data).__name__}")
    return data

def run_bounded(handle, deadline: float):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        handle.cancel()
        raise TimeoutError("Wall-clock budget exhausted")
    try:
        return handle.wait(timeout=remaining)
    except TimeoutError:
        handle.cancel()
        raise

def wait_wave(handles: list, timeout: float, raise_errors: bool = False) -> list:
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
                h.cancel()
                outcomes.append(TimeoutError(f"{getattr(h, 'id', 'handle')} timed out"))
        if raise_errors:
            raise TimeoutError("Wave timed out before all handles completed")
        return outcomes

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
```
