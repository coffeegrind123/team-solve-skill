---
name: team-solve
description: "Drives a task to done with a team of fresh Claude agents that work through files on disk, with a check deciding success instead of any agent's claim. Starts with direct attempts, then a planner, ideators, solver, reviewer, manager and repair rounds if they fail, and never leaves the project worse than a state already proven. Routes roles across Fable, Opus, Sonnet and Haiku. A second mode runs the GVS5H loop for contest problems and math questions. Use when the user wants a team on a hard task, or a task worked until a command passes or a condition holds. Examples: 'team-solve this', 'team-solve until pytest passes', 'have the team fix this bug', 'solve this Codeforces problem with the team', 'resume the team run'. Not for quick edits: a run makes many model calls."
license: Apache-2.0
compatibility: Claude Code CLI, logged in. Needs Python 3.10+, git and bash on Linux or WSL.
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/team_solve.py" *) Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/loop_solve.py" *) Read
---

# Team Solve

The scripts run the team. Start them, wait, and report. Don't do the task in this session, and don't rewrite the user's words into a spec: every role reads the task as given.

## Step 1: Pick the command

| The user has | Command |
|---|---|
| a task, and a command that proves it ("until pytest passes", "go test ./... must pass") | `team_solve.py run "<task>" --check "<command>"` |
| a task, and a condition no command can prove ("until it covers every option") | `team_solve.py run "<task>" --until "<the condition, in their words>"` |
| a task and nothing to check it with | `team_solve.py run "<task>"`: the planner finds a command, or a judge decides |
| a contest problem with samples | `loop_solve.py run --keep-best --stress` in a folder with `task.md` and `tests/N.in` + `tests/N.out` |
| a math or multiple-choice question | `loop_solve.py run --spec aime\|math500\|gpqa\|hle` in a folder with `task.md` |
| an earlier run to continue, inspect or stop | `team_solve.py resume`, `status`, `logs` or `stop` |

Add `--dir <project>` to every command: the project's root, or the subfolder the task is about. For a contest problem, make a new folder and copy the samples from the statement exactly; don't add tests of your own. For a demo, copy `${CLAUDE_SKILL_DIR}/assets/task.md` there and the `.in` and `.out` files beside it into `tests/`.

The user doesn't need to know any option: pick them from what they say. "Keep it cheap" is `--attempts 1`, and "stop after 2 hours" is `--max-hours 2`.

Read `references/options.md` if the user asks for a budget, other models, more attempts, `--fanout`, or a check that already fails before the run.

**Success criteria**: One command chosen, with the user's own words as the task and the right `--dir`.

## Step 2: Check that it can start

For `team_solve.py run`, run the chosen command once with `--preflight` in the foreground. It makes no model call and changes nothing:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/team_solve.py" run --preflight "<task>" --check "<command>" --dir <project>
```

If it refuses, tell the user why and stop. A home directory, or a plain folder holding several repositories, is refused on purpose. Skip this step for the other commands.

**Success criteria**: It printed `preflight ok`, or the command needs no preflight.

## Step 3: Run it in the background

Start the command with Bash and `run_in_background: true`:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/team_solve.py" run "<task>" --check "<command>" --dir <project>
```

Tell the user it started and that it can take from minutes to hours. The session is notified when it exits, so don't poll. If the user asks for progress, run `status`. Don't edit the project while it runs: the team is changing the same files and restoring snapshots of them.

**Success criteria**: The command has exited.

## Step 4: Report the result

| Exit | Meaning | Do |
|---|---|---|
| 0 | solved | report it |
| 1 | not solved; the best state is in the project | say what still fails |
| 2 | could not run (login, bad option) | quote the message; it says nothing about the task |
| 130 | `team_solve.py` stopped, by the user or at a usage limit | say why; `resume` continues it |

`loop_solve.py` exits 2 at a usage limit, and the same command continues it.

Run `status` with the same script and `--dir`, then read the diff in the project. Report the verdict, what decided it, what changed, whether a direct attempt or the team's work was kept, the cost line and any warnings. When status says **judged, not checked**, say so: two model verdicts agreed and nothing was run. **Answered, not checked** (math and multiple choice) is weaker still: the team agreed with itself.

**Success criteria**: The user knows the verdict, what decided it, and what changed.

## Gotchas

- **A result is as strong as its check.** Passing samples is not passing hidden tests, and a narrow command proves only what it tests.
- **Never help it pass.** Don't edit the check, its tests or the run's files, and don't finish the work by hand and report it as the team's.
- **It spends real quota.** A small fix takes about 8 model calls, and a failed first try adds many more. Small tasks are routed to Sonnet, hard ones to Opus and Fable. Suggest `--attempts 1` to spend less.
- **Roles can't write under `.claude/`.** Claude Code blocks that path in headless calls, so do tasks about skills or settings there directly.
- **Roles see no CLAUDE.md, skills, hooks or MCP servers.** The planner gets the start of `CLAUDE.md` and `README.md`. Put any other rule that matters in the task.
- **Writing roles can run any shell command** as the current user, outside the project too. Use a container for untrusted code.
- **Closing the session can end the run.** Finished roles are kept: use `resume`.
- **The loop starts over in its folder.** `loop_solve.py run` empties `solution.py`, `plan.md` and `notes.md`, so never point it at a project.
- **Files with secrets are left out.** The scripts list names such as `id_rsa` and `.env` only to keep those files out of snapshots and prompts.
