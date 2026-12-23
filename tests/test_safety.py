import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from ha_agent import ha_client
from ha_agent.agent import run_agent
from ha_agent.config import Settings
from ha_agent.tools import ToolContext, invoke_tool

THERMOSTAT = {"entity_id": "climate.room", "state": "heat", "attributes": {"temperature": 21}}
SET = {
    "domain": "climate",
    "service": "set_temperature",
    "entity_id": "climate.room",
    "data": {"temperature": 18},
}
TOGGLE = {"domain": "light", "service": "toggle", "entity_id": "light.room"}
LOOKUP = ("list_entities", {"domain": "climate"})
MODE = {**SET, "service": "set_hvac_mode", "data": {"hvac_mode": "auto"}}
HEATING = {**THERMOSTAT, "attributes": {"hvac_modes": ["heat", "off", "auto"]}}


def chat(*calls):
    tools = [
        SimpleNamespace(function=SimpleNamespace(name=name, arguments=args)) for name, args in calls
    ]
    return SimpleNamespace(message=SimpleNamespace(tool_calls=tools, content="done"))


def test_three_working_camera_photos_reach_chat_only():
    keys = ["camera.entrance", "camera.garden", "camera.garage"]
    states = [
        {"entity_id": key, "state": state, "attributes": {"friendly_name": key}}
        for key, state in zip(keys, ["idle", "recording", "streaming"], strict=True)
    ]
    states.append({"entity_id": "camera.d04", "state": "off", "attributes": {}})
    client = Mock()
    client.chat.side_effect = [
        chat(("list_entities", {"domain": "camera"})),
        chat(("send_camera_snapshots", {"entity_ids": keys})),
        chat(),
    ]
    delivered = []
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(
            ha_client, "get_camera_image", return_value=("image/jpeg", b"private-image")
        ) as get,
    ):
        run_agent(
            "покажи фото з трьох працюючих камер",
            [],
            client,
            Settings(),
            attachment_callback=delivered.append,
        )
    assert [c.args[1] for c in get.call_args_list] == keys
    assert len(delivered) == 3 and all(photo.protect_content for photo in delivered)
    messages = client.chat.call_args.kwargs["messages"]
    assert "private-image" not in str(messages)
    assert json.loads(messages[-2]["content"])["sent"] == keys


def test_camera_failures_and_repeated_request(make_context):
    ctx = make_context()
    ctx.user_text = "Надішли знімки камер"
    ctx.attachment_callback = Mock()
    keys = ["camera.offline", "camera.broken", "camera.good"]
    states = [
        {"entity_id": key, "state": state, "attributes": {}}
        for key, state in zip(keys, ["unavailable", "idle", "idle"], strict=True)
    ]
    with (
        patch.object(ha_client, "get_state", side_effect=states),
        patch.object(
            ha_client,
            "get_camera_image",
            side_effect=[ha_client.HomeAssistantUnavailable("offline"), ("image/jpeg", b"jpeg")],
        ) as get,
    ):
        result = invoke_tool("send_camera_snapshots", {"entity_ids": keys}, ctx)
        invoke_tool("send_camera_snapshots", {"entity_ids": keys}, ctx)
    assert result["sent"] == ["camera.good"]
    assert set(result["failed"]) == set(keys[:2])
    assert get.call_count == 2
    ctx.attachment_callback.assert_called_once()


@pytest.mark.parametrize(
    "text,key,telegram",
    [
        ("Які камери працюють?", "camera.door", True),
        ("Не надсилай фото", "camera.door", True),
        ("Фото", "light.room", True),
        ("Фото", "camera.door", False),
    ],
)
def test_camera_requires_photo_request_valid_id_and_delivery(make_context, text, key, telegram):
    ctx = make_context()
    ctx.user_text = text
    if telegram:
        ctx.attachment_callback = Mock()
    with patch.object(ha_client, "get_state") as states:
        assert "error" in invoke_tool("send_camera_snapshots", {"entity_ids": [key]}, ctx)
    states.assert_not_called()


@pytest.mark.parametrize("target,expected", [(18, True), (21, False), (None, None)])
def test_confirm_temperature_by_target_not_mode(target, expected):
    context = ToolContext(Settings(), lambda *_: True)
    after = {**THERMOSTAT, "attributes": {"temperature": target}}
    with (
        patch.object(ha_client, "get_states", return_value=[THERMOSTAT]),
        patch.object(ha_client, "get_state", side_effect=[THERMOSTAT, THERMOSTAT, after]),
        patch.object(ha_client, "call_service", return_value=[after]),
    ):
        invoke_tool(*LOOKUP, context)
        result = invoke_tool("call_service", SET, context)
    assert result["ok"]
    assert result["confirmed"] is expected
    assert result["changed"] is expected


@pytest.mark.parametrize(
    "pct,state,brightness,expected",
    [(50, "on", 128, True), (50, "on", 20, False), (50, "on", None, None), (0, "off", None, True)],
)
def test_confirm_brightness(pct, state, brightness, expected):
    before = {"state": "on", "attributes": {"brightness": 20}}
    after = {"entity_id": "light.room", "state": state, "attributes": {"brightness": brightness}}
    args = {**TOGGLE, "service": "turn_on", "data": {"brightness_pct": pct}}
    with (
        patch.object(ha_client, "get_state", side_effect=[before, after]),
        patch.object(ha_client, "call_service", return_value=[after]),
    ):
        result = invoke_tool("call_service", args, ToolContext(Settings()))
    assert result["confirmed"] is expected


@pytest.mark.parametrize(
    "mode,confirmed,changed",
    [
        ("auto", True, True),
        ("heat", False, False),
        ("off", False, True),
        ("unknown", None, None),
    ],
)
def test_hvac_mode_requires_exact_state(mode, confirmed, changed):
    ctx = ToolContext(Settings(), lambda *_: True)
    after = {**HEATING, "state": mode}
    with (
        patch.object(ha_client, "get_states", return_value=[HEATING]),
        patch.object(ha_client, "get_state", side_effect=[HEATING, HEATING, after]),
        patch.object(ha_client, "call_service", return_value=[after]) as post,
    ):
        invoke_tool(*LOOKUP, ctx)
        result = invoke_tool("call_service", MODE, ctx)
        assert invoke_tool("call_service", MODE, ctx)["error_code"] == "duplicate_write"
    post.assert_called_once_with(
        Settings(), "climate", "set_hvac_mode", {"entity_id": "climate.room", "hvac_mode": "auto"}
    )
    assert result["ok"] and result["confirmed"] is confirmed and result["changed"] is changed


@pytest.mark.parametrize(
    "args",
    [
        {**MODE, "domain": "switch", "entity_id": "switch.room"},
        {**MODE, "data": {}},
        {**MODE, "data": {"hvac_mode": "cool"}},
        {**MODE, "data": {"hvac_mode": ["auto"]}},
        {**MODE, "data": {"hvac_mode": "heat", "temperature": 20}},
        {**MODE, "data": {"hvac_mode": "off", "entity_id": "climate.other"}},
    ],
)
def test_invalid_hvac_command_rejected_before_ha(args, make_context):
    with (
        patch.object(ha_client, "get_states") as read,
        patch.object(ha_client, "call_service") as post,
    ):
        assert not invoke_tool("call_service", args, make_context())["ok"]
    read.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("changed_during_confirmation", [False, True])
def test_mode_must_be_supported_before_and_after_confirmation(changed_during_confirmation):
    confirm = Mock(return_value=True)
    ctx = ToolContext(Settings(), confirm)
    limited = {**HEATING, "attributes": {"hvac_modes": ["heat", "off"]}}
    reads = [HEATING, limited] if changed_during_confirmation else [limited]
    with (
        patch.object(ha_client, "get_states", return_value=[HEATING]),
        patch.object(ha_client, "get_state", side_effect=reads),
        patch.object(ha_client, "call_service") as post,
    ):
        invoke_tool(*LOOKUP, ctx)
        result = invoke_tool("call_service", MODE, ctx)
    assert not result["ok"]
    assert confirm.call_count == int(changed_during_confirmation)
    post.assert_not_called()


def test_preset_rejected_if_dimmer_is_no_longer_supported(make_context):
    args = {**TOGGLE, "service": "turn_on", "data": {"brightness_pct": 50}}
    state = {"state": "off", "attributes": {"supported_color_modes": ["onoff"]}}
    with (
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client, "call_service") as post,
    ):
        assert not invoke_tool("call_service", args, make_context())["ok"]
    post.assert_not_called()


def test_voice_preset_cancelled_if_capability_changes(make_context):
    args = {**TOGGLE, "service": "turn_on", "data": {"brightness_pct": 50}}
    before = {"state": "on", "attributes": {"color_mode": "brightness"}}
    after = {"state": "on", "attributes": {"color_mode": "onoff"}}
    ctx = make_context(lambda *_: True)
    ctx.confirm_all = True
    with (
        patch.object(ha_client, "get_state", side_effect=[before, after]),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        result = invoke_tool("call_service", args, ctx)
    post.assert_not_called()
    assert result["error_code"] == "state_changed"


@pytest.mark.parametrize("error", [httpx.ReadTimeout("timeout"), httpx.ConnectError("offline")])
def test_uncertain_toggle_cannot_be_replayed(error):
    context = ToolContext(Settings())
    with (
        patch.object(ha_client, "get_state", return_value={"state": "off", "attributes": {}}),
        patch.object(ha_client._http, "post", side_effect=error) as post,
    ):
        first = invoke_tool("call_service", TOGGLE, context)
        second = invoke_tool("call_service", TOGGLE, context)
    assert first["error_code"] == "execution_unknown"
    assert second["ok"] is False
    post.assert_called_once()


def test_duplicate_toggle_in_batch():
    client = Mock()
    client.chat.side_effect = [chat(("call_service", TOGGLE), ("call_service", TOGGLE)), chat()]
    with (
        patch.object(ha_client, "get_state", return_value={"state": "off", "attributes": {}}),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": "light.room", "state": "on"}]
        ) as post,
    ):
        run_agent("toggle light.room", [], client, Settings())
    post.assert_called_once()


@pytest.mark.parametrize("same_batch", [True, False])
@pytest.mark.parametrize("command", [SET, MODE])
def test_lookup_must_be_visible_before_write(same_batch, command):
    client = Mock()
    states = [{**THERMOSTAT, "entity_id": f"climate.room_{i}"} for i in range(90)] + [THERMOSTAT]
    change = ("call_service", command)
    client.chat.side_effect = (
        [chat(LOOKUP, change)] if same_batch else [chat(LOOKUP), chat(change)]
    ) + [chat()]
    confirm = Mock(return_value=True)
    with (
        patch.object(ha_client, "get_states", return_value=[THERMOSTAT] if same_batch else states),
        patch.object(ha_client, "get_state", return_value=THERMOSTAT),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        answer = run_agent(
            "set climate.room", [], client, Settings(), confirmation_callback=confirm
        )
    assert "не змінено" in answer
    confirm.assert_not_called()
    post.assert_not_called()


def test_unconfirmed_write_cannot_be_reported_as_success():
    client = Mock()
    client.chat.side_effect = [chat(LOOKUP), chat(("call_service", SET)), chat()]
    with (
        patch.object(ha_client, "get_states", return_value=[THERMOSTAT]),
        patch.object(ha_client, "get_state", return_value=THERMOSTAT),
        patch.object(ha_client, "call_service", return_value=[THERMOSTAT]),
    ):
        answer = run_agent(
            "set climate.room", [], client, Settings(), confirmation_callback=lambda *_: True
        )
    assert "не підтверджено" in answer


def test_no_exception_details_reach_model(caplog):
    client = Mock()
    client.chat.side_effect = [chat(("get_state", {"entity_id": "sensor.room"})), chat()]
    with patch.object(ha_client, "get_state", side_effect=RuntimeError("secret-value")):
        run_agent("state", [], client, Settings())
    result = client.chat.call_args.kwargs["messages"][3]["content"]
    assert json.loads(result)["error_code"] == "tool_failed"
    assert "secret-value" not in result + caplog.text


@pytest.mark.parametrize(
    "domain", ["sensor", "binary_sensor", "climate", "camera", "weather", "light", "switch"]
)
def test_only_safe_attributes_reach_model(domain):
    state = {"state": "on", "attributes": {"friendly_name": "room", "private_token": "secret"}}
    with patch.object(ha_client, "get_state", return_value=state):
        result = invoke_tool("get_state", {"entity_id": domain + ".room"}, ToolContext(Settings()))
    assert result["attributes"] == {"friendly_name": "room"}


def test_failed_latest_lookup_invalidates_previous_list():
    context = ToolContext(Settings(), lambda *_: True)
    with (
        patch.object(
            ha_client,
            "get_states",
            side_effect=[[THERMOSTAT], ha_client.HomeAssistantUnavailable("test")],
        ),
        patch.object(ha_client, "get_state") as get,
    ):
        invoke_tool(*LOOKUP, context)
        result = invoke_tool(*LOOKUP, context)
        assert result["error_code"] == "home_assistant_unavailable"
        assert context.climate_entity_ids is None
        get.assert_not_called()


@pytest.mark.parametrize("before,expected_change", [("on", False), ("off", True)])
def test_read_back_after_empty_reply(before, expected_change):
    with (
        patch.object(ha_client, "get_state", side_effect=[{"state": before}, {"state": "on"}]),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        result = invoke_tool(
            "call_service", {**TOGGLE, "service": "turn_on"}, ToolContext(Settings())
        )
    post.assert_called_once()
    assert result["confirmed"] is True
    assert result["changed"] is expected_change


def test_timeout_stops_agent_before_next_write():
    client = Mock()
    client.chat.side_effect = [chat(("call_service", TOGGLE), ("call_service", TOGGLE)), chat()]
    with (
        patch.object(ha_client, "get_state", return_value={"state": "on"}),
        patch.object(ha_client._http, "post", side_effect=httpx.ReadTimeout("timeout")) as post,
    ):
        answer = run_agent("toggle light.room", [], client, Settings())
    assert "невідомий" in answer
    post.assert_called_once()
    client.chat.assert_called_once()


@pytest.mark.parametrize("unavailable", [True, False])
def test_rejection_cannot_be_overridden_by_model(unavailable):
    client = Mock()
    client.chat.side_effect = [chat(("call_service", TOGGLE)), chat()]
    state = {"state": "unavailable" if unavailable else "on"}
    error = ha_client.HomeAssistantAPIError("home_assistant_auth_failed", "HA відхилив токен.")
    with (
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client, "call_service", side_effect=error) as post,
    ):
        answer = run_agent("toggle light.room", [], client, Settings())
    assert ("недоступний" if unavailable else "відхилив") in answer
    client.chat.assert_called_once()
    assert post.call_count == int(not unavailable)


def test_skipped_commands_are_reported():
    client = Mock()
    client.chat.side_effect = [
        chat(("call_service", TOGGLE), ("call_service", {**TOGGLE, "entity_id": "light.second"}))
    ]
    with (
        patch.object(ha_client, "get_state", return_value={"state": "on"}),
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        answer = run_agent("toggle light.room light.second", [], client, Settings())
    assert "light.room" in answer
    assert "пропущено" in answer
    post.assert_called_once()
