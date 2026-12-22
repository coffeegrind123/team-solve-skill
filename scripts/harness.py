"""Workspace mechanics for team-solve: snapshots, restores, scope, test replay.

Everything here talks to git and the filesystem; nothing here calls a model.
The orchestrator (team_solve.py) works in stages and candidates, and reaches
the working tree only through this module.

Snapshots are tree objects, not stashes or commits on the user's branch:

    working tree ──git add -A (temporary index)──► tree ──commit-tree──► commit
                                                                            │
                                    refs/team-solve/<run>/<name> ◄──────────┘

The temporary index starts as a copy of the real one, so only changed files
are hashed and the user's own index is never written. The ref keeps the
objects alive through `git gc`. A restore diffs the tree now against the
target tree and applies that patch to the working tree only (`git apply`
without `--index`), so ignored files, excluded secrets and the run's own
`.team-solve/` directory are never touched, and HEAD never moves.

Measured upstream (guregodevo/memdoor workflows/team-solve, Nov 2026); the
numbers quoted in comments are theirs, on DeepSeek V4.1 Flash.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

GIT_TIMEOUT = 300
SNAPSHOT_REF_ROOT = "refs/team-solve"
SNAPSHOT_IDENTITY = {
    "GIT_AUTHOR_NAME": "team-solve",
    "GIT_AUTHOR_EMAIL": "team-solve@localhost",
    "GIT_COMMITTER_NAME": "team-solve",
    "GIT_COMMITTER_EMAIL": "team-solve@localhost",
}

# Files that steer agents rather than the product. An edit to one is reported
# even when the Scope covers its directory: a role that "keeps a lesson" in
# AGENTS.md changes every later session (upstream, 2026-11-05).
INSTRUCTION_FILES = {"AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules"}
INSTRUCTION_DIRS = (".pi/", ".claude/", ".cursor/", ".github/copilot")

# A directory named like this anywhere in the path, or a file stem like
# test_*, *_test, *.test.*: the same rule upstream's readonly.sh uses in every
# language.
TEST_DIRS = {"test", "tests", "testing", "__tests__", "spec", "specs"}


class HarnessError(RuntimeError):
    pass


@dataclass(frozen=True)
class Snapshot:
    name: str
    commit: str
    tree: str


@dataclass(frozen=True)
class Change:
    added: str
    removed: str
    path: str


# Written to a shadow repository's info/exclude: build output and dependency
# trees a plain folder has no .gitignore to keep out of every snapshot.
SHADOW_EXCLUDES = (
    ".team-solve/",
    "__pycache__/",
    "node_modules/",
    ".venv/",
    "venv/",
    "target/",
    ".mypy_cache/",
    ".pytest_cache/",
    "*.pyc",
)


class GitWorkspace:
    """The workspace as git sees it.

    Outside a git repository, `shadow_dir` (in the run's state directory)
    becomes a bare repository with the workspace as its work tree, so a plain
    folder gets the same snapshots, diffs, scope report and keep net. The
    project never sees it: nothing is written into the workspace but the state
    directory, which every pathspec excludes. Without `shadow_dir`,
    `available` is False outside git.
    """

    def __init__(self, workspace: Path, excludes: list[str], run_id: str, shadow_dir: Path | None = None):
        self.workspace = workspace
        self.excludes = excludes
        self.run_id = run_id
        self.top: Path | None = None
        self.shadow = False
        self.env: dict[str, str] = {}
        probe = self._raw(["rev-parse", "--show-toplevel"], cwd=workspace, check=False)
        if probe.returncode == 0 and probe.stdout.strip():
            self.top = Path(probe.stdout.strip())
        elif shadow_dir is not None and workspace.is_dir():
            self._init_shadow(shadow_dir)

    def _init_shadow(self, shadow_dir: Path) -> None:
        if not (shadow_dir / "HEAD").exists():
            shadow_dir.parent.mkdir(parents=True, exist_ok=True)
            self._raw(["init", "-q", "--bare", str(shadow_dir)], cwd=shadow_dir.parent)
            with (shadow_dir / "info" / "exclude").open("a", encoding="utf-8") as handle:
                handle.write("\n".join(SHADOW_EXCLUDES) + "\n")
        self.env = {"GIT_DIR": str(shadow_dir), "GIT_WORK_TREE": str(self.workspace)}
        self.shadow = True
        self.top = self.workspace

    @property
    def available(self) -> bool:
        return self.top is not None

    def _raw(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        data: bytes | None = None,
        check: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        try:
            base = {key: value for key, value in os.environ.items()
                    if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                env={**base, **self.env, **(env or {})},
                input=data if not text else (data.decode() if data is not None else None),
                capture_output=True,
                text=text,
                timeout=GIT_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HarnessError(f"git {' '.join(args[:2])}: {exc}") from exc
        if check and result.returncode != 0:
            stderr = result.stderr if text else result.stderr.decode(errors="replace")
            raise HarnessError(f"git {' '.join(args[:3])} exited {result.returncode}: {stderr.strip()[:400]}")
        return result

    def git(self, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        return self._raw(list(args), cwd=self.workspace, env=env, check=check).stdout

    def pathspec(self) -> list[str]:
        return ["--", ".", *self.excludes]

    # ── snapshots ────────────────────────────────────────────────────────

    def head_sha(self) -> str:
        return self.git("rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).strip()

    def head_ref(self) -> str:
        symbolic = self.git("symbolic-ref", "-q", "--short", "HEAD", check=False).strip()
        return symbolic or self.head_sha()

    def tree_now(self) -> str:
        with tempfile.TemporaryDirectory(prefix="team-solve-index-") as tmp:
            index = Path(tmp) / "index"
            real = Path(self.git("rev-parse", "--git-path", "index").strip())
            if not real.is_absolute():
                real = self.workspace / real
            if real.exists():
                shutil.copy2(real, index)
            env = {"GIT_INDEX_FILE": str(index)}
            self.git("add", "-A", *self.pathspec(), env=env)
            return self.git("write-tree", env=env).strip()

    def snapshot(self, name: str) -> Snapshot:
        tree = self.tree_now()
        parent = self.head_sha()
        args = ["commit-tree", tree, "-m", f"team-solve {self.run_id} {name}"]
        if parent:
            args[2:2] = ["-p", parent]
        commit = self.git(*args, env=SNAPSHOT_IDENTITY).strip()
        self.git("update-ref", f"{SNAPSHOT_REF_ROOT}/{self.run_id}/{name}", commit)
        return Snapshot(name=name, commit=commit, tree=tree)

    def lookup(self, name: str) -> Snapshot | None:
        ref = f"{SNAPSHOT_REF_ROOT}/{self.run_id}/{name}"
        commit = self.git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).strip()
        if not commit:
            return None
        tree = self.git("rev-parse", f"{commit}^{{tree}}").strip()
        return Snapshot(name=name, commit=commit, tree=tree)

    def restore(self, target: Snapshot) -> bool:
        """Make the working tree equal `target` within the pathspec; True if anything changed."""
        now = self.tree_now()
        if now == target.tree:
            return False
        patch = self._raw(
            [
                "diff",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--full-index",
                now,
                target.tree,
                *self.pathspec(),
            ],
            cwd=self.workspace,
            text=False,
        ).stdout
        if not patch:
            return False
        assert self.top is not None
        self._raw(
            ["apply", "--binary", "--whitespace=nowarn", "-"],
            cwd=self.top,
            data=patch,
            text=False,
        )
        if self.tree_now() != target.tree:
            raise HarnessError(f"restore of snapshot {target.name} left the tree different from it")
        return True

    # ── what changed ─────────────────────────────────────────────────────

    def diff(
        self,
        base: str,
        target: str,
        *,
        binary: bool = False,
        paths: list[str] | None = None,
    ) -> str:
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--relative"]
        if binary:
            args.append("--binary")
        spec = ["--", *paths] if paths else self.pathspec()
        return self.git(*args, base, target, *spec)

    def changes(self, base: str, target: str) -> list[Change]:
        out = self.git("diff", "--numstat", "--no-renames", "--relative", base, target, *self.pathspec())
        changes: list[Change] = []
        for line in out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3 and parts[2]:
                changes.append(Change(parts[0], parts[1], parts[2]))
        return changes

    def existed(self, tree: str, path: str) -> bool:
        prefix = self.git("rev-parse", "--show-prefix").strip()
        result = self._raw(["cat-file", "-e", f"{tree}:{prefix}{path}"], cwd=self.workspace, check=False)
        return result.returncode == 0

    def restore_paths(self, source: Snapshot, paths: list[str]) -> None:
        """Put `paths` back as they are in `source`, in the working tree only."""
        if paths:
            self.git("restore", f"--source={source.commit}", "--worktree", "--", *paths)

    # ── HEAD guard ───────────────────────────────────────────────────────

    def guard_head(self, want_ref: str, want_sha: str) -> str | None:
        """Undo a role's commit, checkout, or branch switch; return what was done.

        A direct attempt reviewing a commit ran `git checkout HEAD~1` and left
        the tree on the code before it (upstream, 2026-11-05). A soft reset
        keeps every change in the tree and index; only the ref moves back.
        """
        if not want_sha and not want_ref:
            return None
        now_ref = self.head_ref()
        now_sha = self.head_sha()
        if now_ref == want_ref and now_sha == want_sha:
            return None
        if now_ref == want_ref and want_sha:
            self.git("reset", "-q", "--soft", want_sha)
            return f"HEAD on {want_ref} moved to {now_sha[:12]} (a commit); reset --soft to {want_sha[:12]}, changes kept"
        if now_ref == want_ref and not want_sha:
            # The branch was unborn: deleting the ref is the exact undo, and
            # the tree and index keep the work.
            self.git("update-ref", "-d", f"refs/heads/{want_ref}")
            return f"a role made the first commit on unborn {want_ref}; the ref was removed, changes kept"
        if want_ref == want_sha and now_ref == now_sha:
            self.git("reset", "-q", "--soft", want_sha)
            return f"detached HEAD moved to {now_sha[:12]}; reset --soft to {want_sha[:12]}, changes kept"
        result = self._raw(["checkout", "-q", want_ref], cwd=self.workspace, check=False)
        if result.returncode != 0:
            raise HarnessError(
                f"HEAD moved to {now_ref} and could not be put back on {want_ref}: {result.stderr.strip()[:300]}"
            )
        if want_sha and self.head_sha() != want_sha:
            self.git("reset", "-q", "--soft", want_sha)
        return f"HEAD had moved to {now_ref}; put back on {want_ref}"


# ── scope ────────────────────────────────────────────────────────────────


def parse_scope(contract: str) -> list[str]:
    """The backticked paths under `## Scope`, normalised; `.` is the whole tree."""
    match = re.search(r"(?ms)^##\s*Scope\s*$(.*?)(?=^##\s|\Z)", contract)
    if not match:
        return []
    scope: list[str] = []
    for raw in re.findall(r"`([^`]*)`", match.group(1)):
        path = raw.strip()
        path = re.sub(r"^\./", "", path).rstrip("/") or "."
        if path not in scope:
            scope.append(path)
    return scope


def instruction_file(path: str) -> bool:
    return Path(path).name in INSTRUCTION_FILES or path.startswith(INSTRUCTION_DIRS)


def in_scope(path: str, scope: list[str]) -> bool:
    return any(entry == "." or path == entry or path.startswith(entry + "/") for entry in scope)


def beside_scoped_file(path: str, scope: list[str], is_new: bool, workspace: Path) -> bool:
    """A NEW file in the directory of a scoped file is in scope.

    A test needs its fixture beside it, and its name is not known in advance:
    a correct patch added tests/utils_tests/test_module/__main__.py next to
    the scoped tests/utils_tests/test_autoreload.py and was failed (upstream,
    2026-11-05). An edit to an existing file outside the Scope still counts.
    """
    if not is_new:
        return False
    for entry in scope:
        if entry == "." or not (workspace / entry).is_file():
            continue
        parent = str(Path(entry).parent)
        if parent != "." and path.startswith(parent + "/"):
            return True
    return False


@dataclass
class ScopeReport:
    text: str
    outside: list[str]
    inside: list[str]


def scope_report(
    changes: list[Change],
    scope: list[str],
    new_files: set[str],
    workspace: Path,
    head_note: str | None = None,
) -> ScopeReport:
    lines: list[str] = []
    if head_note:
        lines.append(head_note)
    if scope:
        lines.append("scope: " + " ".join(scope))
    else:
        lines.append("scope: none named in backticks in the contract, so not checked")
    outside: list[str] = []
    inside: list[str] = []
    for change in changes:
        counts = f" +{change.added} -{change.removed}"
        if change.added == "-":
            counts = " (binary)"
        covered = not scope or in_scope(change.path, scope) or beside_scoped_file(
            change.path, scope, change.path in new_files, workspace
        )
        if instruction_file(change.path) and not any(
            change.path == entry for entry in scope
        ):
            lines.append(f"OUTSIDE THE SCOPE (instruction file): {change.path}{counts}")
            outside.append(change.path)
        elif covered:
            lines.append(f"changed: {change.path}{counts}")
            inside.append(change.path)
        else:
            lines.append(f"OUTSIDE THE SCOPE: {change.path}{counts}")
            outside.append(change.path)
    if not changes:
        lines.append("no file changed since the run started")
    return ScopeReport(text="\n".join(lines) + "\n", outside=outside, inside=inside)


# ── tests ────────────────────────────────────────────────────────────────


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    if any(part in TEST_DIRS for part in parts[:-1]):
        return True
    name = parts[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return bool(
        re.match(r"^tests?_", stem)
        or re.search(r"_tests?$", stem)
        or re.search(r"\.test\.", name)
    )


_PY_SUMMARY = re.compile(
    r"[0-9]+ (passed|failed|errors?|skipped|deselected|xfailed|xpassed)[ ,].* in [0-9.]+s"
    r"|[0-9]+ (passed|failed|errors?|skipped) in [0-9.]+s"
    r"|no tests ran in [0-9.]+s"
)


def _count(line: str, word: str) -> int:
    match = re.search(rf"([0-9]+) {word}", line)
    return int(match.group(1)) if match else 0


def listed_failures(log: str) -> list[str] | None:
    """The failing tests a runner's log lists, sorted; None when it says nothing usable.

    Port of upstream failures.sh (#109): pytest's short summary, unittest's
    and Django's FAIL:/ERROR: headers, and go test's --- FAIL and package
    lines. None when the log is not a finished run of one of them, when its
    count of failures does not match the list it printed, or when it names no
    failing test: then nothing is known about which tests failed.
    """
    py: set[str] = set()
    py_count = 0
    py_done = False
    py_expected = 0
    ut: set[str] = set()
    ut_count = 0
    ut_ran = False
    ut_done = False
    ut_expected = 0
    go: set[str] = set()
    go_done = False
    for line in log.splitlines():
        if re.match(r"^(FAILED|ERROR) [^ (]", line):
            ident = line.split(" ", 1)[1]
            ident = re.sub(r" - .*$", "", ident)
            py.add(ident)
            py_count += 1
        if _PY_SUMMARY.search(line):
            py_done = True
            py_expected = _count(line, "failed") + _count(line, "error")
        if re.match(r"^(FAIL|ERROR): ", line):
            ut.add(line.split(": ", 1)[1])
            ut_count += 1
        if re.match(r"^Ran [0-9]+ tests? in ", line):
            ut_ran = True
        if ut_ran and re.match(r"^OK( |$)", line):
            ut_done = True
            ut_expected = 0
        if ut_ran and line.startswith("FAILED ("):
            ut_done = True
            ut_expected = 0
            for key in ("failures", "errors"):
                found = re.search(rf"{key}=([0-9]+)", line)
                if found:
                    ut_expected += int(found.group(1))
        go_fail = re.match(r"^[ \t]*--- FAIL: (.*?)(?: \([0-9.]+s\))?$", line)
        if go_fail:
            go.add(go_fail.group(1))
        if re.match(r"^(ok|FAIL|\?)[ \t]+[^ \t:]+([ \t]|$)", line):
            go_done = True
        go_pkg = re.match(r"^FAIL[ \t]+([^ \t:]+)(?:[ \t]+[0-9.]+s)?(?:[ \t].*)?$", line)
        if go_pkg:
            go.add(f"package {go_pkg.group(1)}")
    known = False
    out: set[str] = set()
    if py_done and py_count == py_expected:
        known = True
        out |= py
    elif py_done:
        return None
    if ut_done and ut_count == ut_expected:
        known = True
        out |= ut
    elif ut_ran:
        return None
    if go_done:
        known = True
        out |= go
    if not known or not out:
        return None
    return sorted(out)


def normalised_log(text: str) -> str:
    """The log without its first line and with every number replaced: two
    failures that differ only in timings and counts compare equal."""
    lines = text.splitlines()[1:]
    return "\n".join(re.sub(r"[0-9]+", "#", line) for line in lines)
