from math import isfinite
from time import monotonic

from httpx import TransportError
from ollama import RequestError, ResponseError

from .. import ha_client
from ..tools import invoke_tool
from ..tools.history import chart
from .dialog import result_text


class MenuError(ValueError):
    pass


HOME = ("🏠 Меню", ("menu",))
MENU = [
    [("🌡 Температура", ("temperature",)), ("🌤 Погода", ("weather",))],
    [("💡 Освітлення", ("lights",)), ("🔥 Опалення", ("climate",))],
    [("📈 Графіки", ("charts",)), ("📷 Камери", ("cameras",))],
    [("🔔 Доступність HA", ("alerts",)), ("⚙️ Система", ("status",))],
    [("Довідка", ("help",))],
]
HELP = """🏠 Команди
/menu — головне меню
/status — зв’язок з HA та Ollama
/temperature — температури
/weather — погода
/lights — освітлення
/climate — опалення
/cameras — стани камер
/charts — графіки за 6–168 год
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
    return str(item.get("name") or item["entity_id"])[:54]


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
        "climate": "🔥 Термостати",
        "camera": "📷 Стани камер",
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


def _device(dialog, ctx, key):
    domain = key.split(".")[0]
    result = invoke_tool("get_state", {"entity_id": key}, ctx)
    if "error" in result:
        raise MenuError(result["error"])
    attrs = result.get("attributes", {})
    rows = []
    text = f"{attrs.get('friendly_name') or key}\n{key} · {result.get('state', '')}"
    if domain == "weather":
        text += f"\n🌤 {attrs.get('temperature', '—')} {attrs.get('temperature_unit', '')}\nВологість · {attrs.get('humidity', '—')} %"
    if domain == "light":
        rows.append(
            [("💡 Увімкнути", ("write", key, "turn_on")), ("Вимкнути", ("write", key, "turn_off"))]
        )
    if domain == "climate":
        unit = attrs.get("temperature_unit") or ""
        text += f"\nЗараз {attrs.get('current_temperature', '—')} {unit}\nЗадано {attrs.get('temperature', '—')} {unit}"
        choices = [(f"{v:g}°", ("write", key, "set_temperature", v)) for v in _targets(attrs)]
        rows.extend(choices[i : i + 3] for i in range(0, len(choices), 3))
        rows.append([("📈 Графік", ("charts", (key,), 0))])
    rows.append([("🔄 Оновити", ("device", key)), ("◀ Назад", ("devices", domain)), HOME])
    dialog.send(text, rows)


def _write(dialog, ctx, key, service, temperature=None):
    domain = key.partition(".")[0]
    args = {"domain": domain, "service": service, "entity_id": key}
    if domain == "climate":
        _items(ctx, "climate")
        args["data"] = {"temperature": temperature}
    ctx.user_text = key
    result = invoke_tool("call_service", args, ctx)
    dialog.send(result_text(result), [[("🔄 Перевірити стан", ("device", key)), HOME]])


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
    domains = {"lights": "light", "climate": "climate", "weather": "weather", "cameras": "camera"}
    if command in domains:
        return _devices(dialog, ctx, domains[command])
    handlers = {
        "devices": _devices,
        "device": _device,
        "write": _write,
        "temperature": _temperature,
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
