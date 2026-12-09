import json
import ssl

import ollama

from .tools import ToolContext, invoke_tool, ollama_tools


SYSTEM = (
    "Ти помічник розумного дому на Home Assistant. Відповідай українською, коротко. "
    "Спершу дізнавайся стан через інструменти, не вгадуй. Якщо не знаєш entity_id, "
    "використай list_entities. Не вигадуй сутності. Для камер перевіряй лише стан сутності; "
    "не стверджуй, що відео чи зображення працює, якщо їх окремо не перевірено. "
    "На загальне питання про камери один раз викликай list_entities з domain=camera "
    "без search і перелічуй знайдені назви; не шукай слова «камера» чи «камери» "
    "всередині домену. Якщо список порожній, перевір його без search ще раз, перш ніж "
    "казати, що камер немає; якщо truncated=true, повідом про неповний список. "
    "На питання про доступність Home Assistant завжди викликай check_ha_connection і "
    "відповідай за результатом саме цієї перевірки, а не за попередніми повідомленнями. "
    "Для температур використовуй list_temperature_entities: current_temperature — "
    "фактичне вимірювання, target_temperature — задана температура термостата, "
    "target_temperature_low/high — межі заданого діапазону. Ніколи не підміняй задану "
    "температуру фактичною і не називай їх однаковими. Якщо target_temperature відсутня, "
    "скажи, що задане значення недоступне; звичайні sensor мають лише фактичне значення. "
    "Коли питають обидві, звітуй про кожну лише з відповідного поля. Для всієї оселі "
    "викликай без search; для кімнати передавай назву тією самою мовою і словами, якими "
    "її назвав користувач, не перекладай. Якщо search_matched=false, entities містить "
    "повний список без фільтра: використовуй його для всього дому, а для конкретної "
    "кімнати зістав назви або попроси уточнення. Якщо список порожній, перевір sensor і "
    "climate через list_entities перед висновком, що температурних сутностей немає. "
    "Якщо truncated=true, не роби висновок, що сутності немає. "
    "Для графіка температури використовуй plot_temperature_history; якщо сенсор невідомий, "
    "спершу знайди його через list_entities. Якщо питають про погоду, температуру надворі "
    "або прогноз — використовуй get_weather, а не шукай термостат у climate. Якщо entity_id "
    "погоди невідомий, знайди його через list_entities з domain weather. Якщо інструмент "
    "повернув кілька погодних сутностей, попроси користувача вибрати одну; не вгадуй. "
    "Якщо питають про "
    "задану температуру термостата або змінити її, щоразу знайди актуальну climate-сутність "
    "через list_entities з domain=climate; не покладайся лише на попередню відповідь. "
    "Якщо пошук кімнати повернув search_matched=false, entities містить усі climate-сутності: "
    "зістав їхні назви й entity_id, не вигадуй ID. Якщо відповідність кімнаті неочевидна "
    "або є кілька варіантів, попроси уточнення; не кажи, що термостата немає, поки не "
    "перевірив повний список. Ніколи не вигадуй entity_id у call_service. Якщо він повернув "
    "error_code=entity_not_found зі списком entities, вибери лише точний ID зі списку за "
    "назвою кімнати і повтори дію; якщо відповідність неочевидна, перепитай користувача. "
    "Для рішень щодо "
    "опалення спершу перевір поточну погоду й погодинний прогноз через get_weather. "
    "Якщо інструмент повернув error_code=home_assistant_unavailable, прямо скажи, що "
    "зараз немає зв'язку з Home Assistant; не вигадуй стан і не стверджуй, що дія "
    "виконана. Запропонуй спробувати пізніше. Для call_service ok=true означає, що "
    "Home Assistant прийняв команду. Якщо new_state=null, результат для пристрою "
    "невідомий. Для підтвердження перевір get_state і звір потрібний стан або атрибут. "
    "Не повторюй команду для перевірки. Якщо ok=false, поясни причину відмови. "
    "Якщо error_code=home_assistant_auth_failed, скажи, що HA відхилив токен і його "
    "потрібно перевірити; не показуй URL чи секрети."
)
OLLAMA_TOOLS = ollama_tools()


def build_client(settings):
    verify = ssl.create_default_context(cafile=settings.ollama_ca_cert)
    return ollama.Client(
        host=settings.ollama_host,
        headers={"Authorization": f"Bearer {settings.ollama_key}"},
        verify=verify,
        timeout=settings.ollama_timeout,
    )


def trim_history(history, max_turns):
    excess = (len(history) - 1) // 2 - max_turns
    if excess > 0:
        del history[1:1 + 2 * excess]


def _serialize_tool_output(output, max_chars):
    serialized = json.dumps(output, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized
    original_chars = len(serialized)

    if isinstance(output, dict):
        list_keys = [
            key for key, value in output.items() if isinstance(value, list)
        ]
        if list_keys:
            compact_output = {
                **output,
                **{key: list(output[key]) for key in list_keys},
                **{
                    f"{key}_returned": len(output[key])
                    for key in list_keys
                },
            }
            while True:
                serialized = json.dumps(compact_output, ensure_ascii=False)
                if len(serialized) <= max_chars:
                    return serialized

                largest_list = max(
                    list_keys,
                    key=lambda key: len(compact_output[key]),
                )
                if not compact_output[largest_list]:
                    break
                compact_output[largest_list].pop()
                compact_output["truncated"] = True
                compact_output[f"{largest_list}_returned"] = len(
                    compact_output[largest_list]
                )
                if largest_list == "entities":
                    compact_output["returned"] = len(
                        compact_output[largest_list]
                    )

    return json.dumps(
        {
            "error": "результат інструмента перевищив ліміт і не переданий повністю",
            "output_chars": original_chars,
            "limit_chars": max_chars,
        },
        ensure_ascii=False,
    )


def deliver_attachment(output, callback):
    if not isinstance(output, dict):
        return output
    attachment = output.pop("_attachment", None)
    if attachment is not None:
        if callback is None:
            output["attachment_not_delivered"] = True
        else:
            callback(attachment)
    return output


def run_agent(
    user_text,
    history,
    client,
    settings,
    confirmation_callback=None,
    attachment_callback=None,
):
    if not history:
        history.append({"role": "system", "content": SYSTEM})
    trim_history(history, settings.max_history_turns)
    user_message = {"role": "user", "content": user_text}
    turn_messages = [*history, user_message]
    context = ToolContext(
        settings=settings,
        confirmation_callback=confirmation_callback,
    )
    climate_entities_verified = False

    for _ in range(settings.max_steps):
        response = client.chat(
            model=settings.model,
            messages=turn_messages,
            tools=OLLAMA_TOOLS,
            options={"temperature": 0.6, "num_ctx": 8192},
            think=False,
        )
        message = response.message
        turn_messages.append(message)

        if not message.tool_calls:
            answer = message.content or ""
            history.extend((
                user_message,
                {"role": "assistant", "content": answer},
            ))
            return answer

        for call in message.tool_calls:
            name = call.function.name
            arguments = dict(call.function.arguments)
            print(f"  [tool] {name} {json.dumps(arguments, ensure_ascii=False)}")
            try:
                is_temperature_change = (
                    name == "call_service"
                    and arguments.get("domain") == "climate"
                    and arguments.get("service") == "set_temperature"
                )
                is_climate_entity_lookup = (
                    name == "list_entities"
                    and arguments.get("domain") == "climate"
                )
                if is_temperature_change and not climate_entities_verified:
                    print('  [tool] list_entities {"domain": "climate"}')
                    entities = invoke_tool(
                        "list_entities",
                        {"domain": "climate"},
                        context,
                    )
                    climate_entities_verified = "error" not in entities
                    output = {
                        "ok": False,
                        "error_code": "climate_entities_required",
                        "error": (
                            "Дію не виконано: спочатку перевірено актуальні "
                            "climate-сутності. Обери entity_id точно зі списку; "
                            "якщо відповідність кімнаті неочевидна, уточни її."
                        ),
                        **entities,
                    }
                else:
                    output = invoke_tool(name, arguments, context)
                    if (
                        is_climate_entity_lookup
                        and isinstance(output, dict)
                        and "error" not in output
                    ):
                        climate_entities_verified = True
                output = deliver_attachment(output, attachment_callback)
            except Exception as exc:
                output = {"error": str(exc)}
            turn_messages.append({
                "role": "tool",
                "tool_name": name,
                "content": _serialize_tool_output(
                    output, settings.max_tool_output_chars
                ),
            })
    answer = "Досягнуто ліміт кроків, зупиняюсь."
    history.extend((user_message, {"role": "assistant", "content": answer}))
    return answer
