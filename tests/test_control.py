from unittest.mock import patch

import pytest

from ha_agent import ha_client
from ha_agent.tools import (
    invoke_tool,
)


def test_service_data_cannot_override_target_entity(
    make_context,
):
    with (
        patch.object(ha_client, "get_state") as get,
        patch.object(ha_client.requests, "post") as post,
    ):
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


def test_temperature_and_domain_validation(
    make_context,
):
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


def test_negative_brightness_is_rejected(
    make_context,
):
    with (
        patch.object(ha_client, "get_state") as get,
        patch.object(ha_client.requests, "post") as post,
    ):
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


def test_set_temperature_requires_temperature_data(
    make_context,
):
    with (
        patch.object(ha_client, "get_state") as get,
        patch.object(ha_client, "call_service") as service,
    ):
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


def test_service_call_rejects_a_missing_entity_before_calling_service(
    make_context,
):
    with (
        patch.object(ha_client, "get_state", return_value=None),
        patch.object(ha_client, "call_service") as service,
    ):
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


def test_missing_climate_entity_returns_real_thermostat_ids(
    make_context,
):
    context = make_context(confirmation_callback=lambda *_: True)
    available_climates = [
        {
            "entity_id": "climate.living_room",
            "state": "heat",
            "attributes": {"friendly_name": "Термостат у вітальні"},
        },
        {
            "entity_id": "climate.bathroom",
            "state": "heat",
            "attributes": {"friendly_name": "Термостат у ванній"},
        },
    ]
    with (
        patch.object(ha_client, "get_state", return_value=None),
        patch.object(
            ha_client,
            "get_states",
            side_effect=[
                [{"entity_id": "climate.heatpump_living_room", "state": "heat", "attributes": {}}],
                available_climates,
            ],
        ),
        patch.object(ha_client, "call_service") as service,
    ):
        invoke_tool("list_entities", {"domain": "climate"}, context)
        result = invoke_tool(
            "call_service",
            {
                "domain": "climate",
                "service": "set_temperature",
                "entity_id": "climate.heatpump_living_room",
                "data": {"temperature": 15},
            },
            context,
        )

    assert result["ok"] is False
    assert result["error_code"] == "entity_not_found"
    assert [item["entity_id"] for item in result["entities"]] == [
        "climate.living_room",
        "climate.bathroom",
    ]
    service.assert_not_called()


def test_temperature_change_requires_id_from_latest_lookup(
    make_context,
):
    states = [
        {"entity_id": "climate.bathroom", "state": "heat", "attributes": {}},
        {"entity_id": "climate.kitchen", "state": "heat", "attributes": {}},
    ]
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(ha_client, "get_state") as get_state,
        patch.object(ha_client, "call_service") as service,
    ):
        context = make_context(
            confirmation_callback=lambda *_: pytest.fail("unexpected confirmation")
        )
        invoke_tool("list_entities", {"domain": "climate"}, context)
        invoke_tool("list_entities", {"domain": "climate", "search": "bathroom"}, context)
        result = invoke_tool(
            "call_service",
            {
                "domain": "climate",
                "service": "set_temperature",
                "entity_id": "climate.kitchen",
                "data": {"temperature": 18},
            },
            context,
        )

    assert result["error_code"] == "climate_entities_required"
    get_state.assert_not_called()
    service.assert_not_called()


def test_missing_confirmation_callback_denies_without_reading_stdin(
    make_context,
):
    state = {"attributes": {"friendly_name": "Обігрівач"}}
    with (
        patch("builtins.input") as read_input,
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client, "call_service") as service,
    ):
        result = invoke_tool(
            "call_service",
            {
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.heater",
            },
            make_context(),
        )

    assert result == {
        "ok": False,
        "error_code": "confirmation_denied",
        "error": "користувач не підтвердив дію",
    }
    read_input.assert_not_called()
    service.assert_not_called()


@pytest.mark.parametrize("response", [[], [{"entity_id": "light.other", "state": "on"}]])
def test_service_call_reports_unconfirmed_state(make_context, response):
    state = {
        "state": "off",
        "attributes": {"friendly_name": "Світло у вітальні"},
    }
    with (
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client, "call_service", return_value=response),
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
        "new_state": "off",
        "changed": False,
        "confirmed": False,
    }


def test_unavailable_entity_is_rejected_before_confirmation(
    make_context,
):
    state = {
        "state": "unavailable",
        "attributes": {"friendly_name": "Обігрівач"},
    }
    confirmations = []

    def confirm(*arguments):
        confirmations.append(arguments)
        return True

    with (
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client, "call_service") as service,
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
        "ok": False,
        "error_code": "entity_unavailable",
        "error": "Обігрівач зараз недоступний.",
    }
    assert confirmations == []
    service.assert_not_called()


def test_confirmation_receives_friendly_name_and_changed_count(
    make_context,
):
    state = {
        "state": "off",
        "attributes": {"friendly_name": "Обігрівач у спальні"},
    }
    confirmed_actions = []

    def confirm(*arguments):
        confirmed_actions.append(arguments)
        return True

    with (
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(
            ha_client,
            "call_service",
            return_value=[{"entity_id": "switch.heater", "state": "on"}],
        ),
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
        "confirmed": True,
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
