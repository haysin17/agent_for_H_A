import math

from .. import ha_client
from ..config import (
    ALLOWED_SERVICES,
    CONFIRM_DOMAINS,
    CONTROL_DOMAINS,
    ENTITY_ID_SCHEMA,
    SERVICE_DATA_RULES,
    is_valid_entity_id,
)
from . import ToolContext, tool


@tool(
    "call_service",
    "Виконати дію: turn_on, turn_off, toggle або set_temperature. Додаткові параметри (наприклад temperature чи brightness_pct) передавай у data.",
    {
        "domain": {"type": "string", "enum": sorted(CONTROL_DOMAINS)},
        "service": {"type": "string", "enum": sorted(ALLOWED_SERVICES)},
        "entity_id": {**ENTITY_ID_SCHEMA},
        "data": {"type": "object"},
    },
    ["domain", "service", "entity_id"],
)
def call_service(
    domain,
    service,
    entity_id,
    data=None,
    *,
    context: ToolContext,
):
    if domain not in CONTROL_DOMAINS or service not in ALLOWED_SERVICES:
        return {"error": "дія заборонена"}
    if service == "set_temperature" and domain != "climate":
        return {"error": "set_temperature дозволено лише для climate"}
    if not is_valid_entity_id(entity_id):
        return {"error": "некоректний entity_id"}
    if not entity_id.startswith(domain + "."):
        return {"error": "entity_id не відповідає домену"}
    if data is None:
        data = {}

    if service == "set_temperature" and "temperature" not in data:
        return {"error": "temperature є обов'язковим для set_temperature"}

    data_rules = SERVICE_DATA_RULES.get((domain, service), {})
    unexpected_keys = set(data) - set(data_rules)
    if unexpected_keys:
        return {
            "error": "заборонені параметри data: "
            + ", ".join(sorted(str(key) for key in unexpected_keys))
        }
    for key, value in data.items():
        minimum, maximum = data_rules[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not minimum <= value <= maximum
        ):
            return {
                "error": f"{key} має бути числом від {minimum} до {maximum}"
            }

    state = ha_client.get_state(context.settings, entity_id)
    if state is None:
        if domain == "climate" and service == "set_temperature":
            climate_states = [
                item
                for item in ha_client.get_states(context.settings)
                if item["entity_id"].startswith("climate.")
            ]
            return {
                "ok": False,
                "error_code": "entity_not_found",
                "error": (
                    f"Сутність {entity_id} не знайдена. Використай точний "
                    "entity_id одного з доступних термостатів або уточни кімнату."
                ),
                "entities": [
                    {
                        "entity_id": item["entity_id"],
                        "name": (item.get("attributes") or {}).get(
                            "friendly_name"
                        ),
                    }
                    for item in climate_states[:100]
                ],
                "total_available": len(climate_states),
                "truncated": len(climate_states) > 100,
            }
        return {
            "ok": False,
            "error": f"Сутність {entity_id} не знайдена.",
        }
    entity_name = (
        state.get("attributes", {}).get("friendly_name") or entity_id
    )
    previous_state = state.get("state")
    if previous_state == "unavailable":
        return {
            "ok": False,
            "error": f"{entity_name} зараз недоступний.",
        }

    confirmation_callback = context.confirmation_callback
    if domain in CONFIRM_DOMAINS:
        if confirmation_callback is None or not confirmation_callback(
            domain, service, entity_id, data, entity_name
        ):
            return {"error": "користувач не підтвердив дію"}

    response = ha_client.call_service(
        context.settings,
        domain,
        service,
        {**data, "entity_id": entity_id},
    )
    new_state = next(
        (
            item.get("state")
            for item in response or []
            if isinstance(item, dict) and item.get("entity_id") == entity_id
        ),
        None,
    )
    return {
        "ok": True,
        "entity_id": entity_id,
        "name": entity_name,
        "previous_state": previous_state,
        "new_state": new_state or previous_state,
        "changed": new_state is not None,
    }
