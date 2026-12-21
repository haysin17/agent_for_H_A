"""On-demand reports from Home Assistant state changes. No device control."""

from datetime import UTC, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .. import ha_client
from ..config import ENTITY_ID_SCHEMA, is_valid_entity_id
from .entities import is_temperature_state
from .history import record_time
from .registry import ToolContext, tool

MAX_SENSORS = 6
CONTACTS = {
    "door",
    "garage_door",
    "window",
    "opening",
    "motion",
    "occupancy",
    "tamper",
    "vibration",
}
ENERGY_UNITS = {"Wh": 0.001, "kWh": 1, "MWh": 1000}


def _metric(state):
    domain = state["entity_id"].partition(".")[0]
    attrs = state.get("attributes") or {}
    device = attrs.get("device_class")
    unit = attrs.get("unit_of_measurement")
    if domain == "binary_sensor" and device in CONTACTS:
        return "events", "подій"
    if domain == "climate" and (
        "current_temperature" in attrs
        or "temperature" in attrs
        or state.get("state") in ("unavailable", "unknown")
    ):
        return "temperature", attrs.get("temperature_unit") or "°"
    if domain != "sensor":
        return None
    if is_temperature_state(state) and unit in (None, "°C", "°F", "C", "F", "K"):
        return "temperature", unit or "°"
    if device == "humidity" and unit in ("%", None):
        return "humidity", "%"
    if device in ("energy", None) and unit in ENERGY_UNITS:
        kind = {"total_increasing": "energy", "total": "net_energy"}.get(attrs.get("state_class"))
        if kind:
            return kind, "кВт·год"
    return None


@tool(
    "list_analytics_sensors",
    "Датчики для звітів про температуру, вологість, електроенергію й охоронні події. Пошук за кімнатою, назвою або ID.",
    {"search": {"type": "string", "maxLength": 100}},
)
def list_analytics_sensors(search: str | None = None, *, context: ToolContext) -> dict:
    entities = _sensors(context, search)
    return {"entities": entities[:100], "total": len(entities), "truncated": len(entities) > 100}


def _sensors(context, search=None):
    entities = []
    for state in context.states():
        key = state["entity_id"]
        metric = _metric(state)
        if not metric or not is_valid_entity_id(key):
            continue
        attrs = state.get("attributes") or {}
        name = str(attrs.get("friendly_name") or key)
        if search and not context.areas.matches(search, key, name):
            continue
        entities.append(
            {
                "entity_id": key,
                "name": name[:64],
                **context.areas.metadata(key),
                "metric": metric[0],
                "unit": metric[1],
                "available": state.get("state") not in (None, "unknown", "unavailable"),
            }
        )
    return entities


def _periods(period, zone):
    end = datetime.now(UTC)
    if period == "yesterday":
        midnight = end.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        return tuple((midnight - timedelta(days=n)).astimezone(UTC) for n in (2, 1, 0))
    span = timedelta(days=7 if period == "week" else 1)
    return end - 2 * span, end - span, end


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) and not isinstance(value, bool) else None


def _reading(record, item, default_unit):
    raw = record.get("state")
    if raw in ("unknown", "unavailable", None):
        return None
    metric = item["metric"]
    if metric == "events":
        return {"on": 1, "off": 0}.get(raw)
    attrs = record.get("attributes") or {}
    climate = item["entity_id"].startswith("climate.")
    value = _number(attrs.get("current_temperature") if climate else raw)
    unit = attrs.get("temperature_unit" if climate else "unit_of_measurement") or default_unit
    if value is None:
        return None
    if metric in ("energy", "net_energy"):
        if unit not in ENERGY_UNITS or (metric == "energy" and value < 0):
            return None
        return value * ENERGY_UNITS[unit]
    if metric == "humidity":
        return value if unit == "%" and 0 <= value <= 100 else None
    if unit != item["unit"]:
        return None
    floor = {"°C": -273.15, "C": -273.15, "°F": -459.67, "F": -459.67, "K": 0}
    return value if value >= floor.get(unit, -273.15) else None


def _timeline(records, item, state):
    attrs = state.get("attributes") or {}
    unit = attrs.get("unit_of_measurement") or item["unit"]
    timeline = {}
    for record in records:
        if (
            not isinstance(record, dict)
            or record.get("entity_id", item["entity_id"]) != item["entity_id"]
        ):
            continue
        moment = record_time(record)
        if moment is not None:
            timeline[moment] = (_reading(record, item, unit), record.get("attributes") or {})
    return sorted(timeline.items())


def _window(timeline, start, end):
    # HA returns changes. Keep the preceding state to detect an event exactly at start.
    prior = (None, {})
    points = []
    for t, reading in timeline:
        if t < start:
            prior = reading
        elif t <= end:
            points.append((t, reading))
    return [(start, prior), *points]


def _gauge(spans, duration, climate):
    values = [v for v, _, _ in spans]
    result = {
        "value": round(sum(v * seconds for v, _, seconds in spans) / duration, 2),
        "min": min(values),
        "max": max(values),
    }
    if not climate:
        return result
    actions = [(a.get("hvac_action"), s) for _, a, s in spans]
    if all(action not in (None, "unknown", "unavailable") for action, _ in actions):
        result["heating_minutes"] = round(
            sum(s for action, s in actions if action == "heating") / 60, 1
        )
    targets = [(_number(a.get("temperature")), v, s) for v, a, s in spans]
    if all(target is not None for target, _, _ in targets):
        result["target_gap"] = round(
            sum((target - v) * s for target, v, s in targets) / duration, 2
        )
    return result


def _energy(points, metric):
    changes = []
    resets = 0
    for (t, (old, a)), (until, (new, b)) in zip(points, points[1:], strict=False):
        if t == until or old is None or new is None:
            continue
        if (metric == "energy" and new < old) or b.get("last_reset") != a.get("last_reset"):
            resets += 1
        else:
            changes.append(new - old)
    return {"value": round(sum(changes), 6) if changes else None, "resets": resets}


def _summary(timeline, start, end, item):
    metric = item["metric"]
    points = _window(timeline, start, end)
    spans = []
    known = timedelta()
    events = 0
    for (t, (value, attrs)), (until, (following, _)) in zip(
        points, [*points[1:], (end, (None, {}))], strict=True
    ):
        if value == 0 and following == 1 and until < end:
            events += 1
        if value is not None and until > t:
            span = until - t
            known += span
            spans.append((value, attrs, span.total_seconds()))
    result = {"value": None, "coverage_pct": 100 * known // (end - start)}
    if any(v is None and t < end for t, (v, _) in points[1:]):
        result["invalid_or_unavailable"] = True
    if not spans:
        return result
    if metric == "events":
        result["value"] = events
    elif metric in ("energy", "net_energy"):
        result.update(_energy(points, metric))
    else:
        result.update(
            _gauge(spans, known.total_seconds(), item["entity_id"].startswith("climate."))
        )
    return result


def _compare(context, item, bounds):
    key = item["entity_id"]
    state = context.read_state(key)
    if state is None:
        return {"error": "Сутність не знайдено"}
    before, start, end = bounds
    history = ha_client.get_history(context.settings, key, before, end)
    if (
        not isinstance(history, list)
        or not history
        or not isinstance(history[0], list)
        or not history[0]
    ):
        return {"error": "Історія відсутня"}
    timeline = _timeline(history[0], item, state)
    if not timeline:
        return {"error": "Немає записів із коректним часом"}
    current = _summary(timeline, start, end, item)
    previous = _summary(timeline, before, start, item)
    delta = None
    complete = all(
        s["coverage_pct"] == 100 and s["value"] is not None and not s.get("resets")
        for s in (current, previous)
    )
    if complete and end - start == start - before:
        delta = round(current["value"] - previous["value"], 6)
    return {**current, "previous": previous["value"] if delta is not None else None, "delta": delta}


def _temperature_spread(rows):
    readings = [r for r in rows if r["metric"] == "temperature" and r.get("coverage_pct") == 100]
    units = {r["unit"] for r in readings}
    if len(readings) < 2 or len(units) != 1 or "°" in units:
        return None
    low, *_, high = sorted(readings, key=lambda r: r["value"])
    return {
        "low": low["name"],
        "high": high["name"],
        "difference": round(high["value"] - low["value"], 2),
        "unit": low["unit"],
    }


def _heating_advice(rows, states):
    weather = [
        s
        for s in states
        if s["entity_id"].startswith("weather.")
        and s.get("state") not in ("unknown", "unavailable", None)
    ]
    if len(weather) != 1:
        return None
    attrs = weather[0].get("attributes") or {}
    outside = _number(attrs.get("temperature"))
    if outside is None:
        return None
    for row in rows:
        if (
            row.get("coverage_pct") == 100
            and row.get("target_gap", 0) > 0
            and row.get("heating_minutes", 0) > 0
            and row["unit"] == attrs.get("temperature_unit")
            and outside < row["min"]
        ):
            return (
                f"Надворі зараз {outside:g} {row['unit']}. {row['name']} у середньому нижче цілі. "
                "Перевір розклад опалення та зістав його з прогнозом, перш ніж змінювати температуру."
            )
    return None


@tool(
    "home_report",
    "Звіт лише для читання. day і week — останні 24 або 168 годин, yesterday — вчора. Порівняння з попереднім періодом. Без entity_ids вибирає перші 6 датчиків.",
    {
        "period": {"type": "string", "enum": ["day", "week", "yesterday"]},
        "entity_ids": {
            "type": "array",
            "items": {**ENTITY_ID_SCHEMA},
            "minItems": 1,
            "maxItems": MAX_SENSORS,
            "uniqueItems": True,
        },
    },
)
def home_report(
    period: str = "day", entity_ids: list[str] | None = None, *, context: ToolContext
) -> dict:
    by_id = {item["entity_id"]: item for item in _sensors(context)}
    keys = entity_ids or list(by_id)[:MAX_SENSORS]
    if any(key not in by_id for key in keys):
        return {
            "error": "Вибери ID з list_analytics_sensors. Для обліку енергії потрібен лічильник у Вт·год, кВт·год або МВт·год."
        }
    zone = ZoneInfo(context.settings.home_timezone)
    bounds = _periods(period, zone)
    rows = []
    for key in keys:
        if context.cancel.is_set():
            return {"error": "Запит скасовано."}
        item = by_id[key]
        try:
            data = _compare(context, item, bounds)
        except (ha_client.HomeAssistantError, ValueError):
            data = {"error": "Не вдалося прочитати історію"}
        rows.append({**item, **data})
    before, start, end = (d.astimezone(zone).isoformat(timespec="minutes") for d in bounds)
    return {
        "temperature_spread": _temperature_spread(rows),
        "heating_advice": _heating_advice(rows, context.states()),
        "previous_start": before,
        "start": start,
        "end": end,
        "entities": rows,
        "truncated": not entity_ids and len(by_id) > len(keys),
    }
