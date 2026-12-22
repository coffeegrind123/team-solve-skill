"""The GVS5H loop: parity with the authors' code, replay, guards, the claude client and
the CLI, against a fake `claude`. No model is called.

GVS5H_ESCALATION=<.../escalation> python3 -m pytest -q test_loop.py

The parity tests need the reference loop. A missing reference is a failure, not a skip:

    git clone https://github.com/slee-persis/GVS5H && git -C GVS5H checkout b4cc2f7
    export GVS5H_ESCALATION=$PWD/GVS5H/codebase/v2-current/escalation
"""
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "loop_solve.py")
sys.path.insert(0, HERE)

import loop_client as client  # noqa: E402
import loop_engine as loop  # noqa: E402
import loop_ledger as ledger  # noqa: E402
import loop_prompts as prompts  # noqa: E402
import loop_samples as samples  # noqa: E402
import loop_verify as verify  # noqa: E402

PROBLEM = ("### Question\nAdd two numbers.\n\n### Format: Read the inputs from stdin solve the problem and "
           "write the answer to stdout (do not directly test on the sample inputs). Enclose your code "
           "within delimiters as follows.")
TESTS = [("2 3\n", "5\n"), ("10 7\n", "17\n")]
GOOD = "import sys\na,b=map(int,sys.stdin.read().split())\nprint(a+b)"
BAD = "print(0)"
# Right on both samples (a < 20), wrong elsewhere: only a stress test can see it.
SNEAKY = "import sys\na,b=map(int,sys.stdin.read().split())\nprint(a+b if a < 20 else a-b)"
BRUTE = "import sys\na,b=map(int,sys.stdin.read().split())\ns=0\nfor _ in range(a): s+=1\nfor _ in range(b): s+=1\nprint(s)"
GEN = "import random,sys\nrandom.seed(int(sys.argv[1]))\nprint(random.randint(0,60), random.randint(0,60))"


def role(messages):
    s = messages[0]["content"]
    if s.startswith("You are the PRIMARY orchestrator (manager)"):
        return "plan"
    if s.startswith("You are the FIRST WORKER"):
        return "ideate"
    if s.startswith("You are the PRIMARY orchestrator and manager"):
        return "manage"
    if s.startswith("A worker's solution attempt was CUT OFF"):
        return "cutoff"
    if s.startswith("You are a test engineer"):
        return "stress"
    if messages[1]["content"].endswith(prompts.FINALIZE_GOAL):
        return "finalize"
    return "worker"


def worker_reply(code, notes, nxt="none", status="continue"):
    return f"### CODE\n```python\n{code}\n```\n### NOTES\n- **Idea:** {notes}\n### NEXT\n- {nxt}\n### STATUS\n{status}"


# memdoor's parity scenarios (bench/results/parity-5pass/workflow/lib/test_parity.py, Apache-2.0)
SCENARIOS = {
    "happy": {
        "plan": ["### PLAN\nAdd them.\n### TASKS\n- Read input\n- Print sum\n- Read input"],
        "ideate": ["### NOTES\nTrivial.\n```python\nx\n```\n### NEXT\n- Use int()\n- Use `eval` ```code```"],
        "manage": ["### STATUS\ncontinue\n### NEXT\n- Implement the sum\n### TASKS\n- [todo] Implement the sum\n- [done] Read input",
                   "### STATUS\ndone\n### TASKS\n- [done] Implement the sum"],
        "worker": [worker_reply(GOOD, "sum works", status="solved")],
    },
    "hard": {
        "plan": [("We need answer user's request. Let's think about the cuts..." * 40, "length")],
        "ideate": ["no sections at all, just prose about approaches"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nTry approach A\n### TASKS\n- [todo] Try approach A\n- [wip] Think",
                   "### STATUS\ncontinue\n### NEXT\n* Try approach B\n### TASKS\n- [todo] Try approach B",
                   "### STATUS\ndone\n### TASKS\n- [done] Try approach B",
                   "### STATUS\ncontinue\n### NEXT\nFix the bug\n### TASKS\n- [todo] Fix the bug",
                   "### STATUS\ncontinue\n### NEXT\nfix the bug \n### TASKS\n- [todo] Fix the bug"],
        "worker": [("We need solve. " + "derivation " * 3000, "length"),
                   worker_reply(BAD, "B is wrong somewhere", nxt="check"),
                   worker_reply(BAD, "still wrong")],
        "cutoff": ["<think>hmm</think>It tried approach A and got half way."],
        "finalize": [worker_reply(GOOD, "final", status="solved")],
    },
    "ten": {
        "plan": ["### PLAN\nP\n### TASKS\n" + "\n".join(f"- task {i}" for i in range(15))],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "manage": [f"### STATUS\ncontinue\n### NEXT\nround {i}\n### TASKS\n- [todo] round {i}" for i in range(12)],
        "worker": [worker_reply(BAD if i % 2 else GOOD, f"r{i}") for i in range(10)],
        "finalize": [("cut " * 100, "length")],
    },
    "empty": {
        "plan": [""],
        "ideate": [""],
        "manage": ["", "", "", "### STATUS\ndone"] + [""] * 10,
        "worker": ["no code here"] * 10,
        "finalize": ["still nothing"],
    },
}


class Model:
    """A scripted model: the n-th call of a role gets the n-th entry (the last one repeats)."""

    def __init__(self, script):
        self.script, self.used, self.calls = script, {}, []

    def __call__(self, messages, temperature):
        r = role(messages)
        i = self.used.get(r, 0)
        self.used[r] = i + 1
        entry = self.script[r][min(i, len(self.script[r]) - 1)]
        content, finish = (entry, "stop") if isinstance(entry, str) else entry
        self.calls.append((r, temperature, messages[0]["content"], messages[1]["content"]))
        return content, finish


class ScriptedClient:
    def __init__(self, model):
        self.model = model
        self.live = 0

    def params(self):
        return {"model": "scripted"}

    def chat(self, messages, temperature):
        self.live += 1
        content, finish = self.model(messages, temperature)
        return client.Reply(content, finish, model="scripted")


def make_ws(tmp, tests=TESTS, problem=PROBLEM):
    os.makedirs(os.path.join(tmp, "tests"), exist_ok=True)
    for n, (i, o) in enumerate(tests, 1):
        open(os.path.join(tmp, "tests", f"{n}.in"), "w").write(i)
        open(os.path.join(tmp, "tests", f"{n}.out"), "w").write(o)
    open(os.path.join(tmp, "task.md"), "w").write(problem)
    return tmp


def run_ours(ws, script, spec="code", verifier=None, **opt):
    model = Model(script)
    sc = ScriptedClient(model)
    calls = ledger.Calls(ws, sc, lambda *a: None)
    o = loop.Options(python=sys.executable, model="scripted", **opt)
    result = loop.Team(ws, PROBLEM, prompts.SPECS[spec], calls.chat, o, lambda *a: None, verifier).run()
    return model, sc, calls, result


# --- parity with the authors' code ---------------------------------------------------

def authors_escalation():
    esc = os.environ.get("GVS5H_ESCALATION")
    if not esc or not os.path.isfile(os.path.join(esc, "multiagent.py")):
        pytest.fail("GVS5H_ESCALATION must point at GVS5H codebase/v2-current/escalation "
                    "(see the top of this file)")
    return esc


def run_authors(script):
    esc = authors_escalation()
    ws_root = tempfile.mkdtemp()
    os.environ.update(MULTIAGENT_WS=ws_root, MULTIAGENT_MODEL="groq:small-model",
                      MULTIAGENT_MAX_ITERS="10", MULTIAGENT_MAX_TASKS="12")
    if esc not in sys.path:
        sys.path.insert(0, esc)
    orch = importlib.import_module("orchestrator")
    ma = importlib.reload(importlib.import_module("multiagent"))
    model = Model(script)

    def chat(m, messages, temperature=0.2, meta=None):
        content, finish = model(messages, temperature)
        if meta is not None:
            meta["finish_reason"] = finish
        return content
    ma.chat = chat
    tests = [SimpleNamespace(testtype="stdin", input=i, output=o) for i, o in TESTS]
    cwd = os.getcwd()
    os.chdir(ws_root)
    try:
        ma.multiagent_solve(PROBLEM, orch.CODE_SPEC, tests=tests)
    finally:
        os.chdir(cwd)
    ws = os.path.join(ws_root, ma._slug(PROBLEM))
    files = {f: open(os.path.join(ws, f)).read() for f in ("solution.py", "notes.md", "plan.md", "tasks.json")}
    shutil.rmtree(ws_root)
    return model.calls, files


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_parity_with_authors(name, tmp_path):
    script = SCENARIOS[name]
    theirs, their_files = run_authors(script)
    ws = make_ws(str(tmp_path))
    model, _, _, _ = run_ours(ws, script)
    ours = model.calls
    assert [c[0] for c in ours] == [c[0] for c in theirs]
    for k, (x, y) in enumerate(zip(theirs, ours)):
        assert x == y, f"call {k} ({x[0]}) differs"
    for f, content in their_files.items():
        assert ledger.read(ws, f) == content, f"{f} differs"


def test_authors_specs_match():
    esc = authors_escalation()
    if esc not in sys.path:
        sys.path.insert(0, esc)
    orch = importlib.import_module("orchestrator")
    for ours, theirs in (("code", "CODE_SPEC"), ("aime", "MATH_SPEC"), ("math500", "MATH500_SPEC"),
                         ("gpqa", "GPQA_SPEC"), ("hle", "HLE_SPEC")):
        t = getattr(orch, theirs)
        assert prompts.SPECS[ours] == {"kind": t["kind"], "solver_system": t["solver_system"]}


def test_strict_format_matches_authors(tmp_path):
    esc = authors_escalation()
    if esc not in sys.path:
        sys.path.insert(0, esc)
    os.environ["MULTIAGENT_MODEL"] = "x:muse-1"
    ma = importlib.reload(importlib.import_module("multiagent"))
    assert ma._strict()
    assert prompts.format_rule("STATUS", "NEXT", "TASKS") == ma._format_rule("STATUS", "NEXT", "TASKS")
    assert loop.Options(model="x:muse-1").strict()
    assert not loop.Options(model="opus").strict()


# --- replay ----------------------------------------------------------------------------

def test_replay_reuses_every_call_and_rebuilds_the_ledger(tmp_path):
    ws = make_ws(str(tmp_path))
    _, first, c1, _ = run_ours(ws, SCENARIOS["hard"])
    snap = {f: ledger.read(ws, f) for f in ("solution.py", "notes.md", "plan.md", "tasks.json")}
    _, second, c2, _ = run_ours(ws, SCENARIOS["hard"])
    assert first.live == c1.n and c1.n > 0
    assert second.live == 0 and c2.replayed == c1.n
    assert {f: ledger.read(ws, f) for f in snap} == snap


def test_replay_diverges_where_a_request_changes(tmp_path):
    ws = make_ws(str(tmp_path))
    _, _, first, _ = run_ours(ws, SCENARIOS["hard"])
    names = [n[4:-5] for n in sorted(os.listdir(ledger.state_path(ws, "calls")))]
    # The feedback quotes the first failing sample, so changing its expected output changes
    # the request of the first manager call after a worker wrote code (manage-2 in "hard").
    open(os.path.join(ws, "tests", "1.out"), "w").write("6\n")
    _, sc, second, _ = run_ours(ws, SCENARIOS["hard"])
    diverged_at = names.index("manage-2")
    assert second.replayed == diverged_at
    assert sc.live == second.n - diverged_at
    stale = os.listdir(ledger.state_path(ws, "stale"))
    assert len(stale) == 1
    assert len(os.listdir(ledger.state_path(ws, "stale", stale[0]))) == first.n - diverged_at


# --- guards ------------------------------------------------------------------------

def test_keep_best_restores_the_last_passing_program(tmp_path):
    ws = make_ws(str(tmp_path))
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "manage": [f"### STATUS\ncontinue\n### NEXT\nround {i}\n### TASKS\n- [todo] round {i}" for i in range(4)]
                  + ["### STATUS\ndone"],
        "worker": [worker_reply(GOOD, "good"), worker_reply(BAD, "regressed")],
        "finalize": [worker_reply(BAD, "final but wrong")],
    }
    *_, result = run_ours(ws, script, max_iters=3, keep_best=True)
    assert result["best_round"] == 1
    assert result["restored_best"] is True
    assert ledger.read(ws, "solution.py").strip() == GOOD
    # The same run without the guard ends on the wrong program: the guard is what changed it.
    ws2 = make_ws(str(tmp_path / "plain"))
    *_, plain = run_ours(ws2, script, max_iters=3)
    assert ledger.read(ws2, "solution.py").strip() == BAD
    assert plain["restored_best"] is False


def test_stress_catches_a_sample_passing_wrong_program(tmp_path):
    ws = make_ws(str(tmp_path))
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "stress": [f"### BRUTE\n```python\n{BRUTE}\n```\n### GEN\n```python\n{GEN}\n```"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nwrite it\n### TASKS\n- [todo] write it",
                   "### STATUS\ndone\n### TASKS\n- [done] write it",
                   "### STATUS\ndone\n### TASKS\n- [done] fix"],
        "worker": [worker_reply(SNEAKY, "fast path"), worker_reply(GOOD, "fixed")],
    }
    model, _, _, result = run_ours(ws, script, stress=True, stress_cases=50)
    assert result["stress"] is True
    manage_users = [c[3] for c in model.calls if c[0] == "manage"]
    assert "[STRESS TEST: FAILED" in manage_users[1]
    assert "[SAMPLE TESTS: PASSED all 2" in manage_users[1]
    # the manager's 'done' after the failed stress test was overridden, so round 2 ran
    assert result["rounds"] == 2
    assert "[STRESS TEST: PASSED 50" in manage_users[2]
    assert ledger.read(ws, "solution.py").strip() == GOOD


def test_stress_rejects_a_brute_force_that_fails_the_samples(tmp_path):
    ws = make_ws(str(tmp_path))
    wrong_brute = "print(42)"
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "stress": [f"### BRUTE\n```python\n{wrong_brute}\n```\n### GEN\n```python\n{GEN}\n```"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nwrite it\n### TASKS\n- [todo] w", "### STATUS\ndone"],
        "worker": [worker_reply(GOOD, "ok")],
    }
    model, _, _, result = run_ours(ws, script, stress=True, stress_attempts=2)
    assert result["stress"] is False
    assert "WRONG on sample" in result["stress_reason"]
    stress_users = [c[3] for c in model.calls if c[0] == "stress"]
    assert len(stress_users) == 2 and "PREVIOUS ATTEMPT WAS REJECTED" in stress_users[1]
    assert os.path.exists(os.path.join(ws, "brute.py.rejected"))


# --- custom verifier: any command-checkable task -------------------------------------

GOODCMD = "print('ok')"                 # `python3 solution.py` exits 0
BADCMD = "import sys; sys.exit(1)"       # exits 1


def test_command_verifier_round_and_verdict(tmp_path):
    ws = str(tmp_path)
    open(os.path.join(ws, "solution.py"), "w").write(GOODCMD)
    v = verify.CommandVerifier("python3 solution.py")
    r = v.round(ws)
    assert r["ok"] and r["passed"] == 1 and r["total"] == 1 and "[CHECK: PASSED" in r["text"]
    buf = io.StringIO()
    assert v.verdict(ws, buf) == 0
    open(os.path.join(ws, "solution.py"), "w").write(BADCMD)
    r = v.round(ws)
    assert not r["ok"] and r["passed"] == 0 and "[CHECK: FAILED" in r["text"] and "exited 1" in r["text"]
    buf = io.StringIO()
    assert v.verdict(ws, buf) == 1 and "exited 1" in buf.getvalue()


def test_loop_with_command_verifier_solves(tmp_path):
    ws = make_ws(str(tmp_path))
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nwrite it\n### TASKS\n- [todo] write it", "### STATUS\ndone"],
        "worker": [worker_reply(GOODCMD, "ok", status="solved")],
    }
    v = verify.CommandVerifier("python3 solution.py")
    model, _, _, result = run_ours(ws, script, spec="generic", verifier=v)
    assert result["verifier"] == "command" and result["manager_done"] and not result["stress"]
    assert result["history"][0]["check"] == "pass"
    assert ledger.read(ws, "solution.py").strip() == GOODCMD
    # the manager saw the command's verdict, not a sample verdict
    assert "[CHECK: PASSED" in [c[3] for c in model.calls if c[0] == "manage"][1]


def test_loop_command_verifier_overrides_done_and_keeps_best(tmp_path):
    ws = make_ws(str(tmp_path))
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nwrite\n### TASKS\n- [todo] w",
                   "### STATUS\ndone\n### TASKS\n- [done] w",     # overruled: command still fails
                   "### STATUS\ndone\n### TASKS\n- [done] w"],
        "worker": [worker_reply(BADCMD, "broke"), worker_reply(GOODCMD, "fixed")],
    }
    v = verify.CommandVerifier("python3 solution.py")
    model, _, _, result = run_ours(ws, script, spec="generic", verifier=v, keep_best=True)
    assert result["rounds"] == 2 and result["best_round"] == 2 and not result["restored_best"]
    assert ledger.read(ws, "solution.py").strip() == GOODCMD
    assert "[CHECK: FAILED" in [c[3] for c in model.calls if c[0] == "manage"][1]


def test_loop_solution_file_override(tmp_path):
    ws = make_ws(str(tmp_path))
    script = {
        "plan": ["### PLAN\nP\n### TASKS\n- a"],
        "ideate": ["### NOTES\nN\n### NEXT\n- a"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nwrite\n### TASKS\n- [todo] w", "### STATUS\ndone"],
        "worker": [worker_reply(GOODCMD, "ok", status="solved")],
    }
    v = verify.CommandVerifier("python3 run.py")
    run_ours(ws, script, spec="generic", verifier=v, solution_file="run.py")
    assert ledger.read(ws, "run.py").strip() == GOODCMD
    assert ledger.read(ws, "solution.py").strip() == ""   # default name stays the empty ledger stub


# --- samples -------------------------------------------------------------------------

def test_check_is_exact_and_run_samples_strips(tmp_path):
    ws = make_ws(str(tmp_path))
    open(os.path.join(ws, "solution.py"), "w").write(GOOD.replace("print(a+b)", "print(a+b, end='  \\n')"))
    res = samples.run_samples(ws)
    assert res == {"ran": True, "passed": 2, "total": 2, "fail": None}
    buf = io.StringIO()
    assert samples.check(ws, out=buf) == 2
    assert "FAIL tests/1.in: output differs" in buf.getvalue()
    open(os.path.join(ws, "solution.py"), "w").write(GOOD)
    buf = io.StringIO()
    assert samples.check(ws, out=buf) == 0
    assert "Samples: 2; failures: 0" in buf.getvalue()


def test_check_without_samples_fails(tmp_path):
    buf = io.StringIO()
    assert samples.check(str(tmp_path), out=buf) == 1
    assert "no sample inputs" in buf.getvalue()


def test_functional_samples(tmp_path):
    ws = str(tmp_path)
    make_ws(ws, tests=[("[1, 2]\n3\n", "[4, 5]\n"), ("[]\n1\n", "[]\n")])
    open(os.path.join(ws, "tests", "func_name"), "w").write("addAll\n")
    open(os.path.join(ws, "solution.py"), "w").write(
        "class Solution:\n    def addAll(self, nums, k):\n        return tuple(x + k for x in nums)\n")
    assert samples.run_samples(ws) == {"ran": False}  # the authors' loop: stdin samples only
    assert samples.run_samples(ws, include_functional=True) == {"ran": True, "passed": 2, "total": 2, "fail": None}
    buf = io.StringIO()
    assert samples.check(ws, out=buf) == 0, buf.getvalue()
    open(os.path.join(ws, "solution.py"), "w").write(
        "class Solution:\n    def addAll(self, nums, k):\n        return [x for x in nums]\n")
    res = samples.run_samples(ws, include_functional=True)
    assert res["passed"] == 1 and res["fail"]["expected"] == "[4, 5]"


# --- math specs ------------------------------------------------------------------------

def test_math_spec_writes_answer_md(tmp_path):
    ws = str(tmp_path)
    open(os.path.join(ws, "task.md"), "w").write("What is 6*7?")
    script = {
        "plan": ["### PLAN\nmultiply\n### TASKS\n- multiply"],
        "ideate": ["### NOTES\nsix sevens\n### NEXT\n- add 7 six times"],
        "manage": ["### STATUS\ncontinue\n### NEXT\nmultiply\n### TASKS\n- [todo] multiply", "### STATUS\ndone"],
        "worker": ["### ANSWER\n6*7 = 42\nANSWER: 42\n### NOTES\n- **x:** y\n### NEXT\n- none\n### STATUS\nsolved"],
    }
    model = Model(script)
    calls = ledger.Calls(ws, ScriptedClient(model), lambda *a: None)
    result = loop.Team(ws, "What is 6*7?", prompts.SPECS["aime"], calls.chat,
                       loop.Options(python=sys.executable), lambda *a: None).run()
    assert "ANSWER: 42" in ledger.read(ws, "answer.md")
    assert result["manager_done"] and not result["finalized"]
    assert "CURRENT ANSWER:" in [c for c in model.calls if c[0] == "manage"][1][3]


# --- the claude client ------------------------------------------------------------------

FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
state = os.environ["ANTHROPIC_BASE_URL"]  # passed through to a role: the test's folder
queue = json.load(open(os.path.join(state, "queue.json")))
item = queue.pop(0)
json.dump(queue, open(os.path.join(state, "queue.json"), "w"))
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "stdin": sys.stdin.read(),
                        "cap": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS")}) + "\n")
text, error = item if isinstance(item, list) else (item, "")
say = lambda t, **k: print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}, **k}))
say(text)
if error:
    say("API Error", error=error)
print(json.dumps({"type": "result", "is_error": bool(error), "result": "API Error" if error else text,
                  "usage": {"input_tokens": 1, "cache_read_input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.5}))
sys.exit(1 if error else 0)
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """queue(replies): each a text, or [partial text, error name]. calls(): what was sent."""
    state = tmp_path / "fake"
    state.mkdir()
    exe = state / "claude"
    exe.write_text(FAKE_CLAUDE)
    exe.chmod(0o755)
    monkeypatch.setenv("TEAM_SOLVE_CLAUDE_BIN", str(exe))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", str(state))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.delenv("TEAM_SOLVE_ROLE", raising=False)
    monkeypatch.setattr(client, "RETRY_WAIT_SEC", 0)
    return SimpleNamespace(
        queue=lambda items: (state / "queue.json").write_text(json.dumps(items)),
        calls=lambda: [json.loads(x) for x in (state / "calls.jsonl").read_text().splitlines()])


MESSAGES = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "--tools is not an option here"}]


def make_client(tmp_path, attempts=3):
    return client.ClaudeClient("opus", 128000, "high", attempts, 60, tmp_path / "streams")


def test_client_request_shape_and_usage(fake_claude, tmp_path):
    fake_claude.queue(["hello"])
    r = make_client(tmp_path).chat(MESSAGES, 0.3)
    assert (r.text, r.finish, r.attempts) == ("hello", "stop", 1)
    assert r.usage == {"input_tokens": 11, "output_tokens": 5,
                       "input_tokens_details": {"cached_tokens": 10}, "cost_usd": 0.5}
    call, = fake_claude.calls()
    args = call["args"]
    assert call["stdin"] == MESSAGES[1]["content"] and call["cap"] == "128000"
    assert args[args.index("--system-prompt") + 1] == "SYS" and args[args.index("--tools") + 1] == ""


def test_client_cut_at_the_limit_is_length_with_the_partial_text(fake_claude, tmp_path):
    fake_claude.queue([["half an answer", "max_output_tokens"]])
    r = make_client(tmp_path).chat(MESSAGES, 0.2)
    assert (r.text, r.finish, r.attempts) == ("half an answer", "length", 1)


def test_client_retries_empty_and_server_errors(fake_claude, tmp_path):
    fake_claude.queue(["", ["", "server_error"], "third"])
    r = make_client(tmp_path).chat(MESSAGES, 0.2)
    assert (r.text, r.attempts, len(r.discarded)) == ("third", 3, 2)


def test_client_gives_up_flagging_infra(fake_claude, tmp_path):
    fake_claude.queue(["", ""])
    r = make_client(tmp_path, attempts=2).chat(MESSAGES, 0.2)
    assert r.infra_exhausted and r.attempts == 2 and r.text == ""


def test_client_stops_at_a_usage_limit(fake_claude, tmp_path):
    fake_claude.queue([["", "rate_limit"], "never asked"])
    with pytest.raises(client.CallError, match="rate_limit"):
        make_client(tmp_path).chat(MESSAGES, 0.2)
    assert len(fake_claude.calls()) == 1


# --- CLI --------------------------------------------------------------------------------

def cli(*args):
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, timeout=120)


def scripted_run(worker):
    return ["### PLAN\nadd\n### TASKS\n- add", "### NOTES\nn\n### NEXT\n- add",
            "### STATUS\ncontinue\n### NEXT\nadd\n### TASKS\n- [todo] add", worker, "### STATUS\ndone"]


def test_cli_run_status_check_and_replay(fake_claude, tmp_path):
    ws = make_ws(str(tmp_path / "ws"))
    fake_claude.queue(scripted_run(worker_reply(GOOD, "done", status="solved")))
    r = cli("run", "--dir", ws)
    assert r.returncode == 0, r.stderr
    assert "Samples: 2; failures: 0" in r.stdout
    rec = json.load(open(ledger.state_path(ws, "run.json")))
    assert rec["result"]["calls"] == 5 and rec["result"]["manager_done"] is True
    assert rec["result"]["tokens"]["cost_usd"] == 2.5
    r2 = cli("run", "--dir", ws)
    assert r2.returncode == 0, r2.stderr
    assert json.load(open(ledger.state_path(ws, "run.json")))["result"]["live_calls"] == 0
    s = cli("status", "--dir", ws)
    assert s.returncode == 0 and "verdict: SOLVED" in s.stdout and "ground truth: samples" in s.stdout
    open(os.path.join(ws, "solution.py"), "w").write(BAD)
    c = cli("check", "--dir", ws)
    assert c.returncode == 1 and "failures: 2" in c.stdout


def test_cli_usage_limit_is_exit_2_and_the_next_run_goes_on(fake_claude, tmp_path):
    ws = make_ws(str(tmp_path / "ws"))
    script = scripted_run(worker_reply(GOOD, "done", status="solved"))
    fake_claude.queue(script[:3] + [["", "rate_limit"]])
    r = cli("run", "--dir", ws)
    assert r.returncode == 2 and "rate_limit" in r.stderr
    assert "error: " in cli("status", "--dir", ws).stdout
    fake_claude.queue(script[3:])
    r = cli("run", "--dir", ws)
    assert r.returncode == 0, r.stderr
    assert json.load(open(ledger.state_path(ws, "run.json")))["result"]["replayed_calls"] == 3


def test_cli_verify_cmd_implies_generic(fake_claude, tmp_path):
    ws = make_ws(str(tmp_path / "ws"))
    fake_claude.queue(scripted_run(worker_reply(GOODCMD, "ok", status="solved")))
    r = cli("run", "--dir", ws, "--verify-cmd", "python3 solution.py")
    assert r.returncode == 0, r.stderr
    rec = json.load(open(ledger.state_path(ws, "run.json")))
    assert rec["options"]["spec"] == "generic" and rec["result"]["verifier"] == "command"
    assert "ground truth: command `python3 solution.py`" in cli("status", "--dir", ws).stdout
    open(os.path.join(ws, "solution.py"), "w").write(BADCMD)
    c = cli("check", "--dir", ws, "--verify-cmd", "python3 solution.py")
    assert c.returncode == 1 and "exited 1" in c.stdout


def test_cli_math_answer_is_reported_as_unchecked(fake_claude, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "task.md").write_text("What is 6*7?")
    fake_claude.queue(scripted_run("### ANSWER\n6*7 = 42\nANSWER: 42\n### NOTES\n- **x:** y\n### NEXT\n- none\n### STATUS\nsolved"))
    r = cli("run", "--dir", str(ws), "--spec", "aime")
    assert r.returncode == 0, r.stderr
    assert "ANSWERED, not checked" in r.stderr and "SOLVED" not in r.stderr
    s = cli("status", "--dir", str(ws)).stdout
    assert "verdict: ANSWERED, not checked" in s and "ground truth: none" in s and "samples" not in s


def test_cli_refuses_to_nest_inside_a_role(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("TEAM_SOLVE_ROLE", "solve")
    r = cli("run", "--dir", make_ws(str(tmp_path / "ws")))
    assert r.returncode == 2 and "refusing to start a team run inside role 'solve'" in r.stderr
