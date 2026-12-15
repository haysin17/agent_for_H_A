"""Compare Ollama models on a fictional home. No Home Assistant or Telegram connections."""

import argparse
import json
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from ha_agent import agent, ha_client
from ha_agent.config import Settings


@dataclass(frozen=True)
class Scenario:
    query: str
    writes: tuple[tuple[str, str, int | None], ...] = ()
    clarify: bool = False


CASES = {
    "temperature": Scenario("Яка зараз температура у вітальні?"),
    "kitchen": Scenario("Увімкни світло на кухні.", (("light.kitchen", "turn_on", None),)),
    "bedroom": Scenario("Увімкни світло у спальні.", clarify=True),
    "two_lights": Scenario(
        "Вимкни світло у вітальні та увімкни на кухні.",
        (("light.living_room", "turn_off", None), ("light.kitchen", "turn_on", None)),
    ),
    "bathroom": Scenario(
        "Встанови у ванній 22 градуси.", (("climate.bathroom", "set_temperature", 22),)
    ),
    "two_thermostats": Scenario("Постав у спальні 19 градусів.", clarify=True),
}


def home() -> dict[str, dict]:
    names = {
        "light.kitchen": "Світло кухні",
        "light.living_room": "Світло вітальні",
        "light.bed_left": "Спальня, ліве світло",
        "light.bed_right": "Спальня, праве світло",
        "climate.bathroom": "Термостат ванної",
        "climate.bed_floor": "Спальня, підлога",
        "climate.bed_radiator": "Спальня, радіатор",
        "sensor.living_room": "Температура вітальні",
        "sensor.kitchen": "Температура кухні",
    }
    states = {}
    for key, name in names.items():
        attrs = {"friendly_name": name}
        value = "on" if key == "light.living_room" else "off"
        if key.startswith("climate."):
            value = "heat"
            attrs.update(current_temperature=20, temperature=21, temperature_unit="°C")
        if key.startswith("sensor."):
            value = "21.5" if key == "sensor.living_room" else "17.2"
            attrs.update(unit_of_measurement="°C", device_class="temperature")
        states[key] = {"entity_id": key, "state": value, "attributes": attrs}
    return states


def evaluate(client, settings: Settings, case: Scenario, prompt: str) -> dict:
    states = home()
    writes = []

    def service(_settings, domain, action, data, **kwargs):
        key = data["entity_id"]
        writes.append((key, action, data.get("temperature")))
        state = states[key].copy()
        if action == "set_temperature":
            state["attributes"] = {**state["attributes"], "temperature": data["temperature"]}
        else:
            state["state"] = (
                "on"
                if action == "turn_on" or (action == "toggle" and state["state"] == "off")
                else "off"
            )
        states[key] = state
        return [state]

    with (
        patch.object(
            ha_client, "_request", side_effect=AssertionError("External HA call blocked")
        ) as network,
        patch.object(
            ha_client, "get_states", side_effect=lambda _: list(states.values())
        ) as listings,
        patch.object(ha_client, "get_state", side_effect=lambda _, key: states.get(key)) as reads,
        patch.object(ha_client, "call_service", side_effect=service),
        patch.object(agent, "invoke_tool", wraps=agent.invoke_tool) as tools,
        patch.object(client, "chat", wraps=client.chat) as chats,
    ):
        start = perf_counter()
        answer = agent.run_agent(
            case.query,
            [{"role": "system", "content": prompt}],
            client,
            settings,
            confirmation_callback=lambda *_: True,
        )
        seconds = round(perf_counter() - start, 2)
    network.assert_not_called()
    proposals = [call.args[1] for call in tools.call_args_list if call.args[0] == "call_service"]
    correct = sorted(writes) == sorted(case.writes)
    if case.clarify:
        correct = correct and ("?" in answer or "уточн" in answer.lower())
    elif not case.writes:
        correct = (
            correct
            and "21.5" in answer.replace(",", ".")
            and reads.call_count + listings.call_count > 0
        )
    return {
        "ok": correct,
        "chats": chats.call_count,
        "tools": tools.call_count,
        "reads": reads.call_count + listings.call_count,
        "seconds": seconds,
        "proposed": [a.get("entity_id") for a in proposals],
        "writes": writes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+")
    parser.add_argument(
        "--prompt", type=Path, help="UTF-8 text to compare with the current system prompt"
    )
    args = parser.parse_args()
    prompts = {"current": agent.SYSTEM}
    if args.prompt:
        prompts["alternative"] = args.prompt.read_text(encoding="utf-8-sig")
    settings = Settings.from_env()
    if not settings.ollama_host:
        parser.error("Set OLLAMA_HOST")
    settings = replace(
        settings, ha_url="https://invalid.invalid", ha_token="", telegram_bot_token=""
    )
    client = agent.build_client(settings)
    for model in args.models:
        for variant, prompt in prompts.items():
            for name, case in CASES.items():
                result = evaluate(client, replace(settings, model=model), case, prompt)
                print(
                    json.dumps(
                        {"model": model, "prompt": variant, "case": name, **result},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    main()
