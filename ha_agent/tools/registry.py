from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from threading import Event

import jsonschema

from .. import ha_client
from ..areas import Areas
from ..config import Settings
from ..ha_client import HomeAssistantError


@dataclass(frozen=True)
class Attachment:
    filename: str
    media_type: str
    content: bytes
    caption: str = ""
    protect_content: bool = False


@dataclass
class ToolContext:
    settings: Settings
    confirmation_callback: Callable[..., bool] | None = None
    climate_entity_ids: frozenset[str] | None = None
    attempted_writes: set[str] = field(default_factory=set)
    pending_thermostat: bool = False
    temperature_choice: float | None = None
    user_text: str = field(default="", repr=False)
    tool_calls: int = 0
    cancel: Event = field(default_factory=Event, repr=False)
    confirm_all: bool = False
    read_only: bool = False
    result_callback: Callable[[dict], None] | None = None
    verification_delays: tuple[int, ...] = ()
    reported_result: str = ""
    attachment_callback: Callable[[Attachment], object] | None = None
    attempted_snapshots: set[str] = field(default_factory=set)
    _states: list[dict] | None = field(default=None, repr=False)
    _by_id: dict[str, dict] = field(default_factory=dict, repr=False)

    @cached_property
    def areas(self) -> Areas:
        return ha_client.get_areas(self.settings)

    def clear_states(self) -> None:
        self._states = None
        self._by_id.clear()

    def states(self) -> list[dict]:
        if self._states is None:
            self._states = ha_client.get_states(self.settings)
            self._by_id = {state["entity_id"]: state for state in self._states}
        return self._states

    def read_state(self, entity_id: str, *, refresh: bool = False) -> dict | None:
        if refresh or entity_id not in self._by_id:
            state = ha_client.get_state(self.settings, entity_id)
            if state is None:
                return None
            self._by_id[entity_id] = state
        return self._by_id[entity_id]


REGISTRY = {}
REPORT_TOOLS = {"list_analytics_sensors", "home_report"}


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
    if context.cancel.is_set():
        return {"ok": False, "error_code": "cancelled", "error": "Запит скасовано."}
    if name in REPORT_TOOLS:
        context.read_only = True
    if name == "call_service" and context.read_only:
        return {
            "ok": False,
            "error_code": "report_read_only",
            "error": "У звіті керування заборонено. Надішли окрему команду.",
        }
    result = {"error": "Результат дії невідомий. Перевір стан пристрою."}
    try:
        result = _invoke(name, arguments, context)
        return result
    finally:
        if name == "call_service" and context.result_callback:
            callback, context.result_callback = context.result_callback, None
            callback(result)


def _invoke(name: str, arguments: dict, context: ToolContext) -> dict:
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
