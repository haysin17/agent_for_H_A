from datetime import datetime
from math import isfinite
from time import monotonic
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from httpx import TransportError
from ollama import RequestError, ResponseError

from .. import ha_client
from ..tools import Attachment, invoke_tool
from ..tools.analytics import MAX_SENSORS
from ..tools.entities import supported_hvac_modes, supports_brightness
from ..tools.history import chart
from .dialog import HVAC_LABELS, result_text


class MenuError(ValueError):
    pass


CAMERA_STREAM = 2  # CameraEntityFeature.STREAM у Home Assistant
HOME = ("🏠 Меню", ("menu",))
MENU = [
    [("🌡 Температура", ("temperature",)), ("🌤 Погода", ("weather",))],
    [("💡 Освітлення", ("lights",)), ("🔥 Опалення", ("climate",))],
    [("📈 Графіки", ("charts",)), ("📷 Камери", ("cameras",))],
    [("🔔 Доступність HA", ("alerts",)), ("⚙️ Система", ("status",))],
    [("📊 Звіт", ("report",)), ("Датчики", ("sensors",))],
    [("🔌 Вимикачі", ("switches",)), ("Довідка", ("help",))],
]
HELP = """🏠 Команди
/menu — головне меню
/status — зв’язок з HA та Ollama
/temperature — температури
/weather — погода
/lights — освітлення
/switches — вимикачі
/climate — опалення
/cameras — знімки камер і прямий ефір у HA
/charts — графіки за 6–168 год
/report — звіт за 24 години, вчора або 7 днів
/sensors — вибір датчиків для порівняння
/alerts — доступність Home Assistant
/reset — очистити діалог
/cancel — скасувати запит і чергу

Приклади запитів
«Яка температура у вітальні?»
«Установи у ванній 22 градуси»
«Увімкни світло на кухні»"""


def _status(runtime, dialog):
    lines = []
    for name, check in [
        ("Home Assistant", lambda: ha_client.check_api_connection(runtime.settings)),
        ("Ollama", runtime.client.list),
    ]:
        start = monotonic()
        try:
            check()
        except (
            ha_client.HomeAssistantError,
            TransportError,
            ConnectionError,
            TimeoutError,
            ResponseError,
            RequestError,
            ValueError,
        ):
            lines.append(f"🔴 {name} · немає доступу")
        else:
            lines.append(f"🟢 {name} · {(monotonic() - start) * 1000:.0f} мс")
    lines.extend(
        [
            "🟢 Telegram",
            f"Модель · {runtime.settings.model}",
            f"Активних запитів · {runtime.active}",
            f"Повідомлень у діалозі · {max(0, len(dialog.history) - 1)}",
            f"Час роботи · {int((monotonic() - runtime.started) / 60)} хв",
        ]
    )
    return "\n".join(lines)


def _items(ctx, domain):
    result = invoke_tool("list_entities", {"domain": domain}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    return result


def _name(item):
    name = str(item.get("name") or item["entity_id"])
    area = item.get("area")
    if area and area.casefold() not in name.casefold():
        name = f"{area} · {name}"
    return name[:54]


def _page(dialog, title, rows, route, page):
    start = page * 8
    visible = rows[start : start + 8]
    nav = []
    if page:
        nav.append(("◀", (*route, page - 1)))
    if len(rows) > start + 8:
        nav.append(("▶", (*route, page + 1)))
    dialog.send(title if rows else title + " · немає доступних пристроїв", visible + [nav + [HOME]])


def _devices(dialog, ctx, domain, page=0):
    result = _items(ctx, domain)
    rows = []
    for item in result["entities"]:
        key = item["entity_id"]
        label = f"{_name(item)} · {item['state']}"
        rows.append([(label, ("device", key))])
    title = {
        "light": "💡 Світло",
        "switch": "🔌 Вимикачі",
        "climate": "🔥 Термостати",
        "camera": "📷 Вибери камеру для знімка",
        "weather": "🌤 Погода",
    }[domain]
    if result["truncated"]:
        title += " · перші 100"
    if domain == "weather" and len(rows) == 1:
        return _device(dialog, ctx, result["entities"][0]["entity_id"])
    _page(dialog, title, rows, ("devices", domain), page)


def _temperature(dialog, ctx):
    result = invoke_tool("list_temperature_entities", {}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    lines = ["🌡 Температура"]
    for item in result["entities"]:
        value = item.get("current_temperature", "—")
        target = f" · задано {item['target_temperature']}" if "target_temperature" in item else ""
        lines.append(f"{_name(item)} · {value} {item.get('unit') or ''}{target}")
    if len(lines) == 1:
        lines.append("Показників немає.")
    if result["truncated"]:
        lines.append("Показано перші 100.")
    dialog.send(
        "\n".join(lines), [[("🔄 Оновити", ("temperature",)), ("📈 Графік", ("charts",))], [HOME]]
    )


def _targets(attrs):
    low = attrs.get("min_temp", 5)
    high = attrs.get("max_temp", 30)
    step = attrs.get("target_temp_step", 0.5)
    target = attrs.get("temperature")
    if not all(type(v) in (int, float) and isfinite(v) for v in (low, high, step, target)):
        return []
    if step <= 0:
        return []
    return sorted(
        {
            round(v, 3)
            for v in [target - step, target + step, 18, 20, 22, 24]
            if max(5, low) <= v <= min(30, high)
            and v != target
            and abs((v - target) / step - round((v - target) / step)) < 1e-6
        }
    )


def _climate_controls(key, attrs, current):
    choices = []
    for value in _targets(attrs):
        label = f"{value:g}°"
        delta = round(value - attrs["temperature"], 3)
        if abs(delta) == attrs.get("target_temp_step", 0.5):
            label = f"{delta:+g}° → {label}"
        choices.append((label, ("write", key, "set_temperature", value)))
    rows = [choices[i : i + 3] for i in range(0, len(choices), 3)]
    modes = []
    for mode in supported_hvac_modes(attrs):
        label = "Вимкнути" if mode == "off" else HVAC_LABELS[mode]
        if mode == current:
            label = "✓ " + HVAC_LABELS[mode]
        modes.append((label, ("write", key, "set_hvac_mode", mode)))
    if modes:
        rows.append(modes)
    return rows


def _camera_url(settings, key):
    dashboard = settings.ha_dashboard_url or f"{settings.ha_url}/lovelace/0"
    try:
        url = urlsplit(dashboard)
        if (
            url.scheme in ("http", "https")
            and url.hostname
            and ("." in url.hostname or ":" in url.hostname)
            and url.username is None
            and not url.query
            and not url.fragment
        ):
            return f"{dashboard}?more-info-entity-id={key}"
    except ValueError:
        pass
    return None


def _camera(dialog, ctx, key, name, state, attrs):
    rows = [
        [("🔄 Новий кадр", ("device", key))],
        [("◀ Камери", ("devices", "camera")), HOME],
    ]
    if state in (None, "unavailable", "unknown", "off"):
        return dialog.send(f"📷 {name}\nКамера вимкнена або недоступна.", rows)
    caption = f"📷 {name}\n{key}"
    features = attrs.get("supported_features")
    if state == "streaming" or (type(features) is int and features & CAMERA_STREAM):
        url = _camera_url(ctx.settings, key)
        if url:
            rows.insert(0, [("🔴 Прямий ефір у HA", url)])
        else:
            caption += "\nДля ефіру вкажи адресу панелі HA в HA_DASHBOARD_URL."
    try:
        media_type, image = ha_client.get_camera_image(ctx.settings, key)
    except ha_client.HomeAssistantError as exc:
        return dialog.send(f"{caption}\nЗнімок недоступний. {exc}", rows)
    extension = "jpg" if media_type == "image/jpeg" else "png"
    now = datetime.now(ZoneInfo(ctx.settings.home_timezone))
    photo = Attachment(
        f"{key}.{extension}", media_type, image, f"{caption}\nОтримано о {now:%H:%M:%S}"
    )
    try:
        return dialog.send(photo, rows)
    except RuntimeError:
        dialog.send(f"📷 {name}\nНе вдалося надіслати фото в Telegram.", rows[-2:])


def _device(dialog, ctx, key, notice=""):
    domain = key.split(".")[0]
    result = invoke_tool("get_state", {"entity_id": key}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    attrs = result.get("attributes", {})
    rows = []
    state = result.get("state")
    available = state not in (None, "unknown", "unavailable")
    name = _name({"name": attrs.get("friendly_name"), "entity_id": key, **ctx.areas.metadata(key)})
    if domain == "camera":
        return _camera(dialog, ctx, key, name, state, attrs)
    status = {"on": "Увімкнено", "off": "Вимкнено"}.get(state, state)
    if domain == "climate":
        status = "Режим · " + HVAC_LABELS.get(state, str(state))
    text = f"{name}\n{key}\n{status if available else 'Недоступно'}"
    if domain == "weather":
        text += f"\n🌤 {attrs.get('temperature', '—')} {attrs.get('temperature_unit', '')}\nВологість · {attrs.get('humidity', '—')} %"
    if available and domain in ("light", "switch"):
        rows.append(
            [("Увімкнути", ("write", key, "turn_on")), ("Вимкнути", ("write", key, "turn_off"))]
        )
    if available and domain == "light" and supports_brightness(attrs):
        value = attrs.get("brightness") if state == "on" else 0
        if type(value) is int and 0 <= value <= 255:
            text += f"\nЯскравість · {round(value * 100 / 255)}%"
        rows.append([(f"{pct}%", ("write", key, "turn_on", pct)) for pct in (25, 50, 75, 100)])
    if domain == "climate":
        unit = attrs.get("temperature_unit") or ""
        text += f"\nЗараз {attrs.get('current_temperature', '—')} {unit}\nЗадано {attrs.get('temperature', '—')} {unit}"
        if available:
            rows.extend(_climate_controls(key, attrs, state))
        rows.append([("📈 Графік", ("charts", (key,), 0))])
    rows.append([("🔄 Оновити", ("device", key)), ("◀ Назад", ("devices", domain)), HOME])
    dialog.send(f"{notice}\n\n{text}" if notice else text, rows)


def _write(dialog, ctx, key, service, value=None):
    domain = key.partition(".")[0]
    args = {"domain": domain, "service": service, "entity_id": key}
    if domain == "climate":
        _items(ctx, "climate")
    if value is not None:
        field = {
            "set_temperature": "temperature",
            "set_hvac_mode": "hvac_mode",
            "turn_on": "brightness_pct",
        }[service]
        args["data"] = {field: value}
    ctx.user_text = key
    result = invoke_tool("call_service", args, ctx)
    notice = result_text(result)
    if result.get("ok") and not ctx.cancel.is_set():
        try:
            return _device(dialog, ctx, key, notice)
        except MenuError:
            notice += "\nНе вдалося оновити картку."
    dialog.send(notice, [[("🔄 Перевірити стан", ("device", key)), HOME]])


def _charts(dialog, ctx, selected=(), page=0):
    result = invoke_tool("list_temperature_entities", {}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    rows = []
    for item in result["entities"]:
        key = item["entity_id"]
        chosen = key in selected
        if not chosen and len(selected) >= 3:
            continue
        updated = tuple(k for k in selected if k != key) if chosen else (*selected, key)
        rows.append([(("✓ " if chosen else "") + _name(item), ("charts", updated, 0))])
    if selected:
        rows.insert(0, [(f"{h} год", ("plot", selected, h)) for h in (6, 12, 24, 48, 168)])
    _page(dialog, "📈 Вибери до трьох пристроїв і натисни період", rows, ("charts", selected), page)


def _plot(dialog, ctx, selected, hours):
    result = chart(selected, hours, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    dialog.attach(result["_attachment"])
    dialog.send("Інший період або пристрій?", [[("📈 Графіки", ("charts", selected)), HOME]])


METRICS = {
    "temperature": "Температура",
    "humidity": "Вологість",
    "events": "Кількість спрацювань",
    "energy": "Споживання",
    "net_energy": "Баланс",
}


def _period_buttons(selected):
    return [
        (name, ("report", period, selected))
        for name, period in (("24 год", "day"), ("Вчора", "yesterday"), ("7 днів", "week"))
    ]


def _sensors(dialog, ctx, selected=(), page=0):
    result = invoke_tool("list_analytics_sensors", {}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    rows = []
    for item in result["entities"]:
        key = item["entity_id"]
        chosen = key in selected
        if not chosen and len(selected) >= MAX_SENSORS:
            continue
        updated = tuple(k for k in selected if k != key) if chosen else (*selected, key)
        label = ("✓ " if chosen else "") + METRICS[item["metric"]] + " · " + _name(item)
        rows.append([(label, ("sensors", updated, 0))])
    title = f"📊 Датчики · {result['total']}\nВибери до {MAX_SENSORS} датчиків та період звіту."
    if result["truncated"]:
        title += " Показано перші 100."
    if selected:
        rows.insert(0, _period_buttons(selected))
    _page(dialog, title, rows, ("sensors", selected), page)


def _report_line(item):
    title = f"{_name(item)} · {METRICS[item['metric']]}"
    if not item["available"]:
        title += " · зараз недоступно"
    if "error" in item:
        return title + "\n" + item["error"]
    if item["value"] is None:
        if item.get("resets"):
            return title + "\nСкидання або спад лічильника. Недостатньо даних для розрахунку."
        if item.get("invalid_or_unavailable"):
            return title + "\nНемає коректних показів за період."
        return title + "\nНедостатньо даних за період."
    return title + "\n" + " · ".join(_report_values(item))


def _report_values(item):
    unit = item["unit"]
    details = [str(item["value"]) if item["metric"] == "events" else f"{item['value']:g} {unit}"]
    if "min" in item:
        details[0] = "Сер. " + details[0]
        details.append(f"мін. {item['min']:g}, макс. {item['max']:g}")
    if item["delta"] == 0:
        details.append("без змін")
    elif item["delta"] is not None:
        delta_unit = {"humidity": "в. п.", "events": ""}.get(item["metric"], unit)
        details.append(f"зміна {item['delta']:+g} {delta_unit}".rstrip())
    if "heating_minutes" in item:
        details.append(f"нагрів {item['heating_minutes']:g} хв")
    if "target_gap" in item:
        details.append(f"ціль мінус фактична {item['target_gap']:+g} {unit}")
    if item.get("invalid_or_unavailable"):
        details.append("є недоступні або некоректні покази")
    if item["coverage_pct"] < 100:
        details.append(f"часткові дані · покриття {item['coverage_pct']}%")
    if item.get("resets"):
        details.append("є скидання або спад лічильника, приріст частковий")
    return details


def _report(dialog, ctx, period="day", selected=()):
    args = {"period": period}
    if selected:
        args["entity_ids"] = list(selected)
    result = invoke_tool("home_report", args, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    if not result["entities"]:
        return dialog.send(
            "Датчиків для звіту ще немає. Додай в HA термостат, датчик температури, вологості, відкриття, руху або лічильник енергії.",
            [[HOME]],
        )
    start, end = (datetime.fromisoformat(result[k]) for k in ("start", "end"))
    lines = [f"📊 {start:%d.%m %H:%M} — {end:%d.%m %H:%M} · {ctx.settings.home_timezone}"]
    lines.extend(_report_line(item) for item in result["entities"])
    spread = result.get("temperature_spread")
    if spread:
        lines.append(
            f"Різниця середніх температур · {spread['difference']:g} {spread['unit']} ({spread['high']} − {spread['low']})"
        )
    if result.get("heating_advice"):
        lines.append(result["heating_advice"])
    lines.append(
        "Зміна відносно попереднього періоду показана лише за повних даних та однакової тривалості."
    )
    if result["truncated"]:
        lines.append(f"Перші {MAX_SENSORS} датчиків. Вибери потрібні через /sensors.")
    dialog.send(
        "\n\n".join(lines), [_period_buttons(selected), [("Вибрати датчики", ("sensors",)), HOME]]
    )


def _alerts(runtime, dialog, mode=None):
    monitor = runtime.monitor
    if mode:
        monitor.subscribe(dialog.chat_id, mode)
    labels = {"off": "Вимкнено", "on": "Увімкнено", "quiet": "Уночі без звуку"}
    text = "🔔 Доступність Home Assistant · " + labels[monitor.mode(dialog.chat_id)]
    text += "\nДві невдалі перевірки поспіль або відновлення доступу. Перевірка щохвилини."
    dialog.send(
        text,
        [
            [("Увімкнути", ("alerts", "on")), ("Вимкнути", ("alerts", "off"))],
            [("Без звуку з 22 до 8", ("alerts", "quiet"))],
            [HOME],
        ],
    )


def show(runtime, dialog, ctx, action: tuple):
    command, *args = action
    domains = {
        "lights": "light",
        "switches": "switch",
        "climate": "climate",
        "weather": "weather",
        "cameras": "camera",
    }
    if command in domains:
        return _devices(dialog, ctx, domains[command])
    handlers = {
        "devices": _devices,
        "device": _device,
        "write": _write,
        "temperature": _temperature,
        "sensors": _sensors,
        "report": _report,
        "charts": _charts,
        "plot": _plot,
    }
    if command in handlers:
        return handlers[command](dialog, ctx, *args)
    if command in ("start", "menu"):
        return dialog.send("🏠 Розумний будинок", MENU)
    if command == "alerts":
        return _alerts(runtime, dialog, *args)
    if command == "reset":
        dialog.history.clear()
        return dialog.send("Історію розмови очищено.", [[HOME]])
    if command == "status":
        return dialog.send(_status(runtime, dialog), [[("🔄 Оновити", ("status",)), HOME]])
    dialog.send(HELP, [[HOME]])
