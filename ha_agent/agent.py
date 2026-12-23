import json
import logging
import re
import ssl
from collections.abc import Callable
from time import perf_counter

import httpx
import ollama

from .config import CLIMATE_SERVICES, Settings
from .prompts import SYSTEM
from .tools import Attachment, ToolContext, invoke_tool, ollama_tools
from .tools.registry import REPORT_TOOLS
from .vision import MODEL_SLOTS, camera_question, describe_cameras

logger = logging.getLogger(__name__)
OLLAMA_TOOLS = ollama_tools()


def build_client(settings: Settings) -> ollama.Client:
    verify = ssl.create_default_context(cafile=settings.ollama_ca_cert)
    return ollama.Client(
        host=settings.ollama_host,
        headers={"Authorization": f"Bearer {settings.ollama_key}"},
        verify=verify,
        timeout=httpx.Timeout(settings.ollama_timeout, connect=min(5, settings.ollama_timeout)),
    )


def trim_history(history: list[dict], max_turns: int) -> None:
    excess = (len(history) - 1) // 2 - max_turns
    if excess > 0:
        del history[1 : 1 + 2 * excess]


def _serialize_tool_output(output: dict, max_chars: int) -> str:
    serialized = json.dumps(output, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized
    original_chars = len(serialized)

    if isinstance(output, dict):
        list_keys = [key for key, value in output.items() if isinstance(value, list)]
        if list_keys:
            compact_output = {
                **output,
                **{key: list(output[key]) for key in list_keys},
                **{f"{key}_returned": len(output[key]) for key in list_keys},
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
                compact_output[f"{largest_list}_returned"] = len(compact_output[largest_list])
                if largest_list == "entities":
                    compact_output["returned"] = len(compact_output[largest_list])

    return json.dumps(
        {
            "ok": False,
            "error_code": "output_too_large",
            "error": "результат інструмента перевищив ліміт і не переданий повністю",
            "output_chars": original_chars,
            "limit_chars": max_chars,
        },
        ensure_ascii=False,
    )


def deliver_attachment(output: dict, callback: Callable[[Attachment], object] | None) -> dict:
    if not isinstance(output, dict):
        return output
    attachment = output.pop("_attachment", None)
    if attachment is not None:
        if callback is None:
            output["attachment_not_delivered"] = True
        else:
            callback(attachment)
    return output


def _stop_reason(result: dict) -> str | None:
    if result.get("error_code") in {"climate_entities_required", "entity_not_found"}:
        return None
    if result.get("error_code") == "invalid_tool_arguments":
        return "Уточни, будь ласка, пристрій і параметри дії. Для кожного пристрою вкажи окремий entity_id."
    if not result["ok"]:
        return result["error"]
    if result["confirmed"] is not True:
        return (
            f"Виконання команди для {result['entity_id']} не підтверджено. Перевір стан пристрою."
        )
    return None


def _run_tools(calls, messages: list, context: ToolContext) -> str | None:
    pending_ids = None
    calls = list(calls)
    context.read_only |= any(call.function.name in REPORT_TOOLS for call in calls)
    if context.tool_calls + len(calls) > context.settings.max_tool_calls:
        return "Вичерпано ліміт викликів інструментів. Поточний пакет пропущено. Попередні дії могли виконатися."
    for index, call in enumerate(calls):
        context.reported_result = ""
        context.tool_calls += 1
        name = call.function.name
        arguments = dict(call.function.arguments)
        try:
            output = invoke_tool(name, arguments, context)
            output = deliver_attachment(output, context.attachment_callback)
            content = _serialize_tool_output(output, context.settings.max_tool_output_chars)
        except Exception as exc:  # noqa: BLE001 - isolate tools and keep exception details out of the model
            logger.error("Помилка інструмента (%s)", type(exc).__name__)
            output = {
                "ok": False,
                "error_code": "tool_failed",
                "error": "Внутрішня помилка інструмента.",
            }
            content = json.dumps(output, ensure_ascii=False)
        messages.append({"role": "tool", "tool_name": name, "content": content})
        if (name == "list_entities" and arguments.get("domain") == "climate") or (
            name == "call_service" and "entities" in output
        ):
            # A new list becomes usable only after the model sees the serialized result.
            pending_ids = frozenset(
                item["entity_id"] for item in json.loads(content).get("entities", [])
            )
            context.climate_entity_ids = frozenset()
        if name == "call_service":
            if arguments.get("service") in CLIMATE_SERVICES:
                context.pending_thermostat = not output["ok"]
            reason = _stop_reason(output)
            if reason:
                reason = context.reported_result or reason
                if any(rest.function.name == "call_service" for rest in calls[index + 1 :]):
                    reason += " Решту команд у цьому пакеті пропущено."
                return reason
    if pending_ids is not None:
        context.climate_entity_ids = pending_ids
    return None


def _temperature_choice(context, value, candidates):
    context.temperature_choice = value
    if candidates:
        return f"Обери термостат для {value:g}° — " + ", ".join(candidates[:6]) + "."
    return f"Не вдалося однозначно зіставити кімнату з термостатом. Вкажи його ID для {value:g}°."


def _temperature_fallback(context, messages, answer, *, last_step):
    """Уточнення від моделі не повинно зациклити однозначну команду."""
    match = re.fullmatch(
        r"(?:задай|встанови|установи)\s+(?:у|в|на)\s+(.+?)\s+"
        r"(температуру\s+)?(\d{1,2}(?:[.,]\d)?)\s*(градус(?:и|ів)?|°[сc]?)?[.!]?",
        context.user_text.strip().casefold(),
    )
    if not match or not (match[2] or match[4]) or context.attempted_writes or context.read_only:
        return answer
    room = match[1]
    value = float(match[3].replace(",", "."))
    if value.is_integer():
        value = int(value)
    if not 5 <= value <= 30:
        return "Вкажи температуру від 5 до 30 градусів."
    if context.pending_thermostat or context.tool_calls >= context.settings.max_tool_calls:
        return answer
    if context.climate_entity_ids is None:
        context.tool_calls += 1
        args = {"domain": "climate", "search": room}
        result = invoke_tool("list_entities", args, context)
        if "error" in result:
            return result["error"]
        if last_step or not result["total_matching"]:
            return _temperature_choice(context, value, [s["entity_id"] for s in result["entities"]])
        content = _serialize_tool_output(result, context.settings.max_tool_output_chars)
        messages[-1] = {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "list_entities", "arguments": args}}],
        }
        messages.append({"role": "tool", "tool_name": "list_entities", "content": content})
        context.climate_entity_ids = frozenset(
            row["entity_id"] for row in json.loads(content).get("entities", [])
        )
        return None
    candidates = [
        s["entity_id"]
        for s in context.states()
        if s["entity_id"].startswith("climate.")
        and context.areas.matches(
            room, s["entity_id"], (s.get("attributes") or {}).get("friendly_name") or ""
        )
    ]
    if len(candidates) != 1 or candidates[0] not in context.climate_entity_ids:
        return _temperature_choice(context, value, candidates)
    key = candidates[0]
    context.tool_calls += 1
    result = invoke_tool(
        "call_service",
        {
            "domain": "climate",
            "service": "set_temperature",
            "entity_id": key,
            "data": {"temperature": value},
        },
        context,
    )
    return (
        context.reported_result
        or result.get("error")
        or _stop_reason(result)
        or f"✅ {key} · задано {value:g}°"
    )


def run_agent(
    user_text: str,
    history: list[dict],
    client: ollama.Client,
    settings: Settings,
    confirmation_callback: Callable[..., bool] | None = None,
    attachment_callback: Callable[[Attachment], object] | None = None,
    *,
    context: ToolContext | None = None,
) -> str:
    started = perf_counter()
    if camera_question(user_text):
        return describe_cameras(client, context or ToolContext(settings), user_text)
    if not history:
        history.append({"role": "system", "content": SYSTEM})
    trim_history(history, settings.max_history_turns)
    user_message = {"role": "user", "content": user_text}
    turn_messages = [*history, user_message]
    context = context or ToolContext(settings, confirmation_callback)
    context.user_text = user_text
    context.attachment_callback = attachment_callback
    context.read_only |= bool(
        re.search(r"\b(?:звіт|аналітик|статистик|проаналіз|порівн)", user_text.casefold())
    )

    steps = 0
    for _ in range(settings.max_steps):
        steps += 1
        with MODEL_SLOTS:
            if context.cancel.is_set():
                return "Запит скасовано."
            response = client.chat(
                model=settings.model,
                messages=turn_messages,
                tools=OLLAMA_TOOLS,
                options={"temperature": 0.6, "num_ctx": 8192},
                think=False,
            )
        if context.cancel.is_set():
            return "Запит скасовано."
        message = response.message
        turn_messages.append(message)

        if not message.tool_calls:
            answer = (
                "Налаштування термостата не змінено. Уточни, будь ласка, назву термостата чи кімнати."
                if context.pending_thermostat
                else context.reported_result or message.content or ""
            )
            answer = _temperature_fallback(
                context, turn_messages, answer, last_step=steps == settings.max_steps
            )
            if answer is None:
                continue
            break
        answer = _run_tools(message.tool_calls, turn_messages, context)
        if context.cancel.is_set():
            return "Запит скасовано."
        if answer is not None:
            break
    else:
        answer = "Досягнуто ліміт кроків, зупиняюсь."
    logger.info(
        "Запит завершено за %.2f с, звернень до моделі %d, викликів інструментів %d, спроб запису %d",
        perf_counter() - started,
        steps,
        context.tool_calls,
        len(context.attempted_writes),
    )
    history.extend((user_message, {"role": "assistant", "content": answer}))
    return answer
