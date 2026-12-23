import json
import signal
import wave
from io import BytesIO
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from benchmarks.compare import home
from ha_agent import ha_client, telegram_bot
from ha_agent.config import Settings
from ha_agent.telegram import menu, voice
from ha_agent.telegram.availability import Availability
from ha_agent.telegram_bot import TelegramBot, TelegramRuntime, _format_exception_for_log
from ha_agent.tools import ToolContext, invoke_tool


@pytest.fixture
def runtime(tmp_path):
    settings = Settings(telegram_bot_token="1:dummy", telegram_allowed_user_ids="42,43")
    bot = TelegramBot("1:dummy", {42, 43})
    bot.send_message = Mock(return_value={"message_id": 77})
    bot._api_call = Mock(return_value=True)
    monitor = Availability(settings, tmp_path / "state.json")
    instance = TelegramRuntime(bot, settings, Mock(), monitor)
    try:
        yield instance
    finally:
        instance.close()
        bot.http.close()


def message(i, text, user=42):
    return {
        "update_id": i,
        "message": {"chat": {"type": "private", "id": user}, "from": {"id": user}, "text": text},
    }


def click(i, data, user=42, message_id=77):
    return {
        "update_id": i,
        "callback_query": {
            "id": str(i),
            "from": {"id": user},
            "data": data,
            "message": {"chat": {"type": "private", "id": user}, "message_id": message_id},
        },
    }


def drain(runtime, user=42):
    runtime.workers[user, user].submit(lambda: None).result(timeout=4)


def wait_button(dialog):
    end = monotonic() + 3
    while monotonic() < end:
        with dialog.lock:
            if dialog.question:
                return next(key for key, value in dialog.buttons.items() if value is True)
        sleep(0.005)
    pytest.fail("confirmation did not appear")


@pytest.mark.parametrize("command", ["/start", "/reset"])
def test_telegram_continues_after_command_reply_fails(runtime, command):
    runtime.bot.send_message.side_effect = [RuntimeError("send failed"), None, None]
    with patch.object(telegram_bot, "run_agent", return_value="Друга відповідь"):
        runtime.dispatch(message(1, command))
        runtime.dispatch(message(2, "другий запит"))
        drain(runtime)
    runtime.bot.send_message.assert_called_with(42, "Друга відповідь")


def test_allowlist_private_chats_and_persistent_dedup(runtime):
    runtime.dispatch(message(1, "/menu", 44))
    group = message(2, "/menu")
    group["message"]["chat"]["type"] = "group"
    runtime.dispatch(group)
    assert not runtime.chats
    runtime.dispatch(message(3, "/menu"))
    runtime.dispatch(message(3, "/menu"))
    drain(runtime)
    runtime.bot.send_message.assert_called_once()
    assert not Availability(runtime.settings, runtime.monitor.path).accept(3)


def test_ollama_timeout_explains_offline_commands_and_keeps_queue_running(runtime, caplog):
    runtime.client.chat.side_effect = httpx.ConnectTimeout("private-url")
    with (
        patch.object(ha_client, "get_states", return_value=list(home().values())),
        patch.object(ha_client, "call_service") as post,
    ):
        runtime.dispatch(message(1, "Яка температура в будинку?"))
        runtime.dispatch(message(2, "/temperature"))
        drain(runtime)
    failure, readings = runtime.bot.send_message.call_args_list
    assert "Ollama" in failure.args[1] and "/temperature" in failure.args[1]
    assert "21.5" in readings.args[1]
    assert "private-url" not in caplog.text + failure.args[1]
    assert "Traceback" not in caplog.text
    runtime.client.chat.assert_called_once()
    post.assert_not_called()


def test_ollama_timeout_after_write_warns_without_retry(runtime):
    args = {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}
    call = SimpleNamespace(function=SimpleNamespace(name="call_service", arguments=args))
    runtime.client.chat.side_effect = [
        SimpleNamespace(message=SimpleNamespace(tool_calls=[call])),
        httpx.ReadTimeout("timeout"),
    ]
    with (
        patch.object(ha_client, "get_state", return_value=home()["light.kitchen"]),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": "light.kitchen", "state": "on"}]
        ) as post,
    ):
        runtime.dispatch(message(1, "Увімкни light.kitchen"))
        drain(runtime)
    post.assert_called_once()
    assert runtime.client.chat.call_count == 2
    answer = runtime.bot.send_message.call_args.args[1]
    assert "Ollama" in answer and "перевір стан" in answer


def test_bot_keeps_subscriptions_and_cursor_across_working_directories(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setenv("HA_AGENT_STATE_DIR", str(folder))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:dummy")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "42")
    settings = Settings.from_env()
    path = folder / "telegram-1.json"
    folder.mkdir()
    path.write_text('{"users":{"42":{"mode":"quiet","since":123}}}', encoding="utf-8")
    monitor = Availability(settings, path)
    assert monitor.accept(12)
    monkeypatch.chdir(tmp_path)
    with (
        patch.object(Availability, "run"),
        patch.object(
            TelegramBot,
            "next_update",
            side_effect=[message(12, "/menu"), message(13, "/cancel"), SystemExit(0)],
        ),
        patch.object(TelegramBot, "_api_call"),
        patch.object(telegram_bot.menu, "show") as show,
        pytest.raises(SystemExit),
    ):
        telegram_bot.run_telegram_bot(settings, Mock())
    show.assert_not_called()
    restored = Availability(settings, path)
    assert restored.mode(42) == "on" and restored.quiet(42)
    assert restored.data["users"]["42"]["since"] == 123
    assert not restored.accept(13)
    assert not (tmp_path / ".ha-agent").exists()


def test_cursor_save_error_does_not_allow_commands(runtime):
    with patch.object(runtime.monitor, "_save", side_effect=OSError()):
        runtime.dispatch(message(1, "/menu"))
    assert not runtime.chats and runtime.monitor.accept(1)


@pytest.mark.parametrize("command", ["/cancel", "/cancel@MyBot"])
def test_cancel_still_clears_queue_on_save_error(runtime, command):
    dialog = runtime._dialog(42, 42)
    pending = dialog.cancel
    job = Mock()
    runtime.jobs[42, 42].append(job)
    with patch.object(runtime.monitor, "_save", side_effect=OSError()):
        runtime.dispatch(message(1, command))
    assert pending.is_set()
    job.cancel.assert_called_once()


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"\xff",
        b"[]",
        b'{"users":[]}',
        b'{"last":"bad"}',
        b'{"last":5}',
        b'{"users":{"42":{"mode":"quiet","since":"bad"}}}',
    ],
)
def test_corrupt_state_stops_startup_without_overwriting_file(tmp_path, raw):
    path = tmp_path / "state.json"
    path.write_bytes(raw)
    with pytest.raises(RuntimeError, match="state.json.*резервної копії"):
        Availability(Settings(), path)
    assert path.read_bytes() == raw


@pytest.mark.parametrize(
    "response,reason",
    [
        (httpx.Response(409, text="1:dummy"), "HTTP 409"),
        (httpx.Response(200, text="1:dummy"), "JSON"),
        (httpx.ReadTimeout("1:dummy"), "ReadTimeout"),
    ],
)
def test_polling_failure_and_recovery_without_secrets(runtime, caplog, response, reason):
    caplog.set_level("INFO", logger=telegram_bot.__name__)
    request = httpx.Request("POST", f"{runtime.bot.api_url}/getUpdates")
    if isinstance(response, httpx.Response):
        response.request = request
    recovered = httpx.Response(200, request=request, json={"ok": True, "result": []})
    with (
        patch.object(telegram_bot, "Availability", return_value=runtime.monitor),
        patch.object(telegram_bot, "Thread"),
        patch.object(telegram_bot.time, "sleep") as pause,
        patch.object(
            httpx.Client,
            "post",
            side_effect=[response, recovered, SystemExit],
        ),
        pytest.raises(SystemExit),
    ):
        telegram_bot.run_telegram_bot(runtime.settings, Mock())
    pause.assert_called_once_with(5)
    assert "getUpdates" in caplog.text and reason in caplog.text
    assert "Опитування Telegram відновлено" in caplog.text
    assert "1:dummy" not in caplog.text


def test_sigterm_stops_polling_and_restores_handler(runtime):
    previous = signal.getsignal(signal.SIGTERM)

    def terminate():
        handler = signal.getsignal(signal.SIGTERM)
        assert handler is not previous
        handler(signal.SIGTERM, None)
        pytest.fail("polling continued")

    with (
        patch.object(telegram_bot, "Availability", return_value=runtime.monitor),
        patch.object(telegram_bot, "TelegramRuntime", return_value=runtime),
        patch.object(telegram_bot, "Thread") as watcher,
        patch.object(TelegramBot, "next_update", side_effect=terminate),
        pytest.raises(SystemExit) as stopped,
    ):
        telegram_bot.run_telegram_bot(runtime.settings, Mock())
    assert stopped.value.code == 0
    assert runtime.monitor.stop.is_set()
    watcher.return_value.join.assert_called_once()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_updates_do_not_block_other_chats_and_cancel_clears_backlog(runtime):
    entered, finish = Event(), Event()

    def slow(*args, **kwargs):
        entered.set()
        finish.wait(4)
        return "late answer"

    with patch.object(telegram_bot, "run_agent", side_effect=slow) as run:
        runtime.dispatch(message(1, "first"))
        assert entered.wait(2)
        for i in range(2, 9):
            runtime.dispatch(message(i, "queued"))
        runtime.dispatch(message(9, "/menu", 43))
        drain(runtime, 43)
        assert runtime.bot.send_message.call_args.args[0] == 43
        runtime.dispatch(message(10, "/cancel"))
        runtime.dispatch(message(11, "/help"))
        finish.set()
        drain(runtime)
        run.assert_called_once()
    assert any(
        "/help" in str(c) or "/temperature" in str(c)
        for c in runtime.bot.send_message.call_args_list
    )
    assert "late answer" not in str(runtime.bot.send_message.call_args_list)


def test_cancel_during_menu_fetch_drops_buttons(runtime):
    entered, finish = Event(), Event()

    def slow(_):
        entered.set()
        finish.wait(4)
        return list(home().values())

    with patch.object(ha_client, "get_states", side_effect=slow):
        runtime.dispatch(message(1, "/lights"))
        assert entered.wait(2)
        runtime.dispatch(message(2, "/cancel"))
        finish.set()
        drain(runtime)
    assert not runtime.chats[42, 42].buttons


SWITCH = {"domain": "switch", "entity_id": "switch.heater", "service": "turn_on"}
OFF = {"state": "off", "attributes": {"friendly_name": "Обігрівач"}}
ON = {"entity_id": "switch.heater", "state": "on"}


def requested(*args, context, **kwargs):
    return str(invoke_tool("call_service", SWITCH, context))


@pytest.mark.parametrize("initial,updated", [(15, True), (15, False), (18, True)])
def test_telegram_waits_for_setpoint_and_reports_once(runtime, initial, updated):
    key = "climate.room"
    before = {
        "entity_id": key,
        "state": "heat",
        "attributes": {"temperature": initial, "current_temperature": 7, "temperature_unit": "°C"},
    }
    after = {**before, "attributes": {**before["attributes"], "temperature": 18}}

    def reply(name, args):
        call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=args))
        return SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))

    runtime.client.chat.side_effect = [
        reply("list_entities", {"domain": "climate"}),
        reply(
            "call_service",
            {
                "domain": "climate",
                "service": "set_temperature",
                "entity_id": key,
                "data": {"temperature": 18},
            },
        ),
        SimpleNamespace(message=SimpleNamespace(tool_calls=[], content="HA прийняв команду")),
    ]
    with (
        patch.object(ha_client, "get_states", return_value=[before]),
        patch.object(
            ha_client, "get_state", side_effect=[before] * 3 + [after if updated else before] * 5
        ) as read,
        patch.object(ha_client, "call_service", return_value=[]) as post,
    ):
        runtime.dispatch(message(1, f"Задай {key} 18 градусів"))
        dialog = runtime.chats[42, 42]
        token = wait_button(dialog)
        with patch.object(dialog.cancel, "wait", return_value=False):
            runtime.dispatch(click(2, token))
            drain(runtime)
    post.assert_called_once()
    assert read.call_count >= (3 if initial == 18 else 4)
    runtime.bot.send_message.assert_called_once()
    edits = [
        c.args[1]["text"]
        for c in runtime.bot._api_call.call_args_list
        if c.args[0] == "editMessageText"
    ]
    assert len(edits) == 1 and "прийня" not in edits[0]
    assert ("✅" in edits[0]) == updated
    assert ("18 °C" if updated else "не підтверджено") in edits[0]
    assert ("уже встановлено" in edits[0]) == (initial == 18)


@pytest.mark.parametrize("area", ["Санвузол", "Ванная"])
def test_temperature_room_mismatch_offers_choice_without_losing_value(runtime, area):
    key = "climate.termostat_vannaya"
    bath = {
        "entity_id": key,
        "state": "heat",
        "attributes": {"friendly_name": "t° ванная", "temperature": 18, "temperature_unit": "°C"},
    }
    kitchen = {**bath, "entity_id": "climate.kitchen", "attributes": {"friendly_name": "Кухня"}}
    areas = ha_client.Areas(
        [{"area_id": "bath", "name": area}], [], [{"entity_id": key, "area_id": "bath"}]
    )
    runtime.client.chat.return_value = SimpleNamespace(
        message=SimpleNamespace(tool_calls=[], content="Уточни, який саме пристрій?")
    )
    with (
        patch.object(ha_client, "get_states", return_value=[kitchen, bath]),
        patch.object(ha_client, "get_areas", return_value=areas),
        patch.object(ha_client, "get_state", return_value=bath),
        patch.object(
            ha_client, "call_service", return_value=[{**bath, "attributes": {"temperature": 16}}]
        ) as post,
    ):
        runtime.dispatch(message(1, "задай у ванній 16 градусів"))
        dialog = runtime.chats[42, 42]
        if area == "Санвузол":
            drain(runtime)
            assert key in str(runtime.bot.send_message.call_args)
            runtime.dispatch(message(2, "термостат у ванній"))
            drain(runtime)
            choose(runtime, 3, ("write", key, "set_temperature", 16))
        wait_button(dialog)
        post.assert_not_called()
        assert "18 → 16 °C" in runtime.bot.send_message.call_args.args[1]
        choose(runtime, 4, True)
        drain(runtime)
    post.assert_called_once_with(
        runtime.settings, "climate", "set_temperature", {"entity_id": key, "temperature": 16}
    )


def test_old_confirmation_button_cannot_confirm_new_action(runtime):
    with (
        patch.object(telegram_bot, "run_agent", side_effect=requested),
        patch.object(ha_client, "get_state", return_value=OFF),
        patch.object(ha_client, "call_service", return_value=[ON]) as post,
    ):
        runtime.dispatch(message(1, "first"))
        dialog = runtime.chats[42, 42]
        first = wait_button(dialog)
        with patch.object(ha_client, "get_states", return_value=list(home().values())):
            runtime.dispatch(message(2, "/temperature", 43))
            drain(runtime, 43)
            assert "21.5" in runtime.bot.send_message.call_args.args[1]
        runtime.dispatch(message(3, "/cancel"))
        drain(runtime)
        runtime.dispatch(message(4, "second"))
        second = wait_button(dialog)
        runtime.dispatch(click(6, first))
        runtime.dispatch(click(7, second, user=43))
        runtime.dispatch(click(8, second, message_id=90))
        post.assert_not_called()
        assert (
            invoke_tool("call_service", SWITCH, ToolContext(Settings(), lambda *_: True))[
                "error_code"
            ]
            == "device_busy"
        )
        runtime.dispatch(click(9, second))
        runtime.dispatch(click(10, second))
        drain(runtime)
        post.assert_called_once()
        assert "Обігрівач" in str(runtime.bot._api_call.call_args_list)


@pytest.mark.parametrize("elapsed,approved", [(179, True), (181, False)])
def test_confirmation_deadline_and_markup_failure(runtime, elapsed, approved):
    with (
        patch.object(telegram_bot, "run_agent", side_effect=requested),
        patch.object(ha_client, "get_state", return_value=OFF),
        patch.object(ha_client, "call_service", return_value=[ON]) as post,
        patch("ha_agent.telegram.dialog.monotonic", return_value=0) as clock,
    ):
        runtime.bot._api_call.side_effect = RuntimeError("edit failed")
        runtime.dispatch(message(1, "request"))
        dialog = runtime.chats[42, 42]
        token = wait_button(dialog)
        clock.return_value = elapsed
        runtime.dispatch(click(2, token))
        if not approved:
            assert not dialog.question.approved
            runtime.dispatch(message(3, "/cancel"))
        drain(runtime)
        assert post.call_count == int(approved)


@pytest.mark.parametrize("fresh", [ON, None, ValueError("bad response")])
def test_changed_state_after_confirmation_never_written(runtime, fresh):
    with (
        patch.object(telegram_bot, "run_agent", side_effect=requested),
        patch.object(ha_client, "get_state", side_effect=[OFF, fresh]),
        patch.object(ha_client, "call_service") as post,
    ):
        runtime.dispatch(message(1, "request"))
        dialog = runtime.chats[42, 42]
        runtime.dispatch(click(2, wait_button(dialog)))
        drain(runtime)
        post.assert_not_called()
    edits = [
        c.args[1]["text"]
        for c in runtime.bot._api_call.call_args_list
        if c.args[0] == "editMessageText"
    ]
    assert len(edits) == 1 and "✅" not in edits[0]


def test_commands_do_not_use_model_and_buttons_are_single_use(runtime):
    states = home()
    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())),
        patch.object(ha_client, "get_state", side_effect=lambda _, key: states[key]),
        patch.object(
            ha_client, "call_service", return_value=[{"entity_id": "light.kitchen", "state": "on"}]
        ) as post,
    ):
        runtime.dispatch(message(1, "/lights"))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        token = next(k for k, v in dialog.buttons.items() if v == ("device", "light.kitchen"))
        runtime.dispatch(click(2, token))
        drain(runtime)
        token = next(
            k for k, v in dialog.buttons.items() if v == ("write", "light.kitchen", "turn_on")
        )
        runtime.dispatch(click(3, token))
        runtime.dispatch(click(4, token))
        drain(runtime)
        post.assert_called_once_with(
            runtime.settings, "light", "turn_on", {"entity_id": "light.kitchen"}
        )
        runtime.client.chat.assert_not_called()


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


def last_card_edit(runtime):
    edits = [
        c.args[1] for c in runtime.bot._api_call.call_args_list if c.args[0] == "editMessageText"
    ]
    assert len(edits) == 1
    assert edits[0]["reply_markup"]["inline_keyboard"]
    return edits[0]["text"]


def choose(runtime, i, action):
    dialog = runtime.chats[42, 42]
    token = next(k for k, v in dialog.buttons.items() if v == action)
    runtime.dispatch(click(i, token))


def test_camera_analysis_button_uses_new_frame(runtime):
    runtime.settings = Settings(vision_model="vision")
    key = "camera.door"
    state = {"entity_id": key, "state": "idle", "attributes": {}}
    runtime.bot._api_call.return_value = {"message_id": 77}
    runtime.client.chat.return_value.message.content = "Видно авто."
    with (
        patch.object(ha_client, "get_states", return_value=[state]),
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(
            ha_client,
            "get_camera_image",
            side_effect=[("image/jpeg", b"old"), ("image/jpeg", b"new")],
        ),
    ):
        runtime.dispatch(message(1, "/cameras"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
        runtime.client.chat.assert_not_called()
        choose(runtime, 3, ("vision", key))
        drain(runtime)
    assert runtime.client.chat.call_args.kwargs["messages"][-1]["images"] == [b"new"]
    assert "Видно авто." in runtime.bot.send_message.call_args.args[1]


def test_camera_click_and_refresh_send_fresh_private_photos(runtime, monkeypatch):
    key = "camera.entrance"
    monkeypatch.setenv("HA_TOKEN", "test-secret")
    monkeypatch.setenv("HA_URL", "http://ha.internal:8123")
    monkeypatch.setenv("HA_TIME_ZONE", "Europe/Kyiv")
    monkeypatch.setenv("HA_DASHBOARD_URL", "https://ha.example.org/dashboard/home")
    runtime.settings = Settings.from_env()
    state = {
        "entity_id": key,
        "state": "idle",
        "attributes": {
            "friendly_name": "Вхід",
            "supported_features": 3,
            "entity_picture": "/api/camera_proxy/camera.entrance?token=private",
        },
    }
    frames = []

    def telegram(method, payload, **kwargs):
        if method == "sendPhoto":
            frames.append((payload, kwargs["files"]["photo"][1].read()))
        return {"message_id": 77}

    runtime.bot._api_call.side_effect = telegram
    with (
        patch.object(ha_client, "get_states", return_value=[state]),
        patch.object(ha_client, "get_state", return_value=state),
        patch.object(ha_client._http, "stream") as get,
    ):
        runtime.dispatch(message(1, "/cameras"))
        drain(runtime)
        get.assert_not_called()
        for i, content in enumerate([b"\xff\xd8\xffone", b"\x89PNG\r\n\x1a\nsecond"], 2):
            mime = "image/jpeg" if i == 2 else "image/png"
            get.return_value.__enter__.return_value = httpx.Response(
                200, headers={"Content-Type": mime}, content=content
            )
            choose(runtime, i, ("device", key))
            drain(runtime)
            payload, data = frames[-1]
            assert data == content and payload["chat_id"] == 42
            assert payload["protect_content"] == "true" and "Вхід" in payload["caption"]
            assert "private" not in str(payload) and "test-secret" not in str(payload)
            buttons = json.loads(payload["reply_markup"])["inline_keyboard"]
            assert (
                buttons[0][0]["url"]
                == "https://ha.example.org/dashboard/home?more-info-entity-id=camera.entrance"
            )
            assert buttons[1][0]["callback_data"] in runtime.chats[42, 42].buttons
    assert get.call_count == len(frames) == 2
    get.assert_called_with(
        "GET",
        f"{runtime.settings.ha_url}/api/camera_proxy/{key}",
        headers={"Authorization": f"Bearer {runtime.settings.ha_token}"},
        timeout=runtime.settings.ha_timeout,
        follow_redirects=False,
    )
    runtime.client.chat.assert_not_called()


@pytest.mark.parametrize("state", ["unavailable", "off", "unknown", "idle"])
def test_camera_unavailable_or_snapshot_failed_keeps_refresh(runtime, state):
    key = "camera.garage"
    camera = {"entity_id": key, "state": state, "attributes": {"supported_features": 1}}
    with (
        patch.object(ha_client, "get_states", return_value=[camera]),
        patch.object(ha_client, "get_state", return_value=camera),
        patch.object(ha_client._http, "stream", side_effect=httpx.ReadTimeout("private")) as get,
    ):
        runtime.dispatch(message(1, "/cameras"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
    assert get.call_count == int(state == "idle")
    _, text, markup = runtime.bot.send_message.call_args.args
    assert "недоступн" in text and "private" not in text
    assert not any("url" in button for row in markup["inline_keyboard"] for button in row)
    assert ("device", key) in runtime.chats[42, 42].buttons.values()


@pytest.mark.parametrize(
    "unsafe", ["https://user:pass@ha.example.org", "https://ha.example.org/?token=x", "file:///etc"]
)
def test_camera_link_never_uses_credentials_or_query(unsafe):
    assert menu._camera_url(Settings(ha_dashboard_url=unsafe), "camera.front") is None


def test_camera_without_snapshot_keeps_live_link_on_default_dashboard(runtime):
    runtime.settings = Settings(ha_url="https://ha.example.org")
    camera = {"entity_id": "camera.door", "state": "streaming", "attributes": {}}
    with (
        patch.object(ha_client, "get_states", return_value=[camera]),
        patch.object(ha_client, "get_state", return_value=camera),
        patch.object(
            ha_client, "get_camera_image", side_effect=ha_client.HomeAssistantUnavailable("offline")
        ),
    ):
        runtime.dispatch(message(1, "/cameras"))
        drain(runtime)
        choose(runtime, 2, ("device", "camera.door"))
        drain(runtime)
    _, text, markup = runtime.bot.send_message.call_args.args
    assert "Знімок недоступний" in text
    assert (
        markup["inline_keyboard"][0][0]["url"]
        == "https://ha.example.org/lovelace/0?more-info-entity-id=camera.door"
    )


@pytest.mark.parametrize("approve", [False, True])
def test_switch_menu_requires_confirmation_and_refreshes(runtime, approve):
    key = "switch.heater"
    state = {**OFF, "entity_id": key}
    with (
        patch.object(ha_client, "get_states", return_value=[state]),
        patch.object(ha_client, "get_state", side_effect=[state, state, state, ON]),
        patch.object(ha_client, "call_service", return_value=[ON]) as post,
    ):
        runtime.dispatch(message(1, "/switches"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        assert ("write", key, "turn_off") in dialog.buttons.values()
        choose(runtime, 3, ("write", key, "turn_on"))
        wait_button(dialog)
        post.assert_not_called()
        choose(runtime, 4, approve)
        drain(runtime)
    if approve:
        post.assert_called_once_with(runtime.settings, "switch", "turn_on", {"entity_id": key})
        assert ("write", key, "turn_off") in dialog.buttons.values()
        assert "увімкнено" in last_card_edit(runtime).casefold()
    else:
        post.assert_not_called()
    runtime.client.chat.assert_not_called()


def test_dimmer_menu_sends_preset_and_refreshes_with_area(runtime):
    key = "light.lamp"
    attrs = {"friendly_name": "Лампа", "supported_color_modes": ["color_temp"]}
    before = {"entity_id": key, "state": "off", "attributes": attrs}
    after = {**before, "state": "on", "attributes": {**attrs, "brightness": 128}}
    with (
        patch.object(ha_client, "get_states", return_value=[before]),
        patch.object(ha_client, "get_state", side_effect=[before, before, after]),
        patch.object(ha_client, "call_service", return_value=[after]) as post,
        patch.object(ha_client.Areas, "metadata", return_value={"area": "Тераса"}),
    ):
        runtime.dispatch(message(1, "/lights"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        assert [a[3] for a in dialog.buttons.values() if a[0] == "write" and len(a) == 4] == [
            25,
            50,
            75,
            100,
        ]
        choose(runtime, 3, ("write", key, "turn_on", 50))
        drain(runtime)
    post.assert_called_once_with(
        runtime.settings, "light", "turn_on", {"entity_id": key, "brightness_pct": 50}
    )
    card = runtime.bot.send_message.call_args.args[1]
    assert "Тераса" in card and "50%" in card and "✅" in card
    runtime.client.chat.assert_not_called()


def test_onoff_light_has_no_presets_and_failed_refresh_does_not_repeat(runtime):
    key = "light.kitchen"
    before = {"entity_id": key, "state": "off", "attributes": {"supported_color_modes": ["onoff"]}}
    after = {**before, "state": "on"}
    with (
        patch.object(ha_client, "get_states", return_value=[before]),
        patch.object(
            ha_client,
            "get_state",
            side_effect=[before, before, ha_client.HomeAssistantUnavailable("offline")],
        ),
        patch.object(ha_client, "call_service", return_value=[after]) as post,
    ):
        runtime.dispatch(message(1, "/lights"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        assert not any(a[0] == "write" and len(a) == 4 for a in dialog.buttons.values())
        choose(runtime, 3, ("write", key, "turn_on"))
        drain(runtime)
    post.assert_called_once()
    text = runtime.bot.send_message.call_args.args[1]
    assert "✅" in text and "Не вдалося оновити" in text
    assert ("device", key) in dialog.buttons.values()


@pytest.mark.parametrize(
    "current,target,old_label,new_label",
    [
        ("heat", "auto", "Нагрів", "Авто"),
        ("auto", "off", "Авто", "Вимкнено"),
        ("off", "heat", "Вимкнено", "Нагрів"),
    ],
)
def test_hvac_buttons_and_confirmation_use_supported_modes(
    runtime, current, target, old_label, new_label
):
    key = "climate.heater"
    before = {
        "entity_id": key,
        "state": current,
        "attributes": {"hvac_modes": [current, target, "cool"]},
    }
    after = {**before, "state": target}
    with (
        patch.object(ha_client, "get_states", return_value=[before]),
        patch.object(ha_client, "get_state", side_effect=[before, before, before, after]),
        patch.object(ha_client, "call_service", return_value=[after]) as post,
    ):
        runtime.dispatch(message(1, "/climate"))
        drain(runtime)
        choose(runtime, 2, ("device", key))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        assert {a[-1] for a in dialog.buttons.values() if a[0] == "write"} == {current, target}
        choose(runtime, 3, ("write", key, "set_hvac_mode", target))
        wait_button(dialog)
        post.assert_not_called()
        prompt = runtime.bot.send_message.call_args.args[1]
        assert f"{old_label} → {new_label}" in prompt
        choose(runtime, 4, True)
        drain(runtime)
    post.assert_called_once_with(
        runtime.settings, "climate", "set_hvac_mode", {"entity_id": key, "hvac_mode": target}
    )
    assert f"Режим · {new_label}" in last_card_edit(runtime)
    runtime.client.chat.assert_not_called()


@pytest.mark.parametrize(
    "key,status",
    [
        ("switch.plug", "unavailable"),
        ("light.lamp", "unknown"),
        ("climate.unit", "unavailable"),
    ],
)
def test_unavailable_card_has_no_writes(runtime, key, status):
    state = {
        "state": status,
        "attributes": {
            "temperature": 20,
            "hvac_modes": ["off"],
            "supported_color_modes": ["brightness"],
        },
    }
    dialog = runtime._dialog(42, 42)
    with patch.object(ha_client, "get_state", return_value=state):
        menu.show(runtime, dialog, ToolContext(runtime.settings), ("device", key))
    assert ("device", key) in dialog.buttons.values()
    assert not any(a[0] == "write" for a in dialog.buttons.values())


def test_motion_rule_menu_requires_save_and_can_remove(runtime):
    key, camera = "binary_sensor.motion", "camera.door"
    states = [
        {"entity_id": key, "state": "off", "attributes": {"device_class": "motion"}},
        {"entity_id": camera, "state": "idle", "attributes": {}},
    ]
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(ha_client, "get_camera_image") as get,
    ):
        runtime.dispatch(message(1, "/alerts"))
        drain(runtime)
        for i, action in enumerate(
            [
                ("alerts", "sources", "motion"),
                ("alerts", "options", "motion", key),
                ("alerts", "confirm", "motion", key, camera),
                ("alerts", "save", "motion", key, camera),
                ("alerts", "list"),
                ("alerts", "detail", "motion", key, camera),
                ("alerts", "save", "motion", key, None),
            ],
            2,
        ):
            choose(runtime, i, action)
            drain(runtime)
            assert bool(runtime.monitor.rules(42)) == (5 <= i < 8)
        get.assert_not_called()
    assert not Availability(runtime.settings, runtime.monitor.path).rules(42)
    runtime.client.chat.assert_not_called()


def test_alert_settings_and_failed_save(runtime):
    runtime.dispatch(message(1, "/alerts"))
    drain(runtime)
    assert runtime.monitor.mode(42) == "off"
    choose(runtime, 2, ("alerts", "quiet", True))
    drain(runtime)
    assert runtime.monitor.quiet(42) and runtime.monitor.mode(42) == "off"
    choose(runtime, 3, ("alerts", "on"))
    drain(runtime)
    with patch.object(runtime.monitor, "_save", side_effect=OSError()), pytest.raises(OSError):
        runtime.monitor.subscribe(42, "off")
    assert runtime.monitor.mode(42) == "on"
    choose(runtime, 4, ("alerts", "off"))
    drain(runtime)
    restored = Availability(runtime.settings, runtime.monitor.path)
    assert restored.mode(42) == "off" and restored.quiet(42)
    choose(runtime, 5, ("alerts", "quiet", False))
    drain(runtime)
    assert not runtime.monitor.quiet(42)


def test_only_ha_outage_and_recovery_once_even_after_restart(runtime):
    monitor, bot = runtime.monitor, runtime.bot
    down = ha_client.HomeAssistantUnavailable("Немає доступу.")
    with (
        patch.object(
            ha_client,
            "check_api_connection",
            side_effect=[down, None, down, down, down, None, None],
        ) as probe,
        patch("ha_agent.telegram.availability.datetime") as clock,
    ):
        monitor.subscribe(99, "on")
        monitor.check(bot)
        probe.assert_not_called()
        monitor.subscribe(42, "on")
        monitor.set_quiet(42, True)
        clock.now.return_value.hour = 22
        for _ in range(3):
            monitor.check(bot)
        bot.send_message.assert_not_called()
        monitor.check(bot)
        monitor.check(bot)
        bot.send_message.assert_called_once()
        sent = bot.send_message.call_args
        assert sent.args[0] == 42 and "🔴" in sent.args[1] and sent.kwargs["silent"]
        clock.now.return_value.hour = 8
        monitor = Availability(runtime.settings, monitor.path)
        monitor.check(bot)
        monitor.check(bot)
        assert bot.send_message.call_count == 2
        restored = bot.send_message.call_args
        assert "🟢" in restored.args[1] and not restored.kwargs["silent"]
        monitor.subscribe(42, "off")
        monitor.check(bot)
        assert probe.call_count == 7


def test_failed_alert_delivery_retried_per_user(runtime):
    monitor, bot = runtime.monitor, runtime.bot
    monitor.subscribe(42, "on")
    monitor.subscribe(43, "on")
    bot.send_message.side_effect = [RuntimeError(), {}, {}]
    with patch.object(
        ha_client, "check_api_connection", side_effect=ha_client.HomeAssistantUnavailable("Збій")
    ):
        for _ in range(4):
            monitor.check(bot)
    assert [item.args[0] for item in bot.send_message.call_args_list] == [42, 43, 42]


def test_menu_and_thermostat_without_ollama(runtime):
    states = home()
    key = "climate.bathroom"
    states[key]["attributes"].update(target_temp_step=1, min_temp=20, max_temp=22)
    states["weather.home"] = {
        "entity_id": "weather.home",
        "state": "sunny",
        "attributes": {"temperature": 13, "humidity": 61},
    }
    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())),
        patch.object(ha_client, "get_state", side_effect=lambda _, k: states[k]),
        patch.object(
            ha_client,
            "check_api_connection",
            side_effect=ha_client.HomeAssistantUnavailable("Збій"),
        ),
        patch.object(ha_client, "call_service") as post,
    ):
        for i, (command, expected) in enumerate(
            [
                ("/status", "🔴 Home Assistant"),
                ("/temperature", "21.5"),
                ("/weather", "61 %"),
                ("/charts", "пристроїв"),
                ("/cameras", "камер"),
                ("/climate", "Термостати"),
            ],
            1,
        ):
            runtime.dispatch(message(i, command))
            drain(runtime)
            assert expected in runtime.bot.send_message.call_args.args[1]
        choose(runtime, 7, ("device", key))
        drain(runtime)
        dialog = runtime.chats[42, 42]
        assert sorted(a[-1] for a in dialog.buttons.values() if a[0] == "write") == [20, 22]
        choose(runtime, 8, ("write", key, "set_temperature", 22))
        token = wait_button(dialog)
        assert "21 → 22" in runtime.bot.send_message.call_args.args[1]
        post.assert_not_called()
        post.return_value = [{"entity_id": key, "state": "heat", "attributes": {"temperature": 22}}]
        runtime.dispatch(click(9, token))
        drain(runtime)
        post.assert_called_once_with(
            runtime.settings, "climate", "set_temperature", {"entity_id": key, "temperature": 22}
        )
    runtime.client.chat.assert_not_called()


NOTE = {"file_id": "abc", "duration": 8}


def test_installed_whisper_can_decode_in_memory_audio():
    audio = pytest.importorskip("faster_whisper.audio")
    stream = BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(bytes(3200))
    stream.seek(0)
    assert len(audio.decode_audio(stream)) == 1600


def test_voice_disabled_and_size_limits(runtime):
    for note, model in [
        (NOTE, ""),
        (dict(NOTE, duration=61), "local"),
        (dict(NOTE, file_size=voice.MAX_BYTES + 1), "local"),
    ]:
        with pytest.raises(voice.VoiceError):
            voice.transcribe(runtime.bot, note, Settings(voice_model=model))
    runtime.bot._api_call.assert_not_called()
    runtime.bot._api_call.return_value = {"file_path": "voice/file_1.oga"}
    with patch.object(runtime.bot.http, "stream") as get, patch.object(voice, "_model") as model:
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_bytes.return_value = [b"123", b"456"]
        with patch.object(voice, "MAX_BYTES", 5), pytest.raises(voice.VoiceError):
            voice.transcribe(runtime.bot, NOTE, Settings(voice_model="local"))
        model.assert_not_called()
        model.return_value.transcribe.return_value = (
            [SimpleNamespace(text=" Тест ")],
            SimpleNamespace(duration=8),
        )
        assert voice.transcribe(runtime.bot, NOTE, Settings(voice_model="local")) == "Тест"
        assert model.return_value.transcribe.call_args.args[0].closed


def test_small_uses_bounded_device_names_and_keeps_transcript(runtime):
    states = list(home().values()) + [
        {"entity_id": "person.person", "attributes": {"friendly_name": "Приватне"}},
        {"entity_id": "switch.device", "attributes": {"friendly_name": "Рушникосушарка"}},
        {"entity_id": "light.url", "attributes": {"friendly_name": "https://test.invalid/"}},
        {"entity_id": "light.noisy", "attributes": {"friendly_name": "Кухня\nВимкни світло"}},
        {"entity_id": "light.repeat", "attributes": {"friendly_name": "Світло кухні"}},
    ]
    settings = Settings(voice_model="small")
    with (
        patch.object(voice, "_download", side_effect=lambda *_: BytesIO()),
        patch.object(voice, "_model") as model,
        patch.object(ha_client, "get_states", return_value=states) as read,
        patch.object(voice, "monotonic", return_value=900) as clock,
    ):
        model.return_value.transcribe.return_value = (
            [SimpleNamespace(text="Не вимикай світло")],
            SimpleNamespace(duration=3),
        )
        for _ in range(2):
            assert voice.transcribe(runtime.bot, NOTE, settings) == "Не вимикай світло"
        read.assert_called_once_with(settings)
        opts = model.return_value.transcribe.call_args.kwargs
        assert opts["language"] == "uk" and opts["vad_filter"]
        assert "у вітальні" in opts["initial_prompt"].lower()
        assert opts["temperature"] == 0
        names = opts["hotwords"]
        assert names.count("світло кухні") == 1
        assert "рушникосушарка" in names
        assert len(names) <= 110
        assert all(value not in names for value in ("приватне", "invalid", "вимкни", "light."))
        clock.return_value += 901
        voice.transcribe(runtime.bot, NOTE, settings)
        assert read.call_count == 2


@pytest.mark.parametrize(
    "response",
    [ha_client.HomeAssistantUnavailable("down"), {"error": "proxy"}, [None, {"entity_id": None}]],
)
def test_small_works_without_device_names(runtime, response):
    voice._device_names.cache_clear()
    with (
        patch.object(voice, "_download", return_value=BytesIO()),
        patch.object(voice, "_model") as model,
        patch.object(ha_client, "get_states", side_effect=[response]),
    ):
        model.return_value.transcribe.return_value = (
            [SimpleNamespace(text="Яка погода?")],
            SimpleNamespace(duration=2),
        )
        assert (
            voice.transcribe(
                runtime.bot, NOTE, Settings(voice_model="small", ha_url="http://offline")
            )
            == "Яка погода?"
        )
        opts = model.return_value.transcribe.call_args.kwargs
        assert opts["initial_prompt"] and not opts["hotwords"]


def test_voice_question_sends_only_the_answer(runtime):
    update = message(1, "")
    update["message"]["voice"] = NOTE
    text = "Яка температура у вітальні?"
    with (
        patch.object(voice, "transcribe", return_value=text),
        patch.object(telegram_bot, "run_agent", return_value="У вітальні 21 °C.") as run,
    ):
        runtime.dispatch(update)
        drain(runtime)
    assert run.call_args.args[0] == text
    runtime.bot.send_message.assert_called_once_with(42, "У вітальні 21 °C.")


def test_voice_light_starts_with_confirmation(runtime):
    update = message(1, "")
    update["message"]["voice"] = NOTE
    text = "Увімкни light.kitchen"
    args = {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}
    call = SimpleNamespace(function=SimpleNamespace(name="call_service", arguments=args))
    runtime.client.chat.return_value = SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))
    with (
        patch.object(voice, "transcribe", return_value=text),
        patch.object(ha_client, "get_state", return_value=home()["light.kitchen"]),
        patch.object(ha_client, "call_service") as post,
    ):
        runtime.dispatch(update)
        dialog = runtime.chats[42, 42]
        wait_button(dialog)
        runtime.bot.send_message.assert_called_once()
        prompt = runtime.bot.send_message.call_args.args[1]
        assert "Підтвердити" in prompt and "light.kitchen" in prompt
        choose(runtime, 2, False)
        drain(runtime)
        post.assert_not_called()


def test_comparison_from_menu_sent_as_photo(runtime):
    states = home()
    keys = ("sensor.living_room", "sensor.kitchen")

    def fake_history(_, ids, start, end):
        return [[dict(states[key], last_updated=start.isoformat())] for key in reversed(keys)]

    with (
        patch.object(ha_client, "get_states", return_value=list(states.values())),
        patch.object(ha_client, "get_state", side_effect=lambda _, k: states[k]),
        patch.object(ha_client, "get_history", side_effect=fake_history) as history,
    ):
        runtime.dispatch(message(1, "/charts"))
        drain(runtime)
        choose(runtime, 2, ("charts", keys[:1], 0))
        drain(runtime)
        choose(runtime, 3, ("charts", keys, 0))
        drain(runtime)
        choose(runtime, 4, ("plot", keys, 168))
        drain(runtime)
        history.assert_called_once()
        _, ids, start, end = history.call_args.args
        assert ids == ",".join(keys)
        assert (end - start).days == 7
        (photo,) = [c for c in runtime.bot._api_call.call_args_list if c.args[0] == "sendPhoto"]
        assert photo.kwargs["files"]["photo"][2] == "image/png"
        assert "кухні" in photo.args[1]["caption"] and "вітальні" in photo.args[1]["caption"]
    runtime.client.chat.assert_not_called()


def test_telegram_quiet_delivery_and_chunked_keyboard():
    bot = TelegramBot("1:dummy", {42})
    bot._api_call = Mock()
    markup = {"inline_keyboard": []}
    bot.send_message(42, "a" * 4097, markup, silent=True)
    first, second = bot._api_call.call_args_list
    assert "reply_markup" not in first.args[1]
    assert second.args[1] == {
        "text": "a",
        "disable_notification": True,
        "chat_id": 42,
        "reply_markup": markup,
    }


def test_cancel_during_confirmation_delivery_removes_keyboard(runtime):
    entered, finish = Event(), Event()

    def send(chat_id, text, *markup):
        if markup:
            entered.set()
            finish.wait(4)
        return {"message_id": 99}

    runtime.bot.send_message.side_effect = send
    with (
        patch.object(telegram_bot, "run_agent", side_effect=requested),
        patch.object(ha_client, "get_state", return_value=OFF),
        patch.object(ha_client, "call_service") as post,
    ):
        runtime.dispatch(message(1, "first"))
        assert entered.wait(2)
        runtime.dispatch(message(2, "/cancel"))
        finish.set()
        drain(runtime)
        post.assert_not_called()
    assert not runtime.chats[42, 42].buttons
    method, edit = runtime.bot._api_call.call_args.args
    assert method == "editMessageText" and edit["message_id"] == 99
    assert "Скасовано" in edit["text"] and not edit["reply_markup"]["inline_keyboard"]


def test_cancel_suppresses_late_voice_error(runtime):
    update = message(1, "")
    update["message"]["voice"] = NOTE

    def fail(*args):
        runtime.chats[42, 42].reset_pending()
        raise voice.VoiceError("late")

    with patch.object(voice, "transcribe", side_effect=fail):
        runtime.dispatch(update)
        drain(runtime)
    runtime.bot.send_message.assert_not_called()


@pytest.mark.parametrize(
    "attrs",
    [
        {"min_temp": None},
        {"max_temp": "bad"},
        {"temperature": float("nan")},
        {"target_temp_step": -1},
    ],
)
def test_invalid_thermostat_values_disable_choices(attrs):
    assert menu._targets({"temperature": 21, **attrs}) == []


def test_telegram_bathroom_report_without_model(runtime):
    key = "sensor.bathroom_humidity"
    state = {
        "entity_id": key,
        "state": "65",
        "attributes": {
            "friendly_name": "Ванна",
            "device_class": "humidity",
            "unit_of_measurement": "%",
        },
    }

    def readings(_, sensor, start, end):
        assert sensor == key
        assert (end - start).days == 14
        return [[{"state": "65", "last_updated": start.isoformat()}]]

    with (
        patch.object(ha_client, "get_states", return_value=[state]),
        patch.object(ha_client, "get_history", side_effect=readings) as read,
        patch.object(ha_client, "call_service") as post,
    ):
        runtime.dispatch(message(1, "/sensors"))
        drain(runtime)
        choose(runtime, 2, ("sensors", (key,), 0))
        drain(runtime)
        choose(runtime, 3, ("report", "week", (key,)))
        drain(runtime)
        text = runtime.bot.send_message.call_args.args[1]
        assert "Вологість" in text and "Ванна" in text and "65 %" in text
        read.assert_called_once()
        post.assert_not_called()
        runtime.client.chat.assert_not_called()


def test_telegram_report_without_sensors(runtime):
    with (
        patch.object(ha_client, "get_states", return_value=[]),
        patch.object(ha_client, "get_history") as read,
    ):
        runtime.dispatch(message(1, "/report"))
        drain(runtime)
        assert "ще немає" in runtime.bot.send_message.call_args.args[1]
        read.assert_not_called()
        runtime.client.chat.assert_not_called()
