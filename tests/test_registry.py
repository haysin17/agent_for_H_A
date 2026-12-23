from unittest.mock import patch

import pytest

from ha_agent import ha_client
from ha_agent.config import Settings
from ha_agent.tools import (
    REGISTRY,
    invoke_tool,
    ollama_tools,
)


def test_schemas_and_implementations_are_registered_together():
    names = {tool["function"]["name"] for tool in ollama_tools()}
    assert (
        names
        == set(REGISTRY)
        == {
            "get_state",
            "send_camera_snapshots",
            "home_report",
            "list_analytics_sensors",
            "list_entities",
            "list_temperature_entities",
            "get_weather",
            "check_ha_connection",
            "call_service",
            "plot_temperature_history",
        }
    )
    assert Settings().max_tool_output_chars == 3500


@pytest.mark.parametrize(
    "tool_name,arguments",
    [
        (
            "call_service",
            {
                "domain": ["light"],
                "service": "turn_on",
                "entity_id": "light.room",
            },
        ),
        (
            "call_service",
            {
                "domain": "not_allowed",
                "service": "turn_on",
                "entity_id": "light.room",
            },
        ),
        (
            "list_entities",
            {"domain": "sensor", "search": "x" * 101},
        ),
        (
            "plot_temperature_history",
            {"entity_id": "sensor.room", "hours": 0},
        ),
        (
            "get_state",
            {"entity_id": "Sensor.Room"},
        ),
    ],
)
def test_tool_schema_validation_rejects_invalid_values(make_context, tool_name, arguments):
    with (
        patch.object(ha_client, "get_state") as get,
        patch.object(ha_client, "get_states") as get_states,
    ):
        result = invoke_tool(tool_name, arguments, make_context())

    assert result["error_code"] == "invalid_tool_arguments"
    assert "Некоректні аргументи інструмента" in result["error"]
    get.assert_not_called()
    get_states.assert_not_called()


def test_tool_schema_validation_explains_missing_and_extra_arguments(
    make_context,
):
    missing = invoke_tool(
        "call_service",
        {"domain": "light", "entity_id": "light.room"},
        make_context(),
    )
    unexpected = invoke_tool(
        "call_service",
        {
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.room",
            "unexpected": True,
        },
        make_context(),
    )

    assert "service" in missing["details"]
    assert "required property" in missing["details"]
    assert "unexpected" in unexpected["details"]


def test_path_components_are_rejected_before_home_assistant_request(
    make_context,
):
    with patch.object(ha_client, "get_state") as get:
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room/../../config"},
            make_context(),
        )

    assert result["error_code"] == "invalid_tool_arguments"
    get.assert_not_called()
