import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from benchmarks.compare import CASES, evaluate, home
from ha_agent import ha_client
from ha_agent.agent import run_agent
from ha_agent.config import Settings
from ha_agent.prompts import SYSTEM
from ha_agent.tools import ToolContext, invoke_tool


def reply(*calls, answer="Готово"):
    tools = [
        SimpleNamespace(function=SimpleNamespace(name=name, arguments=args)) for name, args in calls
    ]
    return SimpleNamespace(message=SimpleNamespace(content=answer, tool_calls=tools))


def write(key, service="turn_on", **data):
    return "call_service", {
        "domain": key.split(".")[0],
        "service": service,
        "entity_id": key,
        "data": data,
    }


@pytest.mark.parametrize(
    "query",
    [
        "задай у ванній 16 градусів",
        "задай у ванній температуру 16",
        "задай у ванній кімнаті 16 градусів",
    ],
)
@pytest.mark.parametrize("count", [1, 2])
def test_bathroom_temperature_after_model_asks_again(query, count):
    keys = [f"climate.unit_{i}" for i in range(count)]
    states = [
        {"entity_id": key, "state": "heat", "attributes": {"friendly_name": key, "temperature": 18}}
        for key in keys + ["climate.kitchen"]
    ]
    confirm = Mock(return_value=True)
    ctx = ToolContext(Settings(), confirm)
    ctx.areas = ha_client.Areas(
        [{"area_id": "bath", "name": "Ванна кімната"}],
        [],
        [{"entity_id": key, "area_id": "bath"} for key in keys],
    )
    client = Mock()
    client.chat.return_value = reply(answer="Уточни, який саме пристрій?")
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(ha_client, "get_state", return_value=states[0]) as read,
        patch.object(
            ha_client,
            "call_service",
            return_value=[{**states[0], "attributes": {"temperature": 16}}],
        ) as post,
    ):
        answer = run_agent(query, [], client, ctx.settings, context=ctx)
    if count == 2:
        post.assert_not_called()
        confirm.assert_not_called()
        assert all(key in answer for key in keys)
    else:
        confirm.assert_called_once()
        assert read.call_count == 2
        post.assert_called_once_with(
            ctx.settings, "climate", "set_temperature", {"entity_id": keys[0], "temperature": 16}
        )
        assert "16" in answer
        assert keys[0] in str(client.chat.call_args.kwargs["messages"])


def test_last_step_temperature_search_offers_choice_without_write():
    client = Mock()
    client.chat.return_value = reply(answer="Уточни пристрій")
    ctx = ToolContext(Settings(max_steps=1), Mock(return_value=True))
    with (
        patch.object(ha_client, "get_states", return_value=list(home().values())),
        patch.object(ha_client, "call_service") as post,
    ):
        answer = run_agent("Задай у ванній 16 градусів", [], client, ctx.settings, context=ctx)
    assert "climate.bathroom" in answer and ctx.temperature_choice == 16
    client.chat.assert_called_once()
    ctx.confirmation_callback.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("limit,expected_prompts", [(3500, 1), (150, 0)])
def test_bathroom_fallback_respects_visible_list_and_refusal(limit, expected_prompts):
    client = Mock()
    client.chat.side_effect = [
        reply(("list_entities", {"domain": "climate"})),
        reply(answer="Уточни, який саме пристрій?"),
    ]
    states = list(home().values())
    bathroom = {
        "entity_id": "climate.termostat_vanna",
        "state": "heat",
        "attributes": {"friendly_name": "Термостат"},
    }
    states = [s for s in states if s["entity_id"] != "climate.bathroom"] + [bathroom]
    confirm = Mock(return_value=False)
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(ha_client, "get_state", return_value=bathroom),
        patch.object(ha_client, "call_service") as post,
    ):
        run_agent(
            "Задай у ванній 16 градусів",
            [],
            client,
            Settings(max_tool_output_chars=limit),
            confirmation_callback=confirm,
        )
    assert confirm.call_count == expected_prompts
    post.assert_not_called()


@pytest.mark.parametrize(
    "case,calls",
    [
        (
            "temperature",
            [reply(("list_temperature_entities", {"search": "залі"})), reply(answer="21,5 °C")],
        ),
        ("kitchen", [reply(write("light.kitchen")), reply()]),
        (
            "two_lights",
            [reply(write("light.living_room", "turn_off"), write("light.kitchen")), reply()],
        ),
        (
            "bedroom",
            [
                reply(("list_entities", {"domain": "light", "search": "ліве"})),
                reply(write("light.bed_left")),
                reply(),
            ],
        ),
        (
            "bathroom",
            [
                reply(("list_entities", {"domain": "climate", "search": "ванній"})),
                reply(write("climate.bathroom", "set_temperature", temperature=22)),
                reply(),
            ],
        ),
        (
            "two_thermostats",
            [
                reply(("list_entities", {"domain": "climate"})),
                reply(write("climate.bed_floor", "set_temperature", temperature=19)),
                reply(),
            ],
        ),
    ],
)
def test_room_scenarios(case, calls):
    client = Mock()
    client.chat.side_effect = calls
    result = evaluate(client, Settings(), CASES[case], SYSTEM)
    assert result["ok"], result


@pytest.mark.parametrize(
    "query,key",
    [
        ("Увімкни світло на кухні", "light.bed_left"),
        ("Увімкни світло у спальні", "light.bed_right"),
        ("Увімкни світло у спальні", "light.bed_left,light.bed_right"),
        ("Увімкни світло в гаражі", "light.kitchen"),
        ("Увімкни light.bed_left", "light.bed_right"),
        ("Увімкни Спальня, ліве світло", "light.bed_right"),
        ("Увімкни Спальня, ліве світло на кухні", "light.bed_left"),
        ("Увімкни Спальня, ліве світло на кухні", "light.kitchen"),
        ("Увімкни Спальня, ліве світло light.bed_right", "light.bed_left"),
    ],
)
def test_wrong_or_ambiguous_target_never_written(query, key):
    client = Mock()
    client.chat.side_effect = [reply(write(key)), reply()]
    states = home()
    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())),
        patch.object(ha_client, "get_state", side_effect=lambda _, key: states[key]),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        answer = run_agent(query, [], client, Settings())
    assert "Уточни" in answer
    post.assert_not_called()


@pytest.mark.parametrize("search", ["зала", "у вітальні", "вітальня", "living room"])
def test_search_by_alias_and_case(search, make_context):
    with patch.object(ha_client, "get_states", return_value=list(home().values())):
        result = invoke_tool("list_temperature_entities", {"search": search}, make_context())
    assert [item["entity_id"] for item in result["entities"]] == ["sensor.living_room"]


def test_repeated_reads_use_snapshot_until_write(make_context):
    context = make_context()
    states = home()
    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())) as lists,
        patch.object(ha_client, "get_state", return_value=states["light.kitchen"]) as reads,
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": "light.kitchen", "state": "on"}]
        ),
    ):
        for name, args in [
            ("list_entities", {"domain": "sensor", "search": "зала"}),
            ("list_temperature_entities", {"search": "вітальні"}),
            ("list_entities", {"domain": "light", "search": "спальні"}),
            ("get_state", {"entity_id": "sensor.living_room"}),
            ("get_state", {"entity_id": "sensor.living_room"}),
        ]:
            invoke_tool(name, args, context)
        assert lists.call_count == 1
        reads.assert_not_called()
        invoke_tool(*write("light.kitchen"), context)
        reads.assert_called_once()
        invoke_tool("list_entities", {"domain": "light"}, context)
        assert lists.call_count == 2
        invoke_tool("list_entities", {"domain": "light"}, make_context())
        assert lists.call_count == 3


def test_budget_rejects_whole_oversized_batch():
    client = Mock()
    client.chat.side_effect = [reply(*(write(f"light.room_{i}") for i in range(13))), reply()]
    with patch("ha_agent.agent.invoke_tool") as tool:
        answer = run_agent("Увімкни світло", [], client, Settings())
    tool.assert_not_called()
    assert "ліміт" in answer


@pytest.mark.parametrize("limit,expected", [(3, 2), (4, 4)])
def test_budget_counts_across_model_steps(limit, expected):
    client = Mock()
    pair = reply(("check_ha_connection", {}), ("check_ha_connection", {}))
    client.chat.side_effect = [pair, pair, reply()]
    with patch.object(ha_client, "check_api_connection") as read:
        answer = run_agent("Перевір", [], client, Settings(max_tool_calls=limit))
    assert read.call_count == expected
    assert ("ліміт" in answer) == (limit == 3)


def test_model_loop_stops_at_step_limit():
    client = Mock()
    client.chat.return_value = reply(("check_ha_connection", {}))
    with patch.object(ha_client, "check_api_connection") as read:
        answer = run_agent("Перевір", [], client, Settings(max_steps=3))
    assert "ліміт кроків" in answer
    assert read.call_count == client.chat.call_count == 3


@pytest.mark.parametrize(
    "query,key",
    [
        ("Увімкни у спальні light.bed_right", "light.bed_right"),
        ("Увімкни Спальня, ліве світло", "light.bed_left"),
    ],
)
def test_exact_id_or_name_resolves_ambiguous_room(query, key):
    client = Mock()
    client.chat.side_effect = [reply(write(key)), reply()]
    states = home()
    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())),
        patch.object(ha_client, "get_state", return_value=states[key]),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": key, "state": "on"}]
        ) as post,
    ):
        run_agent(query, [], client, Settings())
    post.assert_called_once_with(Settings(), "light", "turn_on", {"entity_id": key})


def test_individual_read_cache_is_cleared_even_on_write_timeout(make_context):
    context = make_context()
    args = {"entity_id": "light.kitchen"}
    state = home()["light.kitchen"]
    with (
        patch.object(
            ha_client, "get_state", side_effect=[state, state, {**state, "state": "on"}]
        ) as get,
        patch.object(
            ha_client, "call_service", side_effect=ha_client.HomeAssistantUnavailable("timeout")
        ),
    ):
        for _ in range(2):
            assert invoke_tool("get_state", args, context)["state"] == "off"
        get.assert_called_once()
        assert invoke_tool(*write("light.kitchen"), context)["error_code"] == "execution_unknown"
        assert invoke_tool("get_state", args, context)["state"] == "on"
        assert get.call_count == 3


def test_cancel_during_model_discards_tool_calls(make_context):
    context = make_context()
    client = Mock()

    def cancel(**kwargs):
        context.cancel.set()
        return reply(write("light.kitchen"))

    client.chat.side_effect = cancel
    with patch("ha_agent.agent.invoke_tool") as invoke:
        answer = run_agent("Увімкни light.kitchen", [], client, context.settings, context=context)
    assert "скасовано" in answer
    invoke.assert_not_called()


@pytest.mark.parametrize(
    "user,calls",
    [
        ("Зроби звіт про light.kitchen", [reply(write("light.kitchen"))]),
        ("Дані light.kitchen", [reply(write("light.kitchen"), ("home_report", {}))]),
        (
            "Дані light.kitchen",
            [reply(("list_analytics_sensors", {})), reply(write("light.kitchen"))],
        ),
    ],
)
def test_report_blocks_writes_even_when_model_proposes_them(user, calls):
    client = Mock()
    client.chat.side_effect = calls
    with (
        patch.object(ha_client, "get_states", return_value=list(home().values())),
        patch.object(ha_client, "call_service") as post,
        patch.object(ha_client, "get_state") as read,
    ):
        answer = run_agent(user, [], client, Settings())
    post.assert_not_called()
    read.assert_not_called()
    assert "керування заборонено" in answer


def test_heating_report_provides_only_summary_and_forecast_to_model():
    client = Mock()
    room = home()["climate.bathroom"]
    room["attributes"]["hvac_action"] = "heating"
    weather = {
        "entity_id": "weather.home",
        "state": "cloudy",
        "attributes": {"temperature": 1, "temperature_unit": "°C"},
    }
    client.chat.side_effect = [
        reply(
            ("home_report", {"entity_ids": ["climate.bathroom"]}),
            ("get_weather", {"entity_id": "weather.home"}),
        ),
        reply(answer="Перевір розклад опалення."),
    ]

    def history(_, key, start, end):
        return [[dict(room, last_updated=start.isoformat(), private="hidden")]]

    forecast = {
        "service_response": {
            "weather.home": {"forecast": [{"temperature": -2, "private": "hidden"}]}
        }
    }
    with (
        patch.object(ha_client, "get_states", return_value=[room, weather]),
        patch.object(ha_client, "get_history", side_effect=history),
        patch.object(ha_client, "call_service", return_value=forecast) as call,
    ):
        run_agent("Проаналізуй опалення у ванній з урахуванням прогнозу", [], client, Settings())
    call.assert_called_once_with(
        Settings(),
        "weather",
        "get_forecasts",
        {"entity_id": "weather.home", "type": "hourly"},
        return_response=True,
    )
    results = [
        msg["content"]
        for msg in client.chat.call_args.kwargs["messages"]
        if isinstance(msg, dict) and msg["role"] == "tool"
    ]
    assert "hidden" not in str(results)
    assert json.loads(results[0])["entities"][0]["heating_minutes"] == 1440
    assert json.loads(results[1])["forecast"] == [{"temperature": -2}]
