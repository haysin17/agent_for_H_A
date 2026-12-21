import json
import ssl
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from ha_agent import agent, ha_client
from ha_agent.agent import (
    _serialize_tool_output,
    deliver_attachment,
    run_agent,
    trim_history,
)
from ha_agent.config import Settings
from ha_agent.tools import (
    Attachment,
)


def test_build_client_uses_an_ssl_context_for_verification():
    with patch.object(agent.ollama, "Client", return_value="client") as client:
        result = agent.build_client(Settings(ollama_host="https://ollama.example"))

    assert result == "client"
    assert isinstance(client.call_args.kwargs["verify"], ssl.SSLContext)
    timeout = client.call_args.kwargs["timeout"]
    assert timeout.connect == 5
    assert timeout.read == 120


def test_oversized_entity_output_is_trimmed_to_valid_json():
    output = {
        "entities": [
            {"entity_id": f"sensor.item_{index}", "name": "x" * 1000} for index in range(20)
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
        history.extend(
            [
                {"role": "user", "content": f"request {index}"},
                {"role": "assistant", "content": "answer"},
            ]
        )

    trim_history(history, 20)

    assert len(history) == 41
    assert history[1] == {"role": "user", "content": "request 4"}
    assert history[-2] == {"role": "user", "content": "request 23"}
    assert all(
        history[index]["role"] == expected_role
        for index, expected_role in enumerate(["system"] + ["user", "assistant"] * 20)
    )


def test_history_trimming_can_keep_zero_turns():
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "request"},
        {"role": "assistant", "content": "answer"},
    ]

    trim_history(history, 0)

    assert history == [{"role": "system", "content": "system"}]


def test_agent_returns_model_response_after_home_assistant_disconnect():
    function = SimpleNamespace(
        name="get_state",
        arguments={"entity_id": "sensor.room"},
    )
    tool_call = SimpleNamespace(function=function)
    responses = [
        SimpleNamespace(
            message=SimpleNamespace(role="assistant", content="", tool_calls=[tool_call])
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
        ha_client._http,
        "get",
        side_effect=httpx.ConnectError("unreachable"),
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
    with (
        patch.object(
            ha_client,
            "get_states",
            return_value=[climate_state],
        ) as get_states,
        patch.object(
            ha_client,
            "get_state",
            return_value=climate_state,
        ) as get_state,
        patch.object(
            ha_client,
            "call_service",
            return_value=[
                {
                    "entity_id": "climate.tdeg_vanna",
                    "state": "heat",
                    "attributes": {"temperature": 18},
                }
            ],
        ) as call_service,
    ):
        answer = run_agent(
            "Встанови у ванній 18 градусів.",
            history,
            client,
            Settings(ha_url="http://ha", ha_token="test-token"),
            confirmation_callback=lambda *_: True,
        )

    assert answer == "Температуру у ванній встановлено на 18 °C."
    get_states.assert_called_once()
    assert get_state.call_count == 2
    get_state.assert_called_with(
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
