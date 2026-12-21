"""Shared AI provider module -- logged-in subscription CLIs first, else API keys.

Usage::

    from lib.ai import call_ai, KEY_ENV, VALID_PROVIDERS, DEFAULT_AI

    text = call_ai(prompt, "claude")
    text = call_ai(prompt, "grok")
    text = call_ai(prompt, "codex")
    text = call_ai(prompt, "antigravity")
    text = call_ai(prompt, "opencode")  # OPENCODE_URL HTTP
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypedDict

from lib import ai_cli

log = logging.getLogger(__name__)

DEFAULT_AI = "claude"

__all__ = [
    "DEFAULT_AI",
    "call_ai",
    "call_claude",
    "call_openai_compat",
    "call_ollama",
    "VALID_PROVIDERS",
    "KEY_ENV",
    "PROVIDER_MODELS",
]

# ---------------------------------------------------------------------------
# Model defaults
# ---------------------------------------------------------------------------

CLAUDE_MODEL = "claude-sonnet-4-6"
CLAUDE_FALLBACK = "claude-haiku-4-5-20251001"

OPENAI_MODEL = "gpt-4o"
OPENAI_FALLBACK = "gpt-4o-mini"
OPENAI_ENDPOINT = "https://api.openai.com/v1/chat/completions"

MISTRAL_MODEL = "mistral-large-latest"
MISTRAL_FALLBACK = "mistral-small-latest"
MISTRAL_ENDPOINT = "https://api.mistral.ai/v1/chat/completions"

GROK_MODEL = "grok-4"
GROK_ENDPOINT = "https://api.x.ai/v1/chat/completions"
VALID_PROVIDERS: set[str] = {
    "claude",
    "openai",
    "chatgpt",
    "mistral",
    "ollama",
    "grok",
    "cursor",
    "codex",
    "opencode",
    "antigravity",
}

PROVIDER_MODELS: dict[str, list[str]] = {
    "claude": ["claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5-20251001"],
    "openai": ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o1-mini"],
    "chatgpt": ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o1-mini"],
    "mistral": ["mistral-large-latest", "mistral-medium-latest", "mistral-small-latest"],
    "ollama": [],
    "grok": ["grok-4"],
    "cursor": [],
    "codex": [],
    "opencode": ["openai/gpt-5.4"],
    "antigravity": [],
}

KEY_ENV: dict[str, str | None] = {
    "claude": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "chatgpt": "OPENAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "ollama": None,
    "grok": "XAI_API_KEY",
    "cursor": None,
    "codex": None,
    "opencode": None,
    "antigravity": None,
}


# ---------------------------------------------------------------------------
# Provider implementations
# ---------------------------------------------------------------------------


def call_claude(
    prompt: str,
    api_key: str,
    *,
    model: str | None = None,
    temperature: float = 0.4,
    max_tokens: int = 8192,
    retries: int = 6,
) -> str:
    """Call Anthropic Claude API with exponential backoff and model fallback."""
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    models_to_try = [model] if model else [CLAUDE_MODEL, CLAUDE_FALLBACK]
    for m in models_to_try:
        payload = json.dumps(
            {
                "model": m,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode()
        for attempt in range(retries):
            req = urllib.request.Request(url, data=payload, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    body = resp.read()
                try:
                    result = json.loads(body)
                except json.JSONDecodeError as e:
                    raise RuntimeError(f"Claude returned invalid JSON: {e}")
                if m != models_to_try[0]:
                    log.debug("Used fallback model: %s", m)
                try:
                    return result["content"][0]["text"]
                except (KeyError, IndexError, TypeError) as e:
                    raise RuntimeError(f"Claude unexpected response structure: {e} — {str(result)[:200]}")
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries - 1:
                    wait = min(2 ** (attempt + 2), 120)
                    log.warning(
                        "Rate limited (429) on %s, retrying in %ds... (%d/%d)",
                        m,
                        wait,
                        attempt + 1,
                        retries,
                    )
                    time.sleep(wait)
                elif e.code == 429 and m != models_to_try[-1]:
                    log.warning(
                        "%s still rate-limited, switching to %s...",
                        m,
                        models_to_try[-1],
                    )
                    break
                else:
                    raise
    tried = model or f"{CLAUDE_MODEL} and {CLAUDE_FALLBACK}"
    raise RuntimeError(f"Claude API rate-limited on {tried}. Try again later.")


def call_openai_compat(
    prompt: str,
    endpoint: str,
    api_key: str | None,
    models: tuple[str, str],
    *,
    temperature: float = 0.4,
    max_tokens: int = 8192,
    retries: int = 6,
) -> str:
    """Call an OpenAI-compatible chat completions endpoint (OpenAI / Mistral)."""
    primary, fallback = models
    headers = {
        "Authorization": f"Bearer {api_key}",
        "content-type": "application/json",
    }
    for m in (primary, fallback):
        payload = json.dumps(
            {
                "model": m,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        ).encode()
        for attempt in range(retries):
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    body = resp.read()
                try:
                    result = json.loads(body)
                except json.JSONDecodeError as e:
                    raise RuntimeError(f"OpenAI-compat ({endpoint}) returned invalid JSON: {e}")
                if m != primary:
                    log.debug("Used fallback model: %s", m)
                try:
                    return result["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError) as e:
                    raise RuntimeError(
                        f"OpenAI-compat ({endpoint}) unexpected response structure: {e} — {str(result)[:200]}"
                    )
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries - 1:
                    wait = min(2 ** (attempt + 2), 120)
                    log.warning(
                        "Rate limited (429) on %s, retrying in %ds... (%d/%d)",
                        m,
                        wait,
                        attempt + 1,
                        retries,
                    )
                    time.sleep(wait)
                elif e.code == 429 and m != fallback:
                    log.warning(
                        "%s still rate-limited, switching to %s...",
                        m,
                        fallback,
                    )
                    break
                else:
                    raise
    raise RuntimeError(f"API rate-limited on both {primary} and {fallback}. Try again later.")


def call_ollama(
    prompt: str,
    *,
    temperature: float = 0.4,
    retries: int = 3,
) -> str:
    """Call a local Ollama instance (no API key required).

    Configure via OLLAMA_HOST (default: http://localhost:11434)
    and OLLAMA_MODEL (default: llama3).
    """
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    model = os.environ.get("OLLAMA_MODEL", "llama3")
    url = f"{host}/api/chat"
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {"temperature": temperature},
        }
    ).encode()
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read()
            try:
                result = json.loads(body)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Ollama returned invalid JSON: {e}")
            try:
                return result["message"]["content"]
            except (KeyError, IndexError, TypeError) as e:
                raise RuntimeError(f"Ollama unexpected response structure: {e} — {str(result)[:200]}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RuntimeError(f"Model '{model}' not found in Ollama. Pull it first: ollama pull {model}") from e
            raise
        except urllib.error.URLError as e:
            if attempt < retries - 1:
                wait = 2 ** (attempt + 1)
                log.warning(
                    "Ollama unreachable, retrying in %ds... (%d/%d)",
                    wait,
                    attempt + 1,
                    retries,
                )
                time.sleep(wait)
            else:
                raise RuntimeError(f"Cannot connect to Ollama at {host}. Is Ollama running? Try: ollama serve") from e
    raise RuntimeError(f"Cannot connect to Ollama at {host}")


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


DEFAULT_AI_FALLBACK = "claude,codex,grok"


class BackendAttempt(TypedDict):
    backend: str
    status: str


class BackendCall(TypedDict):
    used: str | None
    attempts: list[BackendAttempt]


_backend_calls: ContextVar[list[BackendCall] | None] = ContextVar("backend_calls", default=None)


@contextmanager
def record_ai_backends() -> Iterator[list[BackendCall]]:
    calls: list[BackendCall] = []
    token = _backend_calls.set(calls)
    try:
        yield calls
    finally:
        _backend_calls.reset(token)


def call_ai(
    prompt: str,
    provider: str,
    api_key: str | None = None,
    *,
    model: str | None = None,
    temperature: float = 0.4,
    max_tokens: int = 4096,
    fallback: bool = True,
) -> str:
    """Try the requested backend, then AI_FALLBACK, with safe diagnostics."""
    first = ai_cli.canonical_provider(provider)
    if first not in VALID_PROVIDERS:
        raise ValueError(f"Unknown provider. Valid: {sorted(VALID_PROVIDERS)}")
    configured = os.environ.get("AI_FALLBACK", DEFAULT_AI_FALLBACK) if fallback else ""
    alternatives = [ai_cli.canonical_provider(name.strip().lower()) for name in configured.split(",") if name.strip()]
    chain = dict.fromkeys([first, *alternatives])
    if chain.keys() - VALID_PROVIDERS:
        raise ValueError(f"Unknown provider in AI_FALLBACK. Valid: {sorted(VALID_PROVIDERS)}")

    trace: BackendCall = {"used": None, "attempts": []}
    calls = _backend_calls.get()
    if calls is not None:
        calls.append(trace)
    tried_clis: set[str] = set()
    for backend in chain:
        key_env = KEY_ENV[backend]
        key = (api_key if backend == first else None) or (os.environ.get(key_env) if key_env else None)
        try:
            result = _call_backend(
                prompt,
                backend,
                key,
                model=model if backend == first else None,
                temperature=temperature,
                max_tokens=max_tokens,
                tried_clis=tried_clis,
            )
            if not isinstance(result, str) or not result.strip():
                raise ai_cli.BackendFailure("empty output")
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            reason = ai_cli.failure_reason(exc)
            trace["attempts"].append({"backend": backend, "status": reason})
            log.warning("AI backend %s: %s", backend, reason)
            continue
        trace["used"] = backend
        trace["attempts"].append({"backend": backend, "status": "used"})
        if backend == first:
            print(f"AI backend used: {backend}", file=sys.stderr, flush=True)
        else:
            reason = trace["attempts"][0]["status"]
            print(f"AI backend used: {backend} (fallback from {first}: {reason})", file=sys.stderr, flush=True)
        return result

    summary = ", ".join(f"{a['backend']} ({a['status']})" for a in trace["attempts"])
    raise ai_cli.BackendFailure("exhausted", f"No AI backend succeeded. Backend chain: {summary}")


def _call_backend(
    prompt: str,
    provider: str,
    api_key: str | None,
    *,
    model: str | None,
    temperature: float,
    max_tokens: int,
    tried_clis: set[str],
) -> str:
    """Dispatch one backend while preserving its CLI and API preferences."""
    if provider == "ollama":
        return call_ollama(prompt, temperature=temperature)

    if provider == "opencode":
        from lib.opencode_api import call_opencode_http

        chosen = model or os.environ.get("OPENCODE_MODEL")
        url = os.environ.get("OPENCODE_URL")
        if url:
            return call_opencode_http(prompt, model=chosen, base_url=url)
        if not ai_cli.cli_available("opencode"):
            raise ai_cli.BackendFailure("unavailable")
        return ai_cli.call_cli("opencode", prompt, model=chosen)

    spec = ai_cli.cli_spec_for(provider)
    cli_ready = spec is not None and ai_cli.cli_available(provider) and spec.binary not in tried_clis
    has_api = bool(api_key) and provider in {"claude", "openai", "mistral", "grok"}
    prefer_api = os.environ.get("AI_PREFER_API", "").strip().lower() in {"1", "true", "yes"}
    if spec and cli_ready and not (prefer_api and has_api):
        tried_clis.add(spec.binary)
        try:
            return ai_cli.call_cli(provider, prompt, model=model)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            if not has_api:
                raise
            log.warning("%s CLI failed (%s), trying its API", provider, ai_cli.failure_reason(exc))

    if api_key:
        if provider == "claude":
            return call_claude(
                prompt,
                api_key,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        if provider == "openai":
            primary = model or OPENAI_MODEL
            models = (primary, primary) if model else (OPENAI_MODEL, OPENAI_FALLBACK)
            return call_openai_compat(
                prompt,
                OPENAI_ENDPOINT,
                api_key,
                models,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        if provider == "mistral":
            primary = model or MISTRAL_MODEL
            models = (primary, primary) if model else (MISTRAL_MODEL, MISTRAL_FALLBACK)
            return call_openai_compat(
                prompt,
                MISTRAL_ENDPOINT,
                api_key,
                models,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        if provider == "grok":
            primary = model or GROK_MODEL
            return call_openai_compat(
                prompt,
                GROK_ENDPOINT,
                api_key,
                (primary, primary),
                temperature=temperature,
                max_tokens=max_tokens,
            )

    raise ai_cli.BackendFailure("unavailable")
