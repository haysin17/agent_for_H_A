from .. import ha_client
from ..config import ENTITY_ID_SCHEMA, HVAC_MODES, READ_DOMAINS, is_valid_entity_id
from .registry import ToolContext, tool

SAFE_ATTRIBUTES = {
    "sensor": {"unit_of_measurement", "state_class"},
    "binary_sensor": set(),
    "climate": {
        "current_temperature",
        "temperature",
        "target_temp_low",
        "target_temp_high",
        "temperature_unit",
        "hvac_action",
        "hvac_modes",
        "target_temp_step",
        "min_temp",
        "max_temp",
    },
    "light": {
        "brightness",
        "color_mode",
        "supported_color_modes",
        "color_temp_kelvin",
        "rgb_color",
    },
    "switch": set(),
    "camera": {"supported_features"},
    "weather": {
        "temperature",
        "temperature_unit",
        "humidity",
        "pressure",
        "pressure_unit",
        "wind_speed",
        "wind_speed_unit",
    },
}


def supports_brightness(attrs: dict) -> bool:
    modes = attrs.get("supported_color_modes")
    if modes is None:
        if attrs.get("color_mode") is None:
            return type(attrs.get("brightness")) is int and 0 <= attrs["brightness"] <= 255
        modes = [attrs["color_mode"]]
    return isinstance(modes, list) and any(
        mode in ("brightness", "color_temp", "hs", "xy", "rgb", "rgbw", "rgbww", "white")
        for mode in modes
    )


def supported_hvac_modes(attrs: dict) -> list[str]:
    modes = attrs.get("hvac_modes")
    return [mode for mode in HVAC_MODES if mode in modes] if isinstance(modes, list) else []


def is_temperature_state(state: dict) -> bool:
    attributes = state.get("attributes") or {}
    return attributes.get("device_class") == "temperature" or attributes.get(
        "unit_of_measurement"
    ) in {"°C", "°F", "K", "C", "F"}


@tool(
    "check_ha_connection",
    "Перевірити поточне з'єднання з Home Assistant.",
    {},
)
def check_ha_connection(*, context: ToolContext) -> dict:
    ha_client.check_api_connection(context.settings)
    return {"connected": True}


@tool(
    "list_entities",
    "Список до 100 сутностей домену зі станом. Пошук за кімнатою, entity_id або назвою. Якщо збігів немає, повертається повний список домену з search_matched=false. Відповідь містить truncated, якщо є ще результати.",
    {
        "domain": {"type": "string", "enum": sorted(READ_DOMAINS)},
        "search": {"type": "string", "maxLength": 100},
    },
    ["domain"],
)
def list_entities(domain: str, search: str | None = None, *, context: ToolContext) -> dict:
    if domain not in READ_DOMAINS:
        return {"error": f"домен {domain} заборонено"}
    if domain == "climate":
        if context.climate_entity_ids is not None:
            context.clear_states()
        context.climate_entity_ids = None
    all_states = [
        state for state in context.states() if state["entity_id"].startswith(domain + ".")
    ]
    states = all_states
    metadata = {}
    if search:
        states = [
            state
            for state in all_states
            if context.areas.matches(
                search, state["entity_id"], str(state["attributes"].get("friendly_name") or "")
            )
        ]
        if not states:
            metadata = {"total_available": len(all_states), "search_matched": False}

    visible_states = states or all_states
    entities = [
        {
            "entity_id": state["entity_id"],
            "state": state["state"],
            "name": state["attributes"].get("friendly_name"),
            **context.areas.metadata(state["entity_id"]),
        }
        for state in visible_states[:100]
    ]
    if domain == "climate":
        context.climate_entity_ids = frozenset(item["entity_id"] for item in entities)
    return {
        "entities": entities,
        "truncated": len(visible_states) > 100,
        "total_matching": len(states),
        **metadata,
    }


@tool(
    "list_temperature_entities",
    "Повернути фактичну current_temperature для сенсорів і climate-сутностей, "
    "а для climate також задану target_temperature та межі заданого діапазону, "
    "якщо Home Assistant їх надає. "
    "Для температури в усьому будинку викликай без search; search використовуй "
    "лише якщо потрібна конкретна кімната. Якщо збігів немає, повертається "
    "повний список із search_matched=false.",
    {"search": {"type": "string", "maxLength": 100}},
)
def list_temperature_entities(search: str | None = None, *, context: ToolContext) -> dict:
    results = []
    for state in context.states():
        entity_id = state["entity_id"]
        domain = entity_id.split(".", 1)[0]
        attributes = state.get("attributes") or {}
        if domain == "sensor":
            unit = attributes.get("unit_of_measurement")
            if not is_temperature_state(state):
                continue
            temperature_entry = {"current_temperature": state["state"]}
        elif domain == "climate" and any(
            key in attributes
            for key in (
                "current_temperature",
                "temperature",
                "target_temp_low",
                "target_temp_high",
            )
        ):
            unit = attributes.get("temperature_unit")
            temperature_entry = {
                key: attributes[source_key]
                for key, source_key in (
                    ("current_temperature", "current_temperature"),
                    ("target_temperature", "temperature"),
                    ("target_temperature_low", "target_temp_low"),
                    ("target_temperature_high", "target_temp_high"),
                )
                if source_key in attributes
            }
        else:
            continue

        name = attributes.get("friendly_name") or entity_id
        results.append(
            {
                "entity_id": entity_id,
                "name": name,
                "unit": unit,
                **context.areas.metadata(entity_id),
                **temperature_entry,
            }
        )

    if search:
        matching_results = [
            item
            for item in results
            if context.areas.matches(search, item["entity_id"], item["name"])
        ]
        if matching_results:
            results = matching_results
        else:
            return {
                "entities": results[:100],
                "truncated": len(results) > 100,
                "total_matching": 0,
                "total_available": len(results),
                "search_matched": False,
            }

    return {
        "entities": results[:100],
        "truncated": len(results) > 100,
        "total_matching": len(results),
    }


@tool(
    "get_state",
    "Поточний стан і безпечні атрибути однієї сутності за entity_id. Для camera повертається лише стан, не зображення.",
    {"entity_id": {**ENTITY_ID_SCHEMA}},
    ["entity_id"],
)
def get_state(entity_id: str, *, context: ToolContext) -> dict:
    if not is_valid_entity_id(entity_id):
        return {"error": "некоректний entity_id"}
    if entity_id.split(".", 1)[0] not in READ_DOMAINS:
        return {"error": "ця сутність недоступна агенту"}
    state = context.read_state(entity_id)
    if state is None:
        return {"error": "сутність не знайдено"}
    domain = entity_id.split(".", 1)[0]
    allowed = {"friendly_name", "device_class"} | SAFE_ATTRIBUTES[domain]
    attributes = {
        key: value for key, value in (state.get("attributes") or {}).items() if key in allowed
    }
    return {"entity_id": entity_id, "state": state["state"], "attributes": attributes}
