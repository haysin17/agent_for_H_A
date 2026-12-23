from unittest.mock import patch

import pytest

from ha_agent.config import Settings


def test_telegram_state_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("HA_AGENT_STATE_DIR", raising=False)
    assert Settings.from_env().state_dir == Settings().state_dir
    assert str(Settings().state_dir) == ".ha-agent"
    monkeypatch.setenv("HA_AGENT_STATE_DIR", " ")
    assert Settings.from_env().state_dir == Settings().state_dir
    monkeypatch.setenv("HA_AGENT_STATE_DIR", str(tmp_path))
    assert Settings.from_env().state_dir == tmp_path


def test_ca_certificate_path_defaults_to_configured_file(monkeypatch):
    monkeypatch.delenv("OLLAMA_CA_CERT", raising=False)
    with patch("ha_agent.config.Path.is_file", return_value=False):
        assert Settings.from_env().ollama_ca_cert is None
    monkeypatch.setenv("OLLAMA_CA_CERT", "")
    assert Settings.from_env().ollama_ca_cert is None

    monkeypatch.setenv("OLLAMA_CA_CERT", r"D:\custom\ca.pem")
    assert Settings.from_env().ollama_ca_cert == r"D:\custom\ca.pem"


def test_settings_repr_omits_secret_values():
    settings = Settings(
        ollama_key="ollama-secret",
        ha_token="ha-secret",
        telegram_bot_token="telegram-secret",
    )

    representation = repr(settings)

    assert "ollama-secret" not in representation
    assert "ha-secret" not in representation
    assert "telegram-secret" not in representation


@pytest.mark.parametrize("url", ["ftp://ha.local", "http:///api", "http://[bad", "https://ha:bad"])
def test_invalid_ha_url_rejected_at_startup(url):
    with pytest.raises(RuntimeError, match="HA_URL"):
        Settings(ha_url=url, ollama_host="test", ollama_key="test", ha_token="test").validate()


def test_invalid_home_timezone_is_reported(monkeypatch):
    monkeypatch.setenv("HA_TIME_ZONE", "invalid/timezone")
    monkeypatch.setenv("WHISPER_MODEL", " local-model ")
    settings = Settings.from_env()
    assert settings.voice_model == "local-model"
    with pytest.raises(RuntimeError, match="HA_TIME_ZONE"):
        Settings(
            ollama_host="test",
            ollama_key="test",
            ha_token="test",
            home_timezone=settings.home_timezone,
        ).validate()
