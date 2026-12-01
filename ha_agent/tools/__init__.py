from dataclasses import dataclass
from typing import Callable, Optional

import jsonschema

from ..config import Settings
from ..ha_client import HomeAssistantError


@dataclass(frozen=True)
class Attachment:
    filename: str
    media_type: str
    content: bytes
    caption: str = ""


@dataclass(frozen=True)
class ToolContext:
    settings: Settings
    confirmation_callback: Optional[Callable[..., bool]] = None


REGISTRY = {}


def tool(name, description, properties, required=()):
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


def ollama_tools():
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


def invoke_tool(name, arguments, context):
    definition = REGISTRY.get(name)
    if definition is None:
        return {"error": "інструмент невідомий або заборонений"}
    if not isinstance(arguments, dict):
        return {"error": "аргументи інструмента мають бути об'єктом"}

    try:
        jsonschema.validate(instance=arguments, schema=definition["schema"])
    except jsonschema.ValidationError as exc:
        invalid_path = ".".join(str(part) for part in exc.absolute_path)
        return {
            "error_code": "invalid_tool_arguments",
            "error": (
                "Некоректні аргументи інструмента"
                + (f": {invalid_path}" if invalid_path else ".")
            ),
            "details": exc.message[:200],
        }
    try:
        return definition["function"](**arguments, context=context)
    except HomeAssistantError as exc:
        return {
            "error_code": exc.error_code,
            "error": str(exc),
        }


from . import control, entities, history

__all__ = [
    "Attachment",
    "REGISTRY",
    "ToolContext",
    "control",
    "entities",
    "history",
    "invoke_tool",
    "ollama_tools",
    "tool",
]
