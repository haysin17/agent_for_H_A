from unittest.mock import patch

from ha_agent import ha_client
from ha_agent.tools import (
    invoke_tool,
)


def test_entity_search_matches_room_names_with_spaces_and_underscores(
    make_context,
):
    states = [
        {
            "entity_id": "sensor.living_room_temperature",
            "state": "21",
            "attributes": {"friendly_name": "Living Room temperature"},
        },
        {
            "entity_id": "sensor.bathroom_temperature",
            "state": "23",
            "attributes": {"friendly_name": "Bathroom temperature"},
        },
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool(
            "list_entities",
            {"domain": "sensor", "search": "living room"},
            make_context(),
        )

    assert [entity["entity_id"] for entity in result["entities"]] == [
        "sensor.living_room_temperature"
    ]


def test_entity_search_returns_full_domain_when_search_has_no_match(
    make_context,
):
    states = [
        {
            "entity_id": "climate.living_room",
            "state": "heat",
            "attributes": {"friendly_name": "Вітальня"},
        },
        {
            "entity_id": "climate.bathroom",
            "state": "off",
            "attributes": {"friendly_name": "Ванна"},
        },
        {
            "entity_id": "sensor.room_temperature",
            "state": "21",
            "attributes": {"friendly_name": "Температура"},
        },
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool(
            "list_entities",
            {"domain": "climate", "search": "гостинна"},
            make_context(),
        )

    assert result["search_matched"] is False
    assert result["total_matching"] == 0
    assert result["total_available"] == 2
    assert [entity["entity_id"] for entity in result["entities"]] == [
        "climate.living_room",
        "climate.bathroom",
    ]


def test_camera_search_miss_returns_available_cameras(
    make_context,
):
    states = [
        {
            "entity_id": "camera.front_door",
            "state": "streaming",
            "attributes": {"friendly_name": "Вхідні двері"},
        },
        {
            "entity_id": "camera.back_yard",
            "state": "idle",
            "attributes": {"friendly_name": "Задній двір"},
        },
        {
            "entity_id": "sensor.camera_count",
            "state": "2",
            "attributes": {"friendly_name": "Кількість камер"},
        },
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool(
            "list_entities",
            {"domain": "camera", "search": "камери"},
            make_context(),
        )

    assert result["search_matched"] is False
    assert result["total_available"] == 2
    assert [entity["entity_id"] for entity in result["entities"]] == [
        "camera.front_door",
        "camera.back_yard",
    ]


def test_temperature_listing_filters_sensor_and_climate_entities(
    make_context,
):
    states = [
        {
            "entity_id": "sensor.room_temp",
            "state": "21.5",
            "attributes": {
                "friendly_name": "Вітальня",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "sensor.room_humidity",
            "state": "45",
            "attributes": {
                "friendly_name": "Вологість",
                "device_class": "humidity",
                "unit_of_measurement": "%",
            },
        },
        {
            "entity_id": "sensor.legacy_temp",
            "state": "19.5",
            "attributes": {
                "friendly_name": "Стара температура",
                "unit_of_measurement": "C",
            },
        },
        {
            "entity_id": "climate.living_room",
            "state": "heat",
            "attributes": {
                "friendly_name": "Термостат вітальні",
                "current_temperature": 20.5,
                "temperature": 22,
                "target_temp_low": 19,
                "target_temp_high": 24,
                "temperature_unit": "°C",
            },
        },
        {
            "entity_id": "climate.bathroom",
            "state": "heat",
            "attributes": {
                "friendly_name": "Термостат ванної",
                "temperature": 21,
                "temperature_unit": "°C",
            },
        },
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool(
            "list_temperature_entities",
            {},
            make_context(),
        )

    assert result["total_matching"] == 4
    assert [entity["entity_id"] for entity in result["entities"]] == [
        "sensor.room_temp",
        "sensor.legacy_temp",
        "climate.living_room",
        "climate.bathroom",
    ]
    assert result["entities"][0]["current_temperature"] == "21.5"
    assert "target_temperature" not in result["entities"][0]
    assert result["entities"][1]["current_temperature"] == "19.5"
    assert result["entities"][2]["current_temperature"] == 20.5
    assert result["entities"][2]["target_temperature"] == 22
    assert result["entities"][2]["target_temperature_low"] == 19
    assert result["entities"][2]["target_temperature_high"] == 24
    assert "current_temperature" not in result["entities"][3]
    assert result["entities"][3]["target_temperature"] == 21


def test_temperature_listing_falls_back_to_all_entities_on_search_miss(
    make_context,
):
    states = [
        {
            "entity_id": "sensor.room_temp",
            "state": "21.5",
            "attributes": {
                "friendly_name": "Вітальня",
                "unit_of_measurement": "°C",
            },
        }
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool(
            "list_temperature_entities",
            {"search": "будинок"},
            make_context(),
        )

    assert result["search_matched"] is False
    assert result["total_matching"] == 0
    assert result["total_available"] == 1
    assert result["entities"][0]["entity_id"] == "sensor.room_temp"
