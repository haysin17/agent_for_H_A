"""Entrypoint: run with `python -m ha_agent` after setting environment variables."""

import logging

from httpx import TransportError
from ollama import RequestError, ResponseError

from .agent import build_client, run_agent
from .config import Settings
from .telegram_bot import run_telegram_bot


def cli_confirm(domain: str, service: str, entity_id: str, data: dict, entity_name: str) -> bool:
    answer = input(
        f"  [підтвердження] {domain}.{service} {entity_name} ({entity_id}) {data or ''} (y/n): "
    )
    return answer.strip().lower() == "y"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    settings.validate()
    client = build_client(settings)

    if settings.telegram_bot_token:
        run_telegram_bot(settings, client)
        return

    history = []
    print("Агент HA (Ollama) готовий. Порожній рядок для виходу.")
    while True:
        try:
            text = input("\nТи: ").removeprefix("\ufeff").strip()
        except EOFError:
            break
        if not text:
            break
        try:
            answer = run_agent(
                text,
                history,
                client,
                settings,
                confirmation_callback=cli_confirm,
            )
        except (RequestError, ResponseError):
            print(
                "Помилка запиту до Ollama. Перевір модель, доступ і стан пристрою перед повтором."
            )
            continue
        except (TransportError, ConnectionError, TimeoutError):
            print("Збій зв’язку з Ollama. Якщо запит містив команду, перевір стан пристрою.")
            continue
        print("Агент:", answer)


if __name__ == "__main__":
    main()
