"""Subscription CLI backends for call_ai (OAuth lives in the CLI, not here).

Hybrid rule: API key first, else a logged-in CLI in print/ask mode.
Never spawn repo-driving harnesses (omp, pi) as tailor backends.
OpenCode is allowed: HTTP API (`OPENCODE_URL`) or `opencode run -m provider/model`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError

# Harnesses: they drive a repo (tools, MCP, TUI). Not tailor backends.
HARNESS_BINARIES = frozenset({"omp", "pi"})

ArgvBuilder = Callable[[str, Path, str | None], list[str]]


def _grok_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    effort = (os.environ.get("GROK_EFFORT") or "high").strip() or "high"
    chosen = model or os.environ.get("GROK_MODEL") or "grok-4.6"
    prompt = prompt_file.read_text(encoding="utf-8")
    return [
        binary,
        "-p",
        prompt,
        "--disable-web-search",
        "--no-subagents",
        "--no-plan",
        "--output-format",
        "plain",
        "--reasoning-effort",
        effort,
        "-m",
        chosen,
    ]


def _claude_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    prompt = prompt_file.read_text(encoding="utf-8")
    cmd = [
        binary,
        "-p",
        prompt,
        "--output-format",
        "text",
        "--permission-mode",
        "plan",
    ]
    # Bare mode ignores the login session used by Claude subscriptions.
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        cmd.append("--bare")
    if model:
        cmd.extend(["--model", model])
    return cmd


def _antigravity_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    prompt = prompt_file.read_text(encoding="utf-8")
    cmd = [
        binary,
        "-p",
        prompt,
        "--approval-mode",
        "plan",
        "-o",
        "text",
        "--skip-trust",
    ]
    if model:
        cmd.extend(["-m", model])
    return cmd


def _cursor_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    prompt = prompt_file.read_text(encoding="utf-8")
    cmd = [binary, "-p", "--mode", "ask", "--output-format", "text"]
    if model:
        cmd.extend(["--model", model])
    cmd.append(prompt)
    return cmd


def _codex_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    prompt = prompt_file.read_text(encoding="utf-8")
    cmd = [binary, "exec", "--skip-git-repo-check", "-"]
    if model:
        cmd.extend(["-m", model])
    return cmd


def _opencode_argv(binary: str, prompt_file: Path, model: str | None) -> list[str]:
    prompt = prompt_file.read_text(encoding="utf-8")
    cmd = [binary, "run", "--format", "json", "--pure", "--dir", str(prompt_file.parent)]
    chosen = model or os.environ.get("OPENCODE_MODEL")
    if chosen:
        cmd.extend(["-m", chosen])
    attach = os.environ.get("OPENCODE_URL")
    if attach:
        cmd.extend(["--attach", attach])
    cmd.append(prompt)
    return cmd


@dataclass(frozen=True)
class CliSpec:
    binary: str
    argv: ArgvBuilder
    aliases: tuple[str, ...] = ()
    stdin_prompt: bool = False


CLI_SPECS: dict[str, CliSpec] = {
    "grok": CliSpec(binary="grok", argv=_grok_argv, aliases=("xai",)),
    "claude": CliSpec(binary="claude", argv=_claude_argv),
    "antigravity": CliSpec(
        binary="agy",
        argv=_antigravity_argv,
        aliases=("agy", "gemini"),
    ),
    "cursor": CliSpec(
        binary="cursor-agent",
        argv=_cursor_argv,
        aliases=("cursor-agent",),
    ),
    "codex": CliSpec(binary="codex", argv=_codex_argv, stdin_prompt=True),
    "opencode": CliSpec(binary="opencode", argv=_opencode_argv),
}

# openai/chatgpt have no native CLI; Codex is the ChatGPT subscription fallback.
CLI_FALLBACK: dict[str, str] = {
    "openai": "codex",
}

PROVIDER_ALIASES: dict[str, str] = {}
for _name, _spec in CLI_SPECS.items():
    for _alias in _spec.aliases:
        PROVIDER_ALIASES[_alias] = _name
PROVIDER_ALIASES["chatgpt"] = "openai"
PROVIDER_ALIASES["gpt"] = "openai"


def canonical_provider(provider: str) -> str:
    return PROVIDER_ALIASES.get(provider, provider)


def cli_spec_for(provider: str) -> CliSpec | None:
    name = canonical_provider(provider)
    name = CLI_FALLBACK.get(name, name)
    return CLI_SPECS.get(name)


def cli_available(provider: str, *, which: Callable[[str], str | None] | None = None) -> bool:
    spec = cli_spec_for(provider)
    if spec is None:
        return False
    if spec.binary in HARNESS_BINARIES:
        return False
    finder = which or shutil.which
    return finder(spec.binary) is not None


class BackendFailure(RuntimeError):
    """A backend failure with a safe category and message."""

    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


_USAGE_ERROR = re.compile(
    r"rate[ _-]?limit|usage[ _-]limit|hit your(?: [\w-]+){0,4} limit|\bresets(?: at| in)? \d|quota (?:has been )?exceeded|"
    r"too many requests|out of (?:usage|credits)|insufficient[_ ]quota|\b429\b",
    re.I,
)
_AUTH_ERROR = re.compile(
    r"authenticat\w*|unauthorized|forbidden|(?:invalid|missing|expired) (?:api key|token)|"
    r"oauth|not logged in|please (?:log|sign) in|please run /login|login required|\b(?:401|403)\b",
    re.I,
)

_HOOK_ERROR = re.compile(r"moshi-hook|hooks? module|hook (?:error|failed|failure)", re.I)


def failure_reason(error: Exception | str) -> str:
    """Classify diagnostics without copying them into logs or exceptions."""
    if isinstance(error, BackendFailure):
        return error.reason
    if isinstance(error, HTTPError):
        return {401: "auth", 403: "auth", 429: "usage-limit", 408: "timeout", 504: "timeout"}.get(error.code, "other")
    if isinstance(error, URLError):
        return failure_reason(error.reason) if isinstance(error.reason, TimeoutError) else "other"
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return "timeout"
    diagnostic = str(error)
    if _USAGE_ERROR.search(diagnostic):
        return "usage-limit"
    if _AUTH_ERROR.search(diagnostic):
        return "auth"
    if re.search(r"timed out|timeout", diagnostic, re.I):
        return "timeout"
    if re.search(r"returned (?:empty|no text)", diagnostic, re.I):
        return "empty output"
    # Hook diagnostics can accompany a separate process failure.
    if _HOOK_ERROR.search(diagnostic):
        if any(
            re.match(r"^(?:(?:api )?error|fatal):", line.lstrip(), re.I) and not _HOOK_ERROR.search(line)
            for line in diagnostic.splitlines()
        ):
            return "other"
        return "hook"
    return "other"


def call_cli(
    provider: str,
    prompt: str,
    *,
    model: str | None = None,
    timeout: int = 300,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str:
    """Run a logged-in CLI in an empty temp dir (no CV repo tools)."""
    spec = cli_spec_for(provider)
    if spec is None:
        raise ValueError(f"No CLI backend for {provider!r}")
    if spec.binary in HARNESS_BINARIES:
        raise ValueError(f"{spec.binary} is a harness, not a tailor backend")
    finder = which or shutil.which
    binary = finder(spec.binary)
    if not binary:
        raise BackendFailure("unavailable", f"{spec.binary} CLI not found on PATH")
    tmp = Path(tempfile.mkdtemp(prefix="cv-ai-cli-"))
    prompt_file = tmp / "prompt.txt"
    try:
        prompt_file.write_text(prompt, encoding="utf-8")
        cmd = spec.argv(binary, prompt_file, model)
        run = runner or subprocess.run
        proc = run(
            cmd,
            cwd=str(tmp),
            capture_output=True,
            text=True,
            timeout=timeout,
            input=prompt if spec.stdin_prompt else None,
            env=os.environ.copy(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        reason = failure_reason(exc)
        raise BackendFailure(reason, f"{spec.binary} CLI failed ({reason})") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if proc.returncode != 0:
        reason = failure_reason(f"{proc.stderr or ''}\n{proc.stdout or ''}")
        raise BackendFailure(reason, f"{spec.binary} CLI failed (exit {proc.returncode}, {reason})")
    stdout = (proc.stdout or "").strip()
    # Ignore leading hook warnings while retaining the generated response.
    lines = stdout.splitlines(keepends=True)
    first_output = next((idx for idx, line in enumerate(lines) if not _HOOK_ERROR.match(line)), len(lines))
    text = "".join(lines[first_output:]).lstrip()
    if not text:
        raise BackendFailure("empty output", f"{spec.binary} CLI returned empty stdout")
    # Some CLI versions print a login or quota notice and exit successfully.
    first_line = text.splitlines()[0]
    notice = (
        r"^(?:error:|api error:|you(?:'ve| have) hit|usage[ _-]limit|rate[ _-]limit|"
        r"resets\b|not logged in|please (?:run /login|log|sign)\b)"
    )
    if re.match(notice, first_line, re.I):
        reason = failure_reason(first_line)
        if reason in {"auth", "usage-limit", "timeout"}:
            raise BackendFailure(reason, f"{spec.binary} CLI failed ({reason})")
    return text
