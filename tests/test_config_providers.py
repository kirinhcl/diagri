"""Multi-provider configuration tests for ``RoleModel``."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from growbridge.config import DEFAULT_MODEL, SUPPORTED_PROVIDERS, RoleModel, load

TOKEN = "t" * 32


def _write_config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'device = "SIMULATED"\ntoken = "{TOKEN}"\ndata_dir = "{tmp_path}"\n{extra}')
    return path


def test_default_provider_stays_anthropic_for_backward_compatibility():
    role = RoleModel()
    assert role.provider == "anthropic"
    assert role.model == DEFAULT_MODEL
    assert set(SUPPORTED_PROVIDERS) == {
        "anthropic",
        "openai_compatible",
        "scripted",
        "claude_code",
    }


@pytest.mark.parametrize("provider", SUPPORTED_PROVIDERS)
def test_every_supported_provider_accepts_priced_custom_model(provider):
    role = RoleModel(
        provider=provider,
        model="custom-model-v1",
        input_per_mtok=1.5,
        output_per_mtok=6.0,
    )
    assert role.provider == provider
    assert role.model == "custom-model-v1"


def test_scripted_provider_does_not_require_token_prices():
    role = RoleModel(provider="scripted", model="fixture-model")
    assert role.provider == "scripted"
    assert role.input_per_mtok is None and role.output_per_mtok is None


@pytest.mark.parametrize("provider", ["anthropic", "openai_compatible", "claude_code"])
def test_non_scripted_providers_require_price_for_non_default_models(provider):
    with pytest.raises(ValidationError, match="input_per_mtok"):
        RoleModel(provider=provider, model="gpt-4o")


def test_local_openai_compatible_model_accepts_zero_cost():
    role = RoleModel(
        provider="openai_compatible",
        model="qwen2.5:14b",
        input_per_mtok=0.0,
        output_per_mtok=0.0,
    )
    assert (role.input_per_mtok, role.output_per_mtok) == (0.0, 0.0)


def test_unknown_provider_is_rejected():
    with pytest.raises(ValidationError):
        RoleModel(provider="unknown_vendor")  # type: ignore[arg-type]


def test_config_file_loads_multiple_providers(tmp_path):
    toml = (
        "[roles.orchestrator]\n"
        'provider = "anthropic"\n'
        "\n"
        "[roles.planner]\n"
        'provider = "openai_compatible"\n'
        'model = "gpt-4o"\n'
        "input_per_mtok = 2.5\n"
        "output_per_mtok = 10.0\n"
        "\n"
        "[roles.researcher]\n"
        'provider = "claude_code"\n'
        'model = "claude-sonnet-4-6"\n'
        "input_per_mtok = 3.0\n"
        "output_per_mtok = 15.0\n"
        "\n"
        "[roles.auditor]\n"
        'provider = "scripted"\n'
        'model = "replay-fixture"\n'
    )
    settings = load(_write_config(tmp_path, toml))
    assert settings.roles["orchestrator"].provider == "anthropic"
    assert settings.roles["planner"].provider == "openai_compatible"
    assert settings.roles["researcher"].provider == "claude_code"
    assert settings.roles["auditor"].provider == "scripted"
