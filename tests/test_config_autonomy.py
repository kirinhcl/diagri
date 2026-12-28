"""The deployment setting ``autonomy_enabled``: off unless set, and only with several users."""

import pytest
from pydantic import ValidationError

from growbridge.config import Settings, load


def settings(**fields) -> Settings:
    return Settings(device="AC5-LOCAL", token="t" * 32, data_dir="/tmp/unused", **fields)


def test_autonomy_is_off_unless_set():
    assert settings().autonomy_enabled is False
    assert settings(multi_user=True).autonomy_enabled is False


def test_autonomy_loads_with_several_users():
    assert settings(multi_user=True, autonomy_enabled=True).autonomy_enabled is True


def test_autonomy_without_multi_user_does_not_load():
    with pytest.raises(ValidationError, match="autonomy_enabled needs multi_user"):
        settings(autonomy_enabled=True)


def test_a_config_file_with_autonomy_but_one_user_is_refused_at_loading(tmp_path):
    path = tmp_path / "config.toml"
    lines = ['device = "AC5-LOCAL"', f'token = "{"t" * 32}"', f'data_dir = "{tmp_path}"']
    path.write_text("\n".join([*lines, "autonomy_enabled = true"]) + "\n")

    with pytest.raises(ValidationError, match="autonomy_enabled needs multi_user"):
        load(path)

    path.write_text("\n".join([*lines, "autonomy_enabled = true", "multi_user = true"]) + "\n")
    assert load(path).autonomy_enabled is True
