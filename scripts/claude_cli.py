"""One headless Claude Code call: its argv, environment, and event stream.

Measured on Claude Code 2.1.356 (`claude -p --output-format stream-json`):

* The prompt goes in on stdin: --tools takes several values, so a prompt after
  it is read as a tool name and the call stops.
* The last line is {"type": "result", "is_error": ..., "result": <final text>}.
  `subtype` says "success" even when is_error is true.
* A reply cut at the output limit is continued three times by the CLI. If it is
  still cut, the CLI exits 1 and an assistant event carries
  "error": "max_output_tokens". The partial text is in the events before it.
* Thinking blocks arrive with empty text.
* HOME must be the real one: the login lives under it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

CUTOFF_ERROR = "max_output_tokens"
# Every later call would fail the same way, so the run stops (and can be
# resumed) instead of recording each remaining role as a failed attempt.
BLOCKING_ERRORS = {"authentication_failed", "billing_error", "rate_limit", "model_not_found"}
CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)
PASSED_ENV = (
    *CREDENTIAL_ENV,
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TERM",
    "TZ",
    "NO_COLOR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
)
CLOUD_ENV_PREFIXES = {
    "CLAUDE_CODE_USE_BEDROCK": ("AWS_", "ANTHROPIC_"),
    "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_", "CLOUD_ML_", "VERTEX_", "ANTHROPIC_"),
}
USAGE_KEYS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_input_tokens",
    "cacheWrite": "cache_creation_input_tokens",
}


def binary() -> str:
    return os.environ.get("TEAM_SOLVE_CLAUDE_BIN") or "claude"


def login_problem() -> str | None:
    """Why no call can work here, or None. Makes no model call."""
    path = shutil.which(binary())
    if not path:
        return f"{binary()!r} is not on PATH; install Claude Code or set TEAM_SOLVE_CLAUDE_BIN"
    if any(os.environ.get(key) for key in CREDENTIAL_ENV):
        return None
    try:
        status = subprocess.run(
            [path, "auth", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not run {path} auth status: {exc}"
    if status.returncode != 0:
        return "Claude Code is not logged in; run `claude auth login`"
    return None


def environment() -> dict[str, str]:
    """The allowlisted environment of a role: login, locale, proxy, nothing else."""
    env = {key: os.environ[key] for key in PASSED_ENV if os.environ.get(key)}
    for switch, prefixes in CLOUD_ENV_PREFIXES.items():
        if os.environ.get(switch):
            env.update({key: value for key, value in os.environ.items() if key.startswith(prefixes)})
    return env


def command(
    model: str,
    effort: str,
    tools: str,
    *,
    writes: bool = False,
    system: str = "",
    append_system: str = "",
) -> list[str]:
    """argv for one fresh call. The prompt is stdin, never an argument."""
    argv = [
        binary(),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        # No CLAUDE.md, skills, hooks, plugins or MCP servers: a role reads the
        # ledger alone, and cannot load this skill and start a nested run.
        "--safe-mode",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--model",
        model,
        "--effort",
        effort,
        "--tools",
        tools,
    ]
    if tools:
        argv += ["--allowedTools", tools]
    if writes:
        argv += ["--permission-mode", "acceptEdits"]
    if system:
        argv += ["--system-prompt", system]
    if append_system:
        argv += ["--append-system-prompt", append_system]
    return argv


def _blocks(message: dict[str, Any], kind: str, field: str) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block[field]
        for block in content
        if isinstance(block, dict) and block.get("type") == kind and isinstance(block.get(field), str)
    )


def parse_events(path: Path) -> dict[str, Any]:
    """Read one call's stream.

    last_stop is "stop" for a finished reply, "length" for one cut at the output
    limit, else the error's name. blocked is set for a BLOCKING_ERRORS failure.
    """
    parsed: dict[str, Any] = {
        "text": "",
        "reasoning": "",
        "last_stop": "",
        "last_error": "",
        "settled": False,
        "aborted": False,
        "blocked": "",
        "usage": {},
        "error": "",
    }
    try:
        raw = path.read_bytes()
    except OSError as exc:
        parsed["error"] = f"cannot read the claude event log: {exc}"
        return parsed
    partial: list[str] = []
    reasoning: list[str] = []
    error_kind = ""
    result: dict[str, Any] | None = None
    for line_no, raw_line in enumerate(raw.split(b"\n"), start=1):
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            parsed["error"] = parsed["error"] or f"malformed claude JSON on line {line_no}: {exc}"
            continue
        if not isinstance(event, dict):
            parsed["error"] = parsed["error"] or f"malformed claude event on line {line_no}: expected a JSON object"
            continue
        if event.get("type") == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                parsed["error"] = parsed["error"] or (
                    f"malformed claude event on line {line_no}: message must be an object"
                )
                continue
            if event.get("error"):
                error_kind = str(event["error"])
                continue
            partial.append(_blocks(message, "text", "text"))
            reasoning.append(_blocks(message, "thinking", "thinking"))
        elif event.get("type") == "result":
            result = event
    parsed["reasoning"] = "\n".join(part for part in reasoning if part)
    if result is None:
        return parsed
    parsed["settled"] = True
    parsed["aborted"] = str(result.get("terminal_reason") or "").startswith("aborted")
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    for name, key in USAGE_KEYS.items():
        if isinstance(usage.get(key), (int, float)):
            parsed["usage"][name] = float(usage[key])
    if isinstance(result.get("total_cost_usd"), (int, float)):
        parsed["usage"]["cost_usd"] = float(result["total_cost_usd"])
    final = result.get("result") if isinstance(result.get("result"), str) else ""
    if not result.get("is_error"):
        parsed["text"] = final
        parsed["last_stop"] = "stop"
        return parsed
    parsed["last_error"] = final
    if error_kind == CUTOFF_ERROR:
        parsed["text"] = "\n".join(part for part in partial if part)
        parsed["last_stop"] = "length"
        return parsed
    parsed["last_stop"] = error_kind or "error"
    if error_kind in BLOCKING_ERRORS:
        parsed["blocked"] = f"{error_kind}: {final}"
    return parsed
