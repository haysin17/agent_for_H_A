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
    monitor = Availability(settings, path)
    monitor.subscribe(42, "quiet")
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
    assert restored.mode(42) == "quiet"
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


def choose(runtime, i, action):
    dialog = runtime.chats[42, 42]
    token = next(k for k, v in dialog.buttons.items() if v == action)
    runtime.dispatch(click(i, token))


def test_alert_settings_and_failed_save(runtime):
    runtime.dispatch(message(1, "/alerts"))
    drain(runtime)
    assert runtime.monitor.mode(42) == "off"
    choose(runtime, 2, ("alerts", "quiet"))
    drain(runtime)
    assert Availability(runtime.settings, runtime.monitor.path).mode(42) == "quiet"
    with patch.object(runtime.monitor, "_save", side_effect=OSError()), pytest.raises(OSError):
        runtime.monitor.subscribe(42, "off")
    assert runtime.monitor.mode(42) == "quiet"
    choose(runtime, 3, ("alerts", "off"))
    drain(runtime)
    assert Availability(runtime.settings, runtime.monitor.path).mode(42) == "off"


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
        monitor.subscribe(42, "quiet")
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
