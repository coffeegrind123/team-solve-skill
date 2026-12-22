# team-solve

A [Claude Code](https://claude.com/claude-code) Agent Skill that works a hard task to done
with a team of fresh Claude agents. A check decides success, not an agent's claim.

It makes direct attempts first. If they fail, a planner, two ideators, a solver, a reviewer
and a manager take over, with repair rounds until the check passes or the budget ends. A run
never leaves the project worse than a state already proven.

A second mode runs the GVS5H loop for contest problems and math questions.

## Install

```bash
git clone https://github.com/coffeegrind123/team-solve-skill ~/.claude/skills/team-solve
```

The directory must be named `team-solve`, to match the `name` in `SKILL.md`.

Needs the Claude Code CLI (logged in), Python 3.10+, git and bash, on Linux or WSL.

## Use

Ask in Claude Code:

```
team-solve until pytest passes
have the team fix this bug
solve this Codeforces problem with the team
resume the team run
```

Or run the script directly:

```bash
python3 ~/.claude/skills/team-solve/scripts/team_solve.py run "<task>" --check "<command>" --dir <project>
```

[references/options.md](references/options.md) lists the options, the model for each role and
the files a run leaves.

## Before you run it

- A run makes many model calls and can take hours. `--attempts 1` spends less.
- Roles that write can run any shell command as your user. Use a container for untrusted code.

## Tests

The tests use a fake `claude`, so they make no model calls.

```bash
cd scripts
python3 -m unittest test_team_solve
python3 -m pytest test_loop.py   # needs the GVS5H code: see the top of the file
```

## Licence

Apache-2.0. Adapted from [Memdoor](https://github.com/guregodevo/memdoor) (Apache-2.0) and
[GVS5H](https://github.com/slee-persis/GVS5H) (MIT). [NOTICE](NOTICE) says what came from where.
