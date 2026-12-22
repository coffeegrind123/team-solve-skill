# Options, models and files

Contents: Run options · Models · Loop options · Files a run leaves · Snapshots

## Run options (`team_solve.py run`)

| Option | Default | Effect |
|---|---|---|
| `--check CMD` | planner settles one | exit 0 is right; run with bash in the project |
| `--until SENTENCE` | none | binding end condition for the review and the judge |
| `--task-file FILE` | none | the task from a file |
| `--profile P` | `auto` | model table below; `auto` lets Haiku choose |
| `--attempts N` | 3 | direct attempts before the team, 0-5 |
| `--fanout` | off | surveys the code paths and unstated cases first, and grows to five attempts while the leaders tie. For bugs with several code paths; costs the most |
| `--baseline-failures allow` | `strict` | for a check that already fails for other reasons: counts only failures the change adds |
| `--rounds N` | 10 | repair rounds |
| `--max-hours H` | 72 | budget for the whole run |
| `--role-timeout D`, `--check-timeout D` | 4h, 1h | per role, per check |
| `--multi-day` | auto | Fable for planning, managing and auditing in every profile |
| `--improve` | off | keeps improving after the check passes |
| `--fresh` | off | starts over instead of resuming the same task |

Each has an environment default: `TEAM_SOLVE_ATTEMPTS`, `TEAM_SOLVE_FANOUT`, `TEAM_SOLVE_MAX_ROUNDS`, `TEAM_SOLVE_MAX_HOURS` and so on.

## Models

`team_solve.py preview` prints the full table without a model call. The `coding` profile:

| Role | Model | Effort |
|---|---|---|
| plan, manager, judge, audit | Fable | high |
| attempts, solve, repair, fix, reproduce | Opus | high |
| ideate A and B, review | Sonnet | high |
| router, triage, cut-off summary | Haiku | medium |

`everyday` puts Sonnet on most roles and Opus on review. `research` has Fable solve. `writing` and `general` use Sonnet, with Opus reviewing and Fable auditing. `high-volume` uses Haiku for most roles.

Override a tier with `TEAM_SOLVE_<FABLE|OPUS|SONNET|HAIKU>_MODEL` (an alias or a full model id) and `TEAM_SOLVE_<TIER>_EFFORT` (`low` to `max`). To keep Fable out of a run, set `TEAM_SOLVE_FABLE_MODEL=opus`.

This allocation is a design choice. It has not been benchmarked against one model for every role.

## Loop options (`loop_solve.py run`)

| Option | Default | Effect |
|---|---|---|
| `--keep-best` | off | puts back the last program that passed if the final one fails |
| `--stress` | off | checks programs against a generated brute force on small inputs |
| `--verify-cmd CMD` | samples | a command decides instead of the samples |
| `--spec S` | `code` | `aime`, `math500`, `gpqa` or `hle` write `answer.md` instead of a program |
| `--samples all` | `stdin` | also runs starter-code samples (`tests/func_name`) |
| `--model M`, `--effort E` | `opus`, `high` | one model plays every role, as in the paper |
| `--max-iters N` | 10 | manager and worker rounds |
| `--fresh` | off | asks again instead of replaying finished calls |

The prompts and control flow match the authors' code byte for byte. Claude Code has no temperature setting, so their sampling values are not sent, and their published scores don't carry over.

## Files a run leaves

`.team-solve/` in the project ignores itself in git. In `.team-solve/runs/<id>/`:

| File | Holds |
|---|---|
| `task.md`, `contract.md` | the task; what the planner settled: check, scope, done when |
| `result.json`, `state.json` | the verdict; every stage and role with model, time and cost |
| `keep.txt` | which candidate was kept, and why |
| `final-check.log`, `final-diff.txt` | the last check and the whole change |
| `round-NN/` | each role's answer, prompt and event stream |

`team_solve.py logs --role solve` prints a role's stream, and `check` runs the saved check again.

## Snapshots

Every candidate is kept as a git tree under `refs/team-solve/<id>/` (`base`, `attempt-a`, `round-01`, `team-final`). The branch, index and stash are never touched. Outside git, a repository in `.team-solve/shadow.git` holds them.

To read a file from one: `git show refs/team-solve/<id>/attempt-a:path`. To drop a run's refs: `git for-each-ref --format='%(refname)' refs/team-solve/<id> | xargs -n1 git update-ref -d`.
