#!/usr/bin/env python3
"""Durable team-solve orchestrator for Claude Code.

The workflow follows the GVS5H/Memdoor method:

    route -> plan -> ideate A + B -> solve -> check
          -> triage -> review -> manage -> repair -> check (repeat)
          -> audit -> strict final check

Every model role is a fresh `claude -p` process (claude_cli.py). Roles communicate only
through files in `.team-solve/`, and only the check command decides success.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import claude_cli  # noqa: E402
from harness import (  # noqa: E402
    SNAPSHOT_REF_ROOT,
    Change,
    GitWorkspace,
    HarnessError,
    ScopeReport,
    Snapshot,
    is_test_path,
    listed_failures,
    normalised_log,
    parse_scope,
    scope_report,
)
from prompts import (  # noqa: E402
    ATTEMPT_INFORMED,
    ATTEMPT_ROLES,
    NO_TOOLS_SYSTEM,
    REWORK_GUIDANCE,
    ROLE_PROMPTS,
    role_prompt,
)

STATE_DIR = ".team-solve"
UNTIL_LABEL = "End condition (the run is done only when this holds):"
# 2: stage markers, git snapshots, the contract, direct attempts. A version 1
# run has no snapshot of the tree as found, so it cannot be resumed safely.
STATE_VERSION = 2
MAX_MAX_HOURS = 24 * 366
READ_ONLY_TOOLS = "Read,Grep,Glob"
NO_TOOLS = ""
WRITE_TOOLS = "Read,Bash,Edit,Write,Grep,Glob"
# Aliases, so each tier follows the newest model of its family.
MODEL_DEFAULTS = {tier: tier for tier in ("fable", "opus", "sonnet", "haiku")}
TIER_THINKING = {
    "fable": "high",
    "opus": "high",
    "sonnet": "high",
    "haiku": "medium",
}
VALID_THINKING = {"low", "medium", "high", "xhigh", "max"}
SENSITIVE_NAMES = {
    ".env",
    ".env.local",
    ".env.local.example",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
}
ROLE_TIERS = {
    "coding": {
        "router": "haiku",
        "plan": "fable",
        "ideate-a": "sonnet",
        "ideate-b": "sonnet",
        "solve": "opus",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "sonnet",
        "manager": "fable",
        "repair": "opus",
        "audit": "fable",
    },
    "everyday": {
        "router": "haiku",
        "plan": "sonnet",
        "ideate-a": "sonnet",
        "ideate-b": "sonnet",
        "solve": "sonnet",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "opus",
        "manager": "sonnet",
        "repair": "sonnet",
        "audit": "sonnet",
    },
    "research": {
        "router": "haiku",
        "plan": "fable",
        "ideate-a": "fable",
        "ideate-b": "sonnet",
        "solve": "fable",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "opus",
        "manager": "fable",
        "repair": "fable",
        "audit": "fable",
    },
    "writing": {
        "router": "haiku",
        "plan": "sonnet",
        "ideate-a": "sonnet",
        "ideate-b": "sonnet",
        "solve": "sonnet",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "opus",
        "manager": "sonnet",
        "repair": "sonnet",
        "audit": "fable",
    },
    "general": {
        "router": "haiku",
        "plan": "sonnet",
        "ideate-a": "sonnet",
        "ideate-b": "sonnet",
        "solve": "sonnet",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "opus",
        "manager": "sonnet",
        "repair": "sonnet",
        "audit": "fable",
    },
    "high-volume": {
        "router": "haiku",
        "plan": "sonnet",
        "ideate-a": "haiku",
        "ideate-b": "haiku",
        "solve": "haiku",
        "cutoff": "haiku",
        "triage": "haiku",
        "review": "sonnet",
        "manager": "sonnet",
        "repair": "haiku",
        "audit": "sonnet",
    },
}
# Roles added with the direct-attempt harness take the model of the role whose
# work they share, so every profile and TEAM_SOLVE_*_MODEL override covers them.
ROLE_ALIASES = {
    **{role: "solve" for role in ATTEMPT_ROLES},
    "reproduce": "repair",
    "fix": "repair",
    "readonly-justify": "review",
    "judge": "audit",
    "survey": "review",
    "cases": "review",
    "paths": "repair",
    "diverge": "manager",
}
WRITABLE_ROLES = {"solve", "repair", "fix", "reproduce", "paths", *ATTEMPT_ROLES}
CUTOFF_SUMMARIZABLE_ROLES = {"solve", "repair", "fix", *ATTEMPT_ROLES}
NO_TOOL_ROLES = {"plan", "ideate-a", "ideate-b", "review", "judge", "readonly-justify", "diverge"}
REQUIRED_OUTPUT_ROLES = {*ROLE_PROMPTS, *ATTEMPT_ROLES} - {"attempt"}
LONG_HORIZON_ROLES = {"plan", "manager", "audit"}
DEFAULT_ATTEMPTS = 3
MAX_ATTEMPTS = len(ATTEMPT_ROLES)
BASELINE_FAILURE_MODES = ("strict", "allow")
OUTLINE_FILES = (
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "Makefile",
    "go.mod",
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
)
WALK_SKIP_DIRS = {
    ".git",
    STATE_DIR,
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "target",
    "dist",
    "build",
}
PROFILE_CHOICES = (
    "auto",
    "coding",
    "everyday",
    "research",
    "writing",
    "general",
    "high-volume",
)
CLAIMED_RUN: tuple[Path, Path] | None = None
EARLY_STOP_REQUESTED = False


class TeamSolveError(RuntimeError):
    pass


class TeamStopped(TeamSolveError):
    pass


def request_early_stop(_signum: int, _frame: Any) -> None:
    global EARLY_STOP_REQUESTED
    EARLY_STOP_REQUESTED = True


def log(message: str = "") -> None:
    print(message, file=sys.stderr, flush=True)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_duration(raw: str | int | float, name: str) -> int:
    if isinstance(raw, (int, float)):
        seconds = int(raw)
    else:
        text = str(raw).strip().lower()
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([smhd]?)", text)
        if not match:
            raise TeamSolveError(f"{name} must look like 90s, 30m, 4h, or 2d; got {raw!r}")
        value = float(match.group(1))
        seconds = int(value * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)])
    if seconds <= 0:
        raise TeamSolveError(f"{name} must be greater than zero")
    return seconds


def positive_finite_float(
    raw: str | int | float,
    name: str,
    *,
    maximum: float | None = None,
) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise TeamSolveError(f"{name} must be a finite number greater than zero") from exc
    if not math.isfinite(value) or value <= 0:
        raise TeamSolveError(f"{name} must be a finite number greater than zero")
    if maximum is not None and value > maximum:
        raise TeamSolveError(f"{name} must not exceed {maximum:g}")
    return value


def bounded_int_setting(key: str, default: int, minimum: int, maximum: int) -> int:
    raw = setting(key, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise TeamSolveError(f"{key} must be an integer from {minimum} to {maximum}") from exc
    if value < minimum or value > maximum:
        raise TeamSolveError(f"{key} must be an integer from {minimum} to {maximum}")
    return value


def optional_bool(raw: str | None, name: str) -> bool | None:
    if raw is None or not str(raw).strip():
        return None
    value = str(raw).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise TeamSolveError(f"{name} must be one of 1/0, true/false, yes/no, or on/off; got {raw!r}")


def setting(key: str, default: str = "") -> str:
    return os.environ.get(key) or default


def normalize_model(value: str) -> str:
    value = value.strip()
    if not value:
        raise TeamSolveError("model id is empty")
    return value


def model_for(tier: str) -> str:
    key = f"TEAM_SOLVE_{tier.upper()}_MODEL"
    return normalize_model(setting(key, MODEL_DEFAULTS[tier]))


def thinking_for(tier: str) -> str:
    key = f"TEAM_SOLVE_{tier.upper()}_EFFORT"
    value = setting(key, TIER_THINKING[tier]).strip().lower()
    if value not in VALID_THINKING:
        raise TeamSolveError(f"{key} must be one of {', '.join(sorted(VALID_THINKING))}; got {value!r}")
    return value


def role_spec(
    profile: str,
    role: str,
    *,
    multi_day: bool = False,
) -> tuple[str, str, str]:
    base_role = ROLE_ALIASES.get(role, role)
    tier = ROLE_TIERS[profile][base_role]
    if multi_day and base_role in LONG_HORIZON_ROLES:
        tier = "fable"
    if role in WRITABLE_ROLES:
        tools = WRITE_TOOLS
    elif role in NO_TOOL_ROLES:
        tools = NO_TOOLS
    else:
        tools = READ_ONLY_TOOLS
    return model_for(tier), thinking_for(tier), tools


def state_home(workspace: Path) -> Path:
    return workspace / STATE_DIR


def current_path(workspace: Path) -> Path:
    return state_home(workspace) / "current.json"


def atomic_json(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.chmod(mode)
    os.replace(temp, path)


def atomic_text(path: Path, value: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    temp.write_text(value, encoding="utf-8")
    temp.chmod(mode)
    os.replace(temp, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def claim_run_lock(workspace: Path) -> Iterator[None]:
    if not workspace.is_dir():
        raise TeamSolveError(f"workspace is not a directory: {workspace}")
    home = state_home(workspace)
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    path = home / "run.lock"
    with path.open("a+", encoding="utf-8") as handle:
        path.chmod(0o600)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TeamSolveError(f"another team-solve process owns {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def set_current(workspace: Path, run_dir: Path) -> None:
    atomic_json(
        current_path(workspace),
        {"run_dir": os.path.relpath(run_dir, workspace), "updated_at": utc_now()},
    )


def current_run_dir(workspace: Path) -> Path | None:
    path = current_path(workspace)
    if not path.exists():
        return None
    try:
        data = read_json(path)
        raw = str(data["run_dir"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    run_dir = (workspace / raw).resolve()
    try:
        run_dir.relative_to(state_home(workspace).resolve())
    except ValueError:
        raise TeamSolveError(f"{path} points outside {state_home(workspace)}")
    return run_dir


def proc_start_ticks(pid: int) -> str | None:
    fields = proc_stat_fields(pid)
    return fields[19] if fields and len(fields) > 19 else None


def proc_stat_fields(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    close = raw.rfind(")")
    if close < 0:
        return None
    return raw[close + 2 :].split()


def pid_alive(pid: int | None, start_ticks: str | None = None) -> bool:
    if not pid or pid <= 0:
        return False
    fields = proc_stat_fields(pid)
    if fields and fields[0] == "Z":
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except OSError:
        return False
    if start_ticks and proc_start_ticks(pid) not in (None, start_ticks):
        return False
    return True


def process_tree(root_pid: int) -> tuple[set[int], dict[int, int]]:
    """Return live descendants of root_pid and each process's group id."""
    table: dict[int, tuple[int, int, str]] = {}
    try:
        entries = Path("/proc").iterdir()
    except OSError:
        return {root_pid}, {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        fields = proc_stat_fields(int(entry.name))
        if not fields or len(fields) < 3:
            continue
        table[int(entry.name)] = (int(fields[1]), int(fields[2]), fields[0])

    tree = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, (parent, _, state) in table.items():
            if pid in tree or state == "Z":
                continue
            if parent in tree:
                tree.add(pid)
                changed = True
    groups = {pid: table[pid][1] for pid in tree if pid in table}
    return tree, groups


def signal_process_tree(root_pid: int, owns_process_group: bool, signum: int) -> set[int]:
    pids, groups = process_tree(root_pid)
    current_pid = os.getpid()
    current_group = os.getpgrp()
    target_groups = {
        group
        for pid, group in groups.items()
        if group in pids and group != current_group
    }
    if owns_process_group and root_pid in groups:
        root_group = groups[root_pid]
        if root_group != current_group:
            target_groups.add(root_group)

    signalled_groups: set[int] = set()
    for group in sorted(target_groups):
        if group <= 0 or group == current_group:
            continue
        try:
            os.killpg(group, signum)
            signalled_groups.add(group)
        except OSError:
            continue
    for pid in sorted(pids):
        if pid == current_pid or groups.get(pid) in signalled_groups:
            continue
        try:
            os.kill(pid, signum)
        except OSError:
            continue
    return pids


def wait_for_processes(pids: set[int], timeout: float) -> set[int]:
    deadline = time.time() + timeout
    remaining = set(pids)
    while remaining and time.time() < deadline:
        remaining = {pid for pid in remaining if pid_alive(pid)}
        if remaining:
            time.sleep(0.1)
    return remaining


def stop_process_tree(
    root_pid: int,
    owns_process_group: bool,
    *,
    grace: float = 10,
) -> set[int]:
    pids = signal_process_tree(root_pid, owns_process_group, signal.SIGTERM)
    remaining = wait_for_processes(pids, grace)
    if not remaining:
        return set()
    refreshed, _ = process_tree(root_pid)
    hard_targets = remaining | refreshed
    pids = signal_process_tree(root_pid, owns_process_group, signal.SIGKILL)
    hard_targets |= pids
    for pid in hard_targets:
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            continue
    return wait_for_processes(hard_targets, 5)


def stop_tracked_processes(state: dict[str, Any]) -> set[int]:
    survivors: set[int] = set()
    for raw_record in (state.get("active_processes") or {}).values():
        if not isinstance(raw_record, dict):
            continue
        pid = safe_pid(raw_record.get("pid"))
        ticks = raw_record.get("pid_start_ticks")
        group = safe_pid(raw_record.get("pgroup"))
        if pid and pid_alive(pid, ticks):
            survivors |= stop_process_tree(pid, group == pid, grace=5)
    return {pid for pid in survivors if pid_alive(pid)}


def tail(path: Path, limit: int = 80) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-limit:])


def compact_text(text: str, limit: int = 240) -> str:
    one = " ".join(text.split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def sensitive_path(name: str) -> bool:
    path = Path(name)
    if path.name in SENSITIVE_NAMES or path.name.startswith(".env."):
        return True
    lowered = path.name.lower()
    return (
        path.suffix.lower() in {".key", ".pem", ".p12", ".pfx"}
        or "secret" in lowered
        or "credential" in lowered
    )


def git_excludes() -> list[str]:
    return [
        ":(exclude,glob)**/.team-solve/**",
        ":(exclude).env",
        ":(exclude).env.*",
        ":(exclude,glob)**/.env",
        ":(exclude,glob)**/.env.*",
        ":(exclude,glob)*.pem",
        ":(exclude,glob)**/*.pem",
        ":(exclude,glob)*.key",
        ":(exclude,glob)**/*.key",
        ":(exclude,glob)*.p12",
        ":(exclude,glob)**/*.p12",
        ":(exclude,glob)*.pfx",
        ":(exclude,glob)**/*.pfx",
        ":(exclude,glob)*secret*",
        ":(exclude,glob)**/*secret*",
        ":(exclude,glob)*credential*",
        ":(exclude,glob)**/*credential*",
    ]


def filtered_git_status(workspace: Path) -> str:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ERROR: {exc}"
    records = result.stdout.split(b"\0")
    lines: list[str] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        raw = record.decode("utf-8", errors="surrogateescape")
        status = raw[:2]
        path = raw[3:] if len(raw) > 3 else raw
        source = ""
        if status[:1] in ("R", "C") and index < len(records):
            source = records[index].decode("utf-8", errors="surrogateescape")
            index += 1
        if path.startswith(f"{STATE_DIR}/") or path == STATE_DIR:
            continue
        if sensitive_path(path) or (source and sensitive_path(source)):
            continue
        suffix = f" <- {source}" if source else ""
        lines.append(f"{status} {path}{suffix}")
    return "\n".join(lines) + ("\n" if lines else "")


@dataclass
class RoleRun:
    ok: bool
    text: str
    reason: str
    usage: dict[str, float]
    seconds: float


class Orchestrator:
    def __init__(
        self,
        workspace: Path,
        run_dir: Path,
        state: dict[str, Any],
        *,
        activate: bool = True,
        enforce_budget: bool = True,
    ):
        self.workspace = workspace
        self.run_dir = run_dir
        self.state = state
        self.enforce_budget = enforce_budget
        self.persist_process_state = activate
        self.state_lock = threading.Lock()
        self.proc_lock = threading.Lock()
        self.current_procs: dict[int, subprocess.Popen[bytes]] = {}
        self.last_inventory_refresh = 0.0
        self.stop_requested = False
        self.cancel_requested = threading.Event()
        self.git = GitWorkspace(
            workspace,
            git_excludes(),
            str(state.get("run_id") or "unknown"),
            shadow_dir=state_home(workspace) / "shadow.git",
        )
        self.role_timeout = parse_duration(
            str(state.get("role_timeout_sec") or setting("TEAM_SOLVE_ROLE_TIMEOUT", "4h")),
            "TEAM_SOLVE_ROLE_TIMEOUT",
        )
        self.check_timeout = parse_duration(
            str(state.get("check_timeout_sec") or setting("TEAM_SOLVE_CHECK_TIMEOUT", "1h")),
            "TEAM_SOLVE_CHECK_TIMEOUT",
        )
        raw_started = state.get("started_epoch")
        try:
            started = float(time.time() if raw_started is None else raw_started)
        except (TypeError, ValueError) as exc:
            raise TeamSolveError("saved started_epoch must be a finite positive timestamp") from exc
        if not math.isfinite(started) or started <= 0:
            raise TeamSolveError("saved started_epoch must be a finite positive timestamp")
        profile = str(state.get("profile") or "auto")
        if profile not in PROFILE_CHOICES:
            raise TeamSolveError(
                f"saved profile must be one of {', '.join(PROFILE_CHOICES)}; got {profile!r}"
            )
        raw_max_hours = 72 if state.get("max_hours") is None else state["max_hours"]
        max_hours = positive_finite_float(
            raw_max_hours,
            "max_hours",
            maximum=MAX_MAX_HOURS,
        )
        self.deadline = started + max_hours * 3600
        if not math.isfinite(self.deadline):
            raise TeamSolveError("saved budget produces a non-finite deadline")
        if activate:
            global CLAIMED_RUN
            self.state["pid"] = os.getpid()
            self.state["pid_start_ticks"] = proc_start_ticks(os.getpid())
            self.state["owns_process_group"] = os.getpgrp() == os.getpid()
            self.state["status"] = "running"
            self.state["updated_at"] = utc_now()
            CLAIMED_RUN = (workspace, run_dir)
            self.save()

    def save(self) -> None:
        with self.state_lock:
            self.state["updated_at"] = utc_now()
            atomic_json(self.run_dir / "state.json", self.state)

    def set_phase(self, phase: str, round_no: int | None = None) -> None:
        self.state["phase"] = phase
        if round_no is not None:
            self.state["current_round"] = round_no
        if self.persist_process_state:
            self.save()
        log(f"[team-solve] {phase}" + (f" round {round_no}" if round_no is not None else ""))

    def budget_problem(self) -> str | None:
        if time.time() >= self.deadline:
            return f"total budget expired ({self.state.get('max_hours')} hours)"
        return None

    def require_budget(self) -> None:
        if not self.enforce_budget:
            return
        problem = self.budget_problem()
        if problem:
            raise TeamSolveError(problem)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.time())

    def bounded_timeout(self, requested: float) -> float:
        return min(float(requested), self.remaining_seconds())

    def handle_signal(self, signum: int, _frame: Any) -> None:
        self.stop_requested = True

    def register_process(self, proc: subprocess.Popen[bytes]) -> None:
        with self.proc_lock:
            self.current_procs[proc.pid] = proc
        with self.state_lock:
            self.state.setdefault("active_processes", {})[str(proc.pid)] = {
                "pid": proc.pid,
                "pid_start_ticks": proc_start_ticks(proc.pid),
                "pgroup": proc.pid,
                "root_pid": proc.pid,
            }
        self.refresh_process_inventory(force=True)

    def refresh_process_inventory(self, *, force: bool = False) -> None:
        if not self.persist_process_state:
            return
        now = time.time()
        if not force and now - self.last_inventory_refresh < 1:
            return
        self.last_inventory_refresh = now
        with self.proc_lock:
            roots = list(self.current_procs)
        discovered: dict[str, dict[str, Any]] = {}
        for root_pid in roots:
            pids, groups = process_tree(root_pid)
            for pid in pids:
                if pid == os.getpid() or not pid_alive(pid):
                    continue
                discovered[str(pid)] = {
                    "pid": pid,
                    "pid_start_ticks": proc_start_ticks(pid),
                    "pgroup": groups.get(pid, pid),
                    "root_pid": root_pid,
                }
        with self.state_lock:
            active = self.state.setdefault("active_processes", {})
            for key, record in list(active.items()):
                if not isinstance(record, dict):
                    active.pop(key, None)
                    continue
                pid = safe_pid(record.get("pid"))
                if not pid_alive(pid, record.get("pid_start_ticks")):
                    active.pop(key, None)
            active.update(discovered)
            if not active:
                self.state.pop("active_processes", None)
        self.save()

    def unregister_process(self, proc: subprocess.Popen[bytes]) -> None:
        with self.proc_lock:
            self.current_procs.pop(proc.pid, None)
        with self.state_lock:
            active = self.state.setdefault("active_processes", {})
            active.pop(str(proc.pid), None)
            for key, record in list(active.items()):
                if not isinstance(record, dict) or record.get("root_pid") != proc.pid:
                    continue
                pid = safe_pid(record.get("pid"))
                if not pid_alive(pid, record.get("pid_start_ticks")):
                    active.pop(key, None)
            if not active:
                self.state.pop("active_processes", None)
        if self.persist_process_state:
            self.save()

    def terminate_process(self, proc: subprocess.Popen[bytes], grace: float = 10) -> None:
        try:
            pgroup = os.getpgid(proc.pid)
        except OSError:
            pgroup = proc.pid
        stop_process_tree(proc.pid, pgroup == proc.pid, grace=grace)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def terminate_all(self) -> None:
        with self.proc_lock:
            procs = list(self.current_procs.values())
        for proc in procs:
            self.terminate_process(proc)
        for proc in procs:
            self.unregister_process(proc)

    def install_signals(self) -> None:
        signal.signal(signal.SIGTERM, self.handle_signal)
        signal.signal(signal.SIGINT, self.handle_signal)

    def role_done_path(self, round_no: int, role: str) -> Path:
        round_dir = self.run_dir / f"round-{round_no:02d}"
        if role == "ideate-a":
            return round_dir / "proposals" / "A.md"
        if role == "ideate-b":
            return round_dir / "proposals" / "B.md"
        if role in ATTEMPT_ROLES:
            return round_dir / "attempts" / f"{role.split('-', 1)[1]}.md"
        return round_dir / f"{role}.md"

    def role_key(self, round_no: int, role: str) -> str:
        return f"{round_no:02d}:{role}"

    def role_evidence_paths(self, round_no: int, role: str) -> list[Path]:
        round_dir = self.run_dir / f"round-{round_no:02d}"
        worker = round_dir / ("solve.md" if round_no == 1 else "repair.md")
        task = self.run_dir / "task.md"
        tasks = round_dir / "tasks-before.json"
        plan = round_dir / "plan.md"
        proposal_a = round_dir / "proposals" / "A.md"
        proposal_b = round_dir / "proposals" / "B.md"
        check = round_dir / "check.log"
        diff = round_dir / "diff.txt"
        triage = round_dir / "triage.md"
        review = round_dir / "review.md"
        manager = round_dir / "manager.md"
        contract = self.run_dir / "contract.md"
        scope = round_dir / "scope.txt"
        if role in NO_TOOL_ROLES:
            return [task, self.context_path(round_no, role)]
        survey = self.run_dir / "survey.md"
        cases = self.run_dir / "cases.md"
        if role in {"router", "survey"}:
            return [task]
        if role in {"cases", "paths"}:
            return [task, survey]
        if role in ATTEMPT_ROLES:
            return [task, survey, cases] if self.state.get("fanout") else [task]
        if role == "reproduce":
            return [task, contract]
        if role == "fix":
            first = self.run_dir / "round-01"
            return [task, contract, first / "review.md", first / "judge.md", first / "direct-check.log",
                    first / "direct-scope.txt"]
        if role == "solve":
            first = self.run_dir / "round-01"
            return [
                task, contract, tasks, plan, proposal_a, proposal_b, check, diff,
                first / "pick.txt", first / "direct-check.log", first / "diverge.md",
            ]
        if role == "triage":
            return [task, contract, tasks, plan, proposal_a, proposal_b, check, diff, scope]
        if role == "manager":
            return [task, contract, tasks, plan, proposal_a, proposal_b, check, diff, scope, triage, review, worker]
        if role == "repair":
            previous = self.run_dir / f"round-{round_no - 1:02d}"
            return [
                task,
                contract,
                tasks,
                self.run_dir / "round-01" / "plan.md",
                previous / "scope.txt",
                previous / "readonly.md",
                previous / "manager.md",
                previous / "triage.md",
                previous / "review.md",
                previous / "diff.txt",
                previous / "check.log",
                manager,
            ]
        if role == "cutoff":
            return [task, plan]
        if role == "audit":
            return [
                task,
                self.run_dir / "tasks.json",
                self.run_dir / "final-check.log",
                self.run_dir / "final-diff.txt",
                *sorted(
                    path
                    for path in self.run_dir.rglob("*")
                    if path.is_file()
                    and path.suffix in {".md", ".json", ".txt", ".log"}
                    and path.name not in {"state.json", "result.json"}
                ),
            ]
        return [task]

    def role_evidence_sha256(self, round_no: int, role: str) -> str:
        digest = hashlib.sha256()
        for path in self.role_evidence_paths(round_no, role):
            try:
                relative = path.relative_to(self.run_dir).as_posix()
            except ValueError:
                relative = str(path)
            digest.update(relative.encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            try:
                data = path.read_bytes()
            except OSError:
                digest.update(b"<missing>")
            else:
                digest.update(len(data).to_bytes(8, "big"))
                digest.update(data)
            digest.update(b"\0")
        return digest.hexdigest()

    def role_prompt_sha256(
        self,
        round_no: int,
        role: str,
        extra_context: str = "",
    ) -> str:
        prompt = role_prompt(role) + "\n\n" + self.role_context(round_no, role)
        if extra_context:
            prompt += "\n\n" + extra_context
        evidence = self.role_evidence_sha256(round_no, role)
        return hashlib.sha256((prompt + "\n\nEVIDENCE\n" + evidence).encode()).hexdigest()

    def load_tasks(self) -> list[dict[str, Any]]:
        path = self.run_dir / "tasks.json"
        try:
            data = read_json(path)
        except (OSError, ValueError):
            data = self.state.get("tasks") or []
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def save_tasks(self, tasks: list[dict[str, Any]]) -> None:
        self.state["tasks"] = tasks
        atomic_json(self.run_dir / "tasks.json", tasks)
        if self.persist_process_state:
            self.save()

    def prior_role(
        self,
        round_no: int,
        role: str,
        prompt_sha256: str,
        *,
        model: str = "",
        thinking: str = "",
    ) -> str | None:
        key = self.role_key(round_no, role)
        record = (self.state.get("roles") or {}).get(key) or {}
        output = self.role_done_path(round_no, role)
        if record.get("status") != "done" or not output.exists():
            return None
        if record.get("prompt_sha256") != prompt_sha256:
            return None
        if model and record.get("model") != model:
            return None
        if thinking and record.get("thinking") != thinking:
            return None
        try:
            text = output.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if hashlib.sha256(text.encode()).hexdigest() != record.get("output_sha256"):
            return None
        if text:
            return text
        return None

    def role_context(self, round_no: int, role: str) -> str:
        round_dir = self.run_dir / f"round-{round_no:02d}"
        first = self.run_dir / "round-01"
        contract = self.run_dir / "contract.md"
        repro_line = (
            f"Reproduction (do not edit; run it from the workspace root): {self.repro_path}\n"
            if self.repro_active()
            else ""
        )
        if role in NO_TOOL_ROLES:
            attached = self.context_path(round_no, role)
            return (
                f"The attached file ({attached.name}) holds everything for this answer.\n"
                f"Verification command: {self.check_text()}\n"
                + {
                    "plan": "Answer with the plan, starting with the line ## Deliverable.",
                    "ideate-a": "Answer with your proposal alone.",
                    "ideate-b": "Answer with your proposal alone.",
                    "review": "Start your answer with the line verdict: PASS or verdict: FAIL.",
                    "judge": "Start your answer with the line verdict: PASS or verdict: FAIL.",
                    "readonly-justify": "Start your answer with the line verdict: PASS or verdict: FAIL.",
                    "diverge": "Answer with divergence.md's lines alone.",
                }[role]
            )
        if role in ATTEMPT_ROLES:
            check = self.attempt_check_path(role.split("-", 1)[1])
            informed = ""
            if self.state.get("fanout") and role != "attempt-a":
                informed = (
                    f"Survey of the code paths: {self.run_dir / 'survey.md'}\n"
                    f"Cases the task leaves unstated: {self.run_dir / 'cases.md'}\n"
                    f"{ATTEMPT_INFORMED}\n"
                )
            return (
                f"Workspace: {self.workspace}\n"
                f"Verification command (do not edit): {self.check_text()}\n"
                f"Write your attempt check here, and nothing else outside the workspace: {check}\n"
                f"{repro_line}"
                f"{informed}"
                "Do not delegate to another agent.\n\n"
                "The task, as the person wrote it:\n\n"
                f"{self.state['task_text'].rstrip()}\n"
            )
        if role == "survey":
            return (
                f"Workspace: {self.workspace}\n"
                f"Task file: {self.run_dir / 'task.md'}\n"
                f"Verification command: {self.check_text()}\n"
                "Do not delegate to another agent."
            )
        if role == "cases":
            return (
                f"Workspace: {self.workspace}\n"
                f"Task file: {self.run_dir / 'task.md'}\n"
                f"Survey of the code paths: {self.run_dir / 'survey.md'}\n"
                "Do not delegate to another agent."
            )
        if role == "paths":
            return (
                f"Workspace: {self.workspace}\n"
                f"Task file: {self.run_dir / 'task.md'}\n"
                f"Survey of the code paths: {self.run_dir / 'survey.md'}\n"
                f"Paths directory (write the checks here, nothing else): {self.run_dir / 'paths'}\n"
                "Do not delegate to another agent."
            )
        if role == "reproduce":
            return (
                f"Workspace: {self.workspace}\n"
                f"Task file: {self.run_dir / 'task.md'}\n"
                f"Contract: {contract}\n"
                f"Write the reproduction here: {self.repro_path}\n"
                f"Run directory (the only place you may write): {self.run_dir}\n"
                f"Verification command: {self.check_text()}\n"
                "Do not delegate to another agent."
            )
        if role == "audit":
            tasks_path = self.run_dir / "tasks.json"
        elif role in {"ideate-a", "ideate-b"}:
            tasks_path = round_dir / "tasks-initial.json"
        else:
            tasks_path = round_dir / "tasks-before.json"
        try:
            context_tasks = read_json(tasks_path)
        except (OSError, ValueError):
            context_tasks = self.load_tasks()
        if not isinstance(context_tasks, list):
            context_tasks = []
        tasks_text = task_lines(context_tasks)
        base = (
            f"Workspace: {self.workspace}\n"
            f"Task file: {self.run_dir / 'task.md'}\n"
            f"Contract (Deliverable, Scope, Done when): {contract}\n"
            f"Check command (do not edit): {self.check_text()}\n"
            f"{repro_line}"
            f"Run directory: {self.run_dir}\n"
            f"Round: {round_no}\n"
            f"Profile: {self.state.get('resolved_profile') or self.state['profile']}\n"
            "Use absolute paths from this context. Do not delegate to another agent.\n"
        )
        if role != "router":
            base += (
                f"Task list: {tasks_path}\n"
                f"Current task list:\n{tasks_text}\n"
                f"Current task chosen by the manager: {self.state.get('next_task') or '(none)'}\n"
            )
        if role == "fix":
            return (
                base
                + (
                    f"Read {first / 'review.md'} and {first / 'judge.md'} (the review passed the attempt; "
                    "the judge failed it), "
                    if self.state.get("direct_judge") == "FAIL"
                    else f"Read {first / 'review.md'} (the review that failed the attempt), "
                )
                + f"{first / 'direct-check.log'}, {first / 'direct-scope.txt'}, and the changed files."
            )
        if role == "solve":
            direct = ""
            if (self.stage("pick") or {}).get("picked"):
                test0 = self.stage("test-0") or {}
                direct = (
                    f"A direct attempt is already in the tree and did not pass ({test0.get('reason', 'unknown')}): "
                    f"read {first / 'pick.txt'} and {first / 'direct-check.log'}"
                    + (f" and {first / 'readonly.md'}" if (first / "readonly.md").exists() else "")
                    + ".\n"
                )
            rework = ""
            divergence = first / "diverge.md"
            if divergence.exists():
                refs = ", ".join(
                    self.snapshot_ref(f"attempt-{letter}") for letter in self.attempt_letters()
                )
                rework = (
                    f"divergence.md: {divergence}\ncases.md: {self.run_dir / 'cases.md'}\n"
                    f"survey.md: {self.run_dir / 'survey.md'}\nAttempt snapshots: {refs}\n"
                    f"{REWORK_GUIDANCE}\n"
                )
            return (
                base
                + f"Read {round_dir / 'plan.md'} and both proposals in {round_dir / 'proposals'}.\n"
                + direct
                + rework
                + "Complete the current task as the first milestone toward the full deliverable.\n"
                + "Modify the workspace as needed, then return your completion summary."
            )
        if role == "triage":
            return (
                base
                + f"Read {round_dir / 'check.log'}, {round_dir / 'diff.txt'}, and {round_dir / 'scope.txt'}.\n"
                + "The captured check status is "
                + {True: "passed", False: "failed", None: "undetermined"}[(self.state.get("last_check") or {}).get("passed", False)]
                + f" (exit {(self.state.get('last_check') or {}).get('exit', 'unknown')})."
            )
        if role == "manager":
            improvement = ""
            if (
                self.state.get("improve")
                and round_no < int(self.state.get("max_rounds") or 0)
            ):
                improvement = (
                    "\nImprovement mode is active. The check may already pass. "
                    "Return CONTINUE with the highest-value non-check-gaming improvement "
                    "until the final round; reserve DONE for the final round."
                )
            return (
                base
                + f"Read {first / 'plan.md'}, {round_dir / 'triage.md'}, "
                + f"{round_dir / 'review.md'}, {round_dir / 'check.log'}, "
                + f"{round_dir / 'diff.txt'}, {round_dir / 'scope.txt'}, "
                + f"and {round_dir / ('solve.md' if round_no == 1 else 'repair.md')}."
                + improvement
            )
        if role == "repair":
            previous = self.run_dir / f"round-{round_no - 1:02d}"
            manager = previous / "manager.md"
            manager_text = manager.read_text(encoding="utf-8", errors="replace") if manager.exists() else ""
            next_task = self.state.get("next_task") or field_value(manager_text, "NEXT_TASK")
            readonly = previous / "readonly.md"
            return (
                base
                + f"Read {previous / 'manager.md'}, {previous / 'review.md'}, "
                + f"{previous / 'triage.md'}, {previous / 'diff.txt'}, {previous / 'scope.txt'}, "
                + f"and {previous / 'check.log'}"
                + (f", and {readonly}" if readonly.exists() else "")
                + ".\n"
                + f"The manager's next task is: {next_task or '(not present; read manager.md)'}\n"
                + f"Keep the original plan at {first / 'plan.md'} in view."
            )
        if role == "cutoff":
            return base + "Summarize only the cut-off attempt supplied after this context."
        if role == "audit":
            return (
                base
                + f"Read {self.run_dir / 'final-check.log'}, "
                + f"{self.run_dir / 'final-diff.txt'}, {self.run_dir / 'keep.txt'}, "
                + f"{self.run_dir / 'tasks.json'}, and every ledger file in {self.run_dir}."
            )
        return base

    def role_environment(self, round_no: int, role: str) -> dict[str, str]:
        env = claude_cli.environment()
        env.update(
            {
                key: value
                for key, value in os.environ.items()
                if key.startswith("TEAM_SOLVE_TEST_")
            }
        )
        sandbox = self.run_dir / "sandbox" / f"round-{round_no:02d}" / role
        tmp = sandbox / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        tmp.chmod(0o700)
        env.update(
            {
                "TMPDIR": str(tmp),
                "TEAM_SOLVE_ROLE": role,
                "TEAM_SOLVE_WORKSPACE": str(self.workspace),
                "TEAM_SOLVE_RUN_DIR": str(self.run_dir),
            }
        )
        if role in ATTEMPT_ROLES:
            env["TEAM_SOLVE_ATTEMPT_CHECK"] = str(self.attempt_check_path(role.split("-", 1)[1]))
        if role == "reproduce":
            env["TEAM_SOLVE_REPRO"] = str(self.repro_path)
        return env

    def run_role(self, round_no: int, role: str, extra_context: str = "") -> str:
        if self.cancel_requested.is_set():
            raise TeamSolveError(f"{role} cancelled after a sibling role failed")
        self.require_budget()
        profile = self.state.get("resolved_profile") or self.state.get("profile")
        if profile not in ROLE_TIERS:
            profile = "coding" if role == "router" else "general"
        model, thinking, tools = role_spec(
            profile,
            role,
            multi_day=bool(self.state.get("multi_day")),
        )
        round_dir = self.run_dir / f"round-{round_no:02d}"
        round_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.role_done_path(round_no, role)
        attempts = int(self.state.get("role_retries", 1)) + 1
        prompt = role_prompt(role) + "\n\n" + self.role_context(round_no, role)
        if extra_context:
            prompt += "\n\n" + extra_context
        evidence_sha256 = self.role_evidence_sha256(round_no, role)
        prompt_sha256 = self.role_prompt_sha256(round_no, role, extra_context)
        cached = self.prior_role(
            round_no,
            role,
            prompt_sha256,
            model=model,
            thinking=thinking,
        )
        if cached is not None:
            log(f"  [{role}] already complete; skipped")
            return cached

        role_record = {
            "status": "running",
            "role": role,
            "round": round_no,
            "model": model,
            "thinking": thinking,
            "tools": tools or "none",
            "prompt_sha256": prompt_sha256,
            "evidence_sha256": evidence_sha256,
            "started_at": utc_now(),
        }
        key = self.role_key(round_no, role)
        with self.state_lock:
            self.state.setdefault("roles", {})[key] = role_record
        self.save()

        last_reason = ""
        for attempt in range(1, attempts + 1):
            self.require_budget()
            attempt_timeout = self.bounded_timeout(self.role_timeout)
            if attempt_timeout <= 0:
                self.require_budget()
            log_path = round_dir / f"{role}.attempt-{attempt}.jsonl"
            err_path = round_dir / f"{role}.attempt-{attempt}.stderr.log"
            role_record.update(
                {
                    "status": "running",
                    "reason": "",
                    "attempt": attempt,
                    "attempt_started_at": utc_now(),
                    "log": os.path.relpath(log_path, self.run_dir),
                    "stderr": os.path.relpath(err_path, self.run_dir),
                }
            )
            with self.state_lock:
                self.state.setdefault("roles", {})[key] = dict(role_record)
            self.save()
            log(f"  [{role}] {model} {thinking} attempt {attempt}/{attempts}")
            cmd = claude_cli.command(
                model,
                thinking,
                tools,
                writes=role in WRITABLE_ROLES,
                append_system=NO_TOOLS_SYSTEM if tools == NO_TOOLS else "",
            )
            # The suffix keeps it out of the audit's evidence (*.md, *.txt ...),
            # whose hash decides whether a finished role is reused.
            prompt_path = round_dir / f"{role}.attempt-{attempt}.prompt"
            stdin_text = prompt
            if role in NO_TOOL_ROLES:
                attached = self.context_path(round_no, role)
                stdin_text += f"\n\n---- attached file: {attached.name} ----\n\n{read_text(attached)}"
            atomic_text(prompt_path, stdin_text)
            env = self.role_environment(round_no, role)
            started = time.time()
            with prompt_path.open("rb") as stdin, log_path.open("wb") as out, err_path.open("wb") as err:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=self.workspace,
                        env=env,
                        stdin=stdin,
                        stdout=out,
                        stderr=err,
                        start_new_session=True,
                    )
                except OSError as exc:
                    last_reason = f"could not start claude: {exc}"
                    break
                self.register_process(proc)
                timed_out = False
                try:
                    while proc.poll() is None:
                        if self.stop_requested:
                            self.terminate_process(proc)
                            raise TeamStopped("stopped by operator")
                        if self.cancel_requested.is_set():
                            self.terminate_process(proc)
                            raise TeamSolveError(f"{role} cancelled after a sibling role failed")
                        if time.time() - started > attempt_timeout:
                            timed_out = True
                            self.terminate_process(proc)
                            break
                        self.refresh_process_inventory()
                        time.sleep(0.2)
                    rc = proc.wait()
                finally:
                    self.unregister_process(proc)

            seconds = time.time() - started
            parsed = claude_cli.parse_events(log_path)
            reason = ""
            cutoff_summary = ""
            if timed_out:
                reason = f"timed out after {attempt_timeout:.0f}s"
            elif self.stop_requested:
                raise TeamStopped("stopped by operator")
            elif rc != 0 and parsed["last_stop"] != "length":
                detail = parsed["last_error"] or tail(err_path, 8)
                reason = f"claude exited {rc}: {detail}"
            elif parsed["aborted"]:
                reason = "claude reported an aborted run"
            elif parsed["error"]:
                reason = parsed["error"]
            elif not parsed["settled"]:
                reason = "the claude stream ended without a result"
            elif (
                parsed["last_stop"] == "length"
                and role in CUTOFF_SUMMARIZABLE_ROLES
            ):
                parts = []
                if parsed["reasoning"]:
                    parts.append("## Partial reasoning\n" + parsed["reasoning"])
                if parsed["text"]:
                    parts.append("## Partial text\n" + parsed["text"])
                partial = "\n\n".join(parts).strip() or "(no partial text or reasoning was emitted)"
                if len(partial) > 12000:
                    partial = partial[:4500] + "\n\n[middle omitted]\n\n" + partial[-7000:]
                cutoff_dir = self.run_dir / f"round-{round_no:02d}"
                partial_path = cutoff_dir / f"{role}.cutoff.md"
                atomic_text(partial_path, partial.rstrip() + "\n")
                try:
                    cutoff_summary = self.run_role(
                        round_no,
                        "cutoff",
                        extra_context=(
                            f"The cut-off worker role was {role}.\n"
                            f"The original task was: {self.state.get('next_task') or '(read tasks.json)'}\n\n"
                            f"{partial}"
                        ),
                    ).strip()
                except TeamStopped:
                    raise
                except TeamSolveError as exc:
                    reason = f"cut-off attempt could not be summarized: {exc}"
                else:
                    with self.state_lock:
                        self.state["cutoff_count"] = int(self.state.get("cutoff_count") or 0) + 1
                    log(f"  [{role}] cut off at the output limit; summarized for the manager")
            elif parsed["last_stop"] != "stop":
                reason = (
                    f"assistant did not finish cleanly (stopReason={parsed['last_stop'] or 'missing'}): "
                    f"{parsed['last_error'] or 'no detail'}"
                )
            elif role in REQUIRED_OUTPUT_ROLES and not parsed["text"].strip():
                reason = "role returned no text"

            usage = parsed["usage"]
            common = {
                "seconds": round(seconds, 3),
                "attempt": attempt,
                "log": os.path.relpath(log_path, self.run_dir),
                "stderr": os.path.relpath(err_path, self.run_dir),
                "usage": usage,
                "finished_at": utc_now(),
            }
            if not reason:
                if cutoff_summary:
                    output_text = (
                        parsed["text"].rstrip()
                        + "\n\n## Cut-off summary\n"
                        + cutoff_summary.rstrip()
                        + "\n"
                    )
                else:
                    output_text = parsed["text"].rstrip() + "\n"
                atomic_text(output_path, output_text)
                role_record.update(common)
                role_record.update(
                    {
                        "status": "done",
                        "reason": "",
                        "cutoff_summarized": bool(cutoff_summary),
                        "output_sha256": hashlib.sha256(output_text.encode()).hexdigest(),
                    }
                )
            else:
                role_record.update(common)
                role_record.update({"status": "failed", "reason": reason})
            with self.state_lock:
                self.state.setdefault("roles", {})[key] = dict(role_record)
                totals = self.state.setdefault("usage", {})
                for name, value in usage.items():
                    totals[name] = round(float(totals.get(name, 0)) + float(value), 9)
            self.save()
            if not reason:
                log(f"  [{role}] done in {seconds:.0f}s")
                return parsed["text"]
            last_reason = reason
            log(f"  [{role}] failed: {reason}")
            if parsed["blocked"]:
                raise TeamStopped(f"no Claude call can work now ({parsed['blocked']}); resume when it can")

        role_record["status"] = "failed"
        role_record["reason"] = last_reason
        with self.state_lock:
            self.state.setdefault("roles", {})[key] = dict(role_record)
        self.save()
        raise TeamSolveError(f"{role} failed: {last_reason}")

    def capture_diff(self, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        parts = [
            f"captured_at: {utc_now()}",
            f"workspace: {self.workspace}",
        ]
        git = subprocess.run(
            ["git", "-C", str(self.workspace), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        base = self.base_snapshot() if self.state.get("git") else None
        if base is not None:
            now = self.git.tree_now()
            stat = self.git.git("diff", "--stat", "--no-renames", "--relative", base.tree, now, *self.git.pathspec())
            parts.append(f"\n## changes since the run started (stat)\n{stat}")
            parts.append(f"\n## changes since the run started\n{self.diff_since_base(limit=1_000_000)}")
        elif git.returncode != 0 or git.stdout.strip() != "true":
            parts.append("workspace is not a git repository; no diff snapshot available")
        else:
            parts.append(f"\n## status\n{filtered_git_status(self.workspace)}")
            excludes = git_excludes()
            commands = [
                (
                    "diff stat",
                    [
                        "git",
                        "-C",
                        str(self.workspace),
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--stat",
                        "--",
                        ".",
                        *excludes,
                    ],
                ),
                (
                    "diff",
                    [
                        "git",
                        "-C",
                        str(self.workspace),
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--binary",
                        "--",
                        ".",
                        *excludes,
                    ],
                ),
            ]
            for label, command in commands:
                try:
                    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    parts.append(f"\n## {label}\nERROR: {exc}")
                    continue
                text = (result.stdout + result.stderr).replace(".team-solve/", "<team-solve>/")
                parts.append(f"\n## {label} (exit {result.returncode})\n{text[:1_000_000]}")
                if len(text) > 1_000_000:
                    parts.append(f"\n[truncated {len(text) - 1_000_000} characters]")

            try:
                untracked = subprocess.run(
                    ["git", "-C", str(self.workspace), "ls-files", "--others", "--exclude-standard", "-z"],
                    capture_output=True,
                    timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                parts.append(f"\n## untracked files\nERROR: {exc}")
            else:
                names = [
                    name
                    for name in untracked.stdout.decode("utf-8", errors="surrogateescape").split("\0")
                    if name and not name.startswith(f"{STATE_DIR}/") and not sensitive_path(name)
                ]
                parts.append(f"\n## untracked files\n{len(names)} file(s)")
                for name in names:
                    try:
                        result = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(self.workspace),
                                "diff",
                                "--no-index",
                                "--no-textconv",
                                "--binary",
                                "--",
                                os.devnull,
                                name,
                            ],
                            capture_output=True,
                            text=True,
                            errors="replace",
                            timeout=30,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        parts.append(f"\n### {name}\nERROR: {exc}")
                        continue
                    text = (result.stdout + result.stderr).replace(".team-solve/", "<team-solve>/")
                    parts.append(f"\n### {name}\n{text[:1_000_000]}")
                    if len(text) > 1_000_000:
                        parts.append(f"\n[truncated {len(text) - 1_000_000} characters]")
        content = "\n".join(parts).rstrip() + "\n"
        if len(content) > 2_000_000:
            content = content[:2_000_000] + f"\n[global diff truncated at 2,000,000 characters]\n"
        atomic_text(destination, content)

    def run_process(
        self,
        argv: list[str],
        out: Any,
        timeout_seconds: float,
    ) -> tuple[int, bool]:
        """Run one command with its output in `out`; (exit, timed_out). Stop-aware."""
        try:
            proc = subprocess.Popen(
                argv,
                cwd=self.workspace,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            out.write(f"could not start {argv[0]}: {exc}\n".encode())
            return 127, False
        self.register_process(proc)
        started = time.time()
        timed_out = False
        try:
            while proc.poll() is None:
                if self.stop_requested:
                    self.terminate_process(proc)
                    raise TeamStopped("stopped by operator")
                if time.time() - started > timeout_seconds:
                    timed_out = True
                    self.terminate_process(proc)
                    break
                self.refresh_process_inventory()
                time.sleep(0.2)
            rc = proc.wait()
        finally:
            self.unregister_process(proc)
        return (124 if timed_out else rc), timed_out

    def check_seconds(self) -> float:
        self.require_budget()
        return (
            self.bounded_timeout(self.check_timeout)
            if self.enforce_budget
            else self.check_timeout
        )

    def check_text(self) -> str:
        """The check as every role reads it: the command, or why there is none."""
        if self.state.get("check"):
            source = " (settled by the planner)" if self.state.get("check_source") == "planner" else ""
            return f"{self.state['check']}{source}"
        if self.state.get("check_kind") == "judge":
            return "none: nothing can be run, so a fresh judge decides with the review"
        return "none given: the planner settles one from the project, or the judge decides"

    def run_check(self, destination: Path, *, record: bool = True) -> dict[str, Any]:
        timeout_seconds = self.check_seconds()
        destination.parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        if not self.state.get("check"):
            # No command: the judge decides. `exit: None` is how evaluate()
            # tells this apart from a command that ran.
            atomic_text(destination, "check: no command to run; the judge decides\n")
            result = {"exit": None, "timed_out": False, "seconds": 0.0, "at": utc_now(),
                      "log": os.path.relpath(destination, self.run_dir)}
            if record:
                self.state["last_check"] = result
                self.save()
            return result
        log(f"  [check] {self.state['check']}")
        with destination.open("wb") as out:
            exit_code, timed_out = self.run_process(
                ["bash", "--noprofile", "--norc", "-c", self.state["check"]],
                out,
                timeout_seconds,
            )
        destination.chmod(0o600)
        result = {
            "exit": exit_code,
            "timed_out": timed_out,
            "seconds": round(time.time() - started, 3),
            "at": utc_now(),
            "log": os.path.relpath(destination, self.run_dir),
        }
        if record:
            self.state["last_check"] = result
            self.save()
        log(f"  [check] exit {exit_code}" + (" (timed out)" if timed_out else ""))
        return result

    # ── the effective check ──────────────────────────────────────────────

    @property
    def repro_path(self) -> Path:
        return self.run_dir / "repro"

    def repro_active(self) -> bool:
        repro = self.state.get("repro") or {}
        return bool(repro.get("active")) and os.access(self.repro_path, os.X_OK)

    def baseline_log_text(self) -> str:
        baseline = self.state.get("baseline_check") or {}
        path = self.run_dir / str(baseline.get("log") or "round-00/baseline-check.log")
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def scope_changed(self) -> bool:
        """Whether any file inside the Scope changed since the run started."""
        if not self.git_ready():
            return True
        try:
            report = self.scope_report()
        except HarnessError:
            return True
        return bool(report.inside)

    def evaluate(self, destination: Path, *, record: bool = True) -> dict[str, Any]:
        """The operator's command, read against the baseline, plus the reproduction.

        `passed` is True or False, or None when the command fails on the tree
        as found too and its log names no tests (only with
        --baseline-failures allow): then the judge decides. `exit` stays the
        command's raw exit status.
        """
        result = self.run_check(destination, record=False)
        text = destination.read_text(encoding="utf-8", errors="replace")
        passed: bool | None = None if result["exit"] is None else result["exit"] == 0
        notes: list[str] = []
        baseline = self.state.get("baseline_check") or {}
        # A check the planner chose was not the operator's promise that the
        # tree passes it: like upstream, it counts only the failures a change
        # adds. The operator's own command stays strict unless they allow it.
        allow = (
            self.state.get("baseline_failures") == "allow"
            or self.state.get("check_source") == "planner"
        )
        if (
            passed is False
            and allow
            and baseline
            and baseline.get("exit") not in (None, 0)
        ):
            baseline_text = self.baseline_log_text()
            before = listed_failures(baseline_text)
            after = listed_failures(text)
            touched = self.scope_changed()
            if before is not None and after is not None:
                added = sorted(set(after) - set(before))
                if added:
                    passed = False
                    result["new_failures"] = added
                    notes.append(
                        "the tests this change makes fail (they pass on the tree as found):\n"
                        + "\n".join(f"  {name}" for name in added)
                    )
                elif set(after) == set(before) and not touched:
                    passed = False
                    notes.append(
                        "the check fails exactly as on the tree as found, and no file of the "
                        "Scope changed: the change did nothing it can see"
                    )
                else:
                    passed = True
                    result["preexisting_failures"] = before
                    notes.append(
                        f"the check fails on the tree as found too ({len(before)} failing there); "
                        "this change adds no failing test: it passes (only the failures a change adds count)"
                    )
            elif normalised_log(text) == normalised_log(baseline_text) and not touched:
                passed = False
                notes.append(
                    "the check fails as it did on the tree as found, and no file of the Scope "
                    "changed: the change did nothing it can see"
                )
            else:
                passed = None
                notes.append(
                    "the check also fails on the tree as found and its log lists no tests: "
                    "nothing it says counts, the judge decides"
                )
        if self.repro_active():
            with destination.open("ab") as out:
                out.write(
                    f"\nreproduction: {self.repro_path} (it fails on the tree as the run found it)\n".encode()
                )
                out.flush()
                repro_exit, _ = self.run_process([str(self.repro_path)], out, self.check_seconds())
            result["repro_exit"] = repro_exit
            if repro_exit == 0:
                notes.append("reproduction: passes (exit 0): the behaviour the Prompt describes is gone")
                if passed is None:
                    passed = True
            else:
                notes.append(
                    f"reproduction: FAILS (exit {repro_exit}): the behaviour the Prompt describes is still there"
                )
                passed = False
        if notes:
            with destination.open("a", encoding="utf-8") as out:
                out.write("\n" + "\n".join(notes) + "\n")
        result["passed"] = passed
        result["notes"] = notes
        if record:
            self.state["last_check"] = result
            self.save()
        verdict = {True: "passes", False: "FAILS", None: "undetermined"}[passed]
        log(f"  [check] {verdict}" + (f" ({notes[-1]})" if notes else ""))
        return result

    # ── git, candidates, scope ───────────────────────────────────────────

    def git_ready(self) -> bool:
        info = self.state.get("git") or {}
        return bool(info.get("available")) and self.git.available

    def warn(self, message: str) -> None:
        self.state.setdefault("warnings", []).append(message)
        log(f"[team-solve] warning: {message}")
        self.save()

    def base_snapshot(self) -> Snapshot | None:
        return self.git.lookup("base") if self.git_ready() else None

    def save_candidate(self, name: str) -> Snapshot | None:
        if not self.git_ready():
            return None
        snapshot = self.git.snapshot(name)
        self.state.setdefault("snapshots", {})[name] = {
            "commit": snapshot.commit,
            "tree": snapshot.tree,
            "ref": f"{SNAPSHOT_REF_ROOT}/{self.state['run_id']}/{name}",
        }
        self.save()
        return snapshot

    def restore_candidate(self, name: str) -> bool:
        if not self.git_ready():
            return False
        snapshot = self.git.lookup(name)
        if snapshot is None:
            raise TeamSolveError(f"snapshot {name} is missing from {SNAPSHOT_REF_ROOT}")
        try:
            changed = self.git.restore(snapshot)
        except HarnessError as exc:
            raise TeamSolveError(f"could not restore snapshot {name}: {exc}") from exc
        if changed:
            log(f"  [tree] restored {name}")
        return changed

    def guard_head(self) -> None:
        info = self.state.get("git") or {}
        if not self.git_ready():
            return
        try:
            note = self.git.guard_head(str(info.get("head_ref") or ""), str(info.get("head_sha") or ""))
        except HarnessError as exc:
            self.warn(str(exc))
            return
        if note:
            self.warn(note)

    def changes_since_base(self) -> list[Change]:
        base = self.base_snapshot()
        if base is None:
            return []
        return self.git.changes(base.tree, self.git.tree_now())

    def contract_text(self) -> str:
        path = self.run_dir / "contract.md"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def scope_report(self) -> ScopeReport:
        base = self.base_snapshot()
        if base is None:
            return ScopeReport(text="scope: not checked (no git snapshot of the tree as found)\n", outside=[], inside=[])
        changes = self.git.changes(base.tree, self.git.tree_now())
        new = {change.path for change in changes if not self.git.existed(base.tree, change.path)}
        return scope_report(changes, parse_scope(self.contract_text()), new, self.workspace)

    def write_scope(self, destination: Path) -> ScopeReport:
        try:
            report = self.scope_report()
        except HarnessError as exc:
            report = ScopeReport(text=f"scope: not checked ({exc})\n", outside=[], inside=[])
        atomic_text(destination, report.text)
        return report

    def diff_since_base(self, *, limit: int = 400_000) -> str:
        base = self.base_snapshot()
        if base is None:
            return "(no git snapshot of the tree as found: the change cannot be shown as a diff)\n"
        try:
            text = self.git.diff(base.tree, self.git.tree_now())
        except HarnessError as exc:
            return f"(diff unavailable: {exc})\n"
        text = text.replace(f"{STATE_DIR}/", "<team-solve>/")
        if len(text) > limit:
            text = text[:limit] + f"\n[diff truncated at {limit:,} characters of {len(text):,}]\n"
        return text or "(no change since the run started)\n"

    def has_changes(self) -> bool:
        if not self.git_ready():
            return True
        return bool(self.changes_since_base())

    # ── stages ───────────────────────────────────────────────────────────

    def stage(self, name: str) -> dict[str, Any] | None:
        return (self.state.get("stages") or {}).get(name)

    def mark(self, name: str, **data: Any) -> dict[str, Any]:
        record = {"at": utc_now(), **data}
        self.state.setdefault("stages", {})[name] = record
        self.save()
        return record

    def try_role(self, round_no: int, role: str, extra_context: str = "") -> str | None:
        """A role whose failure is one failed attempt, not the end of the run.

        23 runs of 500 on SWE-bench Verified had ended on a step's clock, 13 of
        them on a tree nothing had checked (upstream #151, #155). Operator stop
        and the total budget still end the run.
        """
        try:
            return self.run_role(round_no, role, extra_context)
        except TeamStopped:
            raise
        except TeamSolveError as exc:
            if self.budget_problem():
                raise
            self.warn(f"{self.role_key(round_no, role)} failed, the run goes on without it: {exc}")
            return None

    def try_parallel(self, round_no: int, roles: tuple[str, ...]) -> dict[str, str | None]:
        """Optional roles side by side; a failed one leaves its sibling running."""
        results: dict[str, str | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(roles)) as pool:
            futures = {role: pool.submit(self.run_role, round_no, role) for role in roles}
            pending = set(futures.values())
            while pending:
                done, pending = concurrent.futures.wait(
                    pending,
                    return_when=concurrent.futures.FIRST_EXCEPTION,
                )
                for future in done:
                    error = future.exception()
                    if isinstance(error, TeamStopped) or (
                        isinstance(error, TeamSolveError) and self.budget_problem()
                    ):
                        self.cancel_requested.set()
                        self.terminate_all()
                        for other in pending:
                            other.cancel()
                        raise error
                    if error is not None and not isinstance(error, TeamSolveError):
                        self.cancel_requested.set()
                        self.terminate_all()
                        raise error
        for role, future in futures.items():
            error = future.exception()
            if error is None:
                results[role] = future.result()
            else:
                self.warn(f"{self.role_key(round_no, role)} failed, the run goes on without it: {error}")
                results[role] = None
        return results

    def stage_base(self) -> None:
        if self.stage("base"):
            return
        info: dict[str, Any] = {"available": self.git.available, "shadow": self.git.shadow}
        if self.git.shadow:
            log(f"[team-solve] not a git repository: {state_home(self.workspace) / 'shadow.git'} tracks the run")
        if self.git.available:
            try:
                snapshot = self.git.snapshot("base")
                info.update(
                    base_tree=snapshot.tree,
                    base_commit=snapshot.commit,
                    head_ref=self.git.head_ref(),
                    head_sha=self.git.head_sha(),
                )
            except HarnessError as exc:
                info["available"] = False
                self.warn(f"no git snapshot of the tree as found ({exc}); the keep net is off")
        else:
            self.warn(
                "no git available for the workspace: one direct attempt, no snapshots, "
                "no keep net, no scope report, no replay of edited tests"
            )
        self.state["git"] = info
        self.mark("base", git=bool(info.get("available")))

    def stage_survey(self) -> None:
        """--fanout: every code path the task goes through, siblings included, before the plan."""
        if not self.state.get("fanout") or self.stage("survey"):
            return
        self.set_phase("survey", 1)
        text = self.try_role(1, "survey")
        atomic_text(self.run_dir / "survey.md", (text or "(no survey)\n").rstrip() + "\n")
        self.guard_head()
        if self.git_ready() and self.has_changes():
            self.warn("survey changed project files; they were put back")
            self.restore_candidate("base")
        self.mark("survey", written=text is not None)

    def stage_plan(self) -> None:
        if self.stage("plan"):
            return
        self.set_phase("plan", 1)
        self.write_context(1, "plan")
        plan = self.try_role(1, "plan") or ""
        self.settle_contract(plan)
        existing_tasks = self.load_tasks()
        tasks = (
            existing_tasks
            if existing_tasks
            else reconcile_tasks([], parse_task_items(plan), "")
        )
        self.save_tasks(tasks)
        initial_tasks = self.run_dir / "round-01" / "tasks-initial.json"
        if not initial_tasks.exists():
            atomic_json(initial_tasks, tasks)
        if tasks and not self.state.get("next_task"):
            self.state["next_task"] = tasks[0]["description"]
        self.mark("plan", planned=bool(plan.strip()))

    def settle_contract(self, plan: str) -> None:
        """The plan's Deliverable, Check, Reproduce, Scope and Done when into contract.md.

        A section the planner left out is filled safely, so a run never stops
        on its plan: the Check from the one the Prompt names, else the judge;
        the Scope from the paths the task names (else the whole tree), Done
        when from the Prompt itself, no reproduction. Two things only the
        operator sets win over the planner: --check is the Check, and --until
        is the first line of Done when, word for word (upstream settle.sh).
        """
        sections = markdown_sections(plan)
        filled: list[str] = []
        deliverable = sections.get("deliverable", "").strip()
        if not deliverable:
            deliverable = "changes to this tree"
            filled.append("Deliverable")
        # A run saved before prompt-only runs has a check and no source: the operator's.
        check_source = self.state.get("check_source", "operator" if self.state.get("check") else "")
        if check_source == "operator":
            kind, command = "command", str(self.state["check"])
        else:
            kind, command = settled_check(sections.get("check", ""), self.state["task_text"])
            if kind == "prompt":
                kind = "command"
                filled.append("Check")
            elif kind == "judge" and not re.match(r"(?i)^\W*judge\b", sections.get("check", "").strip()):
                filled.append("Check")
            check_source = "planner" if kind == "command" else ""
        reproduce_text = sections.get("reproduce", "").strip()
        reproduce = bool(re.match(r"(?i)^`?yes\b", reproduce_text))
        if not reproduce_text:
            reproduce_text = "no (not planned)"
            filled.append("Reproduce")
        scope = parse_scope("## Scope\n" + sections.get("scope", ""))
        if not scope:
            named = [
                path
                for path in dict.fromkeys(re.findall(r"`([^`\s]+)`", self.state["task_text"]))
                if (self.workspace / path.rstrip("/")).exists()
            ]
            scope = named or ["."]
            filled.append("Scope")
        done_when = sections.get("done when", "").strip()
        until = str(self.state.get("until") or "").strip()
        if until:
            rest = [line for line in done_when.splitlines() if line.strip() and until not in line]
            done_when = "\n".join([f"- {until}"] + rest)
        elif not done_when:
            done_when = "- (inferred) Everything the Prompt in task.md asks for, and nothing it does not."
            filled.append("Done when")
        check_line = f"`{command}`" if kind == "command" else "judge (nothing here can check the work: a fresh judge decides)"
        contract = (
            "# Contract\n\n"
            "task.md is the Prompt. This contract is the planner's reading of it.\n\n"
            f"## Deliverable\n{deliverable}\n\n"
            f"## Check\n{check_line}\n\n"
            f"## Reproduce\n{reproduce_text}\n\n"
            "## Scope\n" + "\n".join(f"`{path}`" for path in scope) + "\n\n"
            f"## Done when\n{done_when}\n"
        )
        atomic_text(self.run_dir / "contract.md", contract)
        self.state["contract"] = {"reproduce": reproduce, "scope": scope, "filled": filled}
        self.state["check_kind"] = kind
        self.state["check_source"] = check_source
        if kind == "command":
            self.state["check"] = command
        log(f"[team-solve] check settled: {kind}" + (f" `{command}` ({check_source})" if command and kind == "command" else ""))
        if filled:
            log(f"[team-solve] contract: filled safely: {', '.join(filled)}")
        self.save()

    def stage_settled_baseline(self) -> None:
        """The planner's check on the tree as found, before any attempt runs.

        The roles before this point change nothing (survey and plan are put
        back), so this is the tree the run started from. A command the shell
        cannot find or run (exit 127 or 126) can never pass: the planner chose
        one this project does not have, and the judge decides instead.
        """
        if self.stage("settled-baseline"):
            return
        if self.state.get("check_source") != "planner" or self.state.get("baseline_check"):
            self.mark("settled-baseline", ran=False)
            return
        self.set_phase("baseline", 1)
        baseline = self.run_check(self.run_dir / "round-00" / "baseline-check.log")
        if baseline["exit"] in (126, 127):
            self.warn(
                f"the planner's check `{self.state['check']}` cannot run here (exit {baseline['exit']}); "
                "the judge decides instead"
            )
            self.state.update(check="", check_kind="judge", check_source="")
            contract = self.contract_text()
            if contract:
                contract = re.sub(
                    r"(?ms)^## Check\n.*?(?=^## )",
                    "## Check\njudge (the planner's command cannot run here: a fresh judge decides)\n\n",
                    contract,
                )
                atomic_text(self.run_dir / "contract.md", contract)
            self.state.pop("last_check", None)
        else:
            self.state["baseline_check"] = baseline
            log(f"[team-solve] baseline: the settled check exits {baseline['exit']} on the tree as found")
        self.mark("settled-baseline", ran=True, exit=baseline["exit"])

    def stage_reproduce(self) -> None:
        """A check that fails until the Prompt's defect is gone, proven on the tree as found.

        On SWE-bench Verified 87 of the 107 wrong attempts had passed their
        check (upstream #150), and a check that already passes before any
        change proves no fix (#157). So a reproduction is written when the
        planner reads a defect in the Prompt, and whenever the operator's
        check already passes. It runs beside the check from then on.
        """
        if self.stage("reproduce"):
            return
        contract = self.state.get("contract") or {}
        baseline_passed = (self.state.get("baseline_check") or {}).get("exit") == 0
        if not contract.get("reproduce") and not baseline_passed:
            self.state["repro"] = {"active": False, "reason": "not planned"}
            self.mark("reproduce", active=False)
            return
        self.set_phase("reproduce", 1)
        self.try_role(1, "reproduce")
        self.guard_head()
        if self.git_ready() and self.has_changes():
            self.warn("reproduce changed project files; they were put back")
            self.restore_candidate("base")
        repro: dict[str, Any] = {"active": False}
        if not os.access(self.repro_path, os.X_OK):
            repro["reason"] = "no executable reproduction was written"
        else:
            log_path = self.run_dir / "round-01" / "repro-baseline.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("wb") as out:
                exit_code, _ = self.run_process([str(self.repro_path)], out, self.check_seconds())
            repro["baseline_exit"] = exit_code
            if exit_code != 0:
                repro["active"] = True
                repro["reason"] = f"fails on the tree as found (exit {exit_code})"
            else:
                os.replace(self.repro_path, self.run_dir / "repro.unproven")
                repro["reason"] = "passes on the tree as found: it reproduces nothing; set aside"
                self.warn("the reproduction passes on the tree as found; it was set aside as repro.unproven")
        self.state["repro"] = repro
        log(f"[team-solve] reproduction: {repro['reason']}")
        self.mark("reproduce", active=repro["active"])

    def attempt_letters(self) -> list[str]:
        count = int(self.state.get("attempt_count") or self.state.get("attempts") or 0)
        if count and not self.git_ready():
            count = 1
        return list("abcde"[: min(count, MAX_ATTEMPTS)])

    def attempt_check_path(self, letter: str) -> Path:
        return self.run_dir / "attempts" / letter / "check"

    def stage_fanout_inputs(self) -> None:
        """--fanout: the code paths and unstated cases the attempts read, and the path checks.

        Upstream team-solve-fanout (#280, #293): on the 23 SWE-bench Verified
        instances where no step touched the file the fix needed, the survey
        named every needed file in 17; where right and wrong attempts tied on
        every check, the wrong ones took the other side of a case the task
        never states, and a case list settled it as the reference fix did in
        14 of 21 lists.
        """
        if not self.state.get("fanout"):
            return
        if not self.stage("cases"):
            self.set_phase("cases", 1)
            text = self.try_role(1, "cases")
            atomic_text(self.run_dir / "cases.md", (text or "(no case list)\n").rstrip() + "\n")
            self.guard_head()
            if self.git_ready() and self.has_changes():
                self.warn("cases changed project files; they were put back")
                self.restore_candidate("base")
            self.mark("cases", written=text is not None)
        if not self.stage("paths"):
            self.set_phase("paths", 1)
            paths_dir = self.run_dir / "paths"
            paths_dir.mkdir(parents=True, exist_ok=True)
            self.try_role(1, "paths")
            self.guard_head()
            if self.git_ready() and self.has_changes():
                self.warn("paths changed project files; they were put back")
                self.restore_candidate("base")
            kept: list[str] = []
            for check in sorted(paths_dir.iterdir()):
                if not check.is_file() or not os.access(check, os.X_OK):
                    continue
                with (self.run_dir / "round-01" / f"path-{check.name}-base.log").open("wb") as out:
                    exit_code, _ = self.run_process([str(check)], out, self.check_seconds())
                if exit_code == 0:
                    rejected = paths_dir / "rejected"
                    rejected.mkdir(exist_ok=True)
                    os.replace(check, rejected / check.name)
                    self.warn(f"path check {check.name} passes on the tree as found: set aside")
                    continue
                kept.append(check.name)
            log(f"[team-solve] path checks: {', '.join(kept) or 'none'}")
            self.mark("paths", checks=kept)

    def stage_attempts(self) -> None:
        """Single calls on the Prompt as written, each on the tree as found.

        One of three attempts was right on 85% of SWE-bench Verified instances
        against 78% for one (upstream #159). Each is saved as a snapshot and
        the tree goes back to the start for the next. With --fanout the count
        grows past three, five at most, until the checks settle on a leader.
        """
        if "attempt_count" not in self.state:
            self.state["attempt_count"] = int(self.state.get("attempts") or 0)
            self.save()
        while True:
            for letter in self.attempt_letters():
                self.run_attempt(letter)
            letters = self.attempt_letters()
            if not self.state.get("fanout") or len(letters) >= MAX_ATTEMPTS or not letters:
                return
            if self.attempt_scores()["settled"]:
                return
            self.state["attempt_count"] = len(letters) + 1
            log(f"[team-solve] the checks do not settle on one attempt; attempt {len(letters) + 1}")
            self.save()

    def run_attempt(self, letter: str) -> None:
        name = f"attempt-{letter}"
        if self.stage(name):
            return
        self.set_phase("attempts", 1)
        if self.git_ready():
            self.restore_candidate("base")
        check = self.attempt_check_path(letter)
        check.parent.mkdir(parents=True, exist_ok=True)
        if check.exists():
            check.unlink()
        self.try_role(1, name)
        self.guard_head()
        snapshot = self.save_candidate(name)
        base = self.base_snapshot()
        patch_bytes = 0
        changed = True
        if snapshot is not None and base is not None:
            changed = snapshot.tree != base.tree
            patch_bytes = len(self.git.diff(base.tree, snapshot.tree, binary=True).encode())
        has_check = os.access(check, os.X_OK)
        self.mark(name, changed=changed, check=has_check, patch_bytes=patch_bytes)
        log(f"  [{name}] {'changed the tree' if changed else 'changed nothing'}; "
            f"{'check written' if has_check else 'no check written'}")

    def checks_for_pick(self) -> list[tuple[str, Path, str | None]]:
        """(name, executable, owner letter or None) for every check the pick runs."""
        checks: list[tuple[str, Path, str | None]] = []
        for letter in self.attempt_letters():
            check = self.attempt_check_path(letter)
            if (self.stage(f"attempt-{letter}") or {}).get("check") and os.access(check, os.X_OK):
                checks.append((f"check {letter}", check, letter))
        for name in (self.stage("paths") or {}).get("checks") or []:
            check = self.run_dir / "paths" / name
            if os.access(check, os.X_OK):
                checks.append((f"path {name}", check, None))
        return checks

    def attempt_scores(self) -> dict[str, Any]:
        """Run (or reuse) every check on every attempt that changed the tree.

        Results are cached in state.json by check and attempt, so a resumed
        run and a fan-out that grows do not run a check twice.
        """
        cache: dict[str, Any] = self.state.setdefault("pick_cache", {})
        letters = [
            letter for letter in self.attempt_letters()
            if (self.stage(f"attempt-{letter}") or {}).get("changed")
        ]
        pick_dir = self.run_dir / "round-01" / "pick"
        pick_dir.mkdir(parents=True, exist_ok=True)
        passes: dict[str, bool | None] = {}
        for letter in letters:
            key = f"operator:{letter}"
            if key not in cache:
                self.restore_candidate(f"attempt-{letter}")
                cache[key] = self.evaluate(pick_dir / f"{letter}-check.log", record=False)["passed"]
                self.save()
            passes[letter] = cache[key]
        points = {letter: 0 for letter in letters}
        matrix = [
            f"operator check on {letter}: {({True: 'passes', False: 'FAILS', None: 'undetermined'})[passes[letter]]}"
            for letter in letters
        ]
        discriminating = False
        for label, check, owner in self.checks_for_pick():
            base_key = f"{label}:base"
            if base_key not in cache:
                self.restore_candidate("base")
                with (pick_dir / f"{label.replace(' ', '-')}-base.log").open("wb") as out:
                    cache[base_key], _ = self.run_process([str(check)], out, self.check_seconds())
                self.save()
            if cache[base_key] == 0:
                matrix.append(f"{label}: passes on the tree as found: proves nothing")
                continue
            outcomes: list[bool] = []
            for letter in letters:
                if letter == owner:
                    continue
                key = f"{label}:{letter}"
                if key not in cache:
                    self.restore_candidate(f"attempt-{letter}")
                    with (pick_dir / f"{label.replace(' ', '-')}-on-{letter}.log").open("wb") as out:
                        cache[key], _ = self.run_process([str(check)], out, self.check_seconds())
                    self.save()
                passed = cache[key] == 0
                outcomes.append(passed)
                if passed:
                    points[letter] += 1
                matrix.append(f"{label} on {letter}: {'passes' if passed else 'FAILS'}")
            if len(set(outcomes)) > 1:
                discriminating = True
        rank = {True: 2, None: 1, False: 0}
        if len({passes[letter] for letter in letters}) > 1:
            discriminating = True
        best_key = max(((rank[passes[letter]], points[letter]) for letter in letters), default=None)
        leaders = [letter for letter in letters if (rank[passes[letter]], points[letter]) == best_key]
        return {
            "letters": letters,
            "passes": passes,
            "points": points,
            "matrix": matrix,
            "leaders": leaders,
            "settled": len(leaders) <= 1 or not discriminating,
        }

    def added_lines(self, letter: str) -> set[str]:
        base = self.base_snapshot()
        snapshot = self.git.lookup(f"attempt-{letter}")
        if base is None or snapshot is None:
            return set()
        return {
            line[1:].strip()
            for line in self.git.diff(base.tree, snapshot.tree).splitlines()
            if line.startswith("+") and not line.startswith("+++") and line[1:].strip()
        }

    def stage_pick(self) -> None:
        """Put the attempt the evidence favours into the tree.

        Ranked by the operator's check (with the reproduction), then points
        from the other attempts' checks and, with --fanout, the path checks.
        An attempt's own check must fail on the tree as found or it proves
        nothing, and an attempt never scores on its own check. Where the
        attempts' checks told them apart, upstream's pick was right 11 times
        of 12 (#159). A tie goes to the smaller change; with --fanout it goes
        first to consensus (the leader whose added lines the other leaders
        share most), then to attempt a, the plain call: smaller-change ties
        lost 3 of 30 instances the plain team had resolved (upstream #202,
        #250).
        """
        if self.stage("pick"):
            return
        if not self.attempt_letters():
            self.mark("pick", picked=None, reason="direct attempts are off (--attempts 0)")
            return
        letters = [
            letter for letter in self.attempt_letters()
            if (self.stage(f"attempt-{letter}") or {}).get("changed")
        ]
        if not letters:
            if self.git_ready():
                self.restore_candidate("base")
            atomic_text(self.run_dir / "round-01" / "pick.txt", "picked: nothing (no attempt changed the tree)\n")
            self.mark("pick", picked=None, reason="no attempt changed the tree", ranking=[])
            return
        if not self.git_ready():
            atomic_text(self.run_dir / "round-01" / "pick.txt", "picked: attempt a (the only attempt without git)\n")
            self.mark("pick", picked="a", reason="one attempt without git", ranking=["a"])
            return
        self.set_phase("pick", 1)
        scores = self.attempt_scores()
        passes, points = scores["passes"], scores["points"]
        rank = {True: 2, None: 1, False: 0}
        sizes = {letter: int((self.stage(f"attempt-{letter}") or {}).get("patch_bytes") or 0) for letter in letters}
        consensus = {letter: 0 for letter in letters}
        if self.state.get("fanout") and len(scores["leaders"]) > 1:
            lines = {letter: self.added_lines(letter) for letter in scores["leaders"]}
            for letter in scores["leaders"]:
                consensus[letter] = sum(
                    len(lines[letter] & lines[other]) for other in scores["leaders"] if other != letter
                )

        def order(letter: str) -> tuple:
            if self.state.get("fanout"):
                return (rank[passes[letter]], points[letter], consensus[letter], letter == "a", -letters.index(letter))
            return (rank[passes[letter]], points[letter], -sizes[letter], -letters.index(letter))

        ranking = sorted(letters, key=order, reverse=True)
        best = ranking[0]
        self.restore_candidate(f"attempt-{best}")
        summary = ", ".join(
            f"{letter}: check {({True: 'pass', False: 'fail', None: '?'})[passes[letter]]}, "
            f"{points[letter]} points, {sizes[letter]} bytes"
            + (f", consensus {consensus[letter]}" if self.state.get("fanout") else "")
            for letter in letters
        )
        text = f"picked: attempt {best} ({summary})\n\n" + "\n".join(scores["matrix"]) + "\n"
        atomic_text(self.run_dir / "round-01" / "pick.txt", text)
        log(f"[team-solve] picked attempt {best} ({summary})")
        self.mark("pick", picked=best, passes=passes, points=points, ranking=ranking)

    def route_profile(self) -> str:
        requested = self.state["profile"]
        if requested != "auto":
            self.state["resolved_profile"] = requested
            self.state["route_reason"] = "explicit --profile"
            self.save()
            return requested
        try:
            text = self.run_role(0, "router")
            data = json.loads(text.strip())
            if not isinstance(data, dict):
                raise ValueError("router response must be a JSON object")
            profile = data.get("profile")
            if profile in ("coding", "everyday", "research", "writing", "general", "high-volume"):
                horizon = data.get("horizon")
                if (
                    horizon in ("session", "multi-day")
                    and self.state.get("multi_day") is None
                ):
                    self.state["multi_day"] = horizon == "multi-day"
                self.state["resolved_profile"] = profile
                self.state["route_reason"] = str(data.get("rationale") or "Haiku router")
                self.save()
                return profile
            reason = "router returned an invalid profile"
        except TeamStopped:
            raise
        except TeamSolveError as exc:
            if self.budget_problem():
                raise
            reason = str(exc)
        except (ValueError, TypeError) as exc:
            reason = f"router returned invalid JSON: {exc}"
        profile = heuristic_profile(self.state["task_text"], self.state.get("check") or "")
        if self.state.get("multi_day") is None:
            self.state["multi_day"] = heuristic_multi_day(
                self.state["task_text"],
                self.state.get("check") or "",
            )
        self.state["resolved_profile"] = profile
        self.state["route_reason"] = f"fallback after {reason}"
        self.save()
        return profile


    def stage_test0(self) -> dict[str, Any]:
        """The picked attempt against the check, the Scope, and its tests as they were."""
        done = self.stage("test-0")
        if done:
            return done
        if not self.attempt_letters():
            return self.mark("test-0", passed=False, reason="no direct attempts")
        self.set_phase("test-0", 1)
        round_dir = self.run_dir / "round-01"
        picked = (self.stage("pick") or {}).get("picked")
        changed = picked is not None and self.has_changes()
        result = self.evaluate(round_dir / "direct-check.log")
        scope = self.write_scope(round_dir / "direct-scope.txt")
        readonly = self.readonly_replay(1, round_dir / "direct-check.log", label="direct")
        passed = changed and result["passed"] is not False and readonly.get("ok", True)
        self.save_candidate("direct")
        reason = (
            "nothing changed" if not changed
            else "the check fails" if result["passed"] is False
            else "it breaks tests it then edited" if not readonly.get("ok", True)
            else "passes" if result["passed"] else "undetermined check: the judge decides"
        )
        log(f"[team-solve] direct attempt: {reason}")
        return self.mark(
            "test-0",
            passed=passed,
            check_passed=result["passed"],
            outside=scope.outside,
            readonly=readonly,
            reason=reason,
        )

    def readonly_replay(self, round_no: int, check_log: Path, *, label: str) -> dict[str, Any]:
        """The check again with the change's edits to existing tests put back as they were.

        75 of 82 wrong attempts on SWE-bench Verified edited a test file that
        existed, and the replay against the original files failed a third of
        them (upstream readonly.sh, #169). Runs in place while no role is
        running, so the project's ignored dependencies are there.
        """
        result: dict[str, Any] = {"edited": [], "broken": [], "verdict": None, "ok": True}
        base = self.base_snapshot()
        if base is None or not self.state.get("check"):
            return result
        now = self.git.tree_now()
        edited = [
            change.path
            for change in self.git.changes(base.tree, now)
            if is_test_path(change.path) and self.git.existed(base.tree, change.path)
        ]
        if not edited:
            return result
        result["edited"] = edited
        round_dir = self.run_dir / f"round-{round_no:02d}"
        replay_log = round_dir / f"{label}-readonly-check.log"
        current = self.save_candidate(f"readonly-{label}-{round_no:02d}")
        assert current is not None
        try:
            self.git.restore_paths(base, edited)
            replay = self.run_check(replay_log, record=False)
        finally:
            self.git.restore(current)
        if replay["exit"] == 0:
            log(f"  [readonly] the check passes with the {len(edited)} edited test file(s) as they were")
            return result
        failing = listed_failures(replay_log.read_text(encoding="utf-8", errors="replace"))
        if failing is None:
            broken = ["(the runner's log lists no tests: see its tail below)"]
        else:
            current_failing = listed_failures(check_log.read_text(encoding="utf-8", errors="replace")) if check_log.exists() else None
            baseline_failing = listed_failures(self.baseline_log_text())
            broken = sorted(set(failing) - set(current_failing or []) - set(baseline_failing or []))
        if not broken:
            log("  [readonly] no test fails there that passes on the change")
            return result
        result["broken"] = broken
        edited_diff = self.git.diff(base.tree, now, paths=edited)
        report = (
            "# Tests the change edited, run as they were\n\n"
            f"The change edited these test files, which were there before: {', '.join(edited)}.\n"
            "With those files as they were and the rest of the change in place, the check fails. "
            "These tests fail there, and pass both on the tree as the run found it and on the change:\n\n"
            + "\n".join(f"- {name}" for name in broken)
            + "\n\n## What the check printed (its tail)\n\n```\n"
            + replay_log.read_text(encoding="utf-8", errors="replace")[-6000:]
            + "\n```\n\n## How the change edited those test files\n\n```diff\n"
            + edited_diff[:8000]
            + "\n```\n"
        )
        atomic_text(round_dir / "readonly.md", report)
        self.write_context(round_no, "readonly-justify")
        text = self.try_role(round_no, "readonly-justify")
        verdict = parse_verdict(text or "")
        result["verdict"] = verdict
        result["ok"] = verdict != "FAIL"
        log(f"  [readonly] {len(broken)} test(s) broken with their edits undone; justify: {verdict or 'no verdict'}")
        return result

    def judge(self, round_no: int) -> str | None:
        """One fresh call that has seen none of the team's reasoning decides fit to the task.

        Its `reproduction: wrong` discards the reproduction: the guard against
        one that misreads the Prompt (upstream judge.yaml, keep.yaml).
        """
        self.set_phase("judge", round_no)
        self.write_context(round_no, "judge")
        text = self.try_role(round_no, "judge") or ""
        verdict = parse_verdict(text)
        wrong = bool(re.search(r"(?mi)^\s*reproduction:\s*wrong\s*$", text))
        if wrong and self.repro_active():
            os.replace(self.repro_path, self.run_dir / "repro.rejected")
            repro = self.state.setdefault("repro", {})
            repro.update(active=False, rejected=True, reason="the judge ruled it misreads the Prompt")
            self.warn("the judge ruled the reproduction wrong: discarded (repro.rejected); the check is the command alone")
        self.state["judge"] = {
            "round": round_no,
            "verdict": verdict,
            "reproduction_wrong": wrong,
            "tree": self.git.tree_now() if self.git_ready() else None,
        }
        self.save()
        log(f"[team-solve] judge: {verdict or 'no verdict'}")
        return verdict

    def judge_applies(self) -> str | None:
        judge = self.state.get("judge") or {}
        if not judge:
            return None
        if self.git_ready() and judge.get("tree") != self.git.tree_now():
            return None
        return judge.get("verdict")

    def recheck(self, round_no: int, name: str = "check.log") -> dict[str, Any]:
        round_dir = self.run_dir / f"round-{round_no:02d}"
        result = self.evaluate(round_dir / name)
        self.write_scope(round_dir / "scope.txt")
        readonly = self.readonly_replay(round_no, round_dir / name, label="check")
        result["readonly_ok"] = readonly.get("ok", True)
        if not result["readonly_ok"] and result["passed"] is not False:
            result["passed"] = False
            result.setdefault("notes", []).append("the change breaks tests it then edited (readonly.md)")
        self.state["last_check"] = result
        self.save()
        return result

    def review(self, round_no: int, check_log: Path, scope_path: Path, result: dict[str, Any]) -> str | None:
        self.set_phase("review", round_no)
        self.write_context(round_no, "review", check_log=check_log, scope_path=scope_path, result=result)
        text = self.try_role(round_no, "review")
        verdict = parse_verdict(text or "")
        rule = "PASS" if verdict == "PASS" or (verdict is None and result.get("passed") is True) else "FAIL"
        self.state["last_review"] = {"round": round_no, "verdict": verdict, "rule": rule}
        self.save()
        return verdict

    def fallback(self, round_no: int) -> int:
        """--fanout: the next-ranked attempt replaces what keep kept, when it proves itself.

        Upstream (#236, #322, #349): where the review failed, the fan-out's
        next attempt was right on 11 of 11 LiveCodeBench runs and 9 of 11
        SWE-bench Verified runs, against 10 and 8 for what the run kept. It
        fires on a review's FAIL or on a final check that fails the work keep
        kept. Here the replacement must pass the check without a judge's FAIL,
        so the fallback can never make the run worse.
        """
        done = self.stage("fallback")
        if done:
            return int(done.get("round") or round_no)
        if not self.state.get("fanout") or not self.git_ready():
            return round_no
        review_failed = (self.state.get("last_review") or {}).get("rule") == "FAIL"
        final = self.final_evaluate(round_no)
        kept = str(self.state.get("keep") or "").startswith("kept:")
        check_failed = kept and final.get("passed") is False
        why = "review" if review_failed else "check" if check_failed else ""
        ranking = list((self.stage("pick") or {}).get("ranking") or [])
        if not why or len(ranking) < 2:
            self.mark("fallback", fired=False, why=why or "nothing failed", round=round_no)
            return round_no
        candidate = ranking[1]
        fallback_round = round_no + 2
        self.set_phase("fallback", fallback_round)
        self.save_candidate("pre-fallback")
        self.restore_candidate(f"attempt-{candidate}")
        self.state.pop("final_check", None)
        result = self.final_evaluate(fallback_round)
        verdict = self.judge(fallback_round)
        if proven_by(result["passed"], verdict):
            self.write_keep(
                f"fallback: attempt {candidate}, the fan-out's next attempt, replaced what keep kept "
                f"(the {why} failed it; check passes, judge {verdict or 'none'}; the replaced work is saved at "
                f"{self.snapshot_ref('pre-fallback')}). Before: {self.state.get('keep')}"
            )
            self.mark("fallback", fired=True, why=why, attempt=candidate, kept=True, round=fallback_round)
            return fallback_round
        self.restore_candidate("pre-fallback")
        self.state.pop("final_check", None)
        self.state.pop("judge", None)
        log(f"[team-solve] fallback: attempt {candidate} did not prove itself; what keep kept stays")
        self.mark("fallback", fired=True, why=why, attempt=candidate, kept=False, round=round_no)
        return round_no

    def direct_path(self) -> int:
        """The picked attempt passed: review it, repair on a FAIL, keep only what proves better.

        Upstream (#105, #158): a repair replaces a direct attempt that passed
        only when a check tells them apart, which means the reproduction; with
        the project's tests alone both pass, and it is the review's word
        against the attempt. Otherwise the attempt goes back and the repair is
        saved aside.
        """
        round_dir = self.run_dir / "round-01"
        test0 = self.stage("test-0") or {}
        result = self.state.get("last_check") or {}
        verdict = self.review(1, round_dir / "direct-check.log", round_dir / "direct-scope.txt", result)
        reviewed = "PASS" if verdict == "PASS" or (verdict is None and test0.get("check_passed") is True) else "FAIL"
        self.state["direct_review"] = verdict
        undecided = test0.get("check_passed") is None
        if reviewed == "PASS":
            if not undecided:
                self.write_keep("kept: the direct attempt, untouched (the review passed it)")
                return 1
            # Nothing ran that could decide: the judge's word is the check.
            judged = self.judge(1)
            self.state["direct_judge"] = judged
            if judged != "FAIL":
                self.write_keep(f"kept: the direct attempt, untouched (the review passed it, judge {judged or 'none'})")
                return 1
            log("[team-solve] the judge failed the direct attempt; one repair follows")
        self.set_phase("fix", 2)
        (self.run_dir / "round-02").mkdir(parents=True, exist_ok=True)
        self.try_role(2, "fix")
        self.guard_head()
        fixed = self.recheck(2)
        self.capture_diff(self.run_dir / "round-02" / "diff.txt")
        verdict = self.judge(2)
        if fixed["passed"] is False:
            # A judge PASS cannot carry a failing check.
            verdict = verdict if verdict == "FAIL" else None
        proven = proven_by(fixed["passed"], verdict)
        repro_ok = self.repro_active() and fixed.get("repro_exit") == 0
        # Where no command decides, the judge is what tells the two apart: it
        # passed the repair, and the review or the judge failed the attempt.
        judged_apart = undecided and fixed["passed"] is None and verdict == "PASS"
        self.save_candidate("fix")
        if proven and (repro_ok or judged_apart):
            self.write_keep(
                "kept: the repair ("
                + ("check passes with the reproduction" if repro_ok else "nothing could be run; the judge passed it")
                + f", judge {verdict or 'none'}; the direct attempt passed test-0, "
                + ("the judge failed it)" if self.state.get("direct_judge") == "FAIL" else "the review failed it)")
            )
        else:
            self.restore_candidate("direct")
            why = f"check {'passes' if fixed['passed'] else 'fails'}, judge {verdict or 'none'}"
            if proven:
                why += ", and no reproduction to tell them apart"
            self.write_keep(
                "put back: the direct attempt, which passed test-0 (the repair after the review did "
                f"not prove better: {why}; it is saved at {self.snapshot_ref('fix')})"
            )
        return 2

    def team_path(self) -> int:
        self.set_phase("ideate", 1)
        self.write_context(1, "ideate-a")
        self.try_parallel(1, ("ideate-a", "ideate-b"))
        if (
            self.state.get("fanout")
            and (self.stage("pick") or {}).get("picked")
            and len((self.stage("pick") or {}).get("ranking") or []) > 1
        ):
            self.set_phase("diverge", 1)
            self.write_context(1, "diverge")
            self.try_role(1, "diverge")

        rounds = int(self.state["max_rounds"])
        round_no = 1
        while round_no <= rounds:
            self.require_budget()
            tasks = reconcile_tasks(
                self.load_tasks(),
                self.load_tasks(),
                self.state.get("next_task") or "",
            )
            self.save_tasks(tasks)
            round_dir = self.run_dir / f"round-{round_no:02d}"
            atomic_json(round_dir / "tasks-before.json", tasks)
            if round_no == 1:
                self.set_phase("solve", round_no)
                self.try_role(round_no, "solve")
            else:
                self.set_phase("repair", round_no)
                self.try_role(round_no, "repair")
            self.guard_head()

            self.set_phase("verify", round_no)
            check = self.recheck(round_no)
            passed = check["passed"] is True
            if passed:
                self.save_candidate(f"round-{round_no:02d}")
                proven = self.state.setdefault("proven", [])
                if f"round-{round_no:02d}" not in proven:
                    proven.append(f"round-{round_no:02d}")
                self.save()

            self.capture_diff(round_dir / "diff.txt")
            self.set_phase("triage", round_no)
            self.try_role(round_no, "triage")
            reviewed = self.review(round_no, round_dir / "check.log", round_dir / "scope.txt", check)
            if check["passed"] is None and reviewed == "PASS" and self.has_changes():
                # Nothing ran that could decide: a round the review passes goes
                # to the judge, and a judged PASS is a proven state the keep
                # net can put back if a later round breaks it.
                if self.judge(round_no) == "PASS":
                    passed = True
                    self.save_candidate(f"round-{round_no:02d}")
                    proven = self.state.setdefault("proven", [])
                    if f"round-{round_no:02d}" not in proven:
                        proven.append(f"round-{round_no:02d}")
                    self.save()
            self.set_phase("manage", round_no)
            self.state.pop("next_task", None)
            manager = self.try_role(round_no, "manager")
            if manager is None:
                manager = "STATUS: CONTINUE\n"
            status = field_value(manager, "STATUS").upper()
            next_task = field_value(manager, "NEXT_TASK")
            previous_tasks = self.load_tasks()
            curated = parse_task_items(manager)
            tasks = reconcile_tasks(previous_tasks, curated, next_task)
            if not next_task:
                pending = [task for task in tasks if task.get("status") != "done"]
                if pending:
                    next_task = str(pending[0].get("description") or "")
            tasks = reconcile_tasks(previous_tasks, curated, next_task)
            self.save_tasks(tasks)
            if next_task:
                self.state["next_task"] = next_task
            improving = bool(self.state.get("improve"))
            if passed and status == "DONE" and (not improving or round_no >= rounds):
                break
            if check["passed"] is None and status == "DONE":
                break
            if not passed and status == "DONE":
                log("[team-solve] manager said DONE while the check failed; continuing")
            if improving and passed and status == "DONE":
                log("[team-solve] continuing improvement after a passing check")
            if round_no >= rounds:
                break
            if not passed and not next_task:
                next_task = (
                    "Fix the failing verification command at its root cause, "
                    "or switch to a different approach from the proposals."
                    if check["passed"] is False
                    else "Address the required next action in the review."
                )
                self.state["next_task"] = next_task
                self.save_tasks(
                    reconcile_tasks(
                        self.load_tasks(),
                        self.load_tasks(),
                        next_task,
                    )
                )
            if self.state.get("improve") and not next_task:
                self.state["next_task"] = (
                    "Address the highest-value item in review.md without weakening "
                    "the verification command or its tests."
                )
            round_no += 1
        self.keep_team(round_no)
        return round_no

    def keep_team(self, round_no: int) -> None:
        """Never end worse than a state the check already proved.

        The final tree stays when the check passes on it and the judge does not
        fail it. Otherwise the latest snapshot that passed the check goes back
        (a later round, or --improve, can break a passing tree), and the final
        tree is saved aside. With nothing proven, the team's work stays: it is
        no worse than a direct attempt that also failed. Upstream puts the
        direct attempt back there; this team keeps days of work instead.
        """
        self.set_phase("keep", round_no)
        final = self.final_evaluate(round_no)
        verdict = self.judge(round_no)
        if (self.state.get("repro") or {}).get("rejected") and "repro_exit" in final:
            self.state.pop("final_check", None)
            final = self.final_evaluate(round_no)
        if proven_by(final["passed"], verdict):
            self.write_keep(f"kept: the team's final work (check passes, judge {verdict or 'none'})")
            return
        fallbacks = list(self.state.get("proven") or [])
        test0 = self.stage("test-0") or {}
        if test0.get("passed") and test0.get("check_passed") is True:
            fallbacks.insert(0, "direct")
        now = self.git.tree_now() if self.git_ready() else None
        candidates = [
            name for name in reversed(fallbacks)
            if (self.state.get("snapshots") or {}).get(name, {}).get("tree") != now
        ]
        if not candidates:
            self.write_keep(
                f"kept: the team's final work (nothing proved better: check "
                f"{'passes' if final['passed'] else 'fails'}, judge {verdict or 'none'})"
            )
            return
        self.save_candidate("team-final")
        fallback = candidates[0]
        self.restore_candidate(fallback)
        self.state.pop("final_check", None)
        restored = self.final_evaluate(round_no + 1)
        second = self.judge(round_no + 1)
        self.write_keep(
            f"put back: {fallback}, which passed the check (the final work did not prove itself: check "
            f"{'passes' if final['passed'] else 'fails'}, judge {verdict or 'none'}; it is saved at "
            f"{self.snapshot_ref('team-final')}). On {fallback} now: check "
            f"{'passes' if restored['passed'] else 'fails'}, judge {second or 'none'}"
        )

    def final_evaluate(self, round_no: int) -> dict[str, Any]:
        """The authoritative final check, reused when keep already ran it on this tree.

        It includes the replay of edited tests: a tree that passes only
        because it rewrote the tests it broke is not proven.
        """
        tree = self.git.tree_now() if self.git_ready() else None
        recorded = self.state.get("final_check") or {}
        if tree is not None and recorded.get("tree") == tree and "passed" in recorded:
            return recorded
        result = self.evaluate(self.run_dir / "final-check.log")
        readonly = self.readonly_replay(round_no, self.run_dir / "final-check.log", label="final")
        result["readonly_ok"] = readonly.get("ok", True)
        if not result["readonly_ok"] and result["passed"] is not False:
            result["passed"] = False
            result.setdefault("notes", []).append("the change breaks tests it then edited (readonly.md)")
        result["tree"] = tree
        self.state["final_check"] = result
        self.state["last_check"] = result
        self.save()
        return result

    def snapshot_ref(self, name: str) -> str:
        return f"{SNAPSHOT_REF_ROOT}/{self.state['run_id']}/{name}"

    def write_keep(self, text: str) -> None:
        atomic_text(self.run_dir / "keep.txt", text + "\n")
        self.state["keep"] = text
        log(f"[team-solve] {text}")
        self.save()

    def finish(self, status: str, summary: str) -> None:
        self.state["status"] = status
        self.state["finished"] = True
        self.state["finished_at"] = utc_now()
        self.state["summary"] = summary
        self.save()
        write_result(self.run_dir, self.workspace, self.state)
        report_finished(self)

    def execute(self) -> int:
        if EARLY_STOP_REQUESTED:
            raise TeamStopped("stopped by operator")
        self.install_signals()
        self.set_phase("preflight")
        if self.state.get("finished"):
            write_result(self.run_dir, self.workspace, self.state)
            report_finished(self)
            return 0 if self.state.get("status") == "solved" else 1

        self.stage_base()
        if "check_source" not in self.state:
            # A run saved before prompt-only runs had the operator's check.
            self.state["check_source"] = "operator" if self.state.get("check") else ""
            self.state["check_kind"] = "command" if self.state.get("check") else ""
            self.save()
        baseline_path = self.run_dir / "round-00" / "baseline-check.log"
        baseline = self.state.get("baseline_check")
        if not baseline and self.state.get("check_source") == "operator":
            baseline = self.run_check(baseline_path)
            self.state["baseline_check"] = baseline
            self.save()

        # With no goal the task is "make the check pass", and a passing check
        # is that. With a goal, a check that already passes proves nothing:
        # the reproduction stage writes one that fails until the work is done.
        if (
            baseline
            and baseline["exit"] == 0
            and not self.state.get("improve")
            and not self.state.get("goal_given")
        ):
            self.state["resolved_profile"] = self.state["profile"] if self.state["profile"] != "auto" else "skipped"
            self.state["route_reason"] = "baseline passed; no routing task was started"
            self.finish("solved", "verification command already passed; no model work was needed")
            return 0

        profile = self.route_profile()
        self.state["resolved_profile"] = profile
        self.save()
        log(f"[team-solve] profile: {profile} ({self.state.get('route_reason', '')})")

        self.stage_survey()
        self.stage_plan()
        self.stage_settled_baseline()
        self.stage_reproduce()
        self.stage_fanout_inputs()
        self.stage_attempts()
        self.stage_pick()
        test0 = self.stage_test0()

        # The path and its keep decision are one stage: replaying them on
        # resume would recheck a tree keep already restored and overwrite the
        # snapshots it saved aside.
        done = self.stage("path")
        if done:
            last_round = int(done["round"])
        elif test0.get("passed") and not self.state.get("improve"):
            self.state["path"] = "direct"
            self.save()
            last_round = self.direct_path()
            self.mark("path", path="direct", round=last_round)
        else:
            self.state["path"] = "team"
            self.save()
            last_round = self.team_path()
            self.mark("path", path="team", round=last_round)
        last_round = self.fallback(last_round)

        self.set_phase("final-check", last_round)
        self.capture_diff(self.run_dir / "final-diff.txt")
        final_check = self.final_evaluate(last_round)

        self.set_phase("audit", last_round)
        self.try_role(last_round, "audit")

        survivors = stop_tracked_processes(self.state)
        if survivors:
            self.state.setdefault("warnings", []).append(
                f"live child processes remained after the final check: {sorted(survivors)}"
            )
        else:
            self.state.pop("active_processes", None)

        verdict = self.judge_applies()
        passed = final_check["passed"]
        solved = proven_by(passed, verdict)
        if solved and passed:
            summary = "verification command passed"
            if final_check.get("preexisting_failures"):
                summary += (
                    f" (with {len(final_check['preexisting_failures'])} failure(s) already there "
                    "before the run, under --baseline-failures allow)"
                )
            if final_check.get("repro_exit") == 0:
                summary += "; the reproduction passes"
        elif solved and not self.state.get("check"):
            summary = "judged, not checked: no command could check it; the independent judge passed the change"
        elif solved:
            summary = "the check could not decide; the independent judge passed the change"
        elif passed and verdict == "FAIL":
            summary = "verification command passed, but the independent judge failed the change (see judge.md)"
        elif passed is None and not self.state.get("check"):
            summary = f"judged, not checked: the independent judge did not pass the change ({verdict or 'no verdict'})"
        elif passed is None:
            summary = "the check could not decide and the judge did not pass the change"
        elif final_check.get("readonly_ok") is False:
            summary = "the check passes only with tests the change edited after breaking them (readonly.md)"
        elif final_check.get("repro_exit") not in (None, 0) and final_check["exit"] == 0:
            summary = "verification command passed, but the reproduction still fails"
        else:
            summary = f"verification command exited {final_check['exit']}"
        self.finish("solved" if solved else "failed", summary)
        if solved:
            return 0
        print(tail(self.run_dir / "final-check.log", 200))
        return 1

    # ── what the no-tool roles read ──────────────────────────────────────

    def context_path(self, round_no: int, role: str) -> Path:
        name = "ideate" if role in ("ideate-a", "ideate-b") else role
        return self.run_dir / f"round-{round_no:02d}" / f"{name}.context.md"

    def write_context(self, round_no: int, role: str, **extra: Any) -> Path:
        path = self.context_path(round_no, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        task = (self.run_dir / "task.md").read_text(encoding="utf-8", errors="replace")
        parts = [f"# The Prompt (task.md)\n\n{task.rstrip()}\n"]
        if role != "plan":
            parts.append(f"# The contract (contract.md)\n\n{self.contract_text().rstrip() or '(none)'}\n")
        if role == "plan":
            parts.append(self.outline_text())
        elif role in ("ideate-a", "ideate-b"):
            plan = self.run_dir / "round-01" / "plan.md"
            parts.append(f"# The plan (plan.md)\n\n{read_text(plan) or '(the planner did not answer)'}\n")
            test0 = self.stage("test-0") or {}
            if self.has_changes() and (self.stage("pick") or {}).get("picked"):
                parts.append(
                    "# The direct attempt in the tree (it did not pass: "
                    f"{test0.get('reason', 'unknown')})\n\n"
                    + read_text(self.run_dir / "round-01" / "pick.txt")
                    + "\n## What the check printed on it (its tail)\n\n```\n"
                    + tail(self.run_dir / "round-01" / "direct-check.log", 150)
                    + "\n```\n\n## Its change\n\n```diff\n"
                    + self.diff_since_base(limit=120_000)
                    + "```\n"
                )
            parts.append(self.scope_files_text())
        elif role == "review":
            result = extra.get("result") or {}
            status = {True: "passed", False: "FAILED", None: "undetermined (the judge decides)"}[result.get("passed")]
            parts.append(
                "# What the run changed since it started (a unified diff; new files in full)\n\n```diff\n"
                + self.diff_since_base()
                + "```\n\n# What the verification command printed\n\n"
                + f"Command: {self.check_text()}\nStatus: {status} (exit {result.get('exit', '?')})\n\n```\n"
                + read_tail_chars(extra["check_log"], 60_000)
                + "\n```\n\n# The scope report\n\n```\n"
                + read_text(extra["scope_path"])
                + "```\n"
            )
            readonly = self.run_dir / f"round-{round_no:02d}" / "readonly.md"
            if readonly.exists():
                parts.append(read_text(readonly))
        elif role == "judge":
            parts.append(
                "# The change (a unified diff since the run started; new files in full)\n\n```diff\n"
                + self.diff_since_base()
                + "```\n"
            )
            last = self.state.get("last_check") or {}
            last_log = self.run_dir / str(last.get("log") or "")
            if not self.state.get("check"):
                parts.append(
                    "# The check\n\nNothing here can be run to check this work: your verdict decides it.\n"
                )
            elif last.get("passed") is None and last_log.is_file():
                parts.append(
                    f"# The check could not decide\n\n`{self.state['check']}` fails on the tree as the run "
                    "found it too, so its result says nothing about this change by itself. Read what it "
                    "printed: a change that should make it pass and does not is a FAIL.\n\n```\n"
                    + read_tail_chars(last_log, 20_000)
                    + "\n```\n"
                )
            if self.repro_active():
                last = self.state.get("last_check") or {}
                log_path = self.run_dir / str(last.get("log") or "")
                printed = ""
                if log_path.is_file():
                    text = log_path.read_text(encoding="utf-8", errors="replace")
                    marker = text.find("\nreproduction: ")
                    printed = text[marker:][-8000:] if marker >= 0 else ""
                parts.append(
                    "# The reproduction\n\nA separate worker wrote it from the Prompt, outside the tree, "
                    "and it fails on the tree as the run found it. On this change it "
                    + ("passes (exit 0)" if last.get("repro_exit") == 0 else "FAILS (exit non-zero)")
                    + ".\n\n```\n"
                    + read_text(self.repro_path)[:20_000]
                    + "\n```\n\nWhat it printed on this change:\n\n```\n"
                    + printed
                    + "\n```\n"
                )
        elif role == "readonly-justify":
            parts.append(read_text(self.run_dir / f"round-{round_no:02d}" / "readonly.md"))
        elif role == "diverge":
            parts.append(
                "# The cases the task leaves unstated, and what settles each (cases.md)\n\n"
                + (read_text(self.run_dir / "cases.md") or "(none)\n")
            )
            base = self.base_snapshot()
            for letter in (self.stage("pick") or {}).get("ranking") or []:
                snapshot = self.git.lookup(f"attempt-{letter}") if self.git_ready() else None
                if base is None or snapshot is None:
                    continue
                change = self.git.diff(base.tree, snapshot.tree)
                if len(change) > 60_000:
                    change = change[:60_000] + "\n[change truncated at 60,000 characters]\n"
                parts.append(f"# Attempt {letter}: its change\n\n```diff\n{change}```\n")
            parts.append(
                "# The pick's record: which check failed on which attempt\n\n```\n"
                + read_text(self.run_dir / "round-01" / "pick.txt")
                + "```\n"
            )
        atomic_text(path, "\n".join(parts))
        return path

    def outline_text(self) -> str:
        """The project's shape for the planner, gathered in one pass."""
        baseline = self.state.get("baseline_check") or {}
        if self.state.get("check"):
            parts = [
                "# The operator's verification command\n\n"
                f"`{self.state['check']}`\n\nOn the tree as found it exited {baseline.get('exit', '?')}; "
                "the tail of what it printed:\n\n```\n"
                + tail(self.run_dir / "round-00" / "baseline-check.log", 80)
                + "\n```\n"
            ]
        else:
            parts = [
                "# The verification command\n\n"
                "None was given. Settle one under ## Check from this project (its tests, build or "
                "linters, as the files below show), or write judge when nothing here can check the work.\n"
            ]
        survey = self.run_dir / "survey.md"
        if survey.exists():
            parts.append(
                "# The code paths the task goes through (survey.md); the Scope covers them\n\n"
                + read_text(survey)
            )
        files = project_files(self.workspace, self.git.available and not self.git.shadow)
        parts.append("# The files of the project\n\n```\n" + "\n".join(files[:600]) + "\n```\n")
        if len(files) > 600:
            parts.append(f"({len(files) - 600} more files not listed)\n")
        if self.git.available and not self.git.shadow and self.git.head_sha():
            stat = run_text(["git", "log", "-1", "--stat", "--format=%h %s%n%n%b"], self.workspace)
            show = run_text(["git", "show", "--format=", "HEAD", "--", ".", *git_excludes()], self.workspace)
            parts.append(
                "# The last commit\n\n```\n" + "\n".join(stat.splitlines()[:60]) + "\n```\n\n```diff\n"
                + show[:15_000] + "\n```\n"
            )
        for name in OUTLINE_FILES:
            path = self.workspace / name
            if path.is_file() and not sensitive_path(name):
                parts.append(f"# {name} (the start)\n\n```\n{read_text(path)[:6000]}\n```\n")
        return "\n".join(parts)

    def scope_files_text(self) -> str:
        """The files the Scope names, as they are now (a directory: its file list)."""
        parts: list[str] = []
        budget = 300_000
        files = project_files(self.workspace, self.git.available and not self.git.shadow)
        for entry in parse_scope(self.contract_text()):
            path = self.workspace / entry
            if entry != "." and path.is_file() and not sensitive_path(entry):
                body = read_text(path)[:40_000]
                if len(body) > budget:
                    parts.append(f"# {entry}: omitted (the context budget is spent)\n")
                    continue
                budget -= len(body)
                parts.append(f"# {entry}\n\n```\n{body}\n```\n")
            elif entry == "." or path.is_dir():
                inside = [name for name in files if entry == "." or name.startswith(entry.rstrip("/") + "/")]
                parts.append(f"# {entry} (the files in it)\n\n" + "\n".join(inside[:300]) + "\n")
            else:
                parts.append(f"# {entry}: not there yet (a file the work makes)\n")
        return "\n".join(parts)


def heuristic_profile(task: str, check: str) -> str:
    text = f"{task}\n{check}".lower()
    if re.search(r"\b(research|investigat|survey|compare|analysis|literature)\w*", text):
        return "research"
    if re.search(r"\b(high[- ]volume|batch(?:es)?|bulk)\b", text) or (
        re.search(r"\b(classif(?:y|ication)|normaliz(?:e|ation)|routing)\b", text)
        and re.search(r"\b(records?|items?|rows?|documents?|tickets?|requests?)\b", text)
    ):
        return "high-volume"
    if re.search(r"\b(test|build|compile|lint|refactor|fix|implement|code|bug|agent)\w*", text):
        complex_markers = re.search(
            r"\b(architect|distributed|concurr|race|migrat|multi[- ]file|security|"
            r"performance|optimi[sz]|protocol|compiler|database|schema|"
            r"memory|kernel|refactor)\w*",
            text,
        )
        return "coding" if complex_markers or len(text) > 800 else "everyday"
    if re.search(r"\b(write|writing|document|docs?|readme|prose|report|copyedit)\w*", text):
        return "writing"
    return "general"


def heuristic_multi_day(task: str, check: str) -> bool:
    text = f"{task}\n{check}".lower()
    return bool(
        re.search(
            r"\b(multi[- ]day|multi[- ]week|long[- ]horizon|weeks? of work|"
            r"research program|sustained investigation)\b",
            text,
        )
    )


def task_section(text: str) -> str:
    field = re.search(r"(?ims)^\s*TASKS\s*:\s*$([\s\S]*)", text)
    if field:
        return field.group(1)
    heading = re.search(
        r"(?ims)^\s*#{1,6}\s+(?:tasks|milestones)\s*$([\s\S]*?)(?=^\s*#{1,6}\s+|\Z)",
        text,
    )
    return heading.group(1) if heading else ""


def parse_task_items(text: str, maximum: int = 20) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in task_section(text).splitlines():
        match = re.match(r"^\s*[-*]\s+(?:\[([^\]]+)\]\s*)?(.+?)\s*$", line)
        if not match:
            continue
        raw_status = (match.group(1) or "todo").strip().lower().replace("_", "-")
        if raw_status not in {"todo", "done", "in-progress"}:
            raw_status = "todo"
        description = re.sub(r"\s+", " ", match.group(2)).strip()
        if not description:
            continue
        key = description.casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append({"description": description, "status": raw_status})
        if len(items) >= maximum:
            break
    return items


def reconcile_tasks(
    previous: list[dict[str, Any]],
    curated: list[dict[str, str]],
    next_task: str,
) -> list[dict[str, Any]]:
    source = curated or [
        {
            "description": str(item.get("description") or "").strip(),
            "status": str(item.get("status") or "todo").strip().lower(),
        }
        for item in previous
        if isinstance(item, dict)
    ]
    source = [item for item in source if item["description"]]
    if not source:
        source = [
            {
                "description": (
                    next_task
                    or "Satisfy the verification command and clear required review findings."
                ),
                "status": "todo",
            }
        ]

    ids = {
        str(item.get("description") or "").casefold(): int(item.get("id") or 0)
        for item in previous
        if isinstance(item, dict)
    }
    next_id = max([0, *ids.values()]) + 1
    tasks: list[dict[str, Any]] = []
    for item in source[:20]:
        description = str(item["description"]).strip()
        status = str(item.get("status") or "todo").strip().lower()
        if status not in {"todo", "done", "in-progress"}:
            status = "todo"
        task_id = ids.get(description.casefold())
        if not task_id:
            task_id = next_id
            next_id += 1
        tasks.append({"id": task_id, "description": description, "status": status})

    if next_task:
        matched = False
        for task in tasks:
            if task["description"].casefold() == next_task.casefold():
                task["status"] = "in-progress"
                matched = True
                break
        if not matched and len(tasks) < 20:
            tasks.append({"id": next_id, "description": next_task, "status": "in-progress"})
    return tasks


def task_lines(tasks: list[dict[str, Any]], maximum: int = 20) -> str:
    lines = []
    for task in tasks[:maximum]:
        if not isinstance(task, dict):
            continue
        status = str(task.get("status") or "todo").lower()
        label = "done" if status == "done" else "in-progress" if status == "in-progress" else "todo"
        description = str(task.get("description") or "").strip()
        if description:
            lines.append(f"- [{label}] {description}")
    return "\n".join(lines) or "(none)"


def field_value(text: str, name: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(name)}\s*:\s*(.+?)\s*$", text)
    return match.group(1).strip() if match else ""


def markdown_sections(text: str) -> dict[str, str]:
    """`## Heading` sections by lower-cased heading."""
    sections: dict[str, str] = {}
    for match in re.finditer(r"(?ms)^##\s+([^\n]+?)\s*$(.*?)(?=^##\s|\Z)", text):
        sections.setdefault(match.group(1).strip().lower(), match.group(2).strip("\n"))
    return sections


def parse_verdict(text: str) -> str | None:
    """PASS, FAIL, or None when the call narrated instead of answering.

    Reads `verdict: PASS` on the first non-empty line (the format the review,
    judge and readonly-justify prompts ask for) or a `## Verdict` section
    whose first word is the verdict.
    """
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.match(r"(?i)^\s*\**verdict\**\s*:\s*\**\s*(PASS|FAIL)\b", line)
        if match:
            return match.group(1).upper()
        break
    section = markdown_sections(text).get("verdict", "")
    match = re.match(r"(?i)^\s*\**\s*(PASS|FAIL)\b", section.strip())
    return match.group(1).upper() if match else None


def prompt_check(prompt: str) -> str:
    """A Check the Prompt names in so many words: "Check: <cmd> passes" or "exits 0"."""
    for line in prompt.splitlines():
        index = line.find("Check:")
        if index < 0:
            continue
        rest = line[index + 6:].lstrip(" \t")
        rest = rest[1:] if rest.startswith("`") else rest
        match = re.search(r"`?[ \t]+(passes|exits 0)([^A-Za-z0-9_]|$)", rest)
        if match:
            command = rest[: match.start()].strip()
            if command and "`" not in command:
                return command
    return ""


def settled_check(section: str, prompt: str) -> tuple[str, str]:
    """The planner's ## Check: ("command", cmd), ("judge", ""), or, when the
    planner named neither, ("prompt", cmd) from the Prompt's own words, else
    the judge. The word samples has no runner here, so it is the judge too.
    """
    text = section.strip()
    first = re.sub(r"[^a-z]", "", (text.split() or [""])[0].lower())
    ticked = re.search(r"`([^`]+)`", text)
    command = ticked.group(1).strip() if ticked else ""
    if first in ("judge", "samples") or command in ("judge", "samples"):
        return "judge", ""
    if command:
        return "command", command
    named = prompt_check(prompt)
    if named:
        return "prompt", named
    return "judge", ""


def proven_by(passed: bool | None, verdict: str | None) -> bool:
    """The one proof rule: the check passes and the judge did not fail it,
    or the check cannot decide and the judge passed it."""
    if passed is True:
        return verdict != "FAIL"
    if passed is None:
        return verdict == "PASS"
    return False


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def read_tail_chars(path: Path, limit: int) -> str:
    text = read_text(path)
    return text if len(text) <= limit else f"[first {len(text) - limit:,} characters omitted]\n" + text[-limit:]


def run_text(argv: list[str], cwd: Path) -> str:
    try:
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def project_files(workspace: Path, git: bool, limit: int = 5000) -> list[str]:
    """Files of the project, relative to the workspace: tracked and new, never
    ignored, secret-looking, or the run's own state."""
    names: list[str] = []
    if git:
        out = run_text(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], workspace)
        names = sorted({name for name in out.split("\0") if name})
    else:
        for root, dirs, files in os.walk(workspace):
            dirs[:] = sorted(name for name in dirs if name not in WALK_SKIP_DIRS)
            for name in sorted(files):
                names.append(os.path.relpath(os.path.join(root, name), workspace))
                if len(names) >= limit:
                    break
            if len(names) >= limit:
                break
    return [
        name
        for name in names
        if not name.startswith(f"{STATE_DIR}/") and not sensitive_path(name)
    ][:limit]


def audit_sort_key(path: Path) -> tuple[int, str]:
    match = re.fullmatch(r"round-(\d+)", path.parent.name)
    return (int(match.group(1)) if match else 0, str(path))


def latest_audit(run_dir: Path) -> Path | None:
    audits = sorted(run_dir.glob("round-*/audit.md"), key=audit_sort_key)
    return audits[-1] if audits else None


@contextmanager
def result_lock(run_dir: Path) -> Iterator[None]:
    path = run_dir / ".result.lock"
    with path.open("a+", encoding="utf-8") as handle:
        path.chmod(0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def write_result_unlocked(run_dir: Path, workspace: Path, state: dict[str, Any]) -> None:
    artifacts = {
        name: os.path.relpath(run_dir / name, workspace)
        for name in (
            "task.md",
            "contract.md",
            "tasks.json",
            "state.json",
            "keep.txt",
            "final-check.log",
            "final-diff.txt",
            "repro",
        )
        if (run_dir / name).exists()
    }
    audit = latest_audit(run_dir)
    if audit:
        artifacts["audit"] = os.path.relpath(audit, workspace)
    result = {
        "version": STATE_VERSION,
        "run_id": state.get("run_id"),
        "status": state.get("status"),
        "summary": state.get("summary"),
        "profile": state.get("resolved_profile") or state.get("profile"),
        "multi_day": bool(state.get("multi_day")),
        "route_reason": state.get("route_reason"),
        "check": state.get("check"),
        "check_kind": state.get("check_kind"),
        "check_source": state.get("check_source"),
        "until": state.get("until") or None,
        "baseline_check": state.get("baseline_check"),
        "last_check": state.get("last_check"),
        "final_check": state.get("final_check"),
        "max_rounds": state.get("max_rounds"),
        "max_hours": state.get("max_hours"),
        "created_at": state.get("created_at"),
        "finished_at": state.get("finished_at"),
        "usage": state.get("usage") or {},
        "tasks": state.get("tasks") or [],
        "cutoff_count": state.get("cutoff_count") or 0,
        "roles": state.get("roles") or {},
        "warnings": state.get("warnings") or [],
        "path": state.get("path"),
        "attempts": state.get("attempts"),
        "attempt_count": state.get("attempt_count"),
        "fanout": bool(state.get("fanout")),
        "fallback": (state.get("stages") or {}).get("fallback"),
        "baseline_failures": state.get("baseline_failures"),
        "contract": state.get("contract"),
        "reproduction": state.get("repro"),
        "direct": {
            "pick": (state.get("stages") or {}).get("pick"),
            "test_0": (state.get("stages") or {}).get("test-0"),
            "review": state.get("direct_review"),
        },
        "judge": state.get("judge"),
        "keep": state.get("keep"),
        "snapshots": state.get("snapshots") or {},
        "artifacts": artifacts,
    }
    atomic_json(run_dir / "result.json", result)


def write_result(run_dir: Path, workspace: Path, state: dict[str, Any]) -> None:
    with result_lock(run_dir):
        write_result_unlocked(run_dir, workspace, state)


def report_finished(orchestrator: Orchestrator) -> None:
    status = str(orchestrator.state.get("status") or "unknown").upper()
    summary = orchestrator.state.get("summary") or ""
    log(f"[team-solve] {status}: {summary}")
    audit = latest_audit(orchestrator.run_dir)
    if audit:
        log(f"[team-solve] audit: {audit}")
    log(f"[team-solve] result: {orchestrator.run_dir / 'result.json'}")


def initial_config(args: argparse.Namespace, workspace: Path) -> dict[str, Any]:
    task_text = ""
    goal_given = True
    if args.task_file:
        task_path = Path(args.task_file)
        if not task_path.is_absolute():
            task_path = workspace / task_path
        if not task_path.is_file():
            raise TeamSolveError(f"task file not found: {task_path}")
        task_text = task_path.read_text(encoding="utf-8", errors="replace")
    elif args.goal:
        task_text = " ".join(args.goal).strip()
    check = (args.check or "").strip()
    if args.check is not None and not check:
        raise TeamSolveError("--check must not be empty")
    until = (getattr(args, "until", None) or "").strip()
    if getattr(args, "until", None) is not None and not until:
        raise TeamSolveError("--until must not be empty")
    if not task_text.strip():
        if not check:
            raise TeamSolveError(
                'no task: give one ("what to do"), --task-file FILE, or a --check command to make pass'
            )
        goal_given = False
        task_text = f"Make this verification command pass without weakening it:\n\n{check}"
    if until:
        task_text = task_text.rstrip("\n") + f"\n\n{UNTIL_LABEL} {until}\n"
    profile = args.profile or setting("TEAM_SOLVE_DEFAULT_PROFILE", "auto")
    if profile not in PROFILE_CHOICES:
        raise TeamSolveError(
            "TEAM_SOLVE_DEFAULT_PROFILE must be one of "
            f"{', '.join(PROFILE_CHOICES)}; got {profile!r}"
        )
    rounds = (
        args.rounds
        if args.rounds is not None
        else bounded_int_setting("TEAM_SOLVE_MAX_ROUNDS", 10, 1, 100)
    )
    role_retries = (
        args.role_retries
        if args.role_retries is not None
        else bounded_int_setting("TEAM_SOLVE_ROLE_RETRIES", 1, 0, 5)
    )
    raw_max_hours = args.max_hours
    if raw_max_hours is None:
        raw_max_hours = setting("TEAM_SOLVE_MAX_HOURS", "72")
    max_hours = positive_finite_float(
        raw_max_hours,
        "TEAM_SOLVE_MAX_HOURS" if args.max_hours is None else "--max-hours",
        maximum=MAX_MAX_HOURS,
    )
    role_timeout_raw = args.role_timeout or setting("TEAM_SOLVE_ROLE_TIMEOUT", "4h")
    check_timeout_raw = args.check_timeout or setting("TEAM_SOLVE_CHECK_TIMEOUT", "1h")
    role_timeout = parse_duration(
        role_timeout_raw,
        "--role-timeout" if args.role_timeout else "TEAM_SOLVE_ROLE_TIMEOUT",
    )
    check_timeout = parse_duration(
        check_timeout_raw,
        "--check-timeout" if args.check_timeout else "TEAM_SOLVE_CHECK_TIMEOUT",
    )
    multi_day = getattr(args, "multi_day", None)
    if multi_day is None:
        multi_day = optional_bool(setting("TEAM_SOLVE_MULTI_DAY", ""), "TEAM_SOLVE_MULTI_DAY")
    attempts = (
        args.attempts
        if getattr(args, "attempts", None) is not None
        else bounded_int_setting("TEAM_SOLVE_ATTEMPTS", DEFAULT_ATTEMPTS, 0, MAX_ATTEMPTS)
    )
    baseline_failures = getattr(args, "baseline_failures", None) or setting(
        "TEAM_SOLVE_BASELINE_FAILURES", "strict"
    )
    fanout = bool(getattr(args, "fanout", False)) or bool(
        optional_bool(setting("TEAM_SOLVE_FANOUT", ""), "TEAM_SOLVE_FANOUT")
    )
    if baseline_failures not in BASELINE_FAILURE_MODES:
        raise TeamSolveError(
            f"TEAM_SOLVE_BASELINE_FAILURES must be one of {', '.join(BASELINE_FAILURE_MODES)}; "
            f"got {baseline_failures!r}"
        )
    return {
        "version": STATE_VERSION,
        "run_id": time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6],
        "workspace": str(workspace),
        "task_text": task_text,
        "task_sha256": hashlib.sha256(task_text.encode()).hexdigest(),
        "goal_given": goal_given,
        "check": check,
        "check_source": "operator" if check else "",
        "check_kind": "command" if check else "",
        "until": until,
        "attempts": attempts,
        "fanout": fanout,
        "baseline_failures": baseline_failures,
        "profile": profile,
        "max_rounds": rounds,
        "max_hours": max_hours,
        "role_timeout_sec": role_timeout,
        "check_timeout_sec": check_timeout,
        "role_retries": role_retries,
        "multi_day": multi_day,
        "improve": bool(args.improve),
        "created_at": utc_now(),
        "started_epoch": time.time(),
        "status": "created",
        "phase": "created",
        "roles": {},
        "usage": {},
        "warnings": [],
    }


def config_matches(state: dict[str, Any], config: dict[str, Any]) -> bool:
    keys = (
        "version",
        "workspace",
        "task_sha256",
        "profile",
        "max_rounds",
        "improve",
        "multi_day",
        "attempts",
        "fanout",
        "baseline_failures",
    )
    # The planner may have settled a check the operator did not give, so the
    # operator's own --check is what a resume has to match.
    operator = state.get("check") if state.get("check_source", "operator") == "operator" else ""
    return (
        all(state.get(key) == config.get(key) for key in keys)
        and (operator or None) == (config.get("check") or None)
        and (state.get("until") or None) == (config.get("until") or None)
    )


def write_task(run_dir: Path, task_text: str) -> None:
    path = run_dir / "task.md"
    path.write_text(task_text.rstrip() + "\n", encoding="utf-8")
    path.chmod(0o600)


def create_run(workspace: Path, config: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    home = state_home(workspace)
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    run_dir = home / "runs" / config["run_id"]
    run_dir.mkdir(parents=True, exist_ok=False)
    run_dir.chmod(0o700)
    write_task(run_dir, config["task_text"])
    atomic_json(run_dir / "state.json", config)
    set_current(workspace, run_dir)
    return run_dir, config


def load_current(workspace: Path) -> tuple[Path, dict[str, Any]] | None:
    run_dir = current_run_dir(workspace)
    if run_dir is None or not (run_dir / "state.json").exists():
        return None
    return run_dir, read_json(run_dir / "state.json")


def active_problem(state: dict[str, Any]) -> str | None:
    status = state.get("status")
    if status == "running" and pid_alive(safe_pid(state.get("pid")), state.get("pid_start_ticks")):
        return f"run {state.get('run_id')} is already active in process {state.get('pid')}"
    for record in (state.get("active_processes") or {}).values():
        if not isinstance(record, dict):
            continue
        pid = safe_pid(record.get("pid"))
        if pid_alive(pid, record.get("pid_start_ticks")):
            return (
                f"run {state.get('run_id')} still has a live child process {pid}; "
                "use stop before resuming"
            )
    return None


# How deep, and how many directories, the nested-repository check looks.
NESTED_REPO_DEPTH = 3
NESTED_REPO_SCAN_LIMIT = 5000


def nested_repositories(workspace: Path, limit: int = 3) -> list[str]:
    """Git repositories below a workspace that is not itself in one."""
    found: list[str] = []
    scanned = 0
    for root, dirs, _files in os.walk(workspace):
        depth = len(Path(root).relative_to(workspace).parts)
        if depth and (Path(root) / ".git").exists():
            found.append(Path(root).relative_to(workspace).as_posix())
            dirs[:] = []
            if len(found) >= limit:
                break
            continue
        dirs[:] = [] if depth >= NESTED_REPO_DEPTH else sorted(d for d in dirs if d not in WALK_SKIP_DIRS)
        scanned += 1
        if scanned >= NESTED_REPO_SCAN_LIMIT:
            break
    return found


def workspace_problem(workspace: Path) -> str | None:
    """Why this directory cannot be a run's workspace, or None.

    A run edits whatever its roles find under the workspace. On 2026-12-09 a
    session started in a container home ran team-solve there, and the team
    took "the monolithic js" to be another project's code under it. So a home
    directory (or anything above one) is refused, and so is a folder outside
    git that holds other repositories: neither is one project.
    """
    home = Path(os.environ.get("HOME") or Path.home()).expanduser().resolve()
    if workspace == home or workspace in home.parents:
        return (
            f"{workspace} is a home directory (or above one), not a project. Pass the "
            "project's own directory with --dir."
        )
    inside = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if inside.returncode == 0 and inside.stdout.strip() == "true":
        return None
    nested = nested_repositories(workspace)
    if nested:
        return (
            f"{workspace} is not a git repository but holds other git repositories "
            f"({', '.join(nested)}), so it is not one project. Pass the project's own "
            "directory with --dir."
        )
    return None


def cmd_run(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        raise TeamSolveError(f"workspace is not a directory: {workspace}")
    problem = workspace_problem(workspace)
    if problem:
        raise TeamSolveError(problem)
    problem = claude_cli.login_problem()
    if problem:
        raise TeamSolveError(problem)
    config = initial_config(args, workspace)
    if getattr(args, "preflight", False):
        # Run in the foreground before the background run, so a refusal is seen at once.
        print(f"preflight ok: {workspace}")
        return 0
    with claim_run_lock(workspace):
        existing = load_current(workspace)
        if not args.fresh and existing:
            old_dir, old_state = existing
            if config_matches(old_state, config) and not old_state.get("finished"):
                active = active_problem(old_state)
                if active:
                    raise TeamSolveError(active)
                log(f"[team-solve] resuming {old_state['run_id']} from {old_dir}")
                orchestrator = Orchestrator(workspace, old_dir, old_state)
                return orchestrator.execute()
        if existing:
            active = active_problem(existing[1])
            if active:
                raise TeamSolveError(active)
        run_dir, state = create_run(workspace, config)
        log(f"[team-solve] run {state['run_id']} in {run_dir}")
        orchestrator = Orchestrator(workspace, run_dir, state)
        return orchestrator.execute()


def cmd_resume(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        raise TeamSolveError(f"workspace is not a directory: {workspace}")
    problem = claude_cli.login_problem()
    if problem:
        raise TeamSolveError(problem)
    if not current_path(workspace).exists():
        raise TeamSolveError(f"no previous team-solve run in {workspace}")
    with claim_run_lock(workspace):
        existing = load_current(workspace)
        if not existing:
            raise TeamSolveError(f"no previous team-solve run in {workspace}")
        run_dir, state = existing
        active = active_problem(state)
        if active:
            raise TeamSolveError(active)
        if int(state.get("version") or 1) < STATE_VERSION and state.get("status") != "solved":
            raise TeamSolveError(
                f"run {state.get('run_id')} was made by an older team-solve (state version "
                f"{state.get('version') or 1}) and has no snapshot of the tree as found; "
                "start a new run with run ... --fresh"
            )
        if state.get("finished") and state.get("status") == "solved" and not state.get("check"):
            # Judged, not checked: no command to rerun, and re-judging is a new run.
            print_status(workspace, state)
            return 0
        if state.get("finished") and state.get("status") == "solved":
            checker = Orchestrator(
                workspace,
                run_dir,
                state,
                activate=False,
                enforce_budget=False,
            )
            rechecked = checker.evaluate(run_dir / "resume-check.log", record=False)
            state["last_check"] = rechecked
            state["final_check"] = rechecked
            if rechecked["passed"] is True:
                state["summary"] = "verification command still passes after resume recheck"
                state["finished_at"] = utc_now()
                checker.save()
                write_result(run_dir, workspace, state)
                print_status(workspace, state)
                return 0
            state["status"] = "running"
            state["finished"] = False
            state["finished_at"] = utc_now()
            state["summary"] = "resume recheck failed; reopening the team run"
            state.setdefault("warnings", []).append(
                f"resume recheck exited {rechecked['exit']}; prior solved state was reopened"
            )
            checker.save()
        if args.max_hours is not None:
            state["max_hours"] = positive_finite_float(
                args.max_hours,
                "--max-hours",
                maximum=MAX_MAX_HOURS,
            )
            state["started_epoch"] = time.time()
        state["status"] = "running"
        state["finished"] = False
        state.pop("finished_at", None)
        state.pop("summary", None)
        Orchestrator(
            workspace,
            run_dir,
            state,
            activate=False,
        )
        with result_lock(run_dir):
            result_path = run_dir / "result.json"
            if result_path.exists():
                result_path.unlink()
            orchestrator = Orchestrator(workspace, run_dir, state)
        return orchestrator.execute()


def print_status(workspace: Path, state: dict[str, Any]) -> None:
    pid = safe_pid(state.get("pid"))
    live = pid_alive(pid, state.get("pid_start_ticks"))
    print(f"run       {state.get('run_id')}")
    print(f"status    {state.get('status')}" + (" (process alive)" if live else ""))
    print(f"phase     {state.get('phase')}  round {state.get('current_round', 0)}/{state.get('max_rounds')}")
    profile = state.get("resolved_profile") or state.get("profile")
    print(f"profile   {profile}  {state.get('route_reason', '')}".rstrip())
    print(f"horizon   {'multi-day' if state.get('multi_day') else 'session'}")
    kind = state.get("check_kind") or ("command" if state.get("check") else "unsettled")
    how = {
        "command": f"command `{state.get('check')}` ({state.get('check_source') or 'operator'})",
        "judge": "the judge (judged, not checked: no command could check it)",
    }.get(kind, "not settled yet (the planner settles a command, or the judge)")
    print(f"check by  {how}")
    if state.get("until"):
        print(f"until     {state['until']}")
    tasks = state.get("tasks") or []
    if tasks:
        done = sum(
            1
            for task in tasks
            if isinstance(task, dict) and task.get("status") == "done"
        )
        print(f"tasks     {done}/{len(tasks)} done  next: {state.get('next_task') or '(none)'}")
    if state.get("path"):
        picked = ((state.get("stages") or {}).get("pick") or {}).get("picked")
        test0 = (state.get("stages") or {}).get("test-0") or {}
        print(
            f"path      {state['path']}  attempt {picked or '-'}: {test0.get('reason', '-')}"
        )
    repro = state.get("repro") or {}
    if repro.get("reason"):
        print(f"repro     {'active' if repro.get('active') else 'off'}  {repro['reason']}")
    check = state.get("last_check") or {}
    if check:
        verdict = {True: "passes", False: "fails", None: "undetermined"}.get(check.get("passed"), "")
        print(f"check     exit {check.get('exit')} {verdict}  {check.get('seconds', '?')}s")
    judge = state.get("judge") or {}
    if judge:
        print(f"judge     {judge.get('verdict') or 'no verdict'} (round {judge.get('round')})")
    if state.get("keep"):
        print(f"keep      {compact_text(str(state['keep']), 160)}")
    usage = state.get("usage") or {}
    if usage:
        print(
            "usage     "
            f"input {int(usage.get('input', 0)):,}  output {int(usage.get('output', 0)):,}"
            f"  cost ${float(usage.get('cost_usd', 0)):.4f}"
        )
    roles = state.get("roles") or {}
    if roles:
        print("roles")
        for key, item in sorted(roles.items(), key=role_record_sort_key):
            detail = item.get("reason") or ""
            print(
                f"  {key:<22} {item.get('status', '?'):<8} "
                f"{item.get('model', '?'):<32} {item.get('seconds', 0):>7}s  {compact_text(detail, 90)}"
            )
    if state.get("finished_at"):
        print(f"finished  {state['finished_at']}  {state.get('summary', '')}")
    if state.get("warnings"):
        print("warnings")
        for warning in state["warnings"]:
            print(f"  {warning}")


def role_record_sort_key(item: tuple[str, dict[str, Any]]) -> tuple[int, int, str, str]:
    key, record = item
    round_no = int(record.get("round") or key.split(":", 1)[0] or 0)
    attempt = int(record.get("attempt") or 0)
    started = str(record.get("attempt_started_at") or record.get("started_at") or "")
    return round_no, attempt, started, key


def role_log_path(run_dir: Path, record: dict[str, Any], key: str) -> Path:
    raw = record.get("log")
    if raw:
        return run_dir / str(raw)
    role = str(record.get("role") or key.split(":", 1)[-1])
    round_no = int(record.get("round") or key.split(":", 1)[0] or 0)
    attempt = int(record.get("attempt") or 1)
    return run_dir / f"round-{round_no:02d}" / f"{role}.attempt-{attempt}.jsonl"


def latest_role_record(
    state: dict[str, Any],
    role: str,
) -> tuple[str, dict[str, Any]] | None:
    records = [
        (key, value)
        for key, value in (state.get("roles") or {}).items()
        if value.get("role") == role
    ]
    return max(records, key=role_record_sort_key) if records else None


def latest_running_role(
    state: dict[str, Any],
    roles: set[str],
) -> tuple[str, dict[str, Any]] | None:
    records = [
        (key, value)
        for key, value in (state.get("roles") or {}).items()
        if value.get("role") in roles and value.get("status") == "running"
    ]
    return max(records, key=role_record_sort_key) if records else None


def cmd_status(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    existing = load_current(workspace)
    if not existing:
        print(f"no team-solve run in {workspace}")
        return 1
    run_dir, state = existing
    if state.get("finished"):
        with result_lock(run_dir):
            latest = read_json(run_dir / "state.json")
            state = latest
            if latest.get("finished"):
                write_result_unlocked(run_dir, workspace, latest)
    print_status(workspace, state)
    return 0 if state.get("status") not in ("failed", "error", "stopped") else 1


def cmd_logs(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    existing = load_current(workspace)
    if not existing:
        raise TeamSolveError(f"no team-solve run in {workspace}")
    run_dir, state = existing
    if args.role:
        mapped_role = "manager" if args.role == "manage" else args.role
        if mapped_role in ("check", "verify"):
            round_no = int(state.get("current_round") or 0)
            path = (
                run_dir / f"round-{round_no:02d}" / "check.log"
                if round_no
                else run_dir / "final-check.log"
            )
        elif mapped_role == "final-check":
            path = run_dir / "final-check.log"
        elif mapped_role == "baseline":
            path = run_dir / "round-00" / "baseline-check.log"
        else:
            selected = latest_role_record(state, mapped_role)
            if not selected:
                raise TeamSolveError(f"no logs for role {args.role!r}")
            key, record = selected
            path = role_log_path(run_dir, record, key)
    else:
        role = str(state.get("phase") or "")
        if role in ("check", "verify"):
            round_no = int(state.get("current_round") or 0)
            path = (
                run_dir / f"round-{round_no:02d}" / "check.log"
                if round_no
                else run_dir / "final-check.log"
            )
        elif role == "final-check":
            path = run_dir / "final-check.log"
        elif role in ("preflight", "created"):
            selected = latest_running_role(state, {"router"})
            if selected:
                key, record = selected
                path = role_log_path(run_dir, record, key)
            else:
                path = run_dir / "round-00" / "baseline-check.log"
        elif role == "ideate":
            selected = (
                latest_running_role(state, {"ideate-a", "ideate-b"})
                or latest_role_record(state, "ideate-b")
                or latest_role_record(state, "ideate-a")
            )
            if selected:
                key, record = selected
                path = role_log_path(run_dir, record, key)
            else:
                path = run_dir / "launcher.log"
        elif role == "attempts":
            records = [
                (key, value)
                for key, value in (state.get("roles") or {}).items()
                if value.get("role") in ATTEMPT_ROLES
            ]
            if records:
                key, record = max(records, key=role_record_sort_key)
                path = role_log_path(run_dir, record, key)
            else:
                path = run_dir / "launcher.log"
        elif role in ("pick", "test-0", "keep"):
            last = (state.get("last_check") or {}).get("log")
            path = run_dir / str(last) if last else run_dir / "launcher.log"
        else:
            mapped_role = "manager" if role == "manage" else role
            selected = latest_role_record(state, mapped_role)
            if selected:
                key, record = selected
                path = role_log_path(run_dir, record, key)
            else:
                path = run_dir / "launcher.log"
    print(str(path))
    print(tail(path, args.lines))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        raise TeamSolveError(f"workspace is not a directory: {workspace}")
    if not current_path(workspace).exists():
        raise TeamSolveError(f"no team-solve run in {workspace}")
    with claim_run_lock(workspace):
        existing = load_current(workspace)
        if not existing:
            raise TeamSolveError(f"no team-solve run in {workspace}")
        run_dir, state = existing
        check = args.check or state.get("check")
        if not check:
            judge = state.get("judge") or {}
            verdict = judge.get("verdict") or "none"
            print(f"no command to run: the run is judged, and the last judge said {verdict}")
            return 0 if verdict == "PASS" and state.get("status") == "solved" else 1
        effective_state = dict(state)
        effective_state["check"] = check
        orchestrator = Orchestrator(
            workspace,
            run_dir,
            effective_state,
            activate=False,
            enforce_budget=False,
        )
        result = orchestrator.run_check(run_dir / "manual-check.log", record=False)
        print(f"exit {result['exit']}")
        print(tail(run_dir / "manual-check.log", args.lines))
        return 0 if result["exit"] == 0 else 1


def cmd_stop(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    existing = load_current(workspace)
    if not existing:
        raise TeamSolveError(f"no team-solve run in {workspace}")
    run_dir, state = existing
    pid = safe_pid(state.get("pid"))
    pid_ticks = state.get("pid_start_ticks")
    was_alive = pid_alive(pid, pid_ticks)
    survivors: set[int] = set()
    active_records = dict(state.get("active_processes") or {})
    if was_alive:
        survivors = stop_process_tree(
            pid,
            bool(state.get("owns_process_group")),
            grace=10,
        )

    survivors |= stop_tracked_processes({"active_processes": active_records})
    if survivors:
        print(f"stop incomplete for run {state.get('run_id')}: live pids {sorted(survivors)}")
        return 1

    try:
        with claim_run_lock(workspace):
            latest = read_json(run_dir / "state.json")
            if safe_pid(latest.get("pid")) != pid or latest.get("pid_start_ticks") != pid_ticks:
                print(
                    f"run {state.get('run_id')} changed process generation during stop; "
                    "the new generation was left running"
                )
                return 1
            terminal = latest.get("status") in ("solved", "failed", "error", "stopped")
            if not latest.get("finished") and not terminal:
                latest["status"] = "stopped"
                latest["finished"] = True
                latest["finished_at"] = utc_now()
                latest["summary"] = (
                    "stopped by operator"
                    if was_alive
                    else "stopped by operator (process was no longer alive)"
                )
                finish_running_roles(latest, "stopped", str(latest["summary"]))
                atomic_json(run_dir / "state.json", latest)
            if latest.get("finished"):
                write_result(run_dir, workspace, latest)
    except TeamSolveError as exc:
        print(f"stop could not acquire the run state after termination: {exc}")
        return 1

    if not was_alive:
        print("run is not active")
    else:
        print(f"stopped run {state.get('run_id')}")
    return 0


def requested_workspace(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "dir", ".")).expanduser().resolve()


def finish_running_roles(
    state: dict[str, Any],
    status: str,
    reason: str,
    *,
    clear_processes: bool = True,
) -> None:
    for record in (state.get("roles") or {}).values():
        if not isinstance(record, dict) or record.get("status") != "running":
            continue
        record["status"] = status
        record["reason"] = reason
        record["finished_at"] = utc_now()
    if clear_processes:
        state.pop("active_processes", None)


def safe_pid(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def terminalize_claimed_run(
    args: argparse.Namespace | None,
    status: str,
    summary: str,
) -> bool:
    """Finalize only the run this invocation actually activated."""
    global CLAIMED_RUN
    try:
        if CLAIMED_RUN is None or args is None or not hasattr(args, "dir"):
            return False
        claimed_workspace, run_dir = CLAIMED_RUN
        if claimed_workspace.resolve() != requested_workspace(args):
            return False
        try:
            state = read_json(run_dir / "state.json")
        except (OSError, ValueError):
            return False
        if safe_pid(state.get("pid")) != os.getpid():
            return False
        if state.get("finished") and state.get("status") != "running":
            write_result(run_dir, claimed_workspace, state)
            return False

        survivors = stop_tracked_processes(state)
        if survivors:
            summary = f"{summary}; live child processes remain: {sorted(survivors)}"
        state["status"] = status
        state["finished"] = True
        state["finished_at"] = utc_now()
        state["summary"] = summary
        role_status = "stopped" if status == "stopped" else "failed"
        finish_running_roles(
            state,
            role_status,
            summary,
            clear_processes=not survivors,
        )
        atomic_json(run_dir / "state.json", state)
        write_result(run_dir, claimed_workspace, state)
        return True
    except Exception as exc:
        log(f"[team-solve] could not record terminal state: {type(exc).__name__}: {exc}")
        return False


def validate_cli_number(args: argparse.Namespace) -> None:
    value = getattr(args, "max_hours", None)
    if value is not None:
        positive_finite_float(value, "--max-hours", maximum=MAX_MAX_HOURS)


def cmd_preview(args: argparse.Namespace) -> int:
    profile = args.profile
    print(f"profile   {profile}")
    print(f"check     {args.check or 'settled by the planner (a command, or the judge)'}")
    print("")
    profiles = (
        [profile]
        if profile != "auto"
        else ["coding", "everyday", "research", "writing", "general", "high-volume"]
    )
    for name in profiles:
        print(name)
        roles = (
            "router",
            "survey",
            "plan",
            "reproduce",
            "cases",
            "paths",
            "attempt-a",
            "ideate-a",
            "ideate-b",
            "diverge",
            "solve",
            "cutoff",
            "triage",
            "review",
            "readonly-justify",
            "manager",
            "repair",
            "fix",
            "judge",
            "audit",
        )
        multi_day = args.multi_day
        if multi_day is None:
            multi_day = optional_bool(
                setting("TEAM_SOLVE_MULTI_DAY", ""),
                "TEAM_SOLVE_MULTI_DAY",
            )
        print(f"horizon   {'multi-day' if multi_day else 'session'}")
        for role in roles:
            model, thinking, tools = role_spec(name, role, multi_day=bool(multi_day))
            access = "write" if role in WRITABLE_ROLES else "no tools" if role in NO_TOOL_ROLES else "read-only"
            print(f"  {role:<16} {model:<34} effort={thinking:<6} {access}")
        print("")
    return 0


def cmd_help(_args: argparse.Namespace) -> int:
    print(COMMAND_HELP)
    return 0


COMMAND_HELP = """\
team_solve.py run "what to do" [--until "end condition"] [--check "COMMAND"] [options]
    Start or resume a durable team run.
    --check COMMAND         the verification command (exit 0 = right). Without
                            one the planner settles one from the project, or a
                            fresh judge decides when nothing can be run
    --until SENTENCE        your end condition in plain words: binding for the
                            review and the judge, first line of Done when
    --task-file FILE        use a statement file instead of inline goal words
    --profile PROFILE       auto, coding, everyday, research, writing, general, high-volume
    --rounds N              maximum repair rounds (default 10)
    --max-hours H           total wall-clock budget (default 72)
    --role-timeout D        per-role limit, e.g. 30m, 4h (default 4h)
    --check-timeout D       per-check limit, e.g. 10m, 1h (default 1h)
    --multi-day             promote planning/management/audit to Fable
    --improve               keep improving after the check starts passing
    --dir DIR               the project (default: the current directory)
    --fresh                 start a new run instead of resuming a matching one
    --attempts N            direct single-call attempts before the team (0-5, default 3)
    --fanout                survey, case list and path checks first; attempts
                            grow to five until the checks settle; diverge/rework
                            and a fallback to the next attempt
    --baseline-failures M   strict (default) or allow: a check already failing
                            before the run counts only the failures the change adds

team_solve.py resume [--max-hours H]
    Continue the current durable run from its completed role markers.

team_solve.py status
    Show phase, round, models, check status, usage, and role outcomes.

team_solve.py logs [--role ROLE] [--lines N]
    Show the latest role JSONL or active check log.

team_solve.py check [--check "COMMAND"]
    Rerun the saved command without invoking a model.

team_solve.py stop
    Stop the run and its active role and check processes.

team_solve.py preview [--check "COMMAND"] [--profile PROFILE] [--multi-day]
    Print the model/role allocation without making a model call.

Ground truth is the verification command when there is one, run beside a
reproduction when the task describes a defect. A model cannot mark a failing
check as done; the independent judge can fail a passing one. With no command,
the review and a fresh judge must both pass the work, and status says "judged,
not checked". The run never ends on a tree worse than one already proven.
A run that was interrupted continues with resume.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="team-solve", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="start or resume a run")
    run.add_argument("goal", nargs="*", help="task statement; quote it as one argument")
    add_run_options(run, resume=False)
    run.set_defaults(func=cmd_run)

    resume = sub.add_parser("resume", help="resume the current run")
    resume.add_argument("--dir", default=".")
    resume.add_argument("--max-hours", type=float)
    resume.set_defaults(func=cmd_resume)

    status = sub.add_parser("status", help="show run status")
    status.add_argument("--dir", default=".")
    status.set_defaults(func=cmd_status)

    logs = sub.add_parser("logs", help="show role logs")
    logs.add_argument("--dir", default=".")
    logs.add_argument("--role")
    logs.add_argument("--lines", type=int, default=120)
    logs.set_defaults(func=cmd_logs)

    check = sub.add_parser("check", help="rerun the check")
    check.add_argument("--dir", default=".")
    check.add_argument("--check")
    check.add_argument("--lines", type=int, default=120)
    check.set_defaults(func=cmd_check)

    stop = sub.add_parser("stop", help="stop the current run")
    stop.add_argument("--dir", default=".")
    stop.set_defaults(func=cmd_stop)

    preview = sub.add_parser("preview", help="show model allocation")
    preview.add_argument("--profile", choices=PROFILE_CHOICES, default="auto")
    preview.add_argument("--check", default="")
    preview.add_argument(
        "--multi-day",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    preview.set_defaults(func=cmd_preview)

    help_cmd = sub.add_parser("help", help="show command help")
    help_cmd.set_defaults(func=cmd_help)
    return parser


def add_run_options(parser: argparse.ArgumentParser, *, resume: bool) -> None:
    parser.add_argument("--dir", default=".")
    parser.add_argument("--task-file")
    parser.add_argument(
        "--check",
        help="the verification command (optional: without one the planner settles one, or the judge decides)",
    )
    parser.add_argument("--until", help="the end condition in plain words; the run is done only when it holds")
    if not resume:
        parser.add_argument(
            "--preflight",
            action="store_true",
            help="check the workspace, login and options, then exit without starting a run",
        )
    parser.add_argument("--profile", choices=PROFILE_CHOICES)
    parser.add_argument("--rounds", type=int)
    parser.add_argument("--max-hours", type=float)
    parser.add_argument("--role-timeout")
    parser.add_argument("--check-timeout")
    parser.add_argument("--role-retries", type=int)
    parser.add_argument(
        "--multi-day",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="promote planning, management, and audit to Fable for sustained work",
    )
    parser.add_argument("--improve", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument(
        "--attempts",
        type=int,
        help=f"direct single-call attempts before the team (0-{MAX_ATTEMPTS}, default {DEFAULT_ATTEMPTS})",
    )
    parser.add_argument(
        "--fanout",
        action="store_true",
        help="survey, case list and path checks before the attempts; more attempts until the checks settle",
    )
    parser.add_argument(
        "--baseline-failures",
        choices=BASELINE_FAILURE_MODES,
        help="allow: a check already failing before the run counts only the failures the change adds",
    )


def main(argv: list[str] | None = None) -> int:
    global CLAIMED_RUN, EARLY_STOP_REQUESTED
    CLAIMED_RUN = None
    EARLY_STOP_REQUESTED = False
    args: argparse.Namespace | None = None
    previous_handlers: dict[int, Any] = {}
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if getattr(args, "cmd", "") in ("run", "resume"):
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, request_early_stop)
        if getattr(args, "cmd", "") in ("run", "resume") and os.environ.get("TEAM_SOLVE_ROLE"):
            raise TeamSolveError(
                f"refusing to start a team run inside role {os.environ['TEAM_SOLVE_ROLE']!r}"
            )
        profile = getattr(args, "profile", None)
        if profile is not None and profile not in PROFILE_CHOICES:
            raise TeamSolveError(
                f"TEAM_SOLVE_DEFAULT_PROFILE must be one of {', '.join(PROFILE_CHOICES)}; got {profile!r}"
            )
        rounds = getattr(args, "rounds", None)
        if rounds is not None and (rounds < 1 or rounds > 100):
            raise TeamSolveError("--rounds must be between 1 and 100")
        retries = getattr(args, "role_retries", None)
        if retries is not None and (retries < 0 or retries > 5):
            raise TeamSolveError("--role-retries must be between 0 and 5")
        attempts = getattr(args, "attempts", None)
        if attempts is not None and (attempts < 0 or attempts > MAX_ATTEMPTS):
            raise TeamSolveError(f"--attempts must be between 0 and {MAX_ATTEMPTS}")
        validate_cli_number(args)
        if hasattr(args, "lines") and args.lines < 1:
            raise TeamSolveError("--lines must be greater than zero")
        return int(args.func(args))
    except TeamStopped as exc:
        terminalize_claimed_run(args, "stopped", str(exc))
        log(f"[team-solve] stopped: {exc}")
        return 130
    except KeyboardInterrupt:
        terminalize_claimed_run(args, "stopped", "stopped by operator")
        log("[team-solve] stopped by operator")
        return 130
    except (TeamSolveError, OSError, ValueError, TypeError) as exc:
        terminalize_claimed_run(args, "error", str(exc))
        log(f"[team-solve] {exc}")
        return 2
    except Exception as exc:
        summary = f"{type(exc).__name__}: {exc}"
        terminalize_claimed_run(args, "error", summary)
        log(f"[team-solve] internal error: {summary}")
        return 2
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    raise SystemExit(main())
