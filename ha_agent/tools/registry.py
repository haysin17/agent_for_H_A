from collections.abc import Callable
from dataclasses import dataclass, field

import jsonschema

from ..config import Settings
from ..ha_client import HomeAssistantError


@dataclass(frozen=True)
class Attachment:
    filename: str
    media_type: str
    content: bytes
    caption: str = ""


@dataclass
class ToolContext:
    settings: Settings
    confirmation_callback: Callable[..., bool] | None = None
    climate_entity_ids: frozenset[str] | None = None
    attempted_writes: set[str] = field(default_factory=set)
    pending_thermostat: bool = False


REGISTRY = {}


def tool(
    name: str, description: str, properties: dict, required: tuple[str, ...] | list[str] = ()
) -> Callable:
    def register(function):
        if name in REGISTRY:
            raise RuntimeError(f"Дублікат інструмента: {name}")
        REGISTRY[name] = {
            "function": function,
            "description": description,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
        }
        return function

    return register


def ollama_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": definition["description"],
                "parameters": definition["schema"],
            },
        }
        for name, definition in REGISTRY.items()
    ]


def invoke_tool(name: str, arguments: dict, context: ToolContext) -> dict:
    definition = REGISTRY.get(name)
    if definition is None:
        return {
            "ok": False,
            "error_code": "unknown_tool",
            "error": "інструмент невідомий або заборонений",
        }
    if not isinstance(arguments, dict):
        return {
            "ok": False,
            "error_code": "invalid_tool_arguments",
            "error": "аргументи інструмента мають бути об'єктом",
        }

    try:
        jsonschema.validate(instance=arguments, schema=definition["schema"])
    except jsonschema.ValidationError as exc:
        invalid_path = ".".join(str(part) for part in exc.absolute_path)
        return {
            "ok": False,
            "error_code": "invalid_tool_arguments",
            "error": (
                "Некоректні аргументи інструмента" + (f": {invalid_path}" if invalid_path else ".")
            ),
            "details": exc.message[:200],
        }
    try:
        result = definition["function"](**arguments, context=context)
        if "error" in result:
            result.setdefault("error_code", "tool_error")
            result["ok"] = False
        return result
    except HomeAssistantError as exc:
        return {
            "ok": False,
            "error_code": exc.error_code,
            "error": str(exc),
        }
