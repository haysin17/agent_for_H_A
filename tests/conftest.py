import pytest

from ha_agent import ha_client
from ha_agent.config import Settings
from ha_agent.tools import (
    ToolContext,
)


@pytest.fixture(autouse=True)
def offline_registry(monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("WebSocket disabled in tests")

    monkeypatch.setattr("websocket.create_connection", offline)
    monkeypatch.setattr(ha_client, "_area_cache", None)


@pytest.fixture
def make_context():
    def create(confirmation_callback=None):
        return ToolContext(
            settings=Settings(ha_url="http://ha", ha_token="test-token"),
            confirmation_callback=confirmation_callback,
        )

    return create
