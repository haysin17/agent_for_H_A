"""Правила персональних сповіщень про пристрої Home Assistant."""

import logging
from math import isfinite

from ..config import READ_DOMAINS, is_valid_entity_id
from ..tools.camera import camera_available, camera_photo
from ..tools.entities import is_temperature_state
from ..tools.history import record_time
from . import DeliveryUnknown

LABELS = {
    "door": "🚪 Відчинені двері",
    "cold": "🌡 Низька температура",
    "power": "⚡ Зникнення живлення",
    "leak": "💧 Протікання",
    "offline": "📡 Недоступний пристрій",
    "motion": "📷 Рух із фото",
}
OPTIONS = {
    "door": (5, 10, 15, 30, 60),
    "offline": (5, 10, 15, 30, 60),
    "cold": (0, 5, 10, 12, 15, 16, 17, 18, 19, 20, 21, 22),
    "power": ("off", "on"),
    "leak": ("on",),
}
CLASSES = {
    "door": {"door", "garage_door", "opening", "window"},
    "leak": {"moisture"},
    "motion": {"motion", "occupancy"},
}


def eligible(kind, state):
    key = state.get("entity_id")
    if not is_valid_entity_id(key):
        return False
    domain = key.partition(".")[0]
    attrs = state.get("attributes") or {}
    if kind == "offline":
        return domain in READ_DOMAINS
    if kind == "camera":
        return domain == "camera"
    if kind == "cold":
        return (
            domain == "sensor"
            and is_temperature_state(state)
            and attrs.get("unit_of_measurement") in ("°C", "C")
        ) or (domain == "climate" and attrs.get("temperature_unit") in ("°C", "C"))
    return domain == "binary_sensor" and (
        kind == "power" or attrs.get("device_class") in CLASSES[kind]
    )


def valid_rule(rule):
    if not isinstance(rule, dict):
        return False
    kind, key, value = rule.get("kind"), rule.get("key"), rule.get("value")
    if not isinstance(kind, str) or kind not in LABELS or not is_valid_entity_id(key):
        return False
    domain = key.partition(".")[0]
    domains = {"offline": READ_DOMAINS, "cold": {"sensor", "climate"}}
    if domain not in domains.get(kind, {"binary_sensor"}):
        return False
    if kind == "motion":
        return is_valid_entity_id(value) and value.startswith("camera.")
    return type(value) in (int, str) and value in OPTIONS[kind]


def option_text(kind, value):
    if kind in ("door", "offline"):
        return f"{value} хв"
    if kind == "cold":
        return f"нижче {value} °C"
    if kind == "power":
        return f"збій при {value}"
    return value if kind == "motion" else ""


def _condition(rule, state):
    kind = rule["kind"]
    raw = state.get("state")
    if kind == "offline":
        return raw in (None, "unknown", "unavailable"), ""
    if raw in (None, "unknown", "unavailable") or not eligible(kind, state):
        return None, ""
    if kind == "cold":
        if rule["key"].startswith("climate."):
            raw = state["attributes"].get("current_temperature")
        try:
            temp = float(raw)
        except (TypeError, ValueError):
            return None, ""
        if not isfinite(temp):
            return None, ""
        threshold = rule["value"]
        active = temp < threshold + 0.5 if rule.get("active") else temp < threshold
        return active, f" · {temp:g} °C"
    if raw not in ("on", "off"):
        return None, ""
    return raw == (rule["value"] if kind == "power" else "on"), ""


def transition(rule, state, now):
    """Повертає новий стан правила й повідомлення, яке потребує доставки."""
    kind = rule["kind"]
    triggered, detail = _condition(rule, state)
    updated = rule.copy()
    if not triggered:
        updated.pop("since", None)
    if triggered is None or triggered == bool(rule.get("active")):
        return updated, None
    if triggered and kind in ("door", "offline"):
        since = updated.setdefault("since", now)
        changed = record_time({"last_changed": state.get("last_changed")})
        if changed and since < changed.timestamp() <= now:
            since = updated["since"] = changed.timestamp()
        if now - since < rule["value"] * 60:
            return updated, None
    updated["active"] = triggered
    if kind == "motion":
        if not triggered or now - rule.get("last_sent", -60) < 60:
            return updated, None
        updated["last_sent"] = now
    name = (state.get("attributes") or {}).get("friendly_name") or rule["key"]
    if not triggered:
        recovery = {
            "door": "Зачинено",
            "cold": "Температура відновилася",
            "power": "Живлення відновлено",
            "leak": "Датчик сухий",
            "offline": "Пристрій знову доступний",
        }
        return updated, f"🟢 {recovery[kind]} · {name}{detail}"
    label = "Рух" if kind == "motion" else LABELS[kind]
    option = option_text(kind, rule["value"]) if kind in ("door", "offline", "cold") else ""
    return updated, f"🔴 {label} · {name}{detail} {option}".rstrip()


def deliver(bot, settings, chat, rule, text, states, silent):
    if rule["kind"] == "motion":
        camera = rule["value"]
        if camera_available(states.get(camera, {}).get("state")):
            try:
                photo = camera_photo(settings, camera, f"{text[:500]}\n📷 {camera}")
                bot.send_attachment(chat, photo, silent=silent)
                return
            except DeliveryUnknown:
                logging.getLogger(__name__).warning("Telegram не підтвердив доставку фото руху.")
                return
            except RuntimeError:
                pass
        text += "\nЗнімок недоступний."
    bot.send_message(chat, text, silent=silent)
