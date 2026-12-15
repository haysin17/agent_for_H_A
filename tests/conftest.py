import pytest

from ha_agent.config import Settings
from ha_agent.tools import (
    ToolContext,
)


@pytest.fixture
def make_context():
    def create(confirmation_callback=None):
        return ToolContext(
            settings=Settings(ha_url="http://ha", ha_token="test-token"),
            confirmation_callback=confirmation_callback,
        )

    return create
