from unittest.mock import patch

from ha_agent.config import Settings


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
