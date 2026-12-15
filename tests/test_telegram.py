from unittest.mock import patch

import pytest

from ha_agent import telegram_bot
from ha_agent.config import Settings
from ha_agent.telegram_bot import TelegramBot, _format_exception_for_log


@pytest.mark.parametrize("command", ["/start", "/reset"])
def test_telegram_continues_after_command_reply_fails(command):
    settings = Settings(telegram_bot_token="token", telegram_allowed_user_ids="42")
    sender = {"chat": {"type": "private", "id": 42}, "from": {"id": 42}}
    with (
        patch.object(telegram_bot, "TelegramBot", autospec=True) as bot_class,
        patch.object(telegram_bot, "run_agent", return_value="Друга відповідь"),
    ):
        bot = bot_class.return_value
        bot.allowed_user_ids = {42}
        bot.next_update.side_effect = [
            {"message": {**sender, "text": command}},
            {"message": {**sender, "text": "другий запит"}},
            KeyboardInterrupt(),
        ]
        bot.send_message.side_effect = [RuntimeError("send failed"), None, None]
        with pytest.raises(KeyboardInterrupt):
            telegram_bot.run_telegram_bot(settings, object())
        bot.send_message.assert_called_with(42, "Друга відповідь")


def test_old_confirmation_button_cannot_confirm_new_action():
    bot = TelegramBot("test-token", {42})
    button_payload = {}
    api_calls = []
    sent_messages = []

    def send_message(chat_id, text, reply_markup=None):
        assert chat_id == 10
        assert text
        sent_messages.append(text)
        if reply_markup:
            button_payload["yes"] = reply_markup["inline_keyboard"][0][0]["callback_data"]
        return {"message_id": 77}

    updates = [
        {
            "update_id": 1,
            "callback_query": {
                "id": "stale",
                "from": {"id": 42},
                "message": {"chat": {"id": 10}, "message_id": 77},
                "data": "confirm:yes:old-token",
            },
        },
        {
            "update_id": 2,
            "callback_query": {
                "id": "current",
                "from": {"id": 42},
                "message": {"chat": {"id": 10}, "message_id": 77},
                "data": None,
            },
        },
        {"update_id": 3, "message": {"text": "queued"}},
    ]
    fetch_count = 0

    def fetch_updates(timeout=25):
        nonlocal fetch_count
        assert timeout > 0
        fetch_count += 1
        if fetch_count == 1:
            return updates[:1]
        updates[1]["callback_query"]["data"] = button_payload["yes"]
        return updates[1:]

    bot.send_message = send_message
    bot._fetch_updates = fetch_updates

    def api_call(method, payload=None, **kwargs):
        assert not kwargs
        api_calls.append((method, payload))
        return True

    bot._api_call = api_call

    confirmed = bot.confirm_action(
        10,
        42,
        "climate",
        "set_temperature",
        "climate.room",
        {"temperature": 20},
        "Обігрівач у спальні",
    )

    assert confirmed
    assert "Обігрівач у спальні (climate.room)" in sent_messages[0]
    answered_ids = [
        payload["callback_query_id"]
        for method, payload in api_calls
        if method == "answerCallbackQuery"
    ]
    assert answered_ids == ["current"]
    assert any(method == "editMessageReplyMarkup" for method, _ in api_calls)
    assert bot.pending_updates[-1]["message"]["text"] == "queued"


def test_exception_log_includes_traceback_without_credentials():
    settings = Settings(
        telegram_bot_token="telegram-secret",
        ollama_key="ollama-secret",
        ha_token="ha-secret",
    )
    try:
        raise RuntimeError("failed telegram-secret ollama-secret ha-secret")
    except RuntimeError as exc:
        details = _format_exception_for_log(exc, settings)

    assert "RuntimeError" in details
    assert "[REDACTED]" in details
    assert "telegram-secret" not in details
    assert "ollama-secret" not in details
    assert "ha-secret" not in details


@pytest.mark.parametrize("elapsed,approved", [(179, True), (181, False)])
def test_confirmation_deadline_and_markup_failure(elapsed, approved):
    bot = TelegramBot("test-token", {42})
    update = {
        "callback_query": {
            "from": {"id": 42},
            "id": "query",
            "data": "confirm:yes:token",
            "message": {"message_id": 77, "chat": {"id": 10}},
        }
    }
    with (
        patch.object(bot, "send_message", return_value={"message_id": 77}),
        patch.object(bot, "_fetch_updates", return_value=[update]),
        patch.object(bot, "_api_call", side_effect=[True, RuntimeError("edit failed")]) as api,
        patch.object(telegram_bot.secrets, "token_urlsafe", return_value="token"),
        patch.object(telegram_bot.time, "monotonic", side_effect=[0, 179, elapsed]),
    ):
        assert bot.confirm_action(10, 42, "switch", "turn_on", "switch.room", {}) is approved
    assert api.call_count == (2 if approved else 0)
