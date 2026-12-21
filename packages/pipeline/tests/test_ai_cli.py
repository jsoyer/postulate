"""Unit tests for scripts/lib/ai_cli.py — no live CLI calls."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lib.ai_cli import (
    HARNESS_BINARIES,
    call_cli,
    canonical_provider,
    cli_available,
    cli_spec_for,
)


def test_harnesses_are_not_backends() -> None:
    assert "omp" in HARNESS_BINARIES
    assert "pi" in HARNESS_BINARIES
    assert "opencode" not in HARNESS_BINARIES
    assert cli_spec_for("omp") is None
    assert cli_spec_for("pi") is None
    assert cli_spec_for("opencode") is not None


def test_aliases() -> None:
    assert canonical_provider("xai") == "grok"
    assert canonical_provider("cursor-agent") == "cursor"
    assert canonical_provider("chatgpt") == "openai"
    assert canonical_provider("gemini") == "antigravity"
    assert canonical_provider("agy") == "antigravity"
    assert cli_spec_for("openai") is not None
    assert cli_spec_for("chatgpt").binary == "codex"
    assert cli_spec_for("gemini").binary == "agy"
    assert cli_spec_for("antigravity").binary == "agy"


def test_cli_available_uses_which() -> None:
    assert cli_available("grok", which=lambda name: "/usr/bin/grok" if name == "grok" else None)
    assert not cli_available("grok", which=lambda _name: None)
    assert not cli_available("mistral", which=lambda _name: "/bin/true")


def test_call_cli_runs_in_isolation() -> None:
    seen: dict[str, object] = {}

    def fake_run(cmd, **kwargs):  # noqa: ANN003
        seen["cmd"] = cmd
        seen["cwd"] = kwargs.get("cwd")
        seen["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(cmd, 0, stdout="YAML_OK\n", stderr="")

    text = call_cli(
        "grok",
        "write a cover letter",
        runner=fake_run,
        which=lambda name: "/opt/grok" if name == "grok" else None,
    )
    assert text == "YAML_OK"
    cmd = seen["cmd"]
    assert cmd[0] == "/opt/grok"
    assert cmd[1] == "-p"
    assert "write a cover letter" in cmd[2]
    assert "--prompt-file" not in cmd
    assert "--max-turns" not in cmd
    assert "--reasoning-effort" in cmd
    assert cmd[cmd.index("--reasoning-effort") + 1] == "high"
    assert "-m" in cmd
    assert cmd[cmd.index("-m") + 1] == "grok-4.6"
    assert seen["cwd"]
    assert not Path(str(seen["cwd"])).exists()  # cleaned up


def test_call_cli_rejects_missing_binary() -> None:
    with pytest.raises(RuntimeError, match="not found"):
        call_cli("cursor", "hello", which=lambda _name: None)


def test_call_cli_nonzero_exit() -> None:
    def fake_run(cmd, **kwargs):  # noqa: ANN003
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="login required")

    with pytest.raises(RuntimeError, match="exit 2"):
        call_cli(
            "claude",
            "hello",
            runner=fake_run,
            which=lambda name: "/opt/claude" if name == "claude" else None,
        )



@pytest.mark.parametrize("with_key", [False, True])
def test_claude_bare_mode_requires_api_key(monkeypatch, with_key):
    if with_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    else:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def runner(cmd, **kwargs):
        assert ("--bare" in cmd) == with_key
        return subprocess.CompletedProcess(cmd, 0, stdout="YAML_OK", stderr="")

    assert call_cli("claude", "prompt", which=lambda _: "/mock/claude", runner=runner) == "YAML_OK"


MOSHI_WARNING = "moshi-hook: hooks module not loaded ... (--bare); built-in plugins load regardless"
LOGIN_NOTICE = "Not logged in - Please run /login"
USAGE_NOTICE = "You've hit your 5-hour limit - resets 3pm (Europe/Paris)"


@pytest.mark.parametrize("warning_in_stdout", [False, True])
def test_hook_warning_does_not_invalidate_successful_response(warning_in_stdout):
    def runner(cmd, **kwargs):
        stdout = f"{MOSHI_WARNING}\nYAML_OK" if warning_in_stdout else "YAML_OK"
        stderr = "" if warning_in_stdout else MOSHI_WARNING
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=stderr)

    assert call_cli("claude", "prompt", which=lambda _: "/mock/claude", runner=runner) == "YAML_OK"


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "reason"),
    [
        (1, "", MOSHI_WARNING, "hook"),
        (0, MOSHI_WARNING, "", "empty stdout"),
        (1, "", f"{MOSHI_WARNING}\nError: process interrupted", "other"),
        (1, "", f"{MOSHI_WARNING}\n{LOGIN_NOTICE}", "auth"),
        (1, LOGIN_NOTICE, MOSHI_WARNING, "auth"),
        (1, "", "Please run /login", "auth"),
        (1, "", USAGE_NOTICE, "usage-limit"),
        (1, USAGE_NOTICE, MOSHI_WARNING, "usage-limit"),
        (1, "", "resets 3pm (Europe/Paris)", "usage-limit"),
        (0, USAGE_NOTICE, "", "usage-limit"),
        (1, "", "You hit your usage limit (5h)", "usage-limit"),
        (0, "You've hit your limit · resets 6pm", "", "usage-limit"),
        (1, "", "Authentication failed. Invalid API key", "auth"),
        (0, "Not logged in", "", "auth"),
        (1, "", "Connection timed out", "timeout"),
        (1, "", "Process killed", "other"),
        (0, " ", "", "empty stdout"),
    ],
)
def test_cli_classifies_failures_without_raw_output(code, stdout, stderr, reason):
    def runner(cmd, **kwargs):
        raw = f"{stderr} private diagnostic" if stderr else stderr
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr=raw)

    with pytest.raises(RuntimeError, match=reason) as error:
        call_cli("claude", "private prompt", which=lambda _: "/mock/claude", runner=runner)
    assert "private" not in str(error.value)


def test_cli_timeout_does_not_expose_command():
    def runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    with pytest.raises(RuntimeError, match="timeout") as error:
        call_cli("claude", "private prompt", which=lambda _: "/mock/claude", runner=runner)
    assert "private prompt" not in str(error.value)


def test_opencode_argv_includes_model() -> None:
    seen: dict[str, object] = {}

    def fake_run(cmd, **kwargs):  # noqa: ANN003
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout='{"parts":[{"type":"text","text":"ok"}]}', stderr="")

    call_cli(
        "opencode",
        "hello",
        model="openai/gpt-5.4",
        runner=fake_run,
        which=lambda name: "/opt/opencode" if name == "opencode" else None,
    )
    cmd = seen["cmd"]
    assert cmd[0] == "/opt/opencode"
    assert "run" in cmd
    assert "-m" in cmd
    assert "openai/gpt-5.4" in cmd

