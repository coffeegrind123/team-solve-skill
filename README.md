# team-solve

A [Claude Code](https://claude.com/claude-code) skill that gives a hard task to a team of Claude
agents and keeps going until the work is proven. A test command decides when it's done, not an
agent saying so.

```
/team-solve fix the login bug, done when pytest passes
```

That is all you need to know. Claude picks the options, starts the team in the background and
reports when it finishes.

## Install

```bash
git clone https://github.com/coffeegrind123/team-solve-skill ~/.claude/skills/team-solve
```

Keep the folder name `team-solve`. You need the Claude Code CLI (logged in; no API key needed),
Python 3.10+, git and bash, on Linux or WSL.

## How to use it

Open Claude Code in your project, type `/team-solve`, and say what you want in plain words:

| You type after `/team-solve` | What Claude runs |
|---|---|
| fix the login bug, done when pytest passes | `--check "pytest"` |
| write docs/setup.md until it covers Linux and WSL | `--until "it covers Linux and WSL"` |
| fix the race in the queue, keep it cheap and stop after 2 hours | `--attempts 1 --max-hours 2` |
| refactor the parser, don't use Fable, go test ./... must pass | `--check "go test ./..."`, with Opus in Fable's place |
| solve the contest problem in problem.txt | the contest loop, checked against the problem's samples |
| how's it going? | `status` |
| stop it | `stop` |
| resume it | `resume` |

**Say how to tell it's done.** This matters more than anything else in the prompt:

| You give | What decides | How strong the result is |
|---|---|---|
| a command, such as `pytest` | the command's exit code | as strong as the command |
| a condition in words | a reviewer and a separate judge | two model opinions, reported as "judged, not checked" |
| neither | a command the planner finds in your project, or else the judge | depends on which one it was |

**Leave the project alone while it runs.** The team edits the same files and restores snapshots
of them. It doesn't commit, so you review the result as an ordinary diff.

## What happens in a run

```
plan ── 3 direct attempts ── pick the best ── check ─┬─ passes ── review ── done
                                                     │
                                                     └─ fails ─── 2 proposals ── solve ── check
                                                                                   ▲        │
                                                                                   └ repair ┘  up to 10 rounds
```

1. A planner settles the check and which files the work may touch. For a bug, another agent
   writes a script that reproduces it, and the fix has to make that pass too.
2. Three agents each try the task on their own. Each attempt is tested against the others'
   checks, and the best one is kept.
3. If the best attempt passes, it gets a review and the run ends. Most small tasks stop here.
4. If not, the team takes over: two independent proposals, a solver, then rounds of review and
   repair.

Every agent starts fresh and knows only what is in the run's files. Each state that passes is
saved, so a later round that breaks something is undone. If nothing passes, the run says so and
says what still fails.

## Models

A quick first call to Haiku sizes up the task and picks a set of models. For hard coding work:

| Model | Does |
|---|---|
| Fable | plans, manages the rounds, judges, writes the final report |
| Opus | writes the code |
| Sonnet | makes the proposals, reviews |
| Haiku | sorts the task, reads failed checks |

Small tasks go mostly to Sonnet. This split is a design choice: it has not been benchmarked
against using one model for everything.

## What it costs

It uses your Claude plan or API key, and makes many calls. In test runs, at API prices:

| Run | Cost |
|---|---|
| a small bug fix | $0.45 to $0.66 |
| a task that couldn't pass, with two rounds on the hard-coding models | $2.56 |

Hard tasks can cost much more and run for hours. Say "keep it cheap" for one attempt instead of
three, or give a time limit. The default limit is 72 hours.

## Contest and math problems

A second mode follows the loop from the [GVS5H paper](https://arxiv.org/abs/2608.26480): a plan,
a list of approaches, then a manager and workers for up to 10 rounds. Programs are checked against
the problem's own samples, which is not the same as passing the hidden tests. Nothing checks a
math answer, so it is reported as "answered, not checked".

## Safety

- Agents that write code can run any shell command as your user, outside the project too. Use a
  container for code you don't trust.
- They don't read your `CLAUDE.md`, skills or hooks. Put a rule that matters in the task.
- Files that look like secrets (`.env`, keys, credentials) are kept out of snapshots and diffs.
- It refuses to run on your home directory, or on a plain folder holding several repositories.

## Without Claude Code's prompt

```bash
S=~/.claude/skills/team-solve/scripts
python3 $S/team_solve.py run "fix the login bug" --check "pytest" --dir path/to/project
python3 $S/team_solve.py status --dir path/to/project
python3 $S/team_solve.py help
```

It exits 0 when solved, 1 when not, 2 when it couldn't run, and 130 when stopped.
[references/options.md](references/options.md) has every option, the models for each kind of task,
and the files a run leaves in `.team-solve/`.

## Tests

They use a fake `claude`, so they cost nothing.

```bash
cd scripts
python3 -m unittest test_team_solve
python3 -m pytest test_loop.py   # needs the GVS5H code: see the top of the file
```

## Credits and licence

Apache-2.0. Built on [Memdoor](https://github.com/guregodevo/memdoor)'s team-solve workflows
(Apache-2.0) and [GVS5H](https://github.com/slee-persis/GVS5H) (MIT). [NOTICE](NOTICE) says what
came from where.
