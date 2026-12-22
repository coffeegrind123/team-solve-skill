"""Every prompt the loop sends, in one place.

These strings are the authors' own (GVS5H codebase/v2-current/escalation/multiagent.py
and orchestrator.py at b4cc2f7, MIT). They are copied verbatim on purpose:
test_loop.py runs the authors' code and ours against one scripted model and fails on a
single changed byte. Edit them only together with that test.
"""

# --- task specs (orchestrator.py) ---------------------------------------------

CODE_SOLVER = (
    "You are an elite competitive programmer. Solve the given problem in Python. "
    "Think carefully about algorithmic complexity and edge cases. "
    "Output EXACTLY ONE complete, self-contained Python program inside a single "
    "```python ...``` fenced block, and nothing else after it."
)

# Generic single-file solver for loop mode under a custom --verify-cmd: no contest framing,
# the verification command is the spec. Still one fenced program, because loop-mode workers
# are tool-less and emit text; multi-file or non-Python work belongs in team_solve.py.
GENERIC_SOLVER = (
    "You are an expert programmer. Write a single, complete, self-contained Python program "
    "that accomplishes the task and makes the stated verification command pass. "
    "Output EXACTLY ONE complete Python program inside a single ```python ...``` fenced block, "
    "and nothing else after it."
)

SPECS = {
    "code": {"kind": "code", "solver_system": CODE_SOLVER},
    "generic": {"kind": "code", "solver_system": GENERIC_SOLVER},
    "aime": {"kind": "math", "solver_system": (
        "You are an elite mathematician solving an AIME problem. The answer is an integer "
        "from 0 to 999. Reason step by step, then on the FINAL line output exactly "
        "'ANSWER: <integer>'."
    )},
    "math500": {"kind": "math", "solver_system": (
        "You are an elite mathematician. Solve the problem. Reason step by step, then on the FINAL "
        "line output exactly 'ANSWER: <final answer>' with the answer in simplest form (a number or "
        "simplified expression, written as it would appear in a textbook)."
    )},
    "gpqa": {"kind": "math", "solver_system": (
        "You are a PhD-level expert in physics, chemistry, and biology answering a multiple-choice "
        "question with options A, B, C, D. Reason carefully, then on the FINAL line output exactly "
        "'ANSWER: <letter>' where <letter> is the single correct option (A, B, C, or D)."
    )},
    "hle": {"kind": "math", "solver_system": (
        "You are answering a question from Humanity's Last Exam: an extremely difficult, "
        "expert-level question that may come from any academic discipline. It may be "
        "multiple-choice or require an exact free-form answer (a number, expression, name, or "
        "short phrase). If it is multiple-choice, answer with the option LETTER only -- note "
        "there may be more than four options. Reason carefully, then finish with exactly "
        "these two lines:\n"
        "ANSWER: <your succinct, exact final answer -- no explanation, no units unless asked>\n"
        "CONFIDENCE: <integer 0-100>"
    )},
}

# run_bench.py's LiveCodeBench framing, for `--wrap-lcb` on a bare statement.
FMT_STARTER = ("You will use the following starter code to write the solution to the "
               "problem and enclose your code within delimiters.")
FMT_STDIN = ("Read the inputs from stdin solve the problem and write the answer to stdout "
             "(do not directly test on the sample inputs). Enclose your code within "
             "delimiters as follows. Ensure that when the python program runs, it reads "
             "the inputs, runs the algorithm and writes output to STDOUT.")


def lcb_prompt(question, starter_code=""):
    p = f"### Question\n{question}\n\n"
    if starter_code:
        p += f"### Format: {FMT_STARTER}\n"
        p += f"```python\n{starter_code}\n```\n\n"
    else:
        p += f"### Format: {FMT_STDIN}\n\n"
    return p


# --- loop roles (multiagent.py) -----------------------------------------------

def format_rule(first, *rest):
    others = "".join(f", then the literal line '### {r}'" for r in rest)
    return ("\n\nTHE FORMAT IS MANDATORY AND YOUR REPLY IS PARSED BY A PROGRAM. "
            f"Begin your reply with the literal line '### {first}'{others}. "
            "Write nothing before the first header and nothing outside these sections. "
            "Do NOT solve the problem and do NOT write code -- a later worker does that. "
            "A reply without these exact header lines is discarded.")


def plan_system(kind, strict):
    s = (
        "You are the PRIMARY orchestrator (manager) of a small team of workers, all "
        f"expert at {'competitive programming' if kind == 'code' else 'olympiad mathematics'}. "
        "Given a problem, produce a short overarching plan to solve it, then a task list "
        "the workers can pick up. Respond with EXACTLY these sections:\n"
        "### PLAN\n<3-6 sentence strategy>\n"
        "### TASKS\n<3-6 bullet tasks, each a concrete unit of work>"
    )
    return s + format_rule("PLAN", "TASKS") if strict else s


def ideate_system(strict):
    s = (
        "You are the FIRST WORKER. Do NOT solve the problem and do NOT write any code. "
        "Just think about it: identify the core difficulty, then list SEVERAL DISTINCT "
        "candidate approaches (genuinely different algorithms / data structures / problem "
        "reductions, not variations of one idea), and note pitfalls for each. Describe each "
        "approach in prose only -- absolutely no code blocks; a later worker will implement. "
        "Respond with EXACTLY:\n### NOTES\n<your analysis>\n"
        "### NEXT\n<bullet list of distinct approaches to try next>"
    )
    return s + format_rule("NOTES", "NEXT") if strict else s


def ideate_user(problem, plan):
    return f"PROBLEM:\n{problem}\n\nPLAN:\n{plan}"


MANAGE_SYSTEM = (
    "You are the PRIMARY orchestrator and manager. You OWN the task list and decide "
    "when the problem is solved. Review the current progress and the latest worker's "
    "result, then:\n"
    "- The LATEST WORKER RESULT may include a SAMPLE TESTS verdict from actually running "
    "the code. Treat it as ground truth: only set STATUS 'done' if the solution PASSED the "
    "sample tests; if it FAILED, you MUST set STATUS 'continue' and choose a task that "
    "fixes the failing case or switches to a different approach.\n"
    "- If the current solution/answer is complete and correct, set STATUS to 'done'.\n"
    "- Otherwise CURATE the task list: merge duplicates, drop finished or irrelevant "
    "items, mark completed ones [done], and fold in ONLY genuinely new sub-tasks from "
    "the proposals. Then choose the single most valuable next task.\n"
    "- IMPORTANT: if the current solution keeps failing, or the last worker made no real "
    "progress, do NOT keep refining the same idea. Switch to a DIFFERENT approach "
    "(a different algorithm / data structure / reduction) from the notes, or ask for a "
    "new one. You have many rounds -- use them to try distinct approaches, not to polish "
    "a stuck one.\n"
    "Respond with EXACTLY these sections:\n"
    "### STATUS\n<done|continue>\n"
    "### NEXT\n<exact text of the ONE task to do next; omit if done>\n"
    "### TASKS\n<curated list, one per line, each '- [done] ...' or '- [todo] ...'>"
)


def manage_system(strict):
    return MANAGE_SYSTEM + format_rule("STATUS", "NEXT", "TASKS") if strict else MANAGE_SYSTEM


def manage_user(problem, kind, cur, notes, task_lines, last_summary, prop_lines):
    return (
        f"PROBLEM:\n{problem}\n\nCURRENT {'SOLUTION' if kind == 'code' else 'ANSWER'}:\n"
        f"{cur or '(none yet)'}\n\nNOTES:\n{notes}\n\n"
        f"CURRENT TASK LIST:\n{task_lines}\n\nLATEST WORKER RESULT: {last_summary}\n\n"
        f"PROPOSED NEW STEPS:\n{prop_lines}"
    )


CUTOFF_SYSTEM = (
    "A worker's solution attempt was CUT OFF when it hit the token limit. Summarize its "
    "partial attempt in 3-5 sentences: which approach it was pursuing, what it established "
    "or ruled out, how far it got, and what remained unfinished. Be concrete so another "
    "worker can resume or judge it. Do NOT try to finish the solution yourself."
)

NOTES_FMT = (
    "### NOTES\n<the COMPLETE notes file, rewritten. You are shown the current NOTES "
    "above: fold your findings into them, keep what still matters, and DELETE anything "
    "superseded, disproven, or now obvious. This REPLACES the file, so whatever you omit "
    "is gone. Organise it as '- **Topic:** ...' bullets, under ~800 words. Do NOT use "
    "markdown headings (#, ##), bold-only lines, or ALLCAPS: lines anywhere inside this "
    "section -- the reply is split on those, so they would truncate your notes.>\n"
)


def worker_system(kind, solver_system):
    if kind == "code":
        out_fmt = (
            "### CODE\n```python\n<the FULL updated self-contained program>\n```\n"
            + NOTES_FMT +
            "### NEXT\n<bullet list of remaining steps, or 'none'>\n### STATUS\n<solved|continue>"
        )
    else:
        out_fmt = (
            "### ANSWER\n<full worked solution, ending with the exact final "
            "ANSWER: line your instructions require>\n"
            + NOTES_FMT +
            "### NEXT\n<bullet list of remaining checks, or 'none'>\n### STATUS\n<solved|continue>"
        )
    return (
        f"You are a WORKER subagent, {solver_system} "
        "You share a workspace with the team. Build on the current work and notes where "
        "useful -- but if your task is to try a different approach, write a FRESH solution "
        "for that approach instead of patching the stuck one. "
        f"Respond with EXACTLY these sections:\n{out_fmt}"
    )


FINALIZE_GOAL = "Produce the DEFINITIVE final solution now, using all notes and current work."


def worker_user(problem, plan, notes, cur, goal):
    return (
        f"PROBLEM:\n{problem}\n\nPLAN:\n{plan}\n\n"
        f"NOTES:\n{notes}\n\nCURRENT WORK:\n{cur or '(none yet)'}\n\n"
        f"YOUR TASK: {goal}"
    )


# --- stress guard (ours; not in the authors' loop) ------------------------------

STRESS_SYSTEM = (
    "You are a test engineer for a competitive-programming team. An efficient solution is "
    "not needed here. Write two small, independent Python programs:\n"
    "1. BRUTE: an obviously correct brute force that reads the input from stdin exactly as the "
    "problem specifies and prints the answer exactly as the problem specifies. Use exhaustive "
    "search or direct simulation; speed does not matter, correctness does. It only has to "
    "handle tiny inputs.\n"
    "2. GEN: a random generator of tiny valid inputs. It takes one integer seed as its first "
    "command-line argument (sys.argv[1]), seeds random with it, and prints one complete valid "
    "input in the problem's exact format. Keep every size small enough that BRUTE finishes in "
    "well under a second, cover edge cases (minimum sizes, equal values, extremes of the "
    "small range), and respect every constraint and guarantee in the statement.\n"
    "Respond with EXACTLY these sections:\n"
    "### BRUTE\n```python\n<program>\n```\n"
    "### GEN\n```python\n<program>\n```"
)


def stress_user(problem, feedback=""):
    u = f"PROBLEM:\n{problem}"
    if feedback:
        u += f"\n\nYOUR PREVIOUS ATTEMPT WAS REJECTED: {feedback}\nFix it and answer again in the same format."
    return u
