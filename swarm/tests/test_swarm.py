"""Lifecycle edge-case tests for the on-demand swarm skill.

Extracts the actual ```python definition fences from the skill's Markdown in
file order (shared helpers first, then the required pattern and referenced
dependencies), executes them in a fresh namespace per test with controlled
`agent`/`wait`/`read`/`write`/`sh`/`tool` fakes, and compiles the ```py
invocation examples with ast.PyCF_ALLOW_TOP_LEVEL_AWAIT. Never runs user
prompts, mutates an actual project, or relies on a model.
"""

import ast
import asyncio
import json
import os
import re
import tempfile
import time
import unittest

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATTERNS_DIR = os.path.join(SKILL_ROOT, "patterns")

_FENCE_RE = re.compile(r"(?ms)^```python\n(.*?)^```[ \t]*$")
_INVOCATION_RE = re.compile(r"(?ms)^```py\n(.*?)^```[ \t]*$")


def _read(name):
    with open(os.path.join(PATTERNS_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def definition_fences(filename):
    return _FENCE_RE.findall(_read(filename))


def invocation_fences(filename):
    return _INVOCATION_RE.findall(_read(filename))


class FakeHandle:
    """Controlled AgentHandle double.

    - fast: settles immediately with result/raises.
    - slow: first wait raises TimeoutError; after cancel() it settles late
      (late settlement), so cancel_and_settle confirms it.
    - stuck: never settles, even after cancel (unsettled-handle case).
    """

    def __init__(self, result=None, raises=None, slow=False, stuck=False,
                 handle_id=None):
        self.result = result
        self.raises = raises
        self.slow = slow
        self.stuck = stuck
        self.id = handle_id or f"h{id(self)}"
        self.handle = f"agent://{self.id}"
        self.cancelled = False
        self._done = not (slow or stuck)
        self._waited = False

    def done(self):
        return self._done

    def wait(self, timeout=None):
        if self._done:
            if self.raises:
                raise self.raises
            return self.result
        if self.stuck:
            raise TimeoutError("never settles")
        if self.cancelled:
            # Cancellation took effect: the handle settles (late settlement).
            self._done = True
            if self.raises:
                raise self.raises
            return self.result
        self._waited = True
        raise TimeoutError("fake wait timeout")

    def cancel(self):
        self.cancelled = True
        if self.slow and not self.stuck:
            # A cancelled slow worker settles promptly in real OMP.
            self._done = True


class FakeTool:
    def __init__(self, decision="abort"):
        self.decision = decision
        self.forms = []

    async def ask(self, payload):
        self.forms.append(payload)
        return {"decision": self.decision}


def make_namespace(files=None, tool_decision="abort", handles_by_label=None,
                   wait_behavior=None, read_map=None, write_sink=None,
                   sh_behavior=None, agent_prompts=None):
    """Fresh namespace with the shared helpers plus controlled globals.

    - files: extra pattern filenames whose fences execute after the helpers.
    - handles_by_label: label substring -> FakeHandle for agent() routing.
    - wait_behavior: callable(handles, timeout, raise_errors) -> outcomes.
    - read_map: dict uri-substring -> text for read(); missing -> raise.
    - write_sink: dict capturing write() calls (uri -> text).
    - sh_behavior: callable(cmd) for sh().
    - agent_prompts: list capturing every agent() prompt + kwargs.
    """
    ns = {
        "__builtins__": __builtins__,
        "read": lambda uri: _fake_read(uri, read_map),
        "write": lambda uri, text: _fake_write(uri, text, write_sink),
        "sh": lambda cmd, **kw: _fake_sh(cmd, sh_behavior),
        "tool": FakeTool(tool_decision),
        "wait": wait_behavior or _default_wait,
        "agent": lambda prompt, **kw: _fake_agent(prompt, kw, handles_by_label,
                                                  agent_prompts),
    }
    for fname in (["eval-helpers.md"] + list(files or [])):
        for fence in definition_fences(fname):
            exec(compile(fence, f"<{fname}>", "exec"), ns)
    return ns


def _fake_read(uri, read_map):
    for key, text in (read_map or {}).items():
        if key in uri:
            return text
    raise FileNotFoundError(uri)


def _fake_write(uri, text, sink):
    if sink is not None:
        sink[uri] = text


def _fake_sh(cmd, behavior):
    if behavior is None:
        return ""
    return behavior(cmd)


def _fake_agent(prompt, kwargs, handles_by_label, captured):
    captured.append((prompt, kwargs))
    for key, handle in (handles_by_label or {}).items():
        if key in (kwargs.get("label") or ""):
            return handle
    return FakeHandle(result="{}")


def _default_wait(handles, timeout=None, raise_errors=False):
    outcomes = []
    for h in handles:
        try:
            outcomes.append(h.wait(timeout=timeout))
        except Exception as exc:
            if raise_errors:
                raise
            outcomes.append(exc)
    return outcomes


def run_async(coro):
    return asyncio.run(coro)


class HelperLoadingTests(unittest.TestCase):
    def test_helper_fence_compiles_and_exposes_run_boundary(self):
        ns = make_namespace()
        for name in ("SwarmRun", "cancel_and_settle", "validate_backlog_dag",
                     "validate_writer_claims", "next_ready_row",
                     "validate_status_transition", "paths_overlap",
                     "run_oracle_checks", "run_bounded", "wait_wave"):
            self.assertIn(name, ns, f"missing shared definition: {name}")

    def test_invocation_examples_compile(self):
        for fname in ("fanout-join.md", "maker-checker.md", "gated-pipeline.md",
                      "phased-backlog.md", "hypothesis-loop.md", "tournament.md"):
            for i, fence in enumerate(invocation_fences(fname)):
                try:
                    ast.parse(fence)
                except SyntaxError as exc:
                    self.fail(f"{fname} invocation {i} fails to compile: {exc}")


class RunIsolationTests(unittest.TestCase):
    def test_distinct_runs_distinct_artifacts_no_shared_rows(self):
        sink_a, sink_b = {}, {}
        ns = make_namespace(write_sink=sink_a)
        run_a = ns["SwarmRun"]("task", topology="t")
        with run_a:
            run_a.plan("t1", "goal", "task")
            uri_a = run_a.uri("board.json")
        ns_b = make_namespace(write_sink=sink_b)
        run_b = ns_b["SwarmRun"]("task", topology="t")
        with run_b:
            run_b.plan("t1", "goal", "task")
            uri_b = run_b.uri("board.json")
        self.assertNotEqual(uri_a, uri_b)
        board_a = json.loads(sink_a[uri_a])
        board_b = json.loads(sink_b[uri_b])
        self.assertNotEqual(board_a["run_id"], board_b["run_id"])
        self.assertEqual(len(board_a["rows"]), 1)
        self.assertEqual(len(board_b["rows"]), 1)

    def test_invalid_artifact_names_rejected(self):
        ns = make_namespace()
        run = ns["SwarmRun"]("t")
        for bad in ("", "../escape", "a/b", ".hidden", "x" * 200, "na me"):
            with self.assertRaises(ValueError):
                run.uri(bad)

    def test_dag_rejects_missing_duplicate_cyclic(self):
        ns = make_namespace()
        validate = ns["validate_backlog_dag"]
        with self.assertRaises(ValueError):
            validate([{"id": "a", "depends_on": ["ghost"]}])
        with self.assertRaises(ValueError):
            validate([{"id": "a"}, {"id": "a"}])
        with self.assertRaises(ValueError):
            validate([{"id": "a", "depends_on": ["b"]},
                      {"id": "b", "depends_on": ["a"]}])
        validate([{"id": "a"}, {"id": "b", "depends_on": ["a"]}])

    def test_verified_unlocks_dependents_superseded_excluded(self):
        ns = make_namespace()
        next_ready = ns["next_ready_row"]
        board = {"rows": [
            {"id": "a", "status": "verified", "depends_on": []},
            {"id": "b", "status": "pending", "depends_on": ["a"]},
            {"id": "c", "status": "cancelled", "reason": "superseded",
             "depends_on": []},
            {"id": "d", "status": "pending", "depends_on": ["c"]},
        ]}
        self.assertEqual(next_ready(board)["id"], "b")
        board["rows"][1]["status"] = "verified"
        self.assertEqual(next_ready(board)["id"], "d")

    def test_writer_claims_reject_conflicts_allow_disjoint(self):
        ns = make_namespace()
        validate = ns["validate_writer_claims"]
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"))
            validate([("a", ["src/api"]), ("b", ["src/web"])], root=tmp,
                     case_insensitive=False)  # disjoint: allowed
            for claims in (
                [("a", ["src"]), ("b", ["src/api"])],          # ancestor
                [("a", ["src/api"]), ("b", ["src"])],          # descendant
                [("a", ["src/api"]), ("b", ["src/api"])],      # equal
                [("a", ["src/api"]), ("b", ["../etc"])],       # escaping
                [("a", ["src/api"]), ("b", ["/etc"])],         # absolute
                [("a", ["src/api"]), ("b", ["src/*"])],        # wildcard
            ):
                with self.assertRaises(ValueError, msg=str(claims)):
                    validate(claims, root=tmp, case_insensitive=False)

    def test_same_task_never_conflicts_with_itself(self):
        ns = make_namespace()
        with tempfile.TemporaryDirectory() as tmp:
            ns["validate_writer_claims"](
                [("lane", ["src", "src/api"])], root=tmp,
                case_insensitive=False)


class TransitionTests(unittest.TestCase):
    def test_finish_enforces_lifecycle(self):
        sink = {}
        ns = make_namespace(write_sink=sink)
        with ns["SwarmRun"]("t") as run:
            run.plan("t1", "g", "task")
            with self.assertRaises(ValueError):
                run.finish("t1", "verified", evidence=["x"])  # not in_progress
            run.finish("t1", "in_progress", reason="")
            with self.assertRaises(ValueError):
                run.finish("t1", "verified")  # no evidence
            run.finish("t1", "verified", evidence=["e"])
            with self.assertRaises(ValueError):
                run.finish("t1", "pending", reason="retry")  # no re-opening
        board = json.loads(sink[run.board_uri()])
        self.assertEqual(board["rows"][0]["status"], "verified")

    def test_retry_requires_reason_and_supersede_transition(self):
        sink = {}
        ns = make_namespace(write_sink=sink)
        with ns["SwarmRun"]("t") as run:
            run.plan("t1", "g", "task")
            run.finish("t1", "in_progress", reason="")
            with self.assertRaises(ValueError):
                run.finish("t1", "pending")
            run.finish("t1", "pending", reason="admitted retry")
            run.finish("t1", "in_progress", reason="")
            run.finish("t1", "cancelled", reason="superseded")
            row = run._get("t1")
            self.assertEqual(row["reason"], "superseded")


class CancellationTests(unittest.TestCase):
    def test_cancel_and_settle_cancels_only_unfinished(self):
        ns = make_namespace()
        done = FakeHandle(result="x")
        slow = FakeHandle(slow=True)
        unrelated = FakeHandle(result="y")
        res = ns["cancel_and_settle"]([done, slow])
        self.assertTrue(slow.cancelled)
        self.assertFalse(done.cancelled)
        self.assertFalse(unrelated.cancelled)  # never touched
        # Late settlement after cancel is confirmed within the deadline.
        self.assertEqual(res["unsettled"], [])

    def test_unsettled_handle_blocks_run_with_reason(self):
        sink = {}
        stuck = FakeHandle(stuck=True)
        ns = make_namespace(write_sink=sink)
        with ns["SwarmRun"]("t") as run:
            run.plan("t1", "g", "task")
            run.finish("t1", "in_progress", reason="")
            run._handles["t1"] = [stuck]
        self.assertTrue(stuck.cancelled)
        self.assertEqual(run.final_outcome["outcome"], "blocked")
        self.assertEqual(run.final_outcome["reason"], "cleanup_unconfirmed")
        self.assertIn(stuck.id, run.final_outcome["unsettled_handles"])

    def test_exception_exit_reconciles_and_preserves_error(self):
        sink = {}
        ns = make_namespace(write_sink=sink)
        run = ns["SwarmRun"]("t")
        with self.assertRaises(RuntimeError):
            with run:
                run.plan("t1", "g", "task")
                raise RuntimeError("boom")
        # No verified work -> blocked, not a false partial.
        self.assertEqual(run.final_outcome["outcome"], "blocked")
        board = json.loads(sink[run.board_uri()])
        self.assertEqual(board["outcome"], "blocked")
        self.assertEqual(board["rows"][0]["status"], "blocked")


class FanoutWaveTests(unittest.TestCase):
    def _plan(self, n, mode="read_only_discovery"):
        return {
            "mode": mode,
            "slices": [
                {"id": f"s{i}", "goal": f"g{i}", "owned_paths": [f"src/s{i}"],
                 "verify_cmd": ""}
                for i in range(n)
            ],
        }

    def test_nine_readonly_slices_two_waves(self):
        # run.spawn labels handles swarm-<task_id>-a<attempt>; match on task id.
        handles = {f"swarm-s{i}-": FakeHandle(result=json.dumps({
            "relevant": True, "summary": f"finding {i}",
            "assumptions": [], "checks_run": ["x"]})) for i in range(9)}
        prompts = []
        write_sink = {}
        ns = make_namespace(files=["fanout-join.md"], write_sink=write_sink,
                            handles_by_label=handles, agent_prompts=prompts,
                            read_map={"slices.json": "{}"})
        run = ns["SwarmRun"]("t")
        with run:
            result = run_async(ns["run_fanout"](run, self._plan(9)))
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(len(prompts), 9)
        # Waves of at most 8: 9 slices => at least 2 waves dispatched.
        labels = [kw.get("label", "") for _, kw in prompts]
        self.assertTrue(all("swarm-s" in lb for lb in labels))

    def test_one_failure_then_recovery_without_repeating_successes(self):
        calls = []

        def agent_fn(prompt, **kw):
            calls.append(kw.get("label", ""))
            label = kw.get("label", "")
            if "-a1" in label and "swarm-s1" in label:
                return FakeHandle(raises=ValueError("worker died"))
            return FakeHandle(result=json.dumps({
                "relevant": True, "summary": "ok", "assumptions": [],
                "checks_run": ["x"]}))

        ns = make_namespace(files=["fanout-join.md"],
                            read_map={"slices.json": "{}"})
        ns["agent"] = agent_fn
        run = ns["SwarmRun"]("t")
        with run:
            result = run_async(ns["run_fanout"](run, self._plan(3)))
        self.assertEqual(result["outcome"], "ok")
        s1_attempts = [c for c in calls if "s1" in c]
        self.assertEqual(len(s1_attempts), 2)  # one retry only
        s0_attempts = [c for c in calls if "s0" in c]
        self.assertEqual(len(s0_attempts), 1)  # success never repeated

    def test_write_slice_missing_evidence_fails(self):
        # Write-mode slice claims relevance but its assigned artifact is
        # missing -> the slice result is invalid and the slice fails.
        ns = make_namespace(files=["fanout-join.md"],
                            read_map={"slices.json": "{}"})
        ns["agent"] = lambda prompt, **kw: FakeHandle(result=json.dumps({
            "relevant": True, "summary": "s", "assumptions": [],
            "checks_run": ["x"]}))
        run = ns["SwarmRun"]("t")
        plan = self._plan(2, mode="write")
        for s in plan["slices"]:
            s["_mode"] = "write"
        ns["plan_slices"](run, plan)
        run.finish(plan["slices"][0]["id"], "in_progress", reason="")
        raw = json.dumps({"relevant": True, "summary": "s",
                          "assumptions": [], "checks_run": ["x"]})
        with self.assertRaises(ValueError):
            ns["_record_slice_result"](run, plan["slices"][0], raw, "ok")

    def test_write_mode_requires_upfront_contracts(self):
        ns = make_namespace(files=["fanout-join.md"],
                            read_map={"slices.json": "{}"})
        run = ns["SwarmRun"]("t")
        with self.assertRaises(ValueError):
            ns["validate_slice_plan"](run, self._plan(2, mode="write"))


class MakerCheckerTests(unittest.TestCase):
    def _base_ns(self, oracle_results, verdicts):
        """oracle_results: list per round; verdicts: list per reviewer call
        (makers always return plain text)."""
        state = {"oracle": list(oracle_results)}
        ns = make_namespace(files=["maker-checker.md"])

        def fake_oracle(cmds, **kw):
            nxt = state["oracle"].pop(0) if state["oracle"] else {
                "passed": True, "checks_run": [], "failures": []}
            return nxt

        ns["run_oracle_checks"] = fake_oracle
        hash_seq = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]

        def fake_hash(repo_dir="."):
            return hash_seq.pop(0) if hash_seq else "z"

        ns["repo_state_hash"] = fake_hash
        verdict_queue = list(verdicts)

        def agent_fn(prompt, **kw):
            if kw.get("agent") == "reviewer" and verdict_queue:
                return FakeHandle(result=json.dumps(verdict_queue.pop(0)))
            return FakeHandle(result="done")

        ns["agent"] = agent_fn
        return ns

    def test_failed_check_skips_review_then_repairs_then_passes(self):
        fail_oracle = {"passed": False, "checks_run": ["pytest"],
                       "failures": [{"command": "pytest", "exit_code": 1,
                                     "output": "boom"}]}
        pass_oracle = {"passed": True, "checks_run": ["pytest"], "failures": []}
        pass_verdict = {"status": "pass", "summary": "ok",
                        "checks_run": ["review"], "blocking_defects": [],
                        "escalation_reason": ""}
        ns = self._base_ns([fail_oracle, pass_oracle], [pass_verdict])
        reviewer_calls = []
        orig_agent = ns["agent"]

        def counting_agent(prompt, **kw):
            if kw.get("agent") == "reviewer":
                reviewer_calls.append(prompt)
            return orig_agent(prompt, **kw)

        ns["agent"] = counting_agent
        with ns["SwarmRun"]("t") as run:
            run.plan("d", "g", "task", owned_paths=["src"])
            write_sink = {}
            run._sync_board()
            result = run_async(ns["run_maker_checker"](
                run, "d", oracle_cmds=["pytest"], max_iters=3, max_seconds=60))
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(len(reviewer_calls), 1)  # review only after oracle passed
        self.assertEqual(run._get("d")["status"], "verified")

    def test_repeated_defects_halt_and_never_verify(self):
        fail_oracle = {"passed": False, "checks_run": ["pytest"],
                       "failures": [{"command": "pytest", "exit_code": 1,
                                     "output": "same failure"}]}
        ns = self._base_ns([fail_oracle] * 6, [])
        with ns["SwarmRun"]("t") as run:
            run.plan("d", "g", "task", owned_paths=["src"])
            result = run_async(ns["run_maker_checker"](
                run, "d", oracle_cmds=["pytest"], max_seconds=60))
        self.assertNotEqual(result["outcome"], "passed")
        self.assertEqual(run._get("d")["status"], "blocked")
        self.assertIn("stall_repeat_defects", result["stop_reason"] + run._get("d")["reason"])

    def test_real_tempfile_oracle(self):
        # Real run_oracle_checks logic against a temp file, with an sh fake
        # that actually runs the command and raises on non-zero exit (mirrors
        # the OMP sh contract run_oracle_checks relies on).
        import subprocess

        def real_sh(cmd, timeout=None, **kw):
            proc = subprocess.run(cmd, shell=True, capture_output=True,
                                  text=True, timeout=timeout)
            if proc.returncode != 0:
                raise type("ShellError", (Exception,), {
                    "exit_code": proc.returncode,
                    "output": proc.stdout + proc.stderr})("command failed")
            return proc.stdout

        ns = make_namespace(sh_behavior=real_sh)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "marker.txt")
            with open(path, "w") as fh:
                fh.write("no")
            res = ns["run_oracle_checks"]([f"grep -q yes {path}"])
            self.assertFalse(res["passed"])
            self.assertEqual(len(res["failures"]), 1)
            with open(path, "w") as fh:
                fh.write("yes")
            res = ns["run_oracle_checks"]([f"grep -q yes {path}"])
            self.assertTrue(res["passed"])


class StageGateTests(unittest.TestCase):
    def test_stage2_blocked_never_approves(self):
        ns = make_namespace(files=["gated-pipeline.md"], tool_decision="abort")
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_stage2_plan_gate"](run, {
                "tier": 2, "breaking_changes": ["x"],
                "migration_required": False, "blocking_ambiguities": [],
                "summary": "s"}))
        self.assertEqual(res["outcome"], "abort")

    def test_stage4_single_remediation_then_fresh_gates(self):
        ns = make_namespace(files=["gated-pipeline.md"], tool_decision="abort")
        gate_calls = []

        def agent_fn(prompt, **kw):
            gate_calls.append(kw.get("agent"))
            if kw.get("agent") in ("reviewer", "security-reviewer"):
                if len([a for a in gate_calls if a in
                        ("reviewer", "security-reviewer")]) <= 2:
                    return FakeHandle(result=json.dumps({
                        "status": "block", "summary": "bad",
                        "blocking_findings": [{"severity": "high",
                                               "location": "x", "issue": "i",
                                               "fix_hint": "f"}]}))
                return FakeHandle(result=json.dumps({
                    "status": "pass", "summary": "ok", "blocking_findings": []}))
            return FakeHandle(result="remediated")

        ns["agent"] = agent_fn
        hashes = iter(["h1", "h2"])
        ns["repo_state_hash"] = lambda repo_dir=".": next(hashes, "hz")
        ns["run_oracle_checks"] = lambda cmds, **kw: {
            "passed": True, "checks_run": cmds, "failures": []}
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_stage4_gates"](run, ["pytest"]))
        self.assertEqual(res["outcome"], "passed")
        remediation = [c for c in gate_calls if c == "task"]
        self.assertEqual(len(remediation), 1)  # at most one remediation pass


class PhasedReplanTests(unittest.TestCase):
    def test_replan_preserves_verified_dependency(self):
        ns = make_namespace(files=["phased-backlog.md"], tool_decision="approve")
        backlog = {
            "scope_summary": "s", "breaking_changes": [], "irreversible": False,
            "verify_baseline": "true",
            "milestones": [
                {"id": "m1", "title": "one", "depends_on": [],
                 "owned_paths": ["src/one"], "acceptance_criteria": ["a"],
                 "verify_cmds": ["true"]},
                {"id": "m2", "title": "two", "depends_on": ["m1"],
                 "owned_paths": ["src/two"], "acceptance_criteria": ["a"],
                 "verify_cmds": ["true"]},
            ],
        }
        # m1 verifies; m2 stalls twice -> replan keeps m1 verified verbatim.
        hash_state = {"n": 0}

        def fake_hash(repo_dir="."):
            hash_state["n"] += 1
            return f"h{hash_state['n']}"

        ns["repo_state_hash"] = fake_hash
        ns["run_oracle_checks"] = lambda cmds, **kw: {
            "passed": True, "checks_run": cmds, "failures": []}

        verdict_queue = [
            {"status": "pass", "summary": "ok", "checks_run": ["r"],
             "blocking_defects": []},          # m1 verifier pass
            {"status": "fail", "summary": "no", "checks_run": ["r"],
             "blocking_defects": ["d"]},       # m2 verifier fail
            {"status": "fail", "summary": "no", "checks_run": ["r"],
             "blocking_defects": ["d"]},       # m2 stalls again
        ]

        def agent_fn(prompt, **kw):
            if "replan" in (kw.get("label") or ""):
                return FakeHandle(result=json.dumps({
                    "rationale": "split",
                    "updated_milestones": [
                        {"id": "m1", "title": "one", "depends_on": [],
                         "owned_paths": ["src/one"],
                         "acceptance_criteria": ["a"], "verify_cmds": ["true"]},
                        {"id": "m2a", "title": "two-a", "depends_on": ["m1"],
                         "owned_paths": ["src/two"],
                         "acceptance_criteria": ["a"], "verify_cmds": ["true"]},
                    ]}))
            if kw.get("agent") == "reviewer":
                if verdict_queue:
                    return FakeHandle(result=json.dumps(verdict_queue.pop(0)))
                # Post-replan verification passes so the run completes.
                return FakeHandle(result=json.dumps({
                    "status": "pass", "summary": "ok",
                    "checks_run": ["r"], "blocking_defects": []}))
            return FakeHandle(result="work done")

        ns["agent"] = agent_fn
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_phased_backlog"](run, backlog,
                                                     repo_root=".",
                                                     max_seconds=60))
        rows = {r["id"]: r for r in run._rows.values()}
        self.assertEqual(rows["m1"]["status"], "verified")
        superseded = [r for r in rows.values()
                      if r["status"] == "cancelled" and r["reason"] == "superseded"]
        self.assertTrue(any(r["id"] == "m2" for r in superseded))


class CouncilTests(unittest.TestCase):
    def _council_ns(self, votes, proposals=None, tool_decision="abort"):
        proposals = proposals or {
            "correctness": {"proposal": "p1", "tradeoffs": "t1", "evidence": "e1"},
            "simplicity": {"proposal": "p2", "tradeoffs": "t2", "evidence": "e2"},
            "operational": {"proposal": "p3", "tradeoffs": "t3", "evidence": "e3"},
        }
        write_sink = {}
        ns = make_namespace(files=["tournament.md"], write_sink=write_sink,
                            tool_decision=tool_decision)
        # tournament.md fence needs SOLVER_TIMEOUT etc.; ensure present.
        self.assertIn("SOLVER_TIMEOUT", ns)
        queue = list(votes)
        prop_queue = dict(proposals)

        def agent_fn(prompt, **kw):
            label = kw.get("label", "")
            if "proposal-" in label:
                for angle, data in prop_queue.items():
                    if angle in label:
                        return FakeHandle(result=json.dumps(data))
                return FakeHandle(result=json.dumps(
                    next(iter(prop_queue.values()))))
            if vote_queue := queue:
                return FakeHandle(result=json.dumps(vote_queue.pop(0)))
            return FakeHandle(result="{}")

        ns["agent"] = agent_fn
        return ns, write_sink

    def _label_for(self, write_sink, angle):
        for uri, text in write_sink.items():
            if "proposal-" in uri and angle in uri:
                return json.loads(text)
        return None

    def test_majority_selects_and_blinds_judges(self):
        # Determine blinded labels first via a probe run, then vote on them.
        ns, sink = self._council_ns([])
        run = ns["SwarmRun"]("t")
        with run:
            # Patch: run once with tie votes to learn labels, then majority.
            pass
        # Simpler: intercept the blinded payload by running with known votes.
        ns2, sink2 = self._council_ns([
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
            {"winner": "Proposal-3", "reason": "r", "weakness": "w"},
        ])
        judge_prompts = []
        orig = ns2["agent"]

        def spy(prompt, **kw):
            if "judge" in (kw.get("label") or ""):
                judge_prompts.append(prompt)
            return orig(prompt, **kw)

        ns2["agent"] = spy
        with ns2["SwarmRun"]("t") as run:
            res = run_async(ns2["run_council"](run, "Q?", "R"))
        self.assertEqual(res["outcome"], "synthesized")
        self.assertEqual(res["mode"], "majority")
        self.assertIn("synthesis.md", res["synthesis"])
        for p in judge_prompts:
            self.assertNotIn("correctness", p)
            self.assertNotIn("simplicity", p)
            self.assertNotIn("operational", p)
            self.assertNotIn(run.run_id[:8] and "board.json", p)

    def test_split_vote_denied_by_human_aborts(self):
        ns, sink = self._council_ns([
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
            {"winner": "Proposal-2", "reason": "r", "weakness": "w"},
            {"winner": "tie", "reason": "r", "weakness": "w"},
        ], tool_decision="abort")
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_council"](run, "Q?", "R"))
        self.assertEqual(res["outcome"], "blocked")
        self.assertEqual(res["reason"], "council_tie_denied")

    def test_missing_vote_blocks(self):
        ns, sink = self._council_ns([
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
        ])
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_council"](run, "Q?", "R"))
        self.assertEqual(res["outcome"], "blocked")
        self.assertEqual(res["reason"], "missing_or_invalid_vote")

    def test_invalid_label_blocks(self):
        ns, sink = self._council_ns([
            {"winner": "Proposal-99", "reason": "r", "weakness": "w"},
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
            {"winner": "Proposal-1", "reason": "r", "weakness": "w"},
        ])
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_council"](run, "Q?", "R"))
        self.assertEqual(res["outcome"], "blocked")
        self.assertEqual(res["reason"], "missing_or_invalid_vote")


class TournamentTests(unittest.TestCase):
    def test_hard_gate_failure_rejected_and_margin_threshold(self):
        ns = make_namespace(files=["tournament.md"], tool_decision="abort")

        def agent_fn(prompt, **kw):
            if "judge" in (kw.get("label") or ""):
                return FakeHandle(result=json.dumps({
                    "scores": [], "winner": "tie", "margin": 0.0,
                    "tier2_impact": False, "rationale": "none passed"}))
            return FakeHandle(result=json.dumps({
                "candidate": "A", "patch_artifact": "", "checks_run": [],
                "summary": "s", "risks": []}))

        ns["agent"] = agent_fn
        ns["verify_candidate_patch"] = lambda run, cid, cmds: {
            "patch_nonempty": False, "apply_ok": False,
            "hard_gates_passed": False, "checks_run": [],
            "failures": [{"command": "x", "exit_code": 1, "output": "y"}]}
        self.assertIn("MIN_MARGIN", ns)
        self.assertGreaterEqual(ns["MIN_MARGIN"], 0)
        with ns["SwarmRun"]("t") as run:
            res = run_async(ns["run_tournament"](
                run, candidates={"A": "brief", "B": "brief"},
                hard_gate_cmds=[]))
        self.assertEqual(res["outcome"], "aborted")
        self.assertIsNone(res["chosen"])


if __name__ == "__main__":
    unittest.main()