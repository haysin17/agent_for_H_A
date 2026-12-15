from unittest.mock import patch

from ha_agent import ha_client
from ha_agent.tools import (
    invoke_tool,
)


def test_weather_tool_returns_current_conditions_and_capped_forecast(
    make_context,
):
    forecast = [
        {
            "datetime": f"2026-11-25T{index:02d}:00:00+00:00",
            "condition": "cloudy",
            "temperature": index,
            "provider_internal": "omitted",
        }
        for index in range(26)
    ]
    current_state = {
        "state": "cloudy",
        "attributes": {"temperature": 8, "temperature_unit": "°C"},
    }
    action_response = {
        "service_response": {
            "weather.home": {"forecast": forecast},
        },
    }

    with (
        patch.object(ha_client, "get_state", return_value=current_state),
        patch.object(ha_client, "call_service", return_value=action_response) as call_action,
    ):
        result = invoke_tool(
            "get_weather",
            {"entity_id": "weather.home"},
            make_context(),
        )

    assert result["condition"] == "cloudy"
    assert result["current"]["temperature"] == 8
    assert len(result["forecast"]) == 12
    assert result["truncated"]
    assert "provider_internal" not in result["forecast"][0]
    assert call_action.call_args.kwargs["return_response"]


def test_weather_tool_discovers_the_only_entity_when_model_guesses_wrong_id(
    make_context,
):
    weather_state = {
        "entity_id": "weather.local_station",
        "state": "cloudy",
        "attributes": {"temperature": 8, "temperature_unit": "°C"},
    }
    action_response = {
        "service_response": {
            "weather.local_station": {"forecast": []},
        },
    }
    with (
        patch.object(ha_client, "get_state", return_value=None),
        patch.object(ha_client, "get_states", return_value=[weather_state]),
        patch.object(ha_client, "call_service", return_value=action_response) as call_action,
    ):
        result = invoke_tool(
            "get_weather",
            {"entity_id": "weather.home"},
            make_context(),
        )

    assert result["entity_id"] == "weather.local_station"
    assert result["condition"] == "cloudy"
    assert call_action.call_args.args[2] == "get_forecasts"


def test_weather_tool_lists_choices_if_multiple_entities_exist(
    make_context,
):
    states = [
        {"entity_id": "weather.local", "attributes": {"friendly_name": "Місцева"}},
        {"entity_id": "weather.remote", "attributes": {"friendly_name": "Віддалена"}},
    ]
    with (
        patch.object(ha_client, "get_state", return_value=None),
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(ha_client, "call_service") as call_action,
    ):
        result = invoke_tool(
            "get_weather",
            {"entity_id": "weather.home"},
            make_context(),
        )

    assert result["error_code"] == "weather_entity_ambiguous"
    assert [item["entity_id"] for item in result["entities"]] == [
        "weather.local",
        "weather.remote",
    ]
    call_action.assert_not_called()
