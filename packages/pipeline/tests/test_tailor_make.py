"""Exercise the Git step of the real tailor recipe with generation stubbed."""

import os
import subprocess
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
APP_NAME = "2026-08-example"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.mark.parametrize("mode", ["no-git", "detached", "headless", "manual"])
def test_tailor_git_from_external_app_dir(tmp_path, mode):
    consumer = tmp_path / "consumer"
    app_dir = consumer / "applications" / APP_NAME
    app_dir.mkdir(parents=True)
    (app_dir / "old.txt").write_text("existing app")
    settings = []

    if mode != "no-git":
        git(consumer, "init", "-b", "main")
        git(consumer, "config", "user.name", "Test User")
        git(consumer, "config", "user.email", "test@example.org")
        git(consumer, "add", ".")
        git(consumer, "commit", "-m", "initial")
        if mode == "detached":
            git(consumer, "checkout", "--detach")
        if mode == "headless":
            settings.append("TAILOR_GIT=0")
        if mode == "manual":
            git(tmp_path, "init", "--bare", "remote.git")
            git(consumer, "remote", "add", "origin", str(tmp_path / "remote.git"))
            git(consumer, "push", "-u", "origin", "main")
            (consumer / "unrelated.txt").touch()
            git(consumer, "add", "unrelated.txt")

    fake_python = tmp_path / "python"
    fake_python.write_text(
        '#!/bin/sh\n'
        'test "$1" = scripts/ai-tailor.py && test "$AI_FALLBACK" = codex,grok || exit 1\n'
        'touch "$2/generated.txt"\n'
    )
    fake_python.chmod(0o755)
    env = os.environ.copy()
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    env.pop("TAILOR_GIT", None)
    proc = subprocess.run(
        ["make", "tailor", f"APP_DIR={app_dir.parent}", f"NAME={APP_NAME}",
         f"PYTHON={fake_python}", "AI_FALLBACK=codex,grok", *settings],
        cwd=ENGINE, env=env, capture_output=True, text=True, check=True,
    )
    assert (app_dir / "generated.txt").is_file()
    if mode == "manual":
        assert git(consumer, "log", "-1", "--format=%s") == f"tailor: {APP_NAME}"
        assert git(consumer, "diff", "--cached", "--name-only") == "unrelated.txt"
        assert git(tmp_path / "remote.git", "rev-parse", "main") == git(consumer, "rev-parse", "HEAD")
    else:
        assert "git commit skipped" in proc.stdout
        if mode != "no-git":
            assert git(consumer, "log", "-1", "--format=%s") == "initial"
