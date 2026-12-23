import re
from threading import Lock

from .. import ha_client
from ..config import (
    ALLOWED_SERVICES,
    CLIMATE_SERVICES,
    CONFIRM_DOMAINS,
    CONTROL_DOMAINS,
    ENTITY_ID_SCHEMA,
    HVAC_MODES,
    SERVICE_DATA_RULES,
    is_valid_entity_id,
)
from .entities import list_entities, supported_hvac_modes, supports_brightness
from .registry import ToolContext, tool

_busy: set[str] = set()
_guard = Lock()


def _validate_command(domain: str, service: str, entity_id: str, data: dict) -> dict | None:
    if domain not in CONTROL_DOMAINS or service not in ALLOWED_SERVICES:
        return {"error": "дія заборонена"}
    if service in CLIMATE_SERVICES and domain != "climate":
        return {"error": f"{service} дозволено лише для climate"}
    if not is_valid_entity_id(entity_id):
        return {"error": "некоректний entity_id"}
    if not entity_id.startswith(domain + "."):
        return {"error": "entity_id не відповідає домену"}
    return _validate_data(domain, service, data)


def _validate_data(domain: str, service: str, data: dict) -> dict | None:
    if service == "set_hvac_mode":
        if set(data) != {"hvac_mode"} or data["hvac_mode"] not in HVAC_MODES:
            return {
                "error": "Для set_hvac_mode передай лише hvac_mode зі значенням heat, auto або off."
            }
        return None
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
            or not minimum <= value <= maximum
        ):
            return {"error": f"{key} має бути числом від {minimum} до {maximum}"}

    return None


def _check_target(domain: str, entity_id: str, context: ToolContext) -> dict | None:
    text = context.user_text.casefold()
    if not text:
        return None
    explicit = set(re.findall(r"\b(?:climate|light|switch)\.[a-z0-9_]+\b", text))
    if entity_id in explicit:
        return None
    mentions = context.areas.mentions(text)
    rooms = set().union(*mentions)
    named = set()
    candidates = {}
    for state in context.states():
        key = state["entity_id"]
        if key.startswith(domain + "."):
            name = (state.get("attributes") or {}).get("friendly_name") or ""
            candidates[key] = context.areas.locations(key, name)
            if name and re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", text):
                named.add(key)
    locations = candidates.get(entity_id, set())
    target_rooms = rooms & locations
    matches = [key for key, places in candidates.items() if not rooms or target_rooms & places]
    if named:
        resolved = named.intersection(matches) == {entity_id} and target_rooms == rooms
    else:
        resolved = bool(rooms) and matches == [entity_id]
    ambiguous = len(locations) > 1 or any(len(options) > 1 for options in mentions)
    if not explicit and resolved and not ambiguous:
        return None
    nearby = [key for key, places in candidates.items() if rooms & places]
    choices = ", ".join((nearby or list(candidates))[:6])
    return {
        "ok": False,
        "error_code": "target_ambiguous",
        "error": "Уточни, будь ласка, яким пристроєм керувати. Вкажи точний entity_id"
        + (f" із переліку {choices}." if choices else "."),
    }


def _check_thermostat(entity_id: str, context: ToolContext) -> dict | None:
    if context.climate_entity_ids is None:
        return {
            **list_entities("climate", context=context),
            "ok": False,
            "error_code": "climate_entities_required",
            "error": "Обери термостат із цього списку або уточни кімнату.",
        }
    if entity_id not in context.climate_entity_ids:
        return {
            "ok": False,
            "error_code": "climate_entities_required",
            "error": "Цього ID немає в останньому списку. Уточни пошук через list_entities.",
        }

    return None


def _missing_entity(service: str, entity_id: str, context: ToolContext) -> dict:
    if service in CLIMATE_SERVICES:
        available = list_entities("climate", context=context)
        return {
            **available,
            "total_available": available["total_matching"],
            "ok": False,
            "error_code": "entity_not_found",
            "error": (
                f"Сутність {entity_id} не знайдена. Використай точний "
                "entity_id одного з доступних термостатів або уточни кімнату."
            ),
        }
    return {
        "ok": False,
        "error": f"Сутність {entity_id} не знайдена.",
    }


def _is_on(state: dict) -> bool | None:
    value = state.get("state")
    return None if value in (None, "unknown", "unavailable") else value != "off"


def _observed(state: dict, data: dict) -> float | bool | str | None:
    on = _is_on(state)
    if on is None:
        return None
    if "hvac_mode" in data:
        return state["state"]
    attributes = state.get("attributes") or {}
    if "temperature" in data:
        return attributes.get("temperature")
    if data.get("brightness_pct") == 0:
        return on
    if "brightness_pct" in data:
        return attributes.get("brightness") if on else 0
    return on


def _result(before: dict, after: dict, service: str, data: dict) -> dict:
    old = _observed(before, data)
    new = _observed(after, data)
    if service == "set_hvac_mode":
        target = data["hvac_mode"]
    elif service == "set_temperature":
        target = data["temperature"]
    elif "brightness_pct" in data:
        target = (
            max(1, round(data["brightness_pct"] * 255 / 100)) if data["brightness_pct"] else False
        )
    elif service == "toggle":
        target = None if old is None else not old
    else:
        target = service == "turn_on"
    return {
        "previous_state": before.get("state"),
        "new_state": after.get("state"),
        "confirmed": new == target if new is not None and target is not None else None,
        "changed": old != new if old is not None and new is not None else None,
    }


def _execute(
    context: ToolContext, domain: str, service: str, entity_id: str, data: dict, state: dict
) -> dict:
    context.attempted_writes.add(entity_id)
    context.clear_states()
    try:
        response = ha_client.call_service(
            context.settings, domain, service, {**data, "entity_id": entity_id}
        )
    except ha_client.HomeAssistantAPIError as exc:
        if exc.error_code in {"home_assistant_auth_failed", "home_assistant_bad_request"}:
            raise
        return _unknown_result(entity_id)
    except (ha_client.HomeAssistantUnavailable, ValueError):
        return _unknown_result(entity_id)

    after = next(
        (
            item
            for item in response or []
            if isinstance(item, dict) and item.get("entity_id") == entity_id
        ),
        {},
    )
    result = _result(state, after, service, data)
    for delay in (0, *context.verification_delays):
        if result["confirmed"] is True or context.cancel.is_set():
            break
        if delay and context.cancel.wait(delay):
            break
        try:
            current = context.read_state(entity_id, refresh=True)
        except (ha_client.HomeAssistantError, ValueError):
            break
        if not current:
            break
        result = _result(state, current, service, data)
    return {"ok": True, "entity_id": entity_id, **result}


def _unknown_result(entity_id: str) -> dict:
    return {
        "ok": False,
        "entity_id": entity_id,
        "error_code": "execution_unknown",
        "error": "Результат команди невідомий. Перевір стан пристрою. Не повторюй команду.",
    }


@tool(
    "call_service",
    "Виконати turn_on, turn_off, toggle, set_temperature або set_hvac_mode. У data передавай brightness_pct для світла, temperature для температури або hvac_mode (heat, auto, off) для режиму термостата.",
    {
        "domain": {"type": "string", "enum": sorted(CONTROL_DOMAINS)},
        "service": {"type": "string", "enum": sorted(ALLOWED_SERVICES)},
        "entity_id": {**ENTITY_ID_SCHEMA},
        "data": {"type": "object"},
    },
    ["domain", "service", "entity_id"],
)
def call_service(
    domain: str, service: str, entity_id: str, data: dict | None = None, *, context: ToolContext
) -> dict:
    data = data or {}
    error = _validate_command(domain, service, entity_id, data)
    if error:
        return error
    if entity_id in context.attempted_writes:
        return {
            "ok": False,
            "error_code": "duplicate_write",
            "error": "Команду для цього пристрою вже надсилали. Перевір стан через get_state.",
        }
    if service in CLIMATE_SERVICES:
        error = _check_thermostat(entity_id, context)
        if error:
            return error

    error = _check_target(domain, entity_id, context)
    if error:
        return error
    with _guard:
        if entity_id in _busy:
            return {
                "error_code": "device_busy",
                "error": "Для цього пристрою вже виконується команда. Спробуй пізніше.",
            }
        _busy.add(entity_id)
    try:
        return _apply_command(domain, service, entity_id, data, context)
    finally:
        with _guard:
            _busy.remove(entity_id)


def _apply_command(
    domain: str, service: str, entity_id: str, data: dict, context: ToolContext
) -> dict:
    state = context.read_state(entity_id, refresh=True)
    if state is None:
        context.clear_states()
        return _missing_entity(service, entity_id, context)
    attrs = state.get("attributes") or {}
    name = attrs.get("friendly_name") or entity_id
    if state.get("state") in ("unavailable", "unknown"):
        return {
            "ok": False,
            "error_code": "entity_unavailable",
            "error": f"{name} зараз недоступний.",
        }
    if "hvac_mode" in data and data["hvac_mode"] not in supported_hvac_modes(attrs):
        return {"error_code": "unsupported_mode", "error": "Термостат не підтримує цей режим."}
    if "brightness_pct" in data and not supports_brightness(attrs):
        return {
            "error_code": "unsupported_brightness",
            "error": "Регулювання яскравості недоступне.",
        }

    confirm = context.confirmation_callback
    needs_confirmation = domain in CONFIRM_DOMAINS or context.confirm_all
    if context.cancel.is_set():
        return {"error_code": "cancelled", "error": "Запит скасовано."}
    if needs_confirmation and (
        confirm is None or not confirm(domain, service, entity_id, data, name)
    ):
        return {
            "ok": False,
            "error_code": "confirmation_denied",
            "error": "користувач не підтвердив дію",
        }
    if needs_confirmation:
        fresh = ha_client.get_state(context.settings, entity_id)
        if not fresh or _revision(fresh) != _revision(state):
            return {
                "error_code": "state_changed",
                "error": "Стан пристрою змінився. Дію не виконано. Перевір стан і повтори запит.",
            }
        state = fresh
    if context.cancel.is_set():
        return {"error_code": "cancelled", "error": "Запит скасовано."}
    return {"name": name, **_execute(context, domain, service, entity_id, data, state)}


def _revision(state: dict) -> tuple:
    attrs = state.get("attributes") or {}
    return (
        state.get("state"),
        attrs.get("temperature"),
        attrs.get("brightness"),
        attrs.get("friendly_name"),
        attrs.get("hvac_modes"),
        supports_brightness(attrs),
    )
