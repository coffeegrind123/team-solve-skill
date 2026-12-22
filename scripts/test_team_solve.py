#!/usr/bin/env python3
"""End-to-end tests for the team-solve orchestrator, against a fake `claude`.

No model is called. Run: python3 test_team_solve.py [TeamSolveRuns.test_name]
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "team_solve.py"
HARNESS = HERE / "harness.py"


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json
import os
import pathlib
import subprocess
import sys
import time

role = os.environ["TEAM_SOLVE_ROLE"]
if role == os.environ.get("TEAM_SOLVE_TEST_FAIL_ROLE"):
    time.sleep(float(os.environ.get("TEAM_SOLVE_TEST_FAIL_DELAY", "0")))
    sys.exit(7)
args = sys.argv[1:]
prompt = sys.stdin.read()
record = {
    "role": role,
    "args": args,
    "started": time.time(),
    "prompt": prompt,
    "env": sorted(os.environ),
}
workspace = pathlib.Path.cwd()
if role in ("ideate-a", "ideate-b"):
    time.sleep(0.2)
sleep_roles = {
    item.strip()
    for item in os.environ.get("TEAM_SOLVE_TEST_SLEEP_ROLES", "").split(",")
    if item.strip()
}
if role in sleep_roles:
    pid_dir = pathlib.Path(os.environ["TEAM_SOLVE_TEST_PIDS"])
    pid_dir.mkdir(parents=True, exist_ok=True)
    record_path = pid_dir / f"{role}.json"
    child_pid = None
    detached_pid = None
    if os.environ.get("TEAM_SOLVE_TEST_DESCENDANTS") == "1":
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_pid = child.pid
        detached = subprocess.Popen(
            [sys.executable, "-c", "import os, time; os.setsid(); time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        detached_pid = detached.pid
    record_path.write_text(
        json.dumps(
            {
                "role": role,
                "pid": os.getpid(),
                "child": child_pid,
                "detached": detached_pid,
            }
        ),
        encoding="utf-8",
    )
    time.sleep(120)

fix_roles = {
    item.strip()
    for item in os.environ.get("TEAM_SOLVE_TEST_FIX_ROLES", "solve").split(",")
    if item.strip()
}
if role in fix_roles and os.environ.get("TEAM_SOLVE_TEST_FIX", "1") == "1":
    (workspace / "fixed.txt").write_text("fixed\n", encoding="utf-8")

# Per-role shell hook: TEAM_SOLVE_TEST_SHELL_ATTEMPT_A="..." runs in the
# workspace as role attempt-a, so a test can make a role edit a test file,
# commit, or switch branches.
hook = os.environ.get("TEAM_SOLVE_TEST_SHELL_" + role.upper().replace("-", "_"))
if hook:
    subprocess.run(["bash", "-c", hook], cwd=workspace, check=False)

attempt_check = os.environ.get("TEAM_SOLVE_ATTEMPT_CHECK")
if attempt_check and os.environ.get("TEAM_SOLVE_TEST_ATTEMPT_CHECK"):
    path = pathlib.Path(attempt_check)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + os.environ["TEAM_SOLVE_TEST_ATTEMPT_CHECK"] + "\n", encoding="utf-8")
    path.chmod(0o755)

if role == "reproduce" and os.environ.get("TEAM_SOLVE_TEST_REPRO"):
    path = pathlib.Path(os.environ["TEAM_SOLVE_REPRO"])
    path.write_text("#!/bin/sh\n" + os.environ["TEAM_SOLVE_TEST_REPRO"] + "\n", encoding="utf-8")
    path.chmod(0o755)

if role == "router" and os.environ.get("TEAM_SOLVE_TEST_MALFORMED_ROUTER") == "1":
    print("{not valid json", flush=True)
    text = '{"profile":"coding","rationale":"implementation task"}'
elif role == "router" and os.environ.get("TEAM_SOLVE_TEST_ROUTER_PAYLOAD") == "array":
    text = '[{"profile":"coding","rationale":"array must be rejected"}]'
elif role == "router":
    text = json.dumps(
        {
            "profile": os.environ.get("TEAM_SOLVE_TEST_ROUTER_PROFILE", "coding"),
            "horizon": os.environ.get("TEAM_SOLVE_TEST_ROUTER_HORIZON", "session"),
            "rationale": "implementation task",
        }
    )
elif role == "manager":
    if os.environ.get("TEAM_SOLVE_TEST_MANAGER_CONTINUE") == "1":
        text = (
            "STATUS: CONTINUE\n"
            "NEXT_TASK: create fixed.txt\n"
            "WHY: the check still fails\n"
            "TASKS:\n"
            "- [done] inspect the workspace\n"
            "- [todo] create fixed.txt\n"
        )
    else:
        text = (
            "STATUS: DONE\n"
            "WHY: fixed.txt now exists\n"
            "TASKS:\n"
            "- [done] create fixed.txt\n"
        )
elif role == "cutoff":
    text = (
        "The worker pursued a direct implementation and established that fixed.txt "
        "was required. It did not finish its final verification summary."
    )
elif role == "triage":
    text = "CLASS: implementation\nEVIDENCE: fixed.txt\nREPAIR: implemented\nAVOID: none"
elif role == "plan":
    text = (
        "## Deliverable\nchanges to this tree\n\n"
        + ("## Check\n" + os.environ["TEAM_SOLVE_TEST_PLAN_CHECK"] + "\n\n"
           if os.environ.get("TEAM_SOLVE_TEST_PLAN_CHECK") else "")
        + "## Reproduce\n" + os.environ.get("TEAM_SOLVE_TEST_PLAN_REPRODUCE", "no") + " - test plan\n\n"
        "## Scope\n" + os.environ.get("TEAM_SOLVE_TEST_PLAN_SCOPE", "`.`") + "\n\n"
        "## Done when\n- fixed.txt exists\n\n"
        "## Approach\nwrite the file\n\n"
        "## Tasks\n- [todo] create fixed.txt\n"
    )
elif role == "review":
    text = "verdict: " + os.environ.get("TEAM_SOLVE_TEST_REVIEW", "PASS") + "\nfindings: none"
elif role == "judge":
    verdict = os.environ.get("TEAM_SOLVE_TEST_JUDGE", "PASS")
    # TEAM_SOLVE_TEST_JUDGE_SEQ="FAIL PASS": one verdict per judge call, the
    # last one repeating.
    sequence = os.environ.get("TEAM_SOLVE_TEST_JUDGE_SEQ", "").split()
    if sequence:
        counter = pathlib.Path(os.environ["TEAM_SOLVE_TEST_FAKE_CLAUDE_LOG"] + ".judge-calls")
        calls = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(calls + 1))
        verdict = sequence[min(calls, len(sequence) - 1)]
    text = "verdict: " + verdict.split(",")[0] + ("\nreproduction: wrong" if "WRONG_REPRO" in verdict else "") + "\nthe change matches the prompt"
elif role == "readonly-justify":
    text = "verdict: " + os.environ.get("TEAM_SOLVE_TEST_READONLY", "FAIL") + "\ntest: broken"
else:
    text = f"{role} complete"

def emit(event):
    print(json.dumps(event), flush=True)


def finish(error_kind, result):
    """The last two events of a call that ended in an API error."""
    emit({"type": "assistant", "error": error_kind,
          "message": {"content": [{"type": "text", "text": result}]}})
    emit({"type": "result", "subtype": "success", "is_error": True, "result": result,
          "terminal_reason": "api_error", "usage": {}, "total_cost_usd": 0.001})


code = 0
emit({"type": "system", "subtype": "init", "model": "fake"})
if role == os.environ.get("TEAM_SOLVE_TEST_BLOCK_ROLE"):
    finish("rate_limit", "You've hit your limit")
    code = 1
else:
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
    if role == os.environ.get("TEAM_SOLVE_TEST_STOP_LENGTH_ROLE"):
        finish("max_output_tokens", "API Error: response exceeded the output token maximum")
        code = 1
    else:
        empty = role == os.environ.get("TEAM_SOLVE_TEST_EMPTY_FINAL_ROLE")
        emit({"type": "result", "subtype": "success", "is_error": False,
              "result": "" if empty else text, "terminal_reason": "completed",
              "usage": {"input_tokens": 10, "output_tokens": 2}, "total_cost_usd": 0.001})
record["finished"] = time.time()
with open(os.environ["TEAM_SOLVE_TEST_FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\n")
sys.exit(code)
'''


def write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def load_module():
    spec = importlib.util.spec_from_file_location("team_solve_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TeamSolveRuns(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="team-solve-test-")
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.workspace, check=True)
        self.fake_claude = self.root / "fake-claude"
        self.record = self.root / "claude-calls.jsonl"
        write_executable(self.fake_claude, FAKE_CLAUDE)
        self.env = {
            **os.environ,
            "ANTHROPIC_API_KEY": "test-key-not-real",
            "TEAM_SOLVE_CLAUDE_BIN": str(self.fake_claude),
            "TEAM_SOLVE_TEST_FAKE_CLAUDE_LOG": str(self.record),
            "TEAM_SOLVE_ROLE_TIMEOUT": "10s",
            "TEAM_SOLVE_CHECK_TIMEOUT": "5s",
            "TEAM_SOLVE_MAX_HOURS": "1",
            "TEAM_SOLVE_DEFAULT_PROFILE": "auto",
            "TEAM_SOLVE_TEST_FIX": "1",
        }
        for key in list(self.env):
            if key.startswith("TEAM_SOLVE_") and key not in {
                "TEAM_SOLVE_CLAUDE_BIN",
                "TEAM_SOLVE_ROLE_TIMEOUT",
                "TEAM_SOLVE_CHECK_TIMEOUT",
                "TEAM_SOLVE_MAX_HOURS",
                "TEAM_SOLVE_DEFAULT_PROFILE",
                "TEAM_SOLVE_TEST_FAKE_CLAUDE_LOG",
                "TEAM_SOLVE_TEST_FIX",
            }:
                self.env.pop(key, None)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_team(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args, "--dir", str(self.workspace)]
            if args and args[0] not in {"help", "preview"}
            else [sys.executable, str(SCRIPT), *args],
            cwd=self.workspace,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def start_team(self, *args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(SCRIPT), *args, "--dir", str(self.workspace)],
            cwd=self.workspace,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

    def wait_for(self, predicate, timeout: float = 15) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("timed out waiting for test condition")

    @staticmethod
    def process_alive(pid: int) -> bool:
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().split()
        except OSError:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return len(fields) > 2 and fields[2] != "Z"

    def records(self) -> list[dict[str, object]]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines() if line.strip()]

    @staticmethod
    def option(record: dict, name: str) -> str:
        return record["args"][record["args"].index(name) + 1]

    def current_run(self) -> Path:
        pointer = json.loads((self.workspace / ".team-solve" / "current.json").read_text())
        return self.workspace / pointer["run_dir"]

    def test_end_to_end_parallel_roles_and_authoritative_final_check(self) -> None:
        result = self.run_team(
            "run",
            "implement the missing file",
            "--check",
            "test -f fixed.txt",
            "--rounds",
            "2",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SOLVED", result.stderr)

        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        result_json = json.loads((run_dir / "result.json").read_text())
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["resolved_profile"], "coding")
        self.assertEqual(state["final_check"]["exit"], 0)
        self.assertEqual(result_json["status"], "solved")
        self.assertEqual(result_json["final_check"]["exit"], 0)
        self.assertEqual(state["roles"]["01:solve"]["model"], "opus")
        self.assertEqual(state["roles"]["00:router"]["model"], "haiku")
        self.assertEqual(state["roles"]["01:plan"]["model"], "fable")
        self.assertEqual(json.loads((run_dir / "tasks.json").read_text())[0]["status"], "done")
        self.assertEqual(state["tasks"], result_json["tasks"])
        self.assertFalse((run_dir / "round-01" / "check.log").read_text().strip())
        self.assertEqual(stat.S_IMODE((self.workspace / ".team-solve").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((run_dir / "state.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((run_dir / "result.json").stat().st_mode), 0o600)
        ledgers = "\n".join(
            path.read_text(errors="replace")
            for path in run_dir.rglob("*")
            if path.is_file()
        )
        self.assertNotIn("test-key-not-real", ledgers)

        records = self.records()
        by_role = {record["role"]: record for record in records}
        self.assertEqual(
            set(by_role),
            {
                "router",
                "plan",
                "attempt-a",
                "attempt-b",
                "attempt-c",
                "ideate-a",
                "ideate-b",
                "solve",
                "triage",
                "review",
                "manager",
                "judge",
                "audit",
            },
        )
        self.assertEqual(state["path"], "team")
        self.assertIn("kept: the team's final work", state["keep"])
        for role in ("plan", "ideate-a", "ideate-b", "review", "judge"):
            self.assertEqual(self.option(by_role[role], "--tools"), "", role)
            self.assertNotIn("--allowedTools", by_role[role]["args"], role)
            self.assertEqual(by_role[role]["prompt"].count("---- attached file: "), 1, role)
            self.assertIn("# The Prompt (task.md)", by_role[role]["prompt"], role)
        self.assertIn("Write", self.option(by_role["solve"], "--tools"))
        self.assertEqual(self.option(by_role["solve"], "--permission-mode"), "acceptEdits")
        self.assertEqual(self.option(by_role["triage"], "--tools"), "Read,Grep,Glob")
        self.assertNotIn("--permission-mode", by_role["triage"]["args"])
        self.assertIn("## Scope\n`.`", (run_dir / "contract.md").read_text())
        a = by_role["ideate-a"]
        b = by_role["ideate-b"]
        self.assertLess(max(float(a["started"]), float(b["started"])), min(float(a["finished"]), float(b["finished"])))
        for role in ("plan", "solve", "triage", "review", "manager", "audit"):
            self.assertTrue((run_dir / "round-01" / f"{role}.md").exists(), role)
        self.assertTrue((run_dir / "round-01" / "proposals" / "A.md").exists())
        self.assertTrue((run_dir / "round-01" / "proposals" / "B.md").exists())
        self.assertTrue((run_dir / "round-01" / "audit.md").exists())

    def test_manual_check_does_not_mutate_saved_run(self) -> None:
        started = self.run_team("run", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        run_dir = self.current_run()
        before = json.loads((run_dir / "state.json").read_text())
        state_bytes = (run_dir / "state.json").read_bytes()
        (self.workspace / "fixed.txt").unlink()

        checked = self.run_team("check", "--check", "false")
        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
        after = json.loads((run_dir / "state.json").read_text())
        self.assertEqual((run_dir / "state.json").read_bytes(), state_bytes)
        self.assertEqual(after["status"], "solved")
        self.assertEqual(after["check"], before["check"])
        self.assertEqual(after["pid"], before["pid"])
        self.assertEqual(after["last_check"], before["last_check"])
        self.assertEqual(after["final_check"], before["final_check"])
        self.assertTrue((run_dir / "manual-check.log").exists())

    def test_status_reports_models_and_roles(self) -> None:
        started = self.run_team("run", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        status = self.run_team("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn("status    solved", status.stdout)
        self.assertIn("opus", status.stdout)
        self.assertIn("01:solve", status.stdout)

    def test_manager_done_cannot_override_a_failed_check(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX"] = "0"
        result = self.run_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "1",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(state["status"], "failed")
        self.assertNotEqual(state["final_check"]["exit"], 0)
        self.assertIn("STATUS: DONE", (run_dir / "round-01" / "manager.md").read_text())
        self.assertEqual(json.loads((run_dir / "result.json").read_text())["status"], "failed")

    def test_baseline_pass_skips_router_and_resume_restores_result(self) -> None:
        result = self.run_team("run", "--check", "true", "--profile", "auto")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["resolved_profile"], "skipped")
        self.assertIn("baseline passed", state["route_reason"])
        self.assertEqual(self.records(), [])
        (run_dir / "result.json").unlink()

        resumed = self.run_team("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue((run_dir / "resume-check.log").exists())
        result_json = json.loads((run_dir / "result.json").read_text())
        self.assertEqual(result_json["status"], "solved")
        self.assertEqual(result_json["baseline_check"]["exit"], 0)

    def test_improve_forces_work_after_a_passing_baseline(self) -> None:
        result = self.run_team(
            "run",
            "--check",
            "true",
            "--profile",
            "auto",
            "--improve",
            "--rounds",
            "2",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["resolved_profile"], "coding")
        self.assertIn("00:router", state["roles"])
        self.assertIn("02:audit", state["roles"])
        self.assertIn("02:repair", state["roles"])

    def test_preflight_failure_preserves_the_current_solved_run(self) -> None:
        started = self.run_team("run", "--check", "true", "--profile", "auto")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        run_dir = self.current_run()
        state_before = (run_dir / "state.json").read_bytes()
        result_before = (run_dir / "result.json").read_bytes()

        failed = self.run_team(
            "run",
            "--task-file",
            "missing-task.md",
            "--check",
            "true",
            "--profile",
            "coding",
        )
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertIn("task file not found", failed.stderr)
        self.assertEqual((run_dir / "state.json").read_bytes(), state_before)
        self.assertEqual((run_dir / "result.json").read_bytes(), result_before)

    def test_resume_and_check_do_not_create_a_typo_workspace(self) -> None:
        missing = self.root / "missing-workspace"
        for action in ("resume", "check"):
            result = subprocess.run(
                [sys.executable, str(SCRIPT), action, "--dir", str(missing)],
                cwd=self.root,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("workspace is not a directory", result.stderr)
            self.assertFalse(missing.exists())

    def test_round_two_repair_receives_round_one_manager_artifacts(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX"] = "1"
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "repair"
        self.env["TEAM_SOLVE_TEST_MANAGER_CONTINUE"] = "1"
        result = self.run_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "2",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_dir = self.current_run()
        self.assertIn(
            "NEXT_TASK: create fixed.txt",
            (run_dir / "round-01" / "manager.md").read_text(),
        )
        repair = next(record for record in self.records() if record["role"] == "repair")
        prompt = str(repair["prompt"])
        self.assertIn("round-01/manager.md", prompt)
        self.assertIn("round-01/review.md", prompt)
        self.assertIn("The manager's next task is: create fixed.txt", prompt)
        self.assertEqual(json.loads((run_dir / "state.json").read_text())["status"], "solved")

    def test_stop_kills_parallel_ideators_and_their_descendants(self) -> None:
        pid_dir = self.root / "active-pids"
        self.env["TEAM_SOLVE_TEST_SLEEP_ROLES"] = "ideate-a,ideate-b"
        self.env["TEAM_SOLVE_TEST_DESCENDANTS"] = "1"
        self.env["TEAM_SOLVE_TEST_PIDS"] = str(pid_dir)
        args = (
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "1",
        )
        run_process = self.start_team(*args)
        try:
            self.wait_for(lambda: (self.workspace / ".team-solve" / "current.json").exists())
            self.wait_for(
                lambda: (pid_dir / "ideate-a.json").exists()
                and (pid_dir / "ideate-b.json").exists()
            )

            second = self.run_team(*args)
            self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
            self.assertIn("another team-solve process owns", second.stderr)

            logs = self.run_team("logs", "--role", "ideate-a")
            self.assertEqual(logs.returncode, 0, logs.stdout + logs.stderr)
            self.assertIn("ideate-a.attempt-1.jsonl", logs.stdout)

            stopped = self.run_team("stop")
            self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        finally:
            if run_process.poll() is None:
                os.killpg(run_process.pid, signal.SIGKILL)
        stdout, stderr = run_process.communicate(timeout=20)
        self.assertIn(run_process.returncode, (0, 130, -signal.SIGTERM, -signal.SIGKILL), stdout + stderr)

        pids = [
            int(json.loads((pid_dir / f"{role}.json").read_text())["pid"])
            for role in ("ideate-a", "ideate-b")
        ]
        children = [
            int(json.loads((pid_dir / f"{role}.json").read_text())[field])
            for role in ("ideate-a", "ideate-b")
            for field in ("child", "detached")
        ]
        self.wait_for(lambda: not any(self.process_alive(pid) for pid in pids + children))

        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(state["status"], "stopped")
        self.assertTrue(state["finished"])
        self.assertEqual(json.loads((run_dir / "result.json").read_text())["status"], "stopped")

        self.env.pop("TEAM_SOLVE_TEST_SLEEP_ROLES")
        self.env.pop("TEAM_SOLVE_TEST_DESCENDANTS")
        self.env.pop("TEAM_SOLVE_TEST_PIDS")
        resumed = self.run_team("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        records = self.records()
        self.assertEqual(sum(record["role"] == "plan" for record in records), 1)
        self.assertEqual(sum(record["role"] == "ideate-a" for record in records), 1)
        self.assertEqual(sum(record["role"] == "ideate-b" for record in records), 1)
        self.assertEqual(sum(record["role"] == "solve" for record in records), 1)
        resumed_state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(resumed_state["status"], "solved")
        self.assertEqual(json.loads((run_dir / "result.json").read_text())["status"], "solved")

    def test_hard_killed_orchestrator_leaves_children_for_resume_guard_and_stop(self) -> None:
        pid_dir = self.root / "orphaned-pids"
        self.env["TEAM_SOLVE_TEST_SLEEP_ROLES"] = "ideate-a,ideate-b"
        self.env["TEAM_SOLVE_TEST_DESCENDANTS"] = "1"
        self.env["TEAM_SOLVE_TEST_PIDS"] = str(pid_dir)
        run_process = self.start_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "1",
        )
        try:
            self.wait_for(lambda: (self.workspace / ".team-solve" / "current.json").exists())
            self.wait_for(
                lambda: (pid_dir / "ideate-a.json").exists()
                and (pid_dir / "ideate-b.json").exists()
            )
            run_dir = self.current_run()
            child_pids = {
                int(json.loads((pid_dir / f"{role}.json").read_text())[field])
                for role in ("ideate-a", "ideate-b")
                for field in ("pid", "child", "detached")
            }

            def inventory_complete() -> bool:
                state = json.loads((run_dir / "state.json").read_text())
                tracked = {
                    int(record["pid"])
                    for record in (state.get("active_processes") or {}).values()
                }
                return child_pids <= tracked

            self.wait_for(inventory_complete)
            os.kill(run_process.pid, signal.SIGKILL)
            run_process.communicate(timeout=10)

            resume = self.run_team("resume")
            self.assertEqual(resume.returncode, 2, resume.stdout + resume.stderr)
            self.assertIn("still has a live child process", resume.stderr)

            stopped = self.run_team("stop")
            self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
            self.wait_for(lambda: not any(self.process_alive(pid) for pid in child_pids))
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(state["status"], "stopped")
            self.assertNotIn("active_processes", state)
            self.assertEqual(json.loads((run_dir / "result.json").read_text())["status"], "stopped")
        finally:
            if run_process.poll() is None:
                os.kill(run_process.pid, signal.SIGKILL)
                run_process.communicate(timeout=10)

    def test_a_failed_ideator_is_one_failed_attempt_not_the_end_of_the_run(self) -> None:
        self.env["TEAM_SOLVE_TEST_FAIL_ROLE"] = "ideate-a"
        self.env["TEAM_SOLVE_TEST_FAIL_DELAY"] = "0.5"
        result = self.run_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["roles"]["01:ideate-a"]["status"], "failed")
        self.assertEqual(state["roles"]["01:ideate-b"]["status"], "done")
        self.assertTrue(any("01:ideate-a failed" in warning for warning in state["warnings"]))

    def test_malformed_router_stream_falls_back_to_heuristics(self) -> None:
        self.env["TEAM_SOLVE_TEST_MALFORMED_ROUTER"] = "1"
        result = self.run_team("run", "--check", "test -f fixed.txt", "--profile", "auto")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["resolved_profile"], "everyday")
        self.assertIn("malformed claude JSON on line 1", state["route_reason"])

    def test_router_array_payload_falls_back_instead_of_being_extracted(self) -> None:
        self.env["TEAM_SOLVE_TEST_ROUTER_PAYLOAD"] = "array"
        result = self.run_team("run", "--check", "test -f fixed.txt", "--profile", "auto")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["resolved_profile"], "everyday")
        self.assertIn("router returned invalid JSON", state["route_reason"])

    def test_auto_router_promotes_multi_day_work_without_upgrading_execution(self) -> None:
        self.env["TEAM_SOLVE_TEST_ROUTER_PROFILE"] = "everyday"
        self.env["TEAM_SOLVE_TEST_ROUTER_HORIZON"] = "multi-day"
        result = self.run_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "auto",
            "--rounds",
            "1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["resolved_profile"], "everyday")
        self.assertTrue(state["multi_day"])
        self.assertEqual(
            state["roles"]["01:plan"]["model"],
            "fable",
        )
        self.assertEqual(
            state["roles"]["01:solve"]["model"],
            "sonnet",
        )

    def test_length_and_empty_final_are_rejected_and_the_contract_is_filled_safely(self) -> None:
        self.env["TEAM_SOLVE_TEST_STOP_LENGTH_ROLE"] = "plan"
        args = ("run", "fix `fixed.txt`", "--check", "false", "--profile", "coding", "--rounds", "1", "--attempts", "0")
        length = self.run_team(*args)
        self.assertEqual(length.returncode, 1, length.stdout + length.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertEqual(state["status"], "failed")
        self.assertIn("stopReason=length", state["roles"]["01:plan"]["reason"])
        self.assertEqual(
            state["contract"]["filled"],
            ["Deliverable", "Reproduce", "Scope", "Done when"],
        )
        self.assertEqual(state["contract"]["scope"], ["."])

        self.env.pop("TEAM_SOLVE_TEST_STOP_LENGTH_ROLE")
        self.env["TEAM_SOLVE_TEST_EMPTY_FINAL_ROLE"] = "plan"
        empty = self.run_team(*args, "--fresh")
        self.assertEqual(empty.returncode, 1, empty.stdout + empty.stderr)
        state = json.loads((self.current_run() / "state.json").read_text())
        self.assertIn("role returned no text", state["roles"]["01:plan"]["reason"])

    def test_solver_cutoff_is_summarized_and_does_not_discard_workspace_progress(self) -> None:
        self.env["TEAM_SOLVE_TEST_STOP_LENGTH_ROLE"] = "solve"
        result = self.run_team(
            "run",
            "--check",
            "test -f fixed.txt",
            "--profile",
            "coding",
            "--rounds",
            "1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(state["cutoff_count"], 1)
        self.assertTrue(state["roles"]["01:solve"]["cutoff_summarized"])
        self.assertEqual(state["roles"]["01:cutoff"]["model"], "haiku")
        self.assertIn(
            "fixed.txt was required",
            (run_dir / "round-01" / "solve.md").read_text(),
        )
        self.assertIn(
            "did not finish",
            (run_dir / "round-01" / "cutoff.md").read_text(),
        )

    # ── the direct-attempt harness (Memdoor built-in team-solve port) ─────

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@localhost", *args],
            cwd=self.workspace,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def commit_all(self, message: str = "init") -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message, "--allow-empty")
        return self.git("rev-parse", "HEAD").strip()

    def state(self) -> dict:
        return json.loads((self.current_run() / "state.json").read_text())

    def test_a_direct_attempt_that_passes_skips_the_team(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["path"], "direct")
        self.assertEqual(state["stages"]["pick"]["picked"], "a")
        self.assertTrue(state["stages"]["test-0"]["passed"])
        self.assertIn("kept: the direct attempt", state["keep"])
        roles = {record["role"] for record in self.records()}
        self.assertEqual(roles, {"plan", "attempt-a", "attempt-b", "attempt-c", "review", "audit"})
        self.assertTrue((self.workspace / "fixed.txt").exists())
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/team-solve").split()
        self.assertTrue(any(ref.endswith("/attempt-a") for ref in refs), refs)
        self.assertTrue(any(ref.endswith("/base") for ref in refs), refs)

    def test_the_pick_follows_the_other_attempts_checks_then_the_smaller_change(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "none"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = "echo wrong > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_B"] = "echo good > fixed.txt; echo noise > extra.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_C"] = "echo good > fixed.txt"
        self.env["TEAM_SOLVE_TEST_ATTEMPT_CHECK"] = "grep -q good fixed.txt"
        result = self.run_team("run", "write good to fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["stages"]["pick"]["picked"], "c")
        self.assertEqual(state["stages"]["pick"]["points"], {"a": 0, "b": 2, "c": 2})
        self.assertEqual((self.workspace / "fixed.txt").read_text(), "good\n")
        self.assertFalse((self.workspace / "extra.txt").exists())
        pick = (self.current_run() / "round-01" / "pick.txt").read_text()
        self.assertIn("check a on b: passes", pick)

    def test_the_keep_net_puts_back_a_passing_round_a_later_round_broke(self) -> None:
        self.env["TEAM_SOLVE_TEST_MANAGER_CONTINUE"] = "1"
        self.env["TEAM_SOLVE_TEST_SHELL_REPAIR"] = "rm -f fixed.txt"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "test -f fixed.txt",
            "--profile", "coding", "--rounds", "2", "--attempts", "0",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertTrue(state["keep"].startswith("put back: round-01"), state["keep"])
        self.assertTrue((self.workspace / "fixed.txt").exists())
        self.assertIn("team-final", state["snapshots"])
        self.assertEqual(state["proven"], ["round-01"])

    def test_a_passing_check_with_a_goal_gets_a_reproduction(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_REPRO"] = "test -f fixed.txt"
        result = self.run_team("run", "create fixed.txt", "--check", "true", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertTrue(state["repro"]["active"])
        self.assertEqual(state["repro"]["baseline_exit"], 1)
        self.assertEqual(state["final_check"]["repro_exit"], 0)
        self.assertIn("the reproduction passes", state["summary"])
        self.assertEqual(state["path"], "direct")

    def test_a_passing_check_cannot_carry_a_failing_reproduction(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX"] = "0"
        self.env["TEAM_SOLVE_TEST_REPRO"] = "test -f fixed.txt"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "true",
            "--profile", "coding", "--rounds", "1", "--attempts", "1",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["final_check"]["exit"], 0)
        self.assertNotEqual(state["final_check"]["repro_exit"], 0)
        self.assertIn("reproduction still fails", state["summary"])

    def test_a_reproduction_that_passes_on_the_tree_as_found_is_set_aside(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_REPRO"] = "true"
        self.env["TEAM_SOLVE_TEST_PLAN_REPRODUCE"] = "yes"
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertFalse(state["repro"]["active"])
        self.assertTrue((self.current_run() / "repro.unproven").exists())
        self.assertTrue(any("repro.unproven" in warning for warning in state["warnings"]))

    def test_the_judge_can_discard_a_reproduction_that_misreads_the_prompt(self) -> None:
        self.env["TEAM_SOLVE_TEST_REPRO"] = "false"
        self.env["TEAM_SOLVE_TEST_PLAN_REPRODUCE"] = "yes"
        self.env["TEAM_SOLVE_TEST_JUDGE"] = "PASS,WRONG_REPRO"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "test -f fixed.txt",
            "--profile", "coding", "--rounds", "1", "--attempts", "0",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertTrue(state["repro"]["rejected"])
        self.assertTrue((self.current_run() / "repro.rejected").exists())
        self.assertNotIn("repro_exit", state["final_check"])

    def test_the_judge_fails_a_change_the_check_passes(self) -> None:
        self.env["TEAM_SOLVE_TEST_JUDGE"] = "FAIL"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "test -f fixed.txt",
            "--profile", "coding", "--rounds", "1", "--attempts", "0",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["final_check"]["exit"], 0)
        self.assertIn("independent judge failed", state["summary"])
        self.assertEqual(json.loads((self.current_run() / "result.json").read_text())["judge"]["verdict"], "FAIL")

    def test_a_review_fail_on_a_passing_attempt_needs_a_reproduction_to_replace_it(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_SHELL_FIX"] = "echo repaired > fixed.txt"
        self.env["TEAM_SOLVE_TEST_REVIEW"] = "FAIL"
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["path"], "direct")
        self.assertIn("02:fix", state["roles"])
        self.assertTrue(state["keep"].startswith("put back: the direct attempt"), state["keep"])
        self.assertEqual((self.workspace / "fixed.txt").read_text(), "fixed\n")
        self.assertIn("fix", state["snapshots"])
        self.assertEqual(state["status"], "solved")

    def test_resume_after_keep_does_not_replay_the_path(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_SHELL_FIX"] = "echo repaired > fixed.txt"
        self.env["TEAM_SOLVE_TEST_REVIEW"] = "FAIL"
        first = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        fix_tree = state["snapshots"]["fix"]["tree"]
        state.update(status="error", finished=False)
        (run_dir / "state.json").write_text(json.dumps(state))
        calls = len(self.records())
        resumed = self.run_team("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        after = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(after["snapshots"]["fix"]["tree"], fix_tree)
        self.assertEqual((self.workspace / "fixed.txt").read_text(), "fixed\n")
        replayed = {record["role"] for record in self.records()[calls:]}
        self.assertEqual(replayed, {"audit"})

    def test_a_role_commit_is_undone_and_the_work_kept(self) -> None:
        (self.workspace / "base.txt").write_text("base\n", encoding="utf-8")
        head = self.commit_all()
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = (
            "echo fixed > fixed.txt && git add -A -- fixed.txt && "
            "git -c user.name=r -c user.email=r@x commit -qm role"
        )
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertTrue((self.workspace / "fixed.txt").exists())
        self.assertTrue(any("reset --soft" in warning for warning in self.state()["warnings"]))

    def test_an_edited_test_that_hides_a_regression_sends_the_attempt_to_the_team(self) -> None:
        tests = self.workspace / "tests"
        tests.mkdir()
        (self.workspace / "value.txt").write_text("old\n", encoding="utf-8")
        (tests / "test_value.sh").write_text("grep -qx old value.txt\n", encoding="utf-8")
        self.commit_all()
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "none"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = (
            "echo new > value.txt; echo 'grep -qx new value.txt' > tests/test_value.sh; echo fixed > fixed.txt"
        )
        result = self.run_team(
            "run", "create fixed.txt", "--check", "bash tests/test_value.sh && test -f fixed.txt",
            "--profile", "coding", "--rounds", "1", "--attempts", "1",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["final_check"]["exit"], 0)
        self.assertIn("tests the change edited", state["summary"])
        test0 = state["stages"]["test-0"]
        self.assertFalse(test0["passed"])
        self.assertEqual(test0["readonly"]["edited"], ["tests/test_value.sh"])
        self.assertEqual(test0["readonly"]["verdict"], "FAIL")
        self.assertEqual(state["path"], "team")
        self.assertTrue((self.current_run() / "round-01" / "readonly.md").exists())
        self.assertIn("01:readonly-justify", state["roles"])
        self.assertEqual((self.workspace / "tests" / "test_value.sh").read_text(), "grep -qx new value.txt\n")

    def write_runner_check(self) -> None:
        (self.workspace / "check.sh").write_text(
            "echo 'FAILED t.py::unrelated - boom'\n"
            "if [ -f added.txt ]; then echo 'FAILED t.py::added - new'; echo '2 failed in 0.1s'; exit 1; fi\n"
            "echo '1 failed in 0.1s'\n"
            "exit 1\n",
            encoding="utf-8",
        )
        self.commit_all()

    def test_baseline_failures_allow_counts_only_the_failures_the_change_adds(self) -> None:
        self.write_runner_check()
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "bash check.sh",
            "--profile", "coding", "--baseline-failures", "allow",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["final_check"]["exit"], 1)
        self.assertTrue(state["final_check"]["passed"])
        self.assertEqual(state["final_check"]["preexisting_failures"], ["t.py::unrelated"])
        self.assertIn("already there before the run", state["summary"])

    def test_baseline_failures_allow_still_fails_a_new_failure(self) -> None:
        self.write_runner_check()
        self.env["TEAM_SOLVE_TEST_FIX"] = "0"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = "echo x > added.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_SOLVE"] = "echo x > added.txt"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "bash check.sh", "--profile", "coding",
            "--baseline-failures", "allow", "--rounds", "1", "--attempts", "1",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.state()["final_check"]["new_failures"], ["t.py::added"])

    def test_baseline_failures_strict_is_the_default(self) -> None:
        self.write_runner_check()
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "bash check.sh",
            "--profile", "coding", "--rounds", "1", "--attempts", "1",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.state()["baseline_failures"], "strict")

    def test_a_workspace_outside_git_gets_a_shadow_repository(self) -> None:
        # Outside git a bare repository in .team-solve/shadow.git tracks the
        # run: every attempt, snapshots, the diff and the keep net, and the
        # project itself never becomes a repository.
        subprocess.run(["rm", "-rf", str(self.workspace / ".git")], check=True)
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertTrue(state["git"]["available"])
        self.assertTrue(state["git"]["shadow"])
        roles = {record["role"] for record in self.records()}
        self.assertTrue({"attempt-a", "attempt-b", "attempt-c"} <= roles)
        self.assertFalse((self.workspace / ".git").exists())
        self.assertTrue((self.workspace / ".team-solve" / "shadow.git" / "HEAD").exists())
        self.assertIn("fixed.txt", (self.current_run() / "final-diff.txt").read_text())

    def test_a_home_directory_is_refused_as_a_workspace(self) -> None:
        # 2026-12-09: a session started in the container home ran /team-solve
        # there, and the team rewrote another project under it.
        self.env["HOME"] = str(self.workspace)
        result = self.run_team("run", "refactor the monolith", "--profile", "coding")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is a home directory", result.stdout + result.stderr)
        self.assertEqual(self.records(), [])

    def test_preflight_checks_and_starts_nothing(self) -> None:
        result = self.run_team("run", "--preflight", "create fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("preflight ok", result.stdout)
        self.assertFalse((self.workspace / ".team-solve" / "runs").exists())
        self.assertEqual(self.records(), [])

    def test_a_folder_outside_git_holding_repositories_is_refused(self) -> None:
        subprocess.run(["rm", "-rf", str(self.workspace / ".git")], check=True)
        nested = self.workspace / "projects" / "other"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
        result = self.run_team("run", "refactor the monolith", "--profile", "coding")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("holds other git repositories", result.stdout + result.stderr)
        self.assertIn("projects/other", result.stdout + result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_prompt_alone_is_judged_not_checked(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team("run", "write fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["check_kind"], "judge")
        self.assertEqual(state["check"], "")
        self.assertNotIn("baseline_check", state)
        self.assertIn("judged, not checked", state["summary"])
        self.assertEqual(state["judge"]["verdict"], "PASS")
        self.assertIn("Check", state["contract"]["filled"])
        self.assertIn("## Check\njudge", (self.current_run() / "contract.md").read_text())
        status = self.run_team("status")
        self.assertIn("check by  the judge", status.stdout)
        check = self.run_team("check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("the last judge said PASS", check.stdout)

    def test_a_judged_attempt_the_judge_fails_gets_one_repair_the_judge_passes(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_SHELL_FIX"] = "printf 'better\\n' > fixed.txt"
        self.env["TEAM_SOLVE_TEST_JUDGE_SEQ"] = "FAIL PASS"
        result = self.run_team("run", "write fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["direct_judge"], "FAIL")
        self.assertTrue(state["keep"].startswith("kept: the repair"), state["keep"])
        self.assertEqual((self.workspace / "fixed.txt").read_text(), "better\n")
        roles = [record["role"] for record in self.records()]
        self.assertIn("fix", roles)

    def test_a_judged_run_the_judge_keeps_failing_is_not_solved(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_JUDGE"] = "FAIL"
        result = self.run_team("run", "write fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "failed")
        self.assertIn("judged, not checked", state["summary"])

    def test_the_planner_settles_a_check_and_its_baseline_runs_first(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_PLAN_CHECK"] = "`test -f fixed.txt`"
        result = self.run_team("run", "create fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["status"], "solved")
        self.assertEqual(state["check"], "test -f fixed.txt")
        self.assertEqual(state["check_source"], "planner")
        self.assertEqual(state["baseline_check"]["exit"], 1)
        self.assertEqual(state["summary"], "verification command passed")
        roles = [record["role"] for record in self.records()]
        self.assertLess(roles.index("plan"), roles.index("attempt-a"))

    def test_a_planner_check_that_cannot_run_falls_back_to_the_judge(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        self.env["TEAM_SOLVE_TEST_PLAN_CHECK"] = "`no-such-command-team-solve-test`"
        result = self.run_team("run", "create fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["check_kind"], "judge")
        self.assertEqual(state["check"], "")
        self.assertTrue(any("cannot run here" in warning for warning in state["warnings"]))
        self.assertIn("judged, not checked", state["summary"])
        self.assertIn("## Check\njudge", (self.current_run() / "contract.md").read_text())

    def test_a_check_the_prompt_names_is_used_when_the_plan_names_none(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team("run", "Create fixed.txt. Check: test -f fixed.txt passes.", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["check"], "test -f fixed.txt")
        self.assertEqual(state["check_source"], "planner")
        self.assertIn("Check", state["contract"]["filled"])

    def test_until_is_the_first_line_of_done_when_and_part_of_the_prompt(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team(
            "run", "create fixed.txt", "--until", "fixed.txt says fixed", "--check", "test -f fixed.txt",
            "--profile", "coding",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["until"], "fixed.txt says fixed")
        contract = (self.current_run() / "contract.md").read_text()
        self.assertIn("## Done when\n- fixed.txt says fixed\n", contract)
        self.assertIn("End condition (the run is done only when this holds): fixed.txt says fixed",
                      (self.current_run() / "task.md").read_text())
        self.assertEqual(state["check_source"], "operator")

    def test_a_run_needs_a_task_or_a_check(self) -> None:
        result = self.run_team("run", "--profile", "coding")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no task", result.stdout + result.stderr)
        empty = self.run_team("run", "do it", "--until", " ")
        self.assertNotEqual(empty.returncode, 0)
        self.assertIn("--until must not be empty", empty.stdout + empty.stderr)

    def test_fanout_grows_attempts_until_the_checks_settle_and_consensus_breaks_ties(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "none"
        self.env["TEAM_SOLVE_TEST_SHELL_PATHS"] = (
            'mkdir -p "$TEAM_SOLVE_RUN_DIR/paths" && '
            'printf "#!/bin/sh\\ngrep -qx good fixed.txt\\n" > "$TEAM_SOLVE_RUN_DIR/paths/total" && '
            'printf "#!/bin/sh\\ntrue\\n" > "$TEAM_SOLVE_RUN_DIR/paths/vacuous" && '
            'chmod +x "$TEAM_SOLVE_RUN_DIR"/paths/*'
        )
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = "printf 'good\\nA-only\\n' > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_B"] = "printf 'good\\nshared\\n' > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_C"] = "printf 'bad\\n' > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_D"] = "printf 'good\\nshared\\n' > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_E"] = "printf 'good\\nshared\\n' > fixed.txt"
        result = self.run_team(
            "run", "write good to fixed.txt", "--check", "test -f fixed.txt",
            "--profile", "coding", "--fanout",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertTrue(state["fanout"])
        self.assertEqual(state["attempt_count"], 5)
        self.assertEqual(state["stages"]["paths"]["checks"], ["total"])
        self.assertTrue((self.current_run() / "paths" / "rejected" / "vacuous").exists())
        self.assertEqual(state["stages"]["pick"]["points"], {"a": 1, "b": 1, "c": 0, "d": 1, "e": 1})
        self.assertEqual(state["stages"]["pick"]["picked"], "b")
        roles = [record["role"] for record in self.records()]
        self.assertLess(roles.index("survey"), roles.index("plan"))
        self.assertLess(roles.index("cases"), roles.index("attempt-a"))
        plan = next(record for record in self.records() if record["role"] == "plan")
        self.assertIn("survey.md", plan["prompt"])
        attempt_b = next(record for record in self.records() if record["role"] == "attempt-b")
        attempt_a = next(record for record in self.records() if record["role"] == "attempt-a")
        self.assertIn("cases.md", attempt_b["prompt"])
        self.assertNotIn("cases.md", attempt_a["prompt"])

    def test_fanout_fallback_replaces_a_review_failed_attempt_that_the_next_one_beats(self) -> None:
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "none"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = "echo a > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_B"] = "echo b > fixed.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_C"] = "echo c > fixed.txt"
        self.env["TEAM_SOLVE_TEST_REVIEW"] = "FAIL"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding", "--fanout",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["attempt_count"], 3)
        self.assertEqual(state["stages"]["pick"]["ranking"], ["a", "b", "c"])
        self.assertEqual(state["stages"]["fallback"]["attempt"], "b")
        self.assertTrue(state["stages"]["fallback"]["kept"])
        self.assertTrue(state["keep"].startswith("fallback: attempt b"), state["keep"])
        self.assertEqual((self.workspace / "fixed.txt").read_text(), "b\n")
        self.assertEqual(state["status"], "solved")

    def test_fanout_diverge_feeds_the_solver_after_a_failed_pick(self) -> None:
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_A"] = "echo a > partial-a.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_B"] = "echo b > partial-b.txt"
        self.env["TEAM_SOLVE_TEST_SHELL_ATTEMPT_C"] = "echo c > partial-c.txt"
        result = self.run_team(
            "run", "create fixed.txt", "--check", "test -f fixed.txt",
            "--profile", "coding", "--fanout", "--rounds", "1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.state()
        self.assertEqual(state["path"], "team")
        self.assertIn("01:diverge", state["roles"])
        diverge = next(record for record in self.records() if record["role"] == "diverge")
        context = diverge["prompt"]
        self.assertIn("# Attempt a: its change", context)
        self.assertIn("# Attempt c: its change", context)
        solve = next(record for record in self.records() if record["role"] == "solve")
        self.assertIn("This round is a rework", solve["prompt"])
        self.assertIn("refs/team-solve/", solve["prompt"])

    def test_a_usage_limit_stops_the_run_and_resume_finishes_it(self) -> None:
        self.env["TEAM_SOLVE_TEST_BLOCK_ROLE"] = "solve"
        args = ("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding", "--rounds", "1")
        stopped = self.run_team(*args)
        self.assertEqual(stopped.returncode, 130, stopped.stdout + stopped.stderr)
        state = self.state()
        self.assertEqual(state["status"], "stopped")
        self.assertIn("rate_limit", state["summary"])
        self.assertEqual(sum(record["role"] == "solve" for record in self.records()), 1, "a blocked call is not retried")
        self.env.pop("TEAM_SOLVE_TEST_BLOCK_ROLE")
        resumed = self.run_team("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(sum(record["role"] == "plan" for record in self.records()), 1)

    def test_a_role_sees_the_login_and_not_the_rest_of_the_environment(self) -> None:
        self.env["SOME_SERVICE_PASSWORD"] = "x"
        self.env["CLAUDECODE"] = "1"
        self.env["TEAM_SOLVE_TEST_FIX_ROLES"] = "attempt-a"
        result = self.run_team("run", "create fixed.txt", "--check", "test -f fixed.txt", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for record in self.records():
            self.assertIn("HOME", record["env"])
            self.assertIn("ANTHROPIC_API_KEY", record["env"])
            self.assertNotIn("SOME_SERVICE_PASSWORD", record["env"])
            self.assertNotIn("CLAUDECODE", record["env"])

    def test_a_version_one_run_is_not_resumed(self) -> None:
        result = self.run_team("run", "--check", "true", "--profile", "coding")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_dir = self.current_run()
        state = json.loads((run_dir / "state.json").read_text())
        state.update(version=1, status="failed", finished=True)
        (run_dir / "state.json").write_text(json.dumps(state))
        resumed = self.run_team("resume")
        self.assertEqual(resumed.returncode, 2, resumed.stdout + resumed.stderr)
        self.assertIn("older team-solve", resumed.stderr)


class TeamSolveUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def parse(self, *events: object) -> dict:
        """Each event is a dict, or a string written as it is."""
        with tempfile.TemporaryDirectory(prefix="team-solve-events-") as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events))
            return self.module.claude_cli.parse_events(path)

    @staticmethod
    def said(text: str, **extra: object) -> dict:
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **extra}

    def test_a_finished_call_answers_with_its_result_and_usage(self) -> None:
        parsed = self.parse(
            self.said("Let me look."),
            self.said("The answer."),
            {"type": "result", "is_error": False, "result": "The answer.", "terminal_reason": "completed",
             "usage": {"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": 7,
                       "cache_creation_input_tokens": 11, "server_tool_use": {}},
             "total_cost_usd": 0.25},
        )
        self.assertEqual((parsed["text"], parsed["last_stop"], parsed["error"]), ("The answer.", "stop", ""))
        self.assertTrue(parsed["settled"])
        self.assertEqual(
            parsed["usage"], {"input": 3, "output": 5, "cacheRead": 7, "cacheWrite": 11, "cost_usd": 0.25}
        )

    def test_a_cut_off_call_keeps_its_partial_text_and_not_the_error(self) -> None:
        parsed = self.parse(
            self.said("part one"),
            self.said("part two"),
            self.said("API Error: too long", error="max_output_tokens"),
            {"type": "result", "is_error": True, "result": "API Error: too long", "terminal_reason": "api_error"},
        )
        self.assertEqual((parsed["text"], parsed["last_stop"]), ("part one\npart two", "length"))
        self.assertEqual(parsed["blocked"], "")

    def test_a_success_subtype_with_is_error_is_a_failure(self) -> None:
        for kind, blocked in (("authentication_failed", True), ("model_not_found", True), ("server_error", False)):
            with self.subTest(kind=kind):
                parsed = self.parse(
                    self.said("no", error=kind),
                    {"type": "result", "subtype": "success", "is_error": True, "result": "no"},
                )
                self.assertEqual((parsed["text"], parsed["last_stop"]), ("", kind))
                self.assertEqual(bool(parsed["blocked"]), blocked)

    def test_a_stream_without_a_result_is_not_settled(self) -> None:
        parsed = self.parse(self.said("half"))
        self.assertFalse(parsed["settled"])
        self.assertEqual(parsed["text"], "")

    def test_an_aborted_call_is_reported(self) -> None:
        parsed = self.parse({"type": "result", "is_error": True, "result": "", "terminal_reason": "aborted_tools"})
        self.assertTrue(parsed["aborted"])

    def test_malformed_and_non_object_records_are_reported(self) -> None:
        done = {"type": "result", "is_error": False, "result": "x"}
        self.assertIn("malformed claude JSON on line 2", self.parse(done, "{oops")["error"])
        self.assertIn("expected a JSON object", self.parse(done, "[]")["error"])
        self.assertIn("message must be an object", self.parse({"type": "assistant", "message": []})["error"])

    def test_role_cache_invalidates_on_prompt_or_output_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-cache-") as tmp:
            workspace = Path(tmp) / "workspace"
            run_dir = workspace / ".team-solve" / "runs" / "run"
            output = run_dir / "round-01" / "plan.md"
            output.parent.mkdir(parents=True)
            output.write_text("cached plan\n")
            state = {
                "run_id": "test",
                "check": "true",
                "profile": "coding",
                "resolved_profile": "coding",
                "role_timeout_sec": 3600,
                "check_timeout_sec": 3600,
            }
            orchestrator = self.module.Orchestrator(
                workspace,
                run_dir,
                state,
                activate=False,
            )
            prompt_sha = orchestrator.role_prompt_sha256(1, "plan")
            state["roles"] = {
                "01:plan": {
                    "role": "plan",
                    "round": 1,
                    "status": "done",
                    "model": "fable",
                    "thinking": "high",
                    "prompt_sha256": prompt_sha,
                    "output_sha256": self.module.hashlib.sha256(b"cached plan\n").hexdigest(),
                }
            }
            self.assertEqual(
                orchestrator.prior_role(
                    1,
                    "plan",
                    prompt_sha,
                    model="fable",
                    thinking="high",
                ),
                "cached plan\n",
            )
            self.assertIsNone(
                orchestrator.prior_role(
                    1,
                    "plan",
                    prompt_sha,
                    model="sonnet",
                    thinking="high",
                )
            )
            self.assertIsNone(
                orchestrator.prior_role(
                    1,
                    "plan",
                    prompt_sha,
                    model="fable",
                    thinking="xhigh",
                )
            )
            output.write_text("tampered\n")
            self.assertIsNone(orchestrator.prior_role(1, "plan", prompt_sha))
            output.write_text("cached plan\n")
            self.assertIsNone(orchestrator.prior_role(1, "plan", "different prompt"))

    def test_role_cache_tracks_the_evidence_files_the_role_reads(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-evidence-") as tmp:
            workspace = Path(tmp) / "workspace"
            run_dir = workspace / ".team-solve" / "runs" / "run"
            round_dir = run_dir / "round-01"
            round_dir.mkdir(parents=True)
            (run_dir / "task.md").write_text("task\n")
            check = round_dir / "check.log"
            check.write_text("failure one\n")
            orchestrator = self.module.Orchestrator(
                workspace,
                run_dir,
                {
                    "run_id": "test",
                    "check": "false",
                    "profile": "coding",
                    "resolved_profile": "coding",
                    "role_timeout_sec": 3600,
                    "check_timeout_sec": 3600,
                },
                activate=False,
            )
            before = orchestrator.role_prompt_sha256(1, "triage")
            check.write_text("failure two\n")
            after = orchestrator.role_prompt_sha256(1, "triage")
        self.assertNotEqual(before, after)

    def test_diff_excludes_tracked_and_untracked_secret_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-diff-") as tmp:
            workspace = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
            (workspace / "keep.txt").write_text("visible-before\n")
            (workspace / "secret-config.txt").write_text("secret-before\n")
            subprocess.run(["git", "add", "keep.txt", "secret-config.txt"], cwd=workspace, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Team Solve Test",
                    "-c",
                    "user.email=team-solve@example.invalid",
                    "commit",
                    "-qm",
                    "fixture",
                ],
                cwd=workspace,
                check=True,
            )
            (workspace / "keep.txt").write_text("visible-after\n")
            (workspace / "secret-config.txt").write_text("SECRET_VALUE\n")
            (workspace / "untracked-secret.txt").write_text("UNTRACKED_SECRET\n")
            run_dir = workspace / ".team-solve" / "runs" / "run"
            run_dir.mkdir(parents=True)
            orchestrator = self.module.Orchestrator(
                workspace,
                run_dir,
                {"role_timeout_sec": 3600, "check_timeout_sec": 3600},
                activate=False,
            )
            destination = run_dir / "diff.txt"
            orchestrator.capture_diff(destination)
            captured = destination.read_text()
        self.assertIn("visible-after", captured)
        self.assertNotIn("SECRET_VALUE", captured)
        self.assertNotIn("UNTRACKED_SECRET", captured)
        self.assertNotIn("secret-config.txt", captured)
        self.assertNotIn("untracked-secret.txt", captured)

    def test_latest_role_log_sorting_is_numeric(self) -> None:
        state = {
            "roles": {
                "02:ideate-a": {"role": "ideate-a", "round": 2, "attempt": 1},
                "10:ideate-a": {"role": "ideate-a", "round": 10, "attempt": 1},
            }
        }
        selected = self.module.latest_role_record(state, "ideate-a")
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected[0], "10:ideate-a")

    def test_saved_budget_rejects_non_finite_values(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-budget-") as tmp:
            workspace = Path(tmp)
            run_dir = workspace / ".team-solve" / "runs" / "run"
            run_dir.mkdir(parents=True)
            base = {
                "profile": "coding",
                "role_timeout_sec": 3600,
                "check_timeout_sec": 3600,
            }
            for field, value in (
                ("max_hours", 0),
                ("max_hours", 1e308),
                ("started_epoch", float("nan")),
                ("started_epoch", float("inf")),
            ):
                with self.subTest(field=field, value=value):
                    state = {**base, field: value}
                    with self.assertRaises(self.module.TeamSolveError):
                        self.module.Orchestrator(
                            workspace,
                            run_dir,
                            state,
                            activate=False,
                        )

    def test_stop_terminalizes_a_created_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-created-") as tmp:
            workspace = Path(tmp)
            run_dir = workspace / ".team-solve" / "runs" / "run"
            run_dir.mkdir(parents=True)
            state = {
                "version": self.module.STATE_VERSION,
                "run_id": "created-run",
                "status": "created",
                "phase": "created",
                "roles": {},
                "usage": {},
            }
            self.module.atomic_json(run_dir / "state.json", state)
            self.module.atomic_json(
                self.module.current_path(workspace),
                {
                    "run_dir": os.path.relpath(run_dir, workspace),
                    "updated_at": self.module.utc_now(),
                },
            )
            with redirect_stderr(StringIO()):
                code = self.module.main(["stop", "--dir", str(workspace)])
            self.assertEqual(code, 0)
            stopped = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(stopped["status"], "stopped")
            self.assertTrue(stopped["finished"])
            self.assertEqual(json.loads((run_dir / "result.json").read_text())["status"], "stopped")

    def test_invalid_environment_defaults_fail_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-env-") as tmp:
            cases = [
                {"TEAM_SOLVE_DEFAULT_PROFILE": "bogus"},
                {"TEAM_SOLVE_MAX_HOURS": "nan"},
                {"TEAM_SOLVE_MAX_HOURS": "inf"},
                {"TEAM_SOLVE_MAX_HOURS": "1e308"},
                {"TEAM_SOLVE_MULTI_DAY": "sometimes"},
                {"TEAM_SOLVE_MAX_ROUNDS": "abc"},
            ]
            for values in cases:
                with self.subTest(values=values):
                    stderr = StringIO()
                    run_env = {
                        **values,
                        "ANTHROPIC_API_KEY": "test-key-not-real",
                    }
                    with patch.dict(os.environ, run_env, clear=False):
                        with redirect_stderr(stderr):
                            code = self.module.main(["run", "--dir", tmp, "--check", "true"])
                    self.assertEqual(code, 2)
                    self.assertNotIn("Traceback", stderr.getvalue())
                    for key in values:
                        self.assertIn(key, stderr.getvalue())
                    with patch.dict(os.environ, run_env, clear=False):
                        self.assertEqual(self.module.main(["help"]), 0)
            self.assertFalse((Path(tmp) / ".team-solve").exists())

    def test_model_profiles_and_thinking_are_configurable(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TEAM_SOLVE_FABLE_MODEL": "claude-fable-test",
                "TEAM_SOLVE_FABLE_EFFORT": "xhigh",
                "TEAM_SOLVE_OPUS_MODEL": "claude-opus-test",
            },
            clear=False,
        ):
            self.assertEqual(
                self.module.role_spec("coding", "plan"),
                ("claude-fable-test", "xhigh", self.module.NO_TOOLS),
            )
            self.assertEqual(
                self.module.role_spec("coding", "manager")[2],
                self.module.READ_ONLY_TOOLS,
            )
            self.assertEqual(
                self.module.role_spec("coding", "attempt-b"),
                ("claude-opus-test", "high", self.module.WRITE_TOOLS),
            )
            self.assertEqual(self.module.role_spec("coding", "judge")[:2], ("claude-fable-test", "xhigh"))
            self.assertEqual(
                self.module.role_spec("coding", "solve")[0],
                "claude-opus-test",
            )
        with patch.dict(os.environ, {"TEAM_SOLVE_HAIKU_EFFORT": "turbo"}, clear=False):
            with self.assertRaisesRegex(self.module.TeamSolveError, "TEAM_SOLVE_HAIKU_EFFORT"):
                self.module.role_spec("coding", "triage")

    def test_parser_defaults_cover_multi_day_runs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-defaults-") as tmp:
            with patch.dict(os.environ, {}, clear=False):
                for key in list(os.environ):
                    if key.startswith("TEAM_SOLVE_"):
                        os.environ.pop(key, None)
                args = self.module.build_parser().parse_args(["run", "--check", "true"])
                config = self.module.initial_config(args, Path(tmp))
        self.assertEqual(config["profile"], "auto")
        self.assertEqual(config["max_rounds"], 10)
        self.assertEqual(config["max_hours"], 72)
        self.assertEqual(config["role_timeout_sec"], 4 * 3600)
        self.assertIsNone(config["multi_day"])

    def test_heuristic_profiles_match_the_model_guidance(self) -> None:
        self.assertEqual(self.module.heuristic_profile("research and compare sources", "true"), "research")
        self.assertEqual(self.module.heuristic_profile("write the README", "true"), "writing")
        self.assertEqual(
            self.module.heuristic_profile("bulk-classify these records", "pytest"),
            "high-volume",
        )
        self.assertEqual(self.module.heuristic_profile("fix the build", "pytest"), "everyday")
        self.assertEqual(
            self.module.heuristic_profile("fix tests and update README", "pytest"),
            "everyday",
        )
        self.assertEqual(
            self.module.heuristic_profile("implement a concurrent migration", "pytest"),
            "coding",
        )
        self.assertEqual(self.module.heuristic_profile("answer this question", "true"), "general")

    def test_default_model_allocation_matches_model_strengths(self) -> None:
        models = {
            "fable": ("fable", "high"),
            "opus": ("opus", "high"),
            "sonnet": ("sonnet", "high"),
            "haiku": ("haiku", "medium"),
        }
        with patch.dict(os.environ, {}, clear=False):
            for key in list(os.environ):
                if key.startswith("TEAM_SOLVE_") and key.endswith(("_MODEL", "_EFFORT")):
                    os.environ.pop(key, None)
            for profile, roles in self.module.ROLE_TIERS.items():
                for role, tier in roles.items():
                    want = models[tier]
                    got = self.module.role_spec(profile, role)
                    self.assertEqual((got[0], got[1]), want, f"{profile}/{role}")

    def test_multi_day_runs_promote_long_horizon_roles_to_fable(self) -> None:
        self.assertEqual(
            self.module.role_spec("everyday", "plan", multi_day=True)[:2],
            ("fable", "high"),
        )
        self.assertEqual(
            self.module.role_spec("writing", "audit", multi_day=True)[0],
            "fable",
        )
        self.assertEqual(
            self.module.role_spec("high-volume", "audit", multi_day=True)[0],
            "fable",
        )

    def test_every_role_that_weighs_the_scope_treats_it_as_a_guess(self) -> None:
        # The judge can fail a change whose check passed, so a Scope it reads as
        # a limit throws away a correct fix the planner did not foresee.
        for role in ("review", "judge"):
            self.assertIn("the Scope is the planner's guess", self.module.role_prompt(role), role)
        self.assertNotIn("within\nits Scope", self.module.role_prompt("judge"))
        for text in (*map(self.module.role_prompt, ("ideate-a", "ideate-b")), self.module.REWORK_GUIDANCE):
            self.assertNotRegex(text, r"(?i)(stay|files)\s+within\s+the\s+(contract's\s+)?Scope")

    def test_roles_cannot_start_nested_team_runs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="team-solve-nested-") as tmp:
            stderr = StringIO()
            with patch.dict(os.environ, {"TEAM_SOLVE_ROLE": "solve"}, clear=False):
                with redirect_stderr(stderr):
                    code = self.module.main(["run", "--dir", tmp, "--check", "true"])
        self.assertEqual(code, 2)
        self.assertIn("refusing to start a team run inside role 'solve'", stderr.getvalue())


def load_harness():
    spec = importlib.util.spec_from_file_location("team_solve_harness_under_test", HARNESS)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class HarnessUnits(unittest.TestCase):
    EXCLUDES = [":(exclude).team-solve", ":(exclude).env", ":(exclude,glob)**/.env"]

    @classmethod
    def setUpClass(cls) -> None:
        cls.h = load_harness()
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="team-solve-harness-")
        self.repo = Path(self.temp.name) / "repo"
        (self.repo / "sub" / "tests").mkdir(parents=True)
        self.git("init", "-q")
        (self.repo / "top.txt").write_text("top\n")
        (self.repo / "sub" / "a.txt").write_text("a\n")
        (self.repo / "sub" / "tests" / "test_x.py").write_text("x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.ws = self.repo / "sub"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@x", *args],
            cwd=cwd or self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def test_restore_is_exact_inside_the_workspace_and_touches_nothing_else(self) -> None:
        (self.ws / "a.txt").write_text("a\ndirty\n")
        (self.ws / ".env").write_text("secret\n")
        g = self.h.GitWorkspace(self.ws, self.EXCLUDES, "r1")
        base = g.snapshot("base")
        (self.ws / "a.txt").write_text("changed\n")
        (self.ws / "new.txt").write_text("new\n")
        (self.ws / "tests" / "test_x.py").unlink()
        (self.ws / ".team-solve").mkdir()
        (self.ws / ".team-solve" / "ledger").write_text("keep\n")
        (self.repo / "top.txt").write_text("outside\n")
        work = g.snapshot("work")
        changes = {change.path for change in g.changes(base.tree, work.tree)}
        self.assertEqual(changes, {"a.txt", "new.txt", "tests/test_x.py"})
        self.assertTrue(g.restore(base))
        self.assertEqual((self.ws / "a.txt").read_text(), "a\ndirty\n")
        self.assertFalse((self.ws / "new.txt").exists())
        self.assertTrue((self.ws / "tests" / "test_x.py").exists())
        self.assertEqual((self.ws / ".env").read_text(), "secret\n")
        self.assertTrue((self.ws / ".team-solve" / "ledger").exists())
        self.assertEqual((self.repo / "top.txt").read_text(), "outside\n")
        self.assertFalse(g.restore(base))
        self.assertTrue(g.restore(g.lookup("work")))
        self.assertTrue((self.ws / "new.txt").exists())
        self.assertNotIn(".env", g.diff(base.tree, g.tree_now()))
        self.assertIn("refs/team-solve/r1/work", self.git("for-each-ref", "--format=%(refname)"))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_restore_paths_puts_back_edited_and_deleted_tests(self) -> None:
        g = self.h.GitWorkspace(self.ws, self.EXCLUDES, "r1")
        base = g.snapshot("base")
        (self.ws / "tests" / "test_x.py").unlink()
        self.assertTrue(g.existed(base.tree, "tests/test_x.py"))
        self.assertFalse(g.existed(base.tree, "tests/test_new.py"))
        g.restore_paths(base, ["tests/test_x.py"])
        self.assertEqual((self.ws / "tests" / "test_x.py").read_text(), "x\n")

    def test_guard_head_undoes_commits_branch_switches_and_detached_moves(self) -> None:
        g = self.h.GitWorkspace(self.ws, self.EXCLUDES, "r1")
        ref, sha = g.head_ref(), g.head_sha()
        self.assertIsNone(g.guard_head(ref, sha))
        (self.ws / "a.txt").write_text("work\n")
        self.git("commit", "-qam", "role")
        self.assertIn("reset --soft", g.guard_head(ref, sha))
        self.assertEqual(g.head_sha(), sha)
        self.assertEqual((self.ws / "a.txt").read_text(), "work\n")
        self.git("checkout", "-qb", "elsewhere")
        self.assertIn("put back on", g.guard_head(ref, sha))
        self.assertEqual(g.head_ref(), ref)
        self.assertEqual((self.ws / "a.txt").read_text(), "work\n")
        self.git("checkout", "-q", "--detach")
        detached = g.head_sha()
        self.git("commit", "-qam", "detached role")
        self.assertIn("detached HEAD", g.guard_head(detached, detached))
        self.assertEqual(g.head_sha(), detached)

    def test_guard_head_on_an_unborn_branch_removes_the_role_commit(self) -> None:
        fresh = Path(self.temp.name) / "fresh"
        fresh.mkdir()
        self.git("init", "-q", cwd=fresh)
        g = self.h.GitWorkspace(fresh, self.EXCLUDES, "r1")
        ref, sha = g.head_ref(), g.head_sha()
        self.assertEqual(sha, "")
        base = g.snapshot("base")
        (fresh / "f.txt").write_text("f\n")
        self.git("add", "f.txt", cwd=fresh)
        self.git("commit", "-qm", "role", cwd=fresh)
        self.assertIn("unborn", g.guard_head(ref, sha))
        self.assertEqual(g.head_sha(), "")
        self.assertTrue((fresh / "f.txt").exists())
        self.assertTrue(g.restore(base))
        self.assertFalse((fresh / "f.txt").exists())

    def test_scope_report_marks_outside_beside_and_instruction_files(self) -> None:
        Change = self.h.Change
        (self.ws / "tests" / "test_x.py").write_text("x\n")
        changes = [
            Change("1", "0", "src/x.py"),
            Change("2", "1", "docs/readme.md"),
            Change("3", "0", "tests/fixture.json"),
            Change("1", "0", "AGENTS.md"),
            Change("-", "-", "src/blob.bin"),
        ]
        report = self.h.scope_report(
            changes,
            ["src", "tests/test_x.py"],
            {"tests/fixture.json", "AGENTS.md"},
            self.ws,
        )
        self.assertEqual(report.inside, ["src/x.py", "tests/fixture.json", "src/blob.bin"])
        self.assertEqual(report.outside, ["docs/readme.md", "AGENTS.md"])
        self.assertIn("OUTSIDE THE SCOPE (instruction file): AGENTS.md +1 -0", report.text)
        self.assertIn("changed: src/blob.bin (binary)", report.text)
        everything = self.h.scope_report(changes[:1], ["."], set(), self.ws)
        self.assertEqual(everything.outside, [])

    def test_parse_scope_reads_only_the_scope_section(self) -> None:
        self.assertEqual(
            self.h.parse_scope("## Deliverable\n`x`\n## Scope\n`src/`\n`./a.py`\n`.`\n## Done when\n`y`\n"),
            ["src", "a.py", "."],
        )
        self.assertEqual(self.h.parse_scope("no sections"), [])

    def test_listed_failures_reads_pytest_unittest_and_go(self) -> None:
        f = self.h.listed_failures
        self.assertEqual(f("FAILED t.py::b - x\nFAILED t.py::a\n2 failed, 1 passed in 0.2s"), ["t.py::a", "t.py::b"])
        self.assertIsNone(f("FAILED t.py::a\n2 failed in 0.1s"))
        self.assertEqual(f("FAIL: test_a (m.C)\nERROR: test_b (m.C)\nRan 3 tests in 0.0s\nFAILED (failures=1, errors=1)"),
                         ["test_a (m.C)", "test_b (m.C)"])
        self.assertIsNone(f("Ran 3 tests in 0.0s\nOK"))
        self.assertEqual(f("--- FAIL: TestX (0.01s)\nFAIL\tpkg/x\t0.1s\nok  \tpkg/y\t0.1s"), ["TestX", "package pkg/x"])
        self.assertIsNone(f("segfault"))
        self.assertIsNone(f("1 passed in 0.1s"))

    def test_is_test_path_matches_the_cross_language_rule(self) -> None:
        yes = ["tests/x.py", "pkg/test/a.go", "a/__tests__/b.js", "spec/x.rb", "test_a.py", "a_test.go", "a.test.ts", "a_tests.py"]
        no = ["src/x.py", "testing.md", "contest.py", "attest/x.py"]
        for path in yes:
            self.assertTrue(self.h.is_test_path(path), path)
        for path in no:
            self.assertFalse(self.h.is_test_path(path), path)

    def test_parse_verdict_and_the_proof_rule(self) -> None:
        m = self.module
        self.assertEqual(m.parse_verdict("verdict: PASS\nok"), "PASS")
        self.assertEqual(m.parse_verdict("\n**Verdict:** fail\nbad"), "FAIL")
        self.assertEqual(m.parse_verdict("## Verdict\nPASS\n\n## Findings\nNone"), "PASS")
        self.assertIsNone(m.parse_verdict("I will look at the diff first."))
        self.assertIsNone(m.parse_verdict("The verdict: PASS is likely"))
        self.assertTrue(m.proven_by(True, None))
        self.assertTrue(m.proven_by(True, "PASS"))
        self.assertFalse(m.proven_by(True, "FAIL"))
        self.assertFalse(m.proven_by(None, None))
        self.assertTrue(m.proven_by(None, "PASS"))
        self.assertFalse(m.proven_by(False, "PASS"))

    def test_settle_contract_reads_the_plan_and_fills_what_is_missing(self) -> None:
        workspace = self.ws
        run_dir = workspace / ".team-solve" / "runs" / "x"
        run_dir.mkdir(parents=True)
        state = {
            "run_id": "x",
            "task_text": "fix `a.txt` and `missing.py`",
            "check": "true",
            "profile": "coding",
            "max_hours": 1,
            "started_epoch": time.time(),
        }
        orchestrator = self.module.Orchestrator(workspace, run_dir, state, activate=False)
        orchestrator.settle_contract(
            "## Deliverable\nchanges to this tree\n\n## Reproduce\nyes - wrong output\n\n"
            "## Scope\n`src/`\n\n## Done when\n- it works\n\n## Approach\nx\n"
        )
        self.assertEqual(state["contract"], {"reproduce": True, "scope": ["src"], "filled": []})
        orchestrator.settle_contract("I could not plan.")
        self.assertEqual(state["contract"]["scope"], ["a.txt"])
        self.assertFalse(state["contract"]["reproduce"])
        self.assertEqual(state["contract"]["filled"], ["Deliverable", "Reproduce", "Scope", "Done when"])
        self.assertIn("(inferred)", (run_dir / "contract.md").read_text())


if __name__ == "__main__":
    unittest.main()
