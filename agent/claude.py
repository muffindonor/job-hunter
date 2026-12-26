"""One question to Claude through Claude Code's unattended mode, on the user's own login."""
import json
import re
import shutil
import subprocess
import uuid

from .config import DATA, log_usage


class ClaudeError(RuntimeError):
    """Claude could not answer (no network, signed out, too slow)."""


class LimitError(ClaudeError):
    """The plan's usage limit is reached: nothing more will work until it resets."""


def _error(message: str, status=None) -> ClaudeError:
    limited = status == 429 or re.search(r"\b(?:usage|session|weekly|rate|spend\w*) limit|(?:hit|reached) your\b.{0,30}\blimit"
                                         r"|limit reached|out of (?:extra )?usage|credit balance", message, re.I)
    return (LimitError if limited else ClaudeError)(message)


def ask(prompt: str, schema: dict, system: str, model: str, agent: str, job: str = "", mcp: dict = None,
        timeout: int = 420) -> tuple:
    """Returns (answer matching schema, list-price cost in USD). Claude gets no built-in tools:
    no files, no shell. The only tools are those of the MCP servers passed in. agent and job name
    the call in the token log."""
    DATA.mkdir(exist_ok=True)
    system_file = DATA / f"system_{uuid.uuid4().hex}.txt"   # too long for a Windows command line
    system_file.write_text(system, encoding="utf-8")
    cmd = [shutil.which("claude") or "claude", "-p", "--model", model, "--tools", "", "--setting-sources", "",
           "--strict-mcp-config", "--no-session-persistence", "--output-format", "json",
           "--system-prompt-file", str(system_file), "--json-schema", json.dumps(schema)]
    if mcp:
        cmd += ["--mcp-config", json.dumps({"mcpServers": mcp}),
                "--allowedTools", ",".join(f"mcp__{name}" for name in mcp)]
    try:
        out = subprocess.run(cmd, input=prompt, capture_output=True, encoding="utf-8", errors="replace",
                             timeout=timeout, cwd=DATA)
    except subprocess.TimeoutExpired:
        raise ClaudeError(f"no answer within {timeout} s") from None
    finally:
        system_file.unlink(missing_ok=True)
    try:
        reply = json.loads(out.stdout)
    except ValueError:
        raise _error((out.stderr or out.stdout).strip()[-300:] or f"exit code {out.returncode}") from None
    log_usage(agent, job, reply)
    if reply.get("is_error") or reply.get("structured_output") is None:
        raise _error(str(reply.get("result") or reply.get("subtype"))[:300], reply.get("api_error_status"))
    return reply["structured_output"], reply.get("total_cost_usd") or 0.0
