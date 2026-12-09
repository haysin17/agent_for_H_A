"""Entrypoint: run with `python -m ha_agent` after setting environment variables."""

from httpx import TransportError

from .agent import build_client, run_agent
from .config import Settings
from .telegram_bot import run_telegram_bot


def cli_confirm(domain, service, entity_id, data, entity_name):
    answer = input(
        f"  [підтвердження] {domain}.{service} "
        f"{entity_name} ({entity_id}) {data or ''} (y/n): "
    )
    return answer.strip().lower() == "y"


def main():
    settings = Settings.from_env()
    settings.validate()
    client = build_client(settings)

    if settings.telegram_bot_token:
        run_telegram_bot(settings, client)
        return

    history = []
    print("Агент HA (Ollama) готовий. Порожній рядок для виходу.")
    while True:
        text = input("\nТи: ").strip()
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
        except (TransportError, ConnectionError, TimeoutError):
            print("Збій зв’язку з Ollama. Якщо запит містив команду, перевір стан пристрою.")
            continue
        print("Агент:", answer)


if __name__ == "__main__":
    main()
