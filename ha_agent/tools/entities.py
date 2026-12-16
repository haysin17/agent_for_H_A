import re

from .. import ha_client
from ..config import ENTITY_ID_SCHEMA, READ_DOMAINS, is_valid_entity_id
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
    "light": {"brightness", "color_mode", "color_temp_kelvin", "rgb_color"},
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


ROOMS = {
    "вітальня": "вітальня вітальні вітальню зал зала залі залу livingroom",
    "кухня": "кухня кухні кухню kitchen",
    "спальня": "спальня спальні спальню bedroom",
    "ванна": "ванна ванній ванної ванну bathroom",
    "дитяча": "дитяча дитячій дитячої дитячу nursery",
    "кабінет": "кабінет кабінеті кабінету office",
    "коридор": "коридор коридорі коридору corridor",
    "гараж": "гараж гаражі гаража garage",
    "балкон": "балкон балконі балкона balcony",
}
ROOM_ALIASES = {alias: room for room, aliases in ROOMS.items() for alias in aliases.split()}


def room_names(text: str) -> set[str]:
    words = re.sub(r"\bliving[ _-]+room\b", "livingroom", text.casefold().replace("_", " "))
    return {ROOM_ALIASES[word] for word in re.findall(r"[^\W_]+", words) if word in ROOM_ALIASES}


def _normalize_search(value: str) -> str:
    value = re.sub(r"^(?:у|в|на)\s+", "", value.strip().casefold())
    return re.sub(r"[\s_-]+", "", value)


def _matches(needle: str, entity_id: str, name: str) -> bool:
    if needle in ROOM_ALIASES:
        return ROOM_ALIASES[needle] in room_names(f"{entity_id} {name}")
    return needle in _normalize_search(entity_id) or needle in _normalize_search(name)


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
    "Список до 100 сутностей домену зі станом. Можна відфільтрувати за entity_id або назвою; якщо збігів немає, повертається повний список домену з search_matched=false. Відповідь містить truncated, якщо є ще результати.",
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
        needle = _normalize_search(search)
        states = [
            state
            for state in all_states
            if _matches(
                needle, state["entity_id"], str(state["attributes"].get("friendly_name") or "")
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
    needle = _normalize_search(search) if search else None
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
                **temperature_entry,
            }
        )

    if needle:
        matching_results = [
            item for item in results if _matches(needle, item["entity_id"], item["name"])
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
