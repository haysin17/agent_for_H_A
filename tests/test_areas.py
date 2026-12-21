import json
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from ha_agent import ha_client
from ha_agent.telegram import menu
from ha_agent.tools import invoke_tool


def state(key, name="Лампа"):
    return {
        "entity_id": key,
        "state": "off",
        "attributes": {"friendly_name": name, "unit_of_measurement": "°C"},
    }


@pytest.fixture
def registry(monkeypatch):
    areas = [
        {"area_id": "a", "name": "Тераса", "aliases": ["Веранда", "Двір"]},
        {"area_id": "b", "name": "Підвал", "aliases": ["Льох"]},
        {"area_id": "c", "name": "Зимовий сад", "aliases": ["Зимовому саду", "Двір"]},
        {"area_id": "d", "name": "Сад"},
    ]
    devices = [{"id": "dev", "area_id": "a", "serial_number": "private"}]
    entities = [
        {"entity_id": "light.one", "device_id": "dev", "area_id": None},
        {"entity_id": "light.two", "device_id": "dev", "area_id": "b"},
        {"entity_id": "light.three", "area_id": "c"},
        {"entity_id": "light.four", "area_id": "d"},
        {"entity_id": "sensor.temp", "device_id": "dev"},
        {"entity_id": "sensor.kitchen", "area_id": "b"},
        {"entity_id": "climate.unit", "area_id": "a"},
        {"entity_id": "climate.other", "area_id": "b"},
    ]
    states = [
        state(item["entity_id"], "Кухня" if item["entity_id"] == "sensor.kitchen" else "Лампа")
        for item in entities
    ]
    monkeypatch.setattr(ha_client, "get_states", lambda _: states)
    responses = {"area": areas, "device": devices, "entity": entities}

    def connect(*args, **kwargs):
        socket = Mock()
        messages = [{"type": "auth_required"}]

        def send(data):
            command = json.loads(data)
            if command["type"] == "auth":
                assert command["access_token"] == "test-token"
                messages.append({"type": "auth_ok"})
                return
            kind = command["type"].split("/")[1].removesuffix("_registry")
            assert command["type"] == f"config/{kind}_registry/list"
            messages.append(
                {"type": "result", "id": command["id"], "success": True, "result": responses[kind]}
            )

        socket.send.side_effect = send
        socket.recv.side_effect = lambda: json.dumps(messages.pop(0))
        return socket

    with patch("websocket.create_connection", side_effect=connect) as connections:
        yield connections


@pytest.mark.parametrize(
    "tool,args",
    [
        ("list_entities", {"domain": "sensor"}),
        ("list_temperature_entities", {}),
        ("list_analytics_sensors", {}),
    ],
)
def test_registry_search_and_metadata(registry, make_context, tool, args):
    ctx = make_context()
    for query, key, room in [
        ("на терасі", "sensor.temp", "Тераса"),
        ("Веранда", "sensor.temp", "Тераса"),
        ("у підвалі", "sensor.kitchen", "Підвал"),
    ]:
        result = invoke_tool(tool, {**args, "search": query}, ctx)
        assert [(row["entity_id"], row["area"]) for row in result["entities"]] == [(key, room)]
        assert "private" not in str(result)
    registry.assert_called_once()


@pytest.mark.parametrize(
    "text,key,allowed",
    [
        ("Увімкни світло на терасі", "light.one", True),
        ("Увімкни Лампа на терасі", "light.one", True),
        ("Увімкни Лампа", "light.one", False),
        ("Увімкни світло на терасі", "light.two", False),
        ("Увімкни світло у підвалі", "light.two", True),
        ("Увімкни світло у зимовому саду", "light.three", True),
        ("Увімкни світло у зимовому саду", "light.four", False),
        ("Увімкни світло Двір", "light.one", False),
        ("Увімкни світло Двір", "light.three", False),
    ],
)
def test_area_controls_only_the_right_device(registry, make_context, text, key, allowed):
    ctx = make_context()
    ctx.user_text = text
    with (
        patch.object(ha_client, "get_state", return_value=state(key)),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": key, "state": "on"}]
        ) as post,
    ):
        result = invoke_tool(
            "call_service", {"domain": "light", "service": "turn_on", "entity_id": key}, ctx
        )
    assert post.call_count == int(allowed)
    if not allowed:
        assert result["error_code"] == "target_ambiguous"


def test_registry_cache_expires_and_is_scoped_to_ha(registry, make_context):
    settings = make_context().settings
    with patch.object(ha_client, "monotonic", return_value=0) as clock:
        first = make_context()
        areas = first.areas
        assert registry.call_args.args[0] == "ws://ha/api/websocket"
        clock.return_value = 299
        assert make_context().areas is areas
        clock.return_value = 300
        assert make_context().areas is not areas
        assert first.areas is areas
        other = replace(settings, ha_url="https://ha.example/base")
        ha_client.get_areas(other)
        assert registry.call_args.args[0] == "wss://ha.example/base/api/websocket"
        registry.side_effect = OSError("offline")
        assert not ha_client.get_areas(replace(other, ha_token="other")).by_entity
        assert registry.call_count == 4


def test_registry_recovers_after_outage(registry, make_context):
    with patch.object(ha_client, "monotonic", return_value=0) as clock:
        connect = registry.side_effect
        registry.side_effect = TimeoutError()
        assert not make_context().areas.by_entity
        registry.side_effect = connect
        clock.return_value = 29
        assert not make_context().areas.by_entity
        clock.return_value = 30
        assert make_context().areas.metadata("light.one") == {"area": "Тераса"}
        assert registry.call_count == 2


def test_registered_area_overrides_stale_entity_id_and_name(registry, make_context):
    ctx = make_context()
    result = invoke_tool("list_entities", {"domain": "sensor", "search": "кухня"}, ctx)
    assert result["search_matched"] is False
    assert result["total_matching"] == 0
    assert not ctx.areas.matches("підвалі", "light.one", "Світло підвалу")


def test_unassigned_light_with_conflicting_room_names_needs_clarification(make_context):
    ctx = make_context()
    ctx.user_text = "Увімкни світло на терасі"
    light = state("light.kitchen", "Світильник тераси")
    with (
        patch.object(ha_client, "get_states", return_value=[light]),
        patch.object(ha_client, "get_state", return_value=light),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        result = invoke_tool(
            "call_service",
            {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"},
            ctx,
        )
    post.assert_not_called()
    assert result["error_code"] == "target_ambiguous"


@pytest.mark.parametrize(
    "name,query",
    [
        ("Комора", "у коморі"),
        ("Передпокій", "в передпокої"),
        ("Санвузол", "у санвузлі"),
    ],
)
def test_area_declensions_for_generic_entity_ids(make_context, name, query):
    with (
        patch.object(
            ha_client,
            "_read_areas",
            return_value=ha_client.Areas(
                [{"area_id": "room", "name": name}],
                [],
                [{"entity_id": "light.one", "area_id": "room"}],
            ),
        ),
        patch.object(
            ha_client, "get_states", return_value=[state("light.one"), state("light.two")]
        ),
    ):
        result = invoke_tool("list_entities", {"domain": "light", "search": query}, make_context())
    assert [item["entity_id"] for item in result["entities"]] == ["light.one"]


def test_area_search_can_select_report_sensor_beyond_first_page(registry, make_context):
    ctx = make_context()
    devices = [state(f"sensor.room_{i}") for i in range(100)] + [state("sensor.temp")]
    with (
        patch.object(ha_client, "get_states", return_value=devices),
        patch.object(ha_client, "get_history", return_value=[]),
    ):
        sensors = invoke_tool("list_analytics_sensors", {"search": "на терасі"}, ctx)
        keys = [item["entity_id"] for item in sensors["entities"]]
        assert keys == ["sensor.temp"]
        report = invoke_tool("home_report", {"entity_ids": keys}, ctx)
    assert report["entities"][0]["area"] == "Тераса"


@pytest.mark.parametrize(
    "messages",
    [
        ["invalid"],
        [{"type": "auth_required"}, {"type": "auth_invalid"}],
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"id": 1, "type": "result", "success": False},
        ],
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"id": 9, "type": "result", "success": True, "result": []},
        ],
    ],
)
def test_registry_failure_uses_local_names_without_leaking_credentials(
    make_context, caplog, messages
):
    with (
        patch("websocket.create_connection") as connect,
        patch.object(
            ha_client,
            "get_states",
            return_value=[state("light.one", "Комора"), state("light.two", "Тераса")],
        ),
    ):
        ws = connect.return_value
        ws.recv.side_effect = [json.dumps(message) for message in messages]
        result = invoke_tool(
            "list_entities", {"domain": "light", "search": "у коморі"}, make_context()
        )
        assert not make_context().areas.by_entity
        connect.assert_called_once()
        ws.close.assert_called_once()
    assert [row["entity_id"] for row in result["entities"]] == ["light.one"]
    assert "test-token" not in caplog.text + str(result)


def test_explicit_id_needs_no_registry(registry, make_context):
    ctx = make_context()
    ctx.user_text = "Увімкни light.one"
    with (
        patch.object(ha_client, "get_state", return_value=state("light.one")),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": "light.one", "state": "on"}]
        ) as post,
    ):
        invoke_tool(
            "call_service", {"domain": "light", "service": "turn_on", "entity_id": "light.one"}, ctx
        )
    post.assert_called_once()
    registry.assert_not_called()


def test_area_search_keeps_last_climate_selection_and_confirmation(registry, make_context):
    confirm = Mock(return_value=True)
    ctx = make_context(confirm)
    ctx.user_text = "Встанови на терасі 22 градуси"
    for search in ["підвал", "терасі"]:
        invoke_tool("list_entities", {"domain": "climate", "search": search}, ctx)
    args = {"domain": "climate", "service": "set_temperature", "data": {"temperature": 22}}
    before = state("climate.unit")
    after = {"entity_id": "climate.unit", "state": "heat", "attributes": {"temperature": 22}}
    with (
        patch.object(ha_client, "get_state", return_value=before) as read,
        patch.object(ha_client, "call_service", return_value=[after]) as post,
    ):
        wrong = invoke_tool("call_service", {**args, "entity_id": "climate.other"}, ctx)
        assert wrong["error_code"] == "climate_entities_required"
        post.assert_not_called()
        confirm.assert_not_called()
        result = invoke_tool("call_service", {**args, "entity_id": "climate.unit"}, ctx)
    assert result["confirmed"] is True
    confirm.assert_called_once()
    post.assert_called_once()
    assert read.call_count == 2


def test_analytics_and_menu_distinguish_devices_by_area(registry, make_context):
    with patch.object(
        ha_client,
        "get_history",
        return_value=[[{"state": "21", "last_updated": "2000-01-01T00:00:00Z"}]],
    ):
        result = invoke_tool("home_report", {"entity_ids": ["sensor.temp"]}, make_context())
    (row,) = result["entities"]
    assert row["area"] == "Тераса"
    assert "Тераса" in menu._name(row)
    assert "Тераса" in menu._report_line(row)
