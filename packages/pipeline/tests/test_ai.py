"""Unit tests for scripts/lib/ai.py."""

import io
import json
import subprocess
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from lib.ai import (
    KEY_ENV,
    PROVIDER_MODELS,
    VALID_PROVIDERS,
    call_ai,
    call_claude,
    record_ai_backends,
)


# ---------------------------------------------------------------------------
# Static metadata
# ---------------------------------------------------------------------------


class TestValidProviders:
    def test_is_set(self):
        assert isinstance(VALID_PROVIDERS, set)

    def test_contains_expected_providers(self):
        assert VALID_PROVIDERS == {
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

        for provider in VALID_PROVIDERS:
            assert provider in KEY_ENV

    def test_all_providers_have_model_entry(self):
        for provider in VALID_PROVIDERS:
            assert provider in PROVIDER_MODELS


class TestKeyEnv:
    def test_antigravity_has_no_key(self):
        assert KEY_ENV["antigravity"] is None


    def test_claude_maps_to_anthropic_api_key(self):
        assert KEY_ENV["claude"] == "ANTHROPIC_API_KEY"

    def test_openai_maps_to_openai_api_key(self):
        assert KEY_ENV["openai"] == "OPENAI_API_KEY"

    def test_mistral_maps_to_mistral_api_key(self):
        assert KEY_ENV["mistral"] == "MISTRAL_API_KEY"

    def test_ollama_has_no_key(self):
        assert KEY_ENV["ollama"] is None


class TestProviderModels:
    def test_antigravity_is_cli_only(self):
        assert PROVIDER_MODELS["antigravity"] == []

    def test_claude_has_models(self):
        assert len(PROVIDER_MODELS["claude"]) > 0

    def test_openai_has_models(self):
        assert len(PROVIDER_MODELS["openai"]) > 0

    def test_mistral_has_models(self):
        assert len(PROVIDER_MODELS["mistral"]) > 0

    def test_all_model_entries_are_lists(self):
        for provider, models in PROVIDER_MODELS.items():
            assert isinstance(models, list), f"{provider} models should be a list"

    def test_model_strings_are_nonempty(self):
        for provider, models in PROVIDER_MODELS.items():
            for model in models:
                assert isinstance(model, str) and len(model) > 0


# ---------------------------------------------------------------------------
# call_ai — dispatcher validation
# ---------------------------------------------------------------------------


class TestCallAiDispatcher:
    def test_unknown_provider_raises_value_error(self):
        with pytest.raises(ValueError, match="Unknown provider"):
            call_ai("prompt", "nonexistent_provider")

    def test_skips_missing_clis(self, monkeypatch):
        monkeypatch.delenv("AI_FALLBACK", raising=False)
        for key in ("ANTHROPIC_API_KEY", "XAI_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        with (
            patch("lib.ai_cli.cli_available", side_effect=lambda backend: backend == "codex"),
            patch("lib.ai_cli.call_cli", return_value="from-cli") as cli,
            record_ai_backends() as trace,
        ):
            assert call_ai("prompt", "claude") == "from-cli"
        cli.assert_called_once_with("codex", "prompt", model=None)
        assert trace == [{"used": "codex", "attempts": [
            {"backend": "claude", "status": "unavailable"},
            {"backend": "codex", "status": "used"},
        ]}]

    def test_openai_without_key_uses_cli_when_available(self):
        with patch("lib.ai_cli.cli_available", return_value=True), patch(
            "lib.ai_cli.call_cli", return_value="from-cli"
        ):
            assert call_ai("prompt", "openai", api_key=None) == "from-cli"

    def test_antigravity_uses_cli_when_available(self):
        with patch("lib.ai_cli.cli_available", return_value=True), patch(
            "lib.ai_cli.call_cli", return_value="from-cli"
        ):
            assert call_ai("prompt", "antigravity", api_key=None) == "from-cli"

    def test_claude_cli_failure_falls_back_to_api_key(self):
        with (
            patch("lib.ai_cli.cli_available", return_value=True),
            patch("lib.ai_cli.call_cli", side_effect=RuntimeError("OAuth expired")),
            patch("lib.ai.call_claude", return_value="from-api") as mock_api,
        ):
            assert call_ai("prompt", "claude", api_key="k") == "from-api"
            mock_api.assert_called_once()

    def test_all_fail_in_configured_order_without_repeats(self, monkeypatch, capsys):
        monkeypatch.setenv("AI_FALLBACK", " codex, xai ,grok,claude,codex")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        with (
            patch("lib.ai_cli.cli_available", return_value=True),
            patch("lib.ai_cli.call_cli", side_effect=[
                subprocess.TimeoutExpired(["claude", "private prompt"], 300),
                RuntimeError("OAuth expired: private token"),
                " ",
            ]) as cli,
            record_ai_backends() as trace,
        ):
            with pytest.raises(RuntimeError, match=r"claude \(timeout\), codex \(auth\), grok \(empty output\)") as error:
                call_ai("private prompt", "claude", model="initial-model")
        assert "private" not in str(error.value)
        assert "private" not in str(trace) + capsys.readouterr().err
        assert [(call.args[0], call.kwargs["model"]) for call in cli.call_args_list] == [
            ("claude", "initial-model"), ("codex", None), ("grok", None),
        ]

    def test_configured_backend_order_and_safe_log(self, monkeypatch, capsys):
        monkeypatch.setenv("AI_FALLBACK", "grok,codex")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with (
            patch("lib.ai_cli.cli_available", return_value=True),
            patch("lib.ai_cli.call_cli", side_effect=[
                RuntimeError("moshi-hook: hooks module not loaded"),
                "from-grok",
            ]) as cli,
        ):
            assert call_ai("prompt", "claude") == "from-grok"
        assert [call.args[0] for call in cli.call_args_list] == ["claude", "grok"]
        assert "AI backend used: grok (fallback from claude: hook)" in capsys.readouterr().err

    def test_does_not_repeat_codex_cli_for_openai_alias(self, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK", "codex,grok")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with (
            patch("lib.ai_cli.cli_available", return_value=True),
            patch("lib.ai_cli.call_cli", side_effect=[RuntimeError("CLI failed"), "from-grok"]) as cli,
        ):
            assert call_ai("prompt", "chatgpt") == "from-grok"
        assert [call.args[0] for call in cli.call_args_list] == ["openai", "grok"]

    def test_opencode_uses_http_when_url_set(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_URL", "http://127.0.0.1:4096")
        with patch("lib.opencode_api.call_opencode_http", return_value="via-http"):
            assert call_ai("prompt", "opencode", model="openai/gpt-5.4") == "via-http"

    def test_opencode_uses_cli_without_url(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_URL", raising=False)
        with patch("lib.ai_cli.cli_available", return_value=True), patch(
            "lib.ai_cli.call_cli", return_value="via-cli"
        ):
            assert call_ai("prompt", "opencode", model="openai/gpt-5.4-mini") == "via-cli"



# ---------------------------------------------------------------------------
# HTTP mocks shared by Claude tests
# ---------------------------------------------------------------------------


def _make_mock_response(payload: dict, status: int = 200):
    """Return a context-manager mock that simulates urllib.request.urlopen."""
    body = json.dumps(payload).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = body
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


def _make_http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.com",
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,
        fp=io.BytesIO(b""),
    )


# ---------------------------------------------------------------------------
# call_claude — mocked HTTP
# ---------------------------------------------------------------------------


class TestCallClaude:
    def test_successful_response(self):
        payload = {"content": [{"text": "Hello from Claude"}]}
        mock_resp = _make_mock_response(payload)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            result = call_claude("test prompt", api_key="fake-key", retries=1)
        assert result == "Hello from Claude"

    def test_invalid_json_raises_runtime_error(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"not-json"
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            with pytest.raises(RuntimeError, match="invalid JSON"):
                call_claude("prompt", api_key="fake-key", model="claude-sonnet-4-6", retries=1)

    def test_unexpected_response_structure_raises_runtime_error(self):
        payload = {"wrong": "structure"}
        mock_resp = _make_mock_response(payload)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            with pytest.raises(RuntimeError, match="unexpected response structure"):
                call_claude("prompt", api_key="fake-key", model="claude-sonnet-4-6", retries=1)

    def test_retry_on_429_then_success(self):
        payload = {"content": [{"text": "retry worked"}]}
        success_resp = _make_mock_response(payload)
        http_error_429 = _make_http_error(429)

        call_count = {"n": 0}

        def side_effect(req, timeout):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise http_error_429
            return success_resp

        with patch("urllib.request.urlopen", side_effect=side_effect), patch("time.sleep") as mock_sleep:
            result = call_claude(
                "prompt",
                api_key="fake-key",
                model="claude-sonnet-4-6",
                retries=3,
            )

        assert result == "retry worked"
        mock_sleep.assert_called_once()

    def test_exhausted_retries_propagate_http_error(self):
        # When the fallback model is also rate-limited and has no further fallback,
        # the last HTTPError propagates (the function re-raises it).
        http_error_429 = _make_http_error(429)
        with patch("urllib.request.urlopen", side_effect=http_error_429), patch("time.sleep"):
            with pytest.raises(urllib.error.HTTPError):
                call_claude("prompt", api_key="fake-key", retries=1)

    def test_non_429_http_error_propagates(self):
        http_error_500 = _make_http_error(500)
        with patch("urllib.request.urlopen", side_effect=http_error_500):
            with pytest.raises(urllib.error.HTTPError):
                call_claude("prompt", api_key="fake-key", model="claude-sonnet-4-6", retries=1)
