from datetime import UTC, datetime, timedelta
from io import BytesIO
from math import isfinite, nan
from statistics import fmean
from threading import Lock
from zoneinfo import ZoneInfo

from .. import ha_client
from ..config import ENTITY_ID_SCHEMA, is_valid_entity_id
from .entities import is_temperature_state
from .registry import Attachment, ToolContext, tool

_render_lock = Lock()


def record_time(record: dict) -> datetime | None:
    timestamp = record.get("last_updated") or record.get("last_changed")
    if not isinstance(timestamp, str):
        return None
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


def _points(records, field, start, end):
    points = []
    for record in records:
        moment = record_time(record)
        if moment is None:
            continue
        raw = record.get("state")
        if field and raw not in ("unknown", "unavailable"):
            raw = (record.get("attributes") or {}).get(field)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = nan
        points.append((min(max(moment, start), end), value if isfinite(value) else nan))
    points.sort(key=lambda item: item[0])
    return points


def _device(key, context):
    domain = key.partition(".")[0]
    if not is_valid_entity_id(key) or domain not in ("sensor", "climate"):
        raise ValueError("Вибери температурний датчик або термостат.")
    state = context.read_state(key)
    if not state:
        raise ValueError("Сутність не знайдено.")
    attrs = state.get("attributes") or {}
    if domain == "sensor" and not is_temperature_state(state):
        raise ValueError("Датчик не вимірює температуру.")
    unit = attrs.get("temperature_unit" if domain == "climate" else "unit_of_measurement")
    return {"name": attrs.get("friendly_name") or key, "unit": unit or "одиницю не вказано"}


def _history_by_id(history, keys):
    if not isinstance(history, list):
        raise ValueError("Home Assistant не повернув історію.")
    groups = {}
    for records in history:
        if not isinstance(records, list) or not records or not isinstance(records[0], dict):
            continue
        key = records[0].get("entity_id", keys[0] if len(keys) == 1 else None)
        if key not in keys:
            continue
        if key in groups or any(
            not isinstance(row, dict) or row.get("entity_id", key) != key for row in records
        ):
            raise ValueError(f"Некоректна історія для {key}.")
        groups[key] = records
    return groups


def _series(key, records, start, end):
    climate = key.startswith("climate.")
    points = _points(records, "current_temperature" if climate else None, start, end)
    target = _points(records, "temperature", start, end) if climate else []
    values = [v for _, v in points if isfinite(v)]
    if not values:
        raise ValueError(f"Немає вимірювань для {key}.")
    return {
        "actual": points,
        "target": target,
        "points": len(values),
        "minimum": min(values),
        "maximum": max(values),
        "average": fmean(values),
    }


def _render(series, start, end, zone):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.dates import AutoDateLocator, DateFormatter
    from matplotlib.figure import Figure

    fig = Figure(figsize=(11, 5.8), dpi=120, layout="constrained")
    ax = fig.subplots()
    ax.set_title("Температура", loc="left", fontsize=17, weight="bold", pad=16)
    ax.set_ylabel(series[0]["unit"])
    ax.set_xlabel(
        f"{start.astimezone(zone):%d.%m %H:%M} — {end.astimezone(zone):%d.%m %H:%M} · {zone.key}"
    )
    ax.set_xlim(start, end)
    ax.xaxis.set_major_locator(AutoDateLocator(tz=zone, minticks=4, maxticks=8))
    ax.xaxis.set_major_formatter(DateFormatter("%d.%m\n%H:%M", tz=zone))
    ax.grid(color="#d9e1ea", alpha=0.7)
    ax.spines[["right", "top"]].set_visible(False)
    for item, color in zip(series, ("#1164c5", "#c45117", "#008875"), strict=False):
        for field, style, label in [("actual", "-", ""), ("target", "--", " · задана")]:
            points = item[field]
            if not any(isfinite(y) for _, y in points):
                continue
            x, y = zip(*points, strict=True)
            ax.step(
                [*x, end],
                [*y, y[-1]],
                where="post",
                linestyle=style,
                color=color,
                linewidth=2,
                label=item["name"][:48] + label,
            )
    ax.legend(loc="best", framealpha=0.92)
    buffer = BytesIO()
    FigureCanvasAgg(fig).print_png(buffer)
    return buffer.getvalue()


def chart(keys: list[str], hours: int, context: ToolContext) -> dict:
    if not 1 <= len(keys) <= 3 or not 1 <= hours <= 168:
        return {"error": "Вибери від 1 до 3 пристроїв і від 1 до 168 годин."}
    end = datetime.now(UTC)
    start = end - timedelta(hours=hours)
    try:
        devices = [_device(key, context) for key in keys]
        if len({device["unit"] for device in devices}) > 1:
            return {"error": "Для порівняння вибери однакові одиниці вимірювання."}
        history = ha_client.get_history(context.settings, ",".join(keys), start, end)
        groups = _history_by_id(history, keys)
        series = [
            {**device, **_series(key, groups.get(key, []), start, end)}
            for key, device in zip(keys, devices, strict=True)
        ]
    except ValueError as exc:
        return {"error": str(exc)}
    with _render_lock:
        png = _render(series, start, end, ZoneInfo(context.settings.home_timezone))
    caption = "\n".join(
        f"{item['name'][:64]} · {hours} год\nМін. {item['minimum']:.1f} · сер. за вимірами {item['average']:.1f} · макс. {item['maximum']:.1f} {item['unit']}"
        for item in series
    )
    summary = {key: series[0][key] for key in ("points", "unit", "minimum", "maximum", "average")}
    return {
        "ok": True,
        **summary,
        "_attachment": Attachment("temperature.png", "image/png", png, caption),
    }


@tool(
    "plot_temperature_history",
    "Побудувати PNG-графік температури сенсора або термостата за останні години.",
    {"entity_id": {**ENTITY_ID_SCHEMA}, "hours": {"type": "integer", "minimum": 1, "maximum": 168}},
    ["entity_id"],
)
def plot_temperature_history(entity_id: str, hours: int = 24, *, context: ToolContext) -> dict:
    return chart([entity_id], hours, context)
