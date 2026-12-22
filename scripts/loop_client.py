"""One model call per role for the loop: a fresh `claude -p` with no tools.

`finish` is in the authors' vocabulary: "stop", or "length" for a reply cut at the output
limit. As in their client, an empty reply is discarded and retried. Their temperatures and
sampling knobs have no counterpart in Claude Code: the temperature is recorded with each
call and not sent.
"""
import os
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import claude_cli

RETRY_WAIT_SEC = 3


class CallError(RuntimeError):
    pass


@dataclass
class Reply:
    text: str
    finish: str
    reasoning: str = ""
    usage: dict = field(default_factory=dict)
    attempts: int = 1
    discarded: list = field(default_factory=list)
    infra_exhausted: bool = False
    ms: int = 0
    model: str = ""

    def to_json(self):
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, d):
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def _usage(parsed):
    """claude_cli's usage under the names the ledger reads."""
    u = parsed["usage"]
    cached = u.get("cacheRead", 0)
    return {"input_tokens": int(u.get("input", 0) + cached + u.get("cacheWrite", 0)),
            "output_tokens": int(u.get("output", 0)),
            "input_tokens_details": {"cached_tokens": int(cached)},
            "cost_usd": u.get("cost_usd", 0.0)}


class ClaudeClient:
    def __init__(self, model, max_output_tokens, effort, attempts, call_timeout_sec, stream_dir, log=None):
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.effort = effort
        self.attempts = attempts
        self.call_timeout_sec = call_timeout_sec
        self.stream_dir = Path(stream_dir)
        self.log = log or (lambda *a: None)

    def params(self):
        """The knobs that change a reply, for the replay cache key."""
        return {"model": self.model, "max_output_tokens": self.max_output_tokens, "effort": self.effort}

    def _once(self, messages, timeout):
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n\n".join(m["content"] for m in messages if m["role"] != "system")
        env = claude_cli.environment()
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(self.max_output_tokens)
        env["TEAM_SOLVE_ROLE"] = "loop"
        self.stream_dir.mkdir(parents=True, exist_ok=True)
        path = self.stream_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.jsonl"
        with path.open("wb") as out, path.with_suffix(".stderr").open("wb") as err:
            rc = subprocess.run(
                claude_cli.command(self.model, self.effort, "", system=system),
                input=user.encode("utf-8"), stdout=out, stderr=err, env=env, cwd=self.stream_dir, timeout=timeout,
            ).returncode
        parsed = claude_cli.parse_events(path)
        stderr = path.with_suffix(".stderr").read_text(errors="replace").strip()[-300:]
        return rc, parsed, stderr

    def chat(self, messages, temperature):
        started = time.time()
        deadline = started + self.call_timeout_sec
        discarded = []
        for attempt in range(1, self.attempts + 1):
            try:
                rc, parsed, stderr = self._once(messages, max(1.0, deadline - time.time()))
            except subprocess.TimeoutExpired:
                discarded.append({"attempt": attempt, "why": f"call exceeded its {self.call_timeout_sec}s clock"})
                break
            except OSError as e:
                raise CallError(f"could not run {claude_cli.binary()}: {e}") from e
            if parsed["blocked"]:
                raise CallError(parsed["blocked"])
            finish = parsed["last_stop"]
            if finish in ("stop", "length") and parsed["text"].strip() and not parsed["error"]:
                return Reply(parsed["text"], finish, parsed["reasoning"], _usage(parsed), attempt, discarded,
                             False, int((time.time() - started) * 1000), self.model)
            why = parsed["error"] or parsed["last_error"] or stderr or f"empty reply (exit {rc}, finish {finish})"
            self.log(f"    [claude] attempt {attempt}: {why[:200]}")
            discarded.append({"attempt": attempt, "why": why, "finish": finish})
            if attempt < self.attempts:
                time.sleep(RETRY_WAIT_SEC)
        return Reply("", "error", "", {}, len(discarded), discarded, True,
                     int((time.time() - started) * 1000), self.model)
