import json
import re
import ssl
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from ha_agent import __main__ as cli
from ha_agent import agent, ha_client, telegram_bot
from ha_agent.__main__ import cli_confirm
from ha_agent.agent import (
    _serialize_tool_output,
    deliver_attachment,
    run_agent,
    trim_history,
)
from ha_agent.config import DEFAULT_OLLAMA_CA_CERT, Settings
from ha_agent.telegram_bot import TelegramBot, _format_exception_for_log
from ha_agent.tools import (
    Attachment,
    REGISTRY,
    ToolContext,
    history as history_tools,
    invoke_tool,
    ollama_tools,
)


def make_context(confirmation_callback=None):
    return ToolContext(
        settings=Settings(ha_url="http://ha", ha_token="test-token"),
        confirmation_callback=confirmation_callback,
    )


def test_ca_certificate_path_defaults_to_configured_file(monkeypatch):
    monkeypatch.delenv("OLLAMA_CA_CERT", raising=False)
    assert Settings.from_env().ollama_ca_cert == DEFAULT_OLLAMA_CA_CERT

    monkeypatch.setenv("OLLAMA_CA_CERT", r"D:\custom\ca.pem")
    assert Settings.from_env().ollama_ca_cert == r"D:\custom\ca.pem"


def test_schemas_and_implementations_are_registered_together():
    names = {tool["function"]["name"] for tool in ollama_tools()}
    assert names == set(REGISTRY)
    assert Settings().max_tool_output_chars == 3500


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


def test_build_client_uses_an_ssl_context_for_verification():
    with patch.object(agent.ollama, "Client", return_value="client") as client:
        result = agent.build_client(
            Settings(ollama_host="https://ollama.example")
        )

    assert result == "client"
    assert isinstance(client.call_args.kwargs["verify"], ssl.SSLContext)


def test_oversized_entity_output_is_trimmed_to_valid_json():
    output = {
        "entities": [
            {"entity_id": f"sensor.item_{index}", "name": "x" * 1000}
            for index in range(20)
        ],
        "truncated": False,
        "total_matching": 20,
    }

    serialized = _serialize_tool_output(output, 6000)
    compact = json.loads(serialized)

    assert len(serialized) <= 6000
    assert compact["truncated"]
    assert compact["returned"] == len(compact["entities"])
    assert compact["returned"] < output["total_matching"]


def test_oversized_forecast_output_is_trimmed_to_valid_json():
    output = {
        "forecast": [
            {
                "datetime": f"2026-11-25T{index:02d}:00:00+02:00",
                "condition": "partlycloudy",
                "temperature": 18.25,
                "templow": 14.75,
                "apparent_temperature": 17.5,
                "precipitation": 0.0,
                "precipitation_probability": 10,
                "wind_speed": 5.2,
                "humidity": 54,
            }
            for index in range(24)
        ],
        "truncated": False,
    }

    serialized = _serialize_tool_output(output, 3500)
    compact = json.loads(serialized)

    assert len(serialized) <= 3500
    assert compact["truncated"]
    assert compact["forecast_returned"] == len(compact["forecast"])
    assert compact["forecast_returned"] < 24


def test_attachment_dispatch_is_interface_agnostic():
    attachment = Attachment(
        filename="chart.svg",
        media_type="image/svg+xml",
        content=b"<svg/>",
        caption="chart",
    )
    output = {"ok": True, "_attachment": attachment}
    delivered = []

    result = deliver_attachment(output, delivered.append)

    assert delivered == [attachment]
    assert result == {"ok": True}


def test_history_trimming_keeps_most_recent_complete_turns():
    history = [{"role": "system", "content": "system"}]
    for index in range(24):
        history.extend([
            {"role": "user", "content": f"request {index}"},
            {"role": "assistant", "content": "answer"},
        ])

    trim_history(history, 20)

    assert len(history) == 41
    assert history[1] == {"role": "user", "content": "request 4"}
    assert history[-2] == {"role": "user", "content": "request 23"}
    assert all(
        history[index]["role"] == expected_role
        for index, expected_role in enumerate(
            ["system"] + ["user", "assistant"] * 20
        )
    )


def test_history_trimming_can_keep_zero_turns():
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "request"},
        {"role": "assistant", "content": "answer"},
    ]

    trim_history(history, 0)

    assert history == [{"role": "system", "content": "system"}]


def test_service_data_cannot_override_target_entity():
    with patch.object(ha_client, "get_state") as get, patch.object(
        ha_client.requests, "post"
    ) as post:
        result = invoke_tool(
            "call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.room",
                "data": {"entity_id": "light.all"},
            },
            make_context(),
        )

    assert "error" in result
    get.assert_not_called()
    post.assert_not_called()


def test_temperature_and_domain_validation():
    context = make_context(confirmation_callback=lambda *_: True)
    wrong_domain = invoke_tool(
        "call_service",
        {
            "domain": "switch",
            "service": "set_temperature",
            "entity_id": "switch.heater",
            "data": {"temperature": 20},
        },
        context,
    )
    too_hot = invoke_tool(
        "call_service",
        {
            "domain": "climate",
            "service": "set_temperature",
            "entity_id": "climate.room",
            "data": {"temperature": 99},
        },
        context,
    )
    mismatched_entity = invoke_tool(
        "call_service",
        {
            "domain": "light",
            "service": "turn_on",
            "entity_id": "switch.room",
        },
        context,
    )

    assert "error" in wrong_domain
    assert "error" in too_hot
    assert "error" in mismatched_entity


def test_negative_brightness_is_rejected():
    with patch.object(ha_client, "get_state") as get, patch.object(
        ha_client.requests, "post"
    ) as post:
        result = invoke_tool(
            "call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.room",
                "data": {"brightness_pct": -5},
            },
            make_context(),
        )

    assert "error" in result
    get.assert_not_called()
    post.assert_not_called()


def test_set_temperature_requires_temperature_data():
    with patch.object(ha_client, "get_state") as get, patch.object(
        ha_client, "call_service"
    ) as service:
        result = invoke_tool(
            "call_service",
            {
                "domain": "climate",
                "service": "set_temperature",
                "entity_id": "climate.room",
            },
            make_context(confirmation_callback=lambda *_: True),
        )

    assert "temperature" in result["error"]
    get.assert_not_called()
    service.assert_not_called()


def test_service_call_rejects_a_missing_entity_before_calling_service():
    with patch.object(ha_client, "get_state", return_value=None), patch.object(
        ha_client, "call_service"
    ) as service:
        result = invoke_tool(
            "call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.nonexistent",
            },
            make_context(),
        )

    assert result["ok"] is False
    assert "не знайдена" in result["error"]
    service.assert_not_called()


def test_missing_climate_entity_returns_real_thermostat_ids():
    available_climates = [
        {
            "entity_id": "climate.living_room",
            "attributes": {"friendly_name": "Термостат у вітальні"},
        },
        {
            "entity_id": "climate.bathroom",
            "attributes": {"friendly_name": "Термостат у ванній"},
        },
    ]
    with patch.object(
        ha_client, "get_state", return_value=None
    ), patch.object(
        ha_client, "get_states", return_value=available_climates
    ), patch.object(ha_client, "call_service") as service:
        result = invoke_tool(
            "call_service",
            {
                "domain": "climate",
                "service": "set_temperature",
                "entity_id": "climate.heatpump_living_room",
                "data": {"temperature": 15},
            },
            make_context(confirmation_callback=lambda *_: True),
        )

    assert result["ok"] is False
    assert result["error_code"] == "entity_not_found"
    assert [item["entity_id"] for item in result["entities"]] == [
        "climate.living_room",
        "climate.bathroom",
    ]
    service.assert_not_called()


def test_missing_confirmation_callback_denies_without_reading_stdin():
    state = {"attributes": {"friendly_name": "Обігрівач"}}
    with patch("builtins.input") as read_input, patch.object(
        ha_client, "get_state", return_value=state
    ), patch.object(ha_client, "call_service") as service:
        result = invoke_tool(
            "call_service",
            {
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.heater",
            },
            make_context(),
        )

    assert result == {"error": "користувач не підтвердив дію"}
    read_input.assert_not_called()
    service.assert_not_called()


@pytest.mark.parametrize(
    "answer,expected",
    [("y", True), ("n", False), ("", False)],
)
def test_cli_confirmation_callback_interprets_input(monkeypatch, answer, expected):
    def fake_input(prompt):
        assert "підтвердження" in prompt
        return answer

    monkeypatch.setattr("builtins.input", fake_input)

    assert cli_confirm(
        "switch",
        "turn_on",
        "switch.heater",
        {},
        "Обігрівач",
    ) is expected


@pytest.mark.parametrize("response", [[], [{"entity_id": "light.other", "state": "on"}]])
def test_service_call_reports_unconfirmed_state(response):
    state = {
        "state": "off",
        "attributes": {"friendly_name": "Світло у вітальні"},
    }
    with patch.object(
        ha_client, "get_state", return_value=state
    ), patch.object(
        ha_client, "call_service", return_value=response
    ):
        result = invoke_tool(
            "call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.living_room",
            },
            make_context(),
        )

    assert result == {
        "ok": True,
        "entity_id": "light.living_room",
        "name": "Світло у вітальні",
        "previous_state": "off",
        "new_state": None,
        "changed": None,
    }


def test_unavailable_entity_is_rejected_before_confirmation():
    state = {
        "state": "unavailable",
        "attributes": {"friendly_name": "Обігрівач"},
    }
    confirmations = []

    def confirm(*arguments):
        confirmations.append(arguments)
        return True

    with patch.object(
        ha_client, "get_state", return_value=state
    ), patch.object(
        ha_client, "call_service"
    ) as service:
        result = invoke_tool(
            "call_service",
            {
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.heater",
            },
            make_context(confirm),
        )

    assert result == {
        "ok": False,
        "error": "Обігрівач зараз недоступний.",
    }
    assert confirmations == []
    service.assert_not_called()


def test_confirmation_receives_friendly_name_and_changed_count():
    state = {
        "state": "off",
        "attributes": {"friendly_name": "Обігрівач у спальні"},
    }
    confirmed_actions = []

    def confirm(*arguments):
        confirmed_actions.append(arguments)
        return True

    with patch.object(
        ha_client, "get_state", return_value=state
    ), patch.object(
        ha_client,
        "call_service",
        return_value=[{"entity_id": "switch.heater", "state": "on"}],
    ):
        result = invoke_tool(
            "call_service",
            {
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.heater",
            },
            make_context(confirm),
        )

    assert result == {
        "ok": True,
        "entity_id": "switch.heater",
        "name": "Обігрівач у спальні",
        "previous_state": "off",
        "new_state": "on",
        "changed": True,
    }
    assert confirmed_actions == [
        (
            "switch",
            "turn_on",
            "switch.heater",
            {},
            "Обігрівач у спальні",
        )
    ]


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
def test_tool_schema_validation_rejects_invalid_values(tool_name, arguments):
    with patch.object(ha_client, "get_state") as get, patch.object(
        ha_client, "get_states"
    ) as get_states:
        result = invoke_tool(tool_name, arguments, make_context())

    assert result["error_code"] == "invalid_tool_arguments"
    assert "Некоректні аргументи інструмента" in result["error"]
    get.assert_not_called()
    get_states.assert_not_called()


def test_tool_schema_validation_explains_missing_and_extra_arguments():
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


def test_path_components_are_rejected_before_home_assistant_request():
    with patch.object(ha_client, "get_state") as get:
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room/../../config"},
            make_context(),
        )

    assert result["error_code"] == "invalid_tool_arguments"
    get.assert_not_called()


@pytest.mark.parametrize(
    "exception_type",
    [ha_client.requests.ConnectionError, ha_client.requests.Timeout],
)
def test_home_assistant_connection_errors_are_reported_to_the_model(
    exception_type,
):
    with patch.object(
        ha_client.requests,
        "get",
        side_effect=exception_type("unreachable"),
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == "home_assistant_unavailable"
    assert "Home Assistant" in result["error"]


def test_health_check_reports_current_home_assistant_connection():
    response = ha_client.requests.Response()
    response.status_code = 200
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ) as get:
        result = invoke_tool(
            "check_ha_connection",
            {},
            make_context(),
        )

    assert result == {"connected": True}
    get.assert_called_once_with(
        "http://ha/api/",
        headers={"Authorization": "Bearer test-token"},
        timeout=10,
    )


def test_entity_search_matches_room_names_with_spaces_and_underscores():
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


def test_entity_search_returns_full_domain_when_search_has_no_match():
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


def test_camera_search_miss_returns_available_cameras():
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


def test_temperature_listing_filters_sensor_and_climate_entities():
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


def test_temperature_listing_falls_back_to_all_entities_on_search_miss():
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


def test_temperature_chart_extends_to_end_and_rounds_caption_values():
    end = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return end if tz is not None else end.replace(tzinfo=None)

    current_state = {
        "state": "21.26",
        "attributes": {
            "friendly_name": "Вітальня",
            "unit_of_measurement": "C",
        },
    }
    history = [[
        {
            "state": "20.04",
            "last_changed": (end - timedelta(hours=3)).isoformat(),
            "attributes": {},
        },
        {
            "state": "21.26",
            "last_changed": (end - timedelta(hours=1)).isoformat(),
            "attributes": {},
        },
    ]]

    with patch.object(history_tools, "datetime", FrozenDateTime), patch.object(
        ha_client, "get_state", return_value=current_state
    ), patch.object(
        ha_client, "get_history", return_value=history
    ):
        result = invoke_tool(
            "plot_temperature_history",
            {"entity_id": "sensor.living_room", "hours": 4},
            make_context(),
        )

    svg = result["_attachment"].content.decode("utf-8")
    polyline = re.search(r'<polyline points="([^"]+)"', svg)

    assert result["points"] == 2
    assert result["minimum"] == 20.04
    assert result["maximum"] == 21.26
    assert result["_attachment"].caption == (
        "Графік температури: 2 точок, 20.0–21.3 C."
    )
    assert polyline is not None
    assert polyline.group(1).split()[-1].startswith("872.0,")


def test_agent_returns_model_response_after_home_assistant_disconnect():
    function = SimpleNamespace(
        name="get_state",
        arguments={"entity_id": "sensor.room"},
    )
    tool_call = SimpleNamespace(function=function)
    responses = [
        SimpleNamespace(
            message=SimpleNamespace(
                role="assistant", content="", tool_calls=[tool_call]
            )
        ),
        SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content="Зараз немає зв'язку з Home Assistant.",
                tool_calls=[],
            )
        ),
    ]
    tool_result = {}
    history = []

    class FakeClient:
        def chat(self, **kwargs):
            if len(responses) == 1:
                tool_result["message"] = kwargs["messages"][-1]
            return responses.pop(0)

    with patch.object(
        ha_client.requests,
        "get",
        side_effect=ha_client.requests.ConnectionError("unreachable"),
    ):
        answer = run_agent(
            "Яка температура?",
            history,
            FakeClient(),
            Settings(ha_url="http://ha", ha_token="test-token"),
        )

    assert answer == "Зараз немає зв'язку з Home Assistant."
    assert json.loads(tool_result["message"]["content"])["error_code"] == (
        "home_assistant_unavailable"
    )
    assert [message["role"] for message in history] == [
        "system",
        "user",
        "assistant",
    ]
    assert all(isinstance(message, dict) for message in history)


def test_agent_checks_climate_entities_before_setting_temperature():
    def make_call(entity_id):
        return SimpleNamespace(
            function=SimpleNamespace(
                name="call_service",
                arguments={
                    "domain": "climate",
                    "service": "set_temperature",
                    "entity_id": entity_id,
                    "data": {"temperature": 18},
                },
            )
        )

    responses = [
        SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content="",
                tool_calls=[make_call("climate.bathroom")],
            )
        ),
        SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content="",
                tool_calls=[make_call("climate.tdeg_vanna")],
            )
        ),
        SimpleNamespace(
            message=SimpleNamespace(
                role="assistant",
                content="Температуру у ванній встановлено на 18 °C.",
                tool_calls=[],
            )
        ),
    ]

    class FakeClient:
        def __init__(self):
            self.messages = []

        def chat(self, **kwargs):
            self.messages.append(list(kwargs["messages"]))
            return responses.pop(0)

    client = FakeClient()
    climate_state = {
        "entity_id": "climate.tdeg_vanna",
        "state": "heat",
        "attributes": {"friendly_name": "Термостат ванної"},
    }
    history = []
    with patch.object(
        ha_client,
        "get_states",
        return_value=[climate_state],
    ) as get_states, patch.object(
        ha_client,
        "get_state",
        return_value=climate_state,
    ) as get_state, patch.object(
        ha_client,
        "call_service",
        return_value=[{"entity_id": "climate.tdeg_vanna", "state": "heat"}],
    ) as call_service:
        answer = run_agent(
            "Встанови у ванній 18 градусів.",
            history,
            client,
            Settings(ha_url="http://ha", ha_token="test-token"),
            confirmation_callback=lambda *_: True,
        )

    assert answer == "Температуру у ванній встановлено на 18 °C."
    get_states.assert_called_once()
    get_state.assert_called_once_with(
        Settings(ha_url="http://ha", ha_token="test-token"),
        "climate.tdeg_vanna",
    )
    call_service.assert_called_once_with(
        Settings(ha_url="http://ha", ha_token="test-token"),
        "climate",
        "set_temperature",
        {"temperature": 18, "entity_id": "climate.tdeg_vanna"},
    )
    assert "climate_entities_required" in client.messages[1][-1]["content"]


def test_agent_timeout_does_not_store_orphaned_user_messages():
    class FailedClient:
        def __init__(self):
            self.users = []

        def chat(self, **kwargs):
            self.users.append(kwargs["messages"][-1]["content"])
            raise TimeoutError("Ollama timeout")

    client = FailedClient()
    history = []
    for text in ("first request", "second request"):
        with pytest.raises(TimeoutError, match="Ollama timeout"):
            run_agent(text, history, client, Settings())

    assert [message["role"] for message in history] == ["system"]
    assert client.users == ["first request", "second request"]


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("timeout"), ConnectionError()])
def test_cli_continues_after_connection_failure(monkeypatch, capsys, failure):
    settings = Settings(ollama_host="http://local", ollama_key="test", ha_token="test")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    prompts = iter(["перший запит", "другий запит", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(prompts))
    with patch.object(cli, "build_client") as build:
        chat = build.return_value.chat
        chat.side_effect = [
            failure,
            SimpleNamespace(message=SimpleNamespace(content="Друга відповідь", tool_calls=[])),
        ]
        cli.main()

    output = capsys.readouterr().out
    assert "Збій зв’язку з Ollama" in output
    assert "Друга відповідь" in output
    assert [call.kwargs["messages"][1]["content"] for call in chat.call_args_list] == [
        "перший запит", "другий запит",
    ]


@pytest.mark.parametrize("command", ["/start", "/reset"])
def test_telegram_continues_after_command_reply_fails(command):
    settings = Settings(telegram_bot_token="token", telegram_allowed_user_ids="42")
    sender = {"chat": {"type": "private", "id": 42}, "from": {"id": 42}}
    with patch.object(telegram_bot, "TelegramBot", autospec=True) as bot_class, patch.object(
        telegram_bot, "run_agent", return_value="Друга відповідь"
    ):
        bot = bot_class.return_value
        bot.allowed_user_ids = {42}
        bot.next_update.side_effect = [
            {"message": {**sender, "text": command}},
            {"message": {**sender, "text": "другий запит"}},
            KeyboardInterrupt(),
        ]
        bot.send_message.side_effect = [RuntimeError("send failed"), None, None]
        with pytest.raises(KeyboardInterrupt):
            telegram_bot.run_telegram_bot(settings, object())
        bot.send_message.assert_called_with(42, "Друга відповідь")


def test_agent_uses_qwen3_sampling_without_thinking():
    class FakeClient:
        def chat(self, **kwargs):
            self.arguments = kwargs
            return SimpleNamespace(
                message=SimpleNamespace(
                    role="assistant",
                    content="Привіт.",
                    tool_calls=[],
                )
            )

    client = FakeClient()
    answer = run_agent(
        "Привіт",
        [],
        client,
        Settings(),
    )

    assert answer == "Привіт."
    assert client.arguments["options"] == {
        "temperature": 0.6,
        "num_ctx": 8192,
    }
    assert client.arguments["think"] is False


def test_home_assistant_gateway_errors_are_reported_as_unavailable():
    response = ha_client.requests.Response()
    response.status_code = 503
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == "home_assistant_unavailable"


@pytest.mark.parametrize(
    "status_code,error_code",
    [
        (401, "home_assistant_auth_failed"),
        (400, "home_assistant_bad_request"),
        (500, "home_assistant_server_error"),
    ],
)
def test_home_assistant_http_errors_are_structured_without_internal_url(
    status_code,
    error_code,
):
    response = ha_client.requests.Response()
    response.status_code = status_code
    response.url = "http://ha.internal/api/states/sensor.room"
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == error_code
    assert "http://" not in result["error"]


def test_weather_tool_returns_current_conditions_and_capped_forecast():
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

    with patch.object(
        ha_client, "get_state", return_value=current_state
    ), patch.object(
        ha_client, "call_service", return_value=action_response
    ) as call_action:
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


def test_weather_tool_discovers_the_only_entity_when_model_guesses_wrong_id():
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
    with patch.object(
        ha_client, "get_state", return_value=None
    ), patch.object(
        ha_client, "get_states", return_value=[weather_state]
    ), patch.object(
        ha_client, "call_service", return_value=action_response
    ) as call_action:
        result = invoke_tool(
            "get_weather",
            {"entity_id": "weather.home"},
            make_context(),
        )

    assert result["entity_id"] == "weather.local_station"
    assert result["condition"] == "cloudy"
    assert call_action.call_args.args[2] == "get_forecasts"


def test_weather_tool_lists_choices_if_multiple_entities_exist():
    states = [
        {"entity_id": "weather.local", "attributes": {"friendly_name": "Місцева"}},
        {"entity_id": "weather.remote", "attributes": {"friendly_name": "Віддалена"}},
    ]
    with patch.object(
        ha_client, "get_state", return_value=None
    ), patch.object(
        ha_client, "get_states", return_value=states
    ), patch.object(ha_client, "call_service") as call_action:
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


def test_old_confirmation_button_cannot_confirm_new_action():
    bot = TelegramBot("test-token", {42})
    button_payload = {}
    api_calls = []
    sent_messages = []

    def send_message(chat_id, text, reply_markup=None):
        assert chat_id == 10
        assert text
        sent_messages.append(text)
        if reply_markup:
            button_payload["yes"] = reply_markup["inline_keyboard"][0][0][
                "callback_data"
            ]
        return {"message_id": 77}

    updates = [
        {
            "update_id": 1,
            "callback_query": {
                "id": "stale",
                "from": {"id": 42},
                "message": {"chat": {"id": 10}, "message_id": 77},
                "data": "confirm:yes:old-token",
            },
        },
        {
            "update_id": 2,
            "callback_query": {
                "id": "current",
                "from": {"id": 42},
                "message": {"chat": {"id": 10}, "message_id": 77},
                "data": None,
            },
        },
        {"update_id": 3, "message": {"text": "queued"}},
    ]
    fetch_count = 0

    def fetch_updates(timeout=25):
        nonlocal fetch_count
        assert timeout > 0
        fetch_count += 1
        if fetch_count == 1:
            return updates[:1]
        updates[1]["callback_query"]["data"] = button_payload["yes"]
        return updates[1:]

    bot.send_message = send_message
    bot._fetch_updates = fetch_updates

    def api_call(method, payload=None, **kwargs):
        assert not kwargs
        api_calls.append((method, payload))
        return True

    bot._api_call = api_call

    confirmed = bot.confirm_action(
        10,
        42,
        "climate",
        "set_temperature",
        "climate.room",
        {"temperature": 20},
        "Обігрівач у спальні",
    )

    assert confirmed
    assert "Обігрівач у спальні (climate.room)" in sent_messages[0]
    answered_ids = [
        payload["callback_query_id"]
        for method, payload in api_calls
        if method == "answerCallbackQuery"
    ]
    assert answered_ids == ["current"]
    assert any(method == "editMessageReplyMarkup" for method, _ in api_calls)
    assert bot.pending_updates[-1]["message"]["text"] == "queued"


def test_exception_log_includes_traceback_without_credentials():
    settings = Settings(
        telegram_bot_token="telegram-secret",
        ollama_key="ollama-secret",
        ha_token="ha-secret",
    )
    try:
        raise RuntimeError("failed telegram-secret ollama-secret ha-secret")
    except RuntimeError as exc:
        details = _format_exception_for_log(exc, settings)

    assert "RuntimeError" in details
    assert "[REDACTED]" in details
    assert "telegram-secret" not in details
    assert "ollama-secret" not in details
    assert "ha-secret" not in details
