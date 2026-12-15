import json
import logging
import ssl
from collections.abc import Callable

import ollama

from .config import Settings
from .prompts import SYSTEM
from .tools import Attachment, ToolContext, invoke_tool, ollama_tools

logger = logging.getLogger(__name__)
OLLAMA_TOOLS = ollama_tools()


def build_client(settings: Settings) -> ollama.Client:
    verify = ssl.create_default_context(cafile=settings.ollama_ca_cert)
    return ollama.Client(
        host=settings.ollama_host,
        headers={"Authorization": f"Bearer {settings.ollama_key}"},
        verify=verify,
        timeout=settings.ollama_timeout,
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
    if not result["ok"]:
        return result["error"]
    if result["confirmed"] is not True:
        return (
            f"Home Assistant прийняв команду для {result['entity_id']}, "
            "але потрібний стан не підтверджено. Перевір стан пристрою."
        )
    return None


def _run_tools(calls, messages: list, context: ToolContext, attachment_callback) -> str | None:
    pending_ids = None
    calls = list(calls)
    for index, call in enumerate(calls):
        name = call.function.name
        arguments = dict(call.function.arguments)
        try:
            output = invoke_tool(name, arguments, context)
            output = deliver_attachment(output, attachment_callback)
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
            if arguments.get("service") == "set_temperature":
                context.pending_thermostat = not output["ok"]
            reason = _stop_reason(output)
            if reason:
                if any(rest.function.name == "call_service" for rest in calls[index + 1 :]):
                    reason += " Решту команд у цьому пакеті пропущено."
                return reason
    if pending_ids is not None:
        context.climate_entity_ids = pending_ids
    return None


def run_agent(
    user_text: str,
    history: list[dict],
    client: ollama.Client,
    settings: Settings,
    confirmation_callback: Callable[..., bool] | None = None,
    attachment_callback: Callable[[Attachment], object] | None = None,
) -> str:
    if not history:
        history.append({"role": "system", "content": SYSTEM})
    trim_history(history, settings.max_history_turns)
    user_message = {"role": "user", "content": user_text}
    turn_messages = [*history, user_message]
    context = ToolContext(
        settings=settings,
        confirmation_callback=confirmation_callback,
    )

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
            answer = (
                "Задану температуру не змінено. Уточни, будь ласка, назву термостата чи кімнати."
                if context.pending_thermostat
                else message.content or ""
            )
            break
        answer = _run_tools(message.tool_calls, turn_messages, context, attachment_callback)
        if answer is not None:
            break
    else:
        answer = "Досягнуто ліміт кроків, зупиняюсь."
    history.extend((user_message, {"role": "assistant", "content": answer}))
    return answer
