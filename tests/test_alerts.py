from unittest.mock import Mock, patch

import httpx
import pytest

from ha_agent import ha_client
from ha_agent.config import Settings
from ha_agent.telegram.availability import Availability
from ha_agent.telegram_bot import TelegramBot


def state(key, raw, device_class=None, **attrs):
    return {"entity_id": key, "state": raw, "attributes": {"device_class": device_class, **attrs}}


@pytest.fixture
def monitor(tmp_path):
    return Availability(Settings(), tmp_path / "state.json")


@pytest.fixture
def bot():
    return Mock(allowed_user_ids={42, 43})


@pytest.mark.parametrize(
    "kind,raw,normal", [("door", "on", "off"), ("offline", "unavailable", "on")]
)
def test_delay_reset_restart_recovery(monitor, bot, kind, raw, normal):
    key = "binary_sensor.entry"
    device = state(key, raw, "door")
    monitor.configure(42, kind, key, 10)
    with (
        patch.object(ha_client, "get_states", return_value=[device]),
        patch(
            "ha_agent.telegram.availability.time.time",
            side_effect=[0, 590, 600, 1199, 1200, 1220, 1240, 1300],
        ),
    ):
        monitor.check_devices(bot)
        device["state"] = normal
        monitor.check_devices(bot)
        device["state"] = raw
        monitor.check_devices(bot)
        monitor.check_devices(bot)
        bot.send_message.assert_not_called()
        monitor.check_devices(bot)
        monitor = Availability(monitor.settings, monitor.path)
        monitor.check_devices(bot)
        bot.send_message.assert_called_once()
        device["state"] = normal
        monitor.check_devices(bot)
        monitor.check_devices(bot)
    assert bot.send_message.call_count == 2
    assert "🟢" in bot.send_message.call_args.args[1]


def test_temperature_uses_measured_value_and_hysteresis(monitor, bot):
    key = "climate.room"
    monitor.configure(42, "cold", key, 18)
    device = state(key, "heat", temperature=24, temperature_unit="°C")
    with patch.object(ha_client, "get_states", return_value=[device]):
        for value in [18, 17.9, None, "nan", 18.1, 17.5, 18.5, 19]:
            device["attributes"]["current_temperature"] = value
            monitor.check_devices(bot)
    assert bot.send_message.call_count == 2
    assert "17.9 °C" in bot.send_message.call_args_list[0].args[1]
    assert "18.5 °C" in bot.send_message.call_args.args[1]


@pytest.mark.parametrize(
    "kind,device_class,value",
    [("power", "power", "off"), ("power", "problem", "on"), ("leak", "moisture", "on")],
)
def test_delivery_per_user_and_retry(monitor, bot, kind, device_class, value):
    key = "binary_sensor.alert"
    device = state(key, value, device_class)
    for user in (42, 43, 99):
        monitor.configure(user, kind, key, value)
    bot.send_message.side_effect = [RuntimeError(), {}, {}, {}]
    with patch.object(ha_client, "get_states", return_value=[device]) as get:
        monitor.check_devices(bot)
        get.assert_called_once()
        monitor.check_devices(bot)
        monitor.configure(43, kind, key, None)
        device["state"] = "unknown"
        monitor.check_devices(bot)
        device["state"] = "on" if value == "off" else "off"
        monitor.check_devices(bot)
    assert [call.args[0] for call in bot.send_message.call_args_list] == [42, 43, 42, 42]


def test_motion_silent_protected_photo_cooldown_and_fallback(monitor, bot):
    motion = state("binary_sensor.motion", "on", "motion")
    camera = state("camera.entry", "idle")
    monitor.configure(42, "motion", motion["entity_id"], camera["entity_id"])
    monitor.set_quiet(42, True)
    with (
        patch.object(ha_client, "get_states", return_value=[motion, camera]),
        patch.object(
            ha_client,
            "get_camera_image",
            side_effect=[("image/jpeg", b"private"), ha_client.HomeAssistantUnavailable("offline")],
        ) as photo,
        patch("ha_agent.telegram.availability.datetime") as clock,
        patch("ha_agent.telegram.availability.time.time", side_effect=[0, 5, 10, 15, 65, 70, 75]),
    ):
        clock.now.return_value.hour = 23
        for value in ["on", "on", "off", "on", "on", "off", "on"]:
            monitor.configure(42, "motion", motion["entity_id"], camera["entity_id"])
            motion["state"] = value
            monitor.check_devices(bot)
    assert photo.call_count == 2
    bot.send_attachment.assert_called_once()
    sent = bot.send_attachment.call_args
    assert sent.args[0] == 42 and sent.kwargs["silent"]
    assert sent.args[1].protect_content and sent.args[1].content == b"private"
    assert "private" not in monitor.path.read_text()
    bot.send_message.assert_called_once()
    assert "недоступний" in bot.send_message.call_args.args[1]


def test_failed_state_save_does_not_block_or_repeat_alerts(monitor, bot):
    for user in (42, 43):
        monitor.subscribe(user, "on")
        monitor.configure(user, "leak", "binary_sensor.water", "on")
    before = monitor.path.read_bytes()
    with (
        patch.object(
            ha_client,
            "check_api_connection",
            side_effect=ha_client.HomeAssistantUnavailable("down"),
        ),
        patch.object(
            ha_client, "get_states", return_value=[state("binary_sensor.water", "on", "moisture")]
        ),
    ):
        with patch.object(monitor, "_save", side_effect=OSError):
            for _ in range(3):
                monitor.check(bot)
                monitor.check_devices(bot)
            assert monitor.path.read_bytes() == before
            assert monitor.data == Availability(monitor.settings, monitor.path).data
            assert bot.send_message.call_count == 4
        monitor.check_devices(bot)
        restored = Availability(monitor.settings, monitor.path)
        restored.check_devices(bot)
        restored.check(bot)
        restored.check(bot)
    assert [c.args[0] for c in bot.send_message.call_args_list] == [42, 43, 42, 43]


def test_quiet_change_during_delivery_keeps_outage(monitor, bot):
    monitor.subscribe(42, "on")
    bot.send_message.side_effect = lambda *a, **kw: monitor.set_quiet(42, True)
    with patch.object(
        ha_client, "check_api_connection", side_effect=ha_client.HomeAssistantUnavailable("down")
    ):
        for _ in range(3):
            monitor.check(bot)
    bot.send_message.assert_called_once()
    assert monitor.quiet(42)


@pytest.mark.parametrize(
    "response,methods",
    [
        (httpx.ReadTimeout("timeout"), ["sendPhoto"]),
        (httpx.Response(400), ["sendPhoto", "sendMessage"]),
    ],
)
def test_motion_photo_fallback_only_after_rejection(monitor, response, methods):
    monitor.configure(42, "motion", "binary_sensor.motion", "camera.entry")
    bot = TelegramBot("1:dummy", {42})
    with (
        bot.http,
        patch.object(
            bot.http, "post", side_effect=[response, httpx.Response(200, json={"ok": True})]
        ) as post,
        patch.object(
            ha_client,
            "get_states",
            return_value=[
                state("binary_sensor.motion", "on", "motion"),
                state("camera.entry", "idle"),
            ],
        ),
        patch.object(ha_client, "get_camera_image", return_value=("image/jpeg", b"photo")),
    ):
        monitor.check_devices(bot)
        monitor.check_devices(bot)
    assert [c.args[0].rsplit("/", 1)[1] for c in post.call_args_list] == methods


def test_no_subscribers_or_failed_ha_never_trigger_alerts(monitor, bot):
    with patch.object(
        ha_client, "get_states", side_effect=[ha_client.HomeAssistantUnavailable("down"), []]
    ) as get:
        monitor.configure(99, "offline", "light.room", 5)
        monitor.check_devices(bot)
        get.assert_not_called()
        monitor.configure(42, "offline", "light.room", 5)
        monitor.check_devices(bot)
        monitor.check_devices(bot)
    assert "since" not in monitor.rules(42)[0]
    bot.send_message.assert_not_called()


def test_invalid_camera_and_failed_save_do_not_subscribe(monitor):
    with pytest.raises(ValueError):
        monitor.configure(42, "motion", "binary_sensor.entry", "sensor.private")
    with patch.object(monitor, "_save", side_effect=OSError), pytest.raises(OSError):
        monitor.configure(42, "motion", "binary_sensor.entry", "camera.front")
    assert not monitor.rules(42)


def test_new_opening_restarts_door_timer_between_checks(monitor, bot):
    door = state("binary_sensor.entry", "on", "door")
    monitor.configure(42, "door", door["entity_id"], 5)
    with (
        patch.object(ha_client, "get_states", return_value=[door]),
        patch("ha_agent.telegram.availability.time.time", side_effect=[0, 300, 590]),
    ):
        monitor.check_devices(bot)
        door["last_changed"] = "1970-01-01T00:04:50+00:00"
        monitor.check_devices(bot)
        bot.send_message.assert_not_called()
        monitor.check_devices(bot)
    bot.send_message.assert_called_once()


@pytest.mark.parametrize("fast", [False, True])
def test_watcher_shares_one_snapshot_and_preserves_ha_interval(monitor, bot, fast):
    monitor.subscribe(42, "on")
    monitor.configure(42, "cold", "sensor.room", 18)
    if fast:
        monitor.configure(43, "leak", "binary_sensor.water", "on")

    def wait(seconds):
        if pause.call_count == 3:
            monitor.stop.set()

    with (
        patch.object(monitor.stop, "wait", side_effect=wait) as pause,
        patch("ha_agent.telegram.availability.time.monotonic", side_effect=[0, 5, 60]),
        patch.object(
            ha_client,
            "get_states",
            return_value=[state("sensor.room", "17", "temperature", unit_of_measurement="°C")],
        ) as get,
        patch.object(ha_client, "check_api_connection") as probe,
    ):
        monitor.run(bot)
    assert probe.call_count == 2
    assert get.call_count == (3 if fast else 2)
    bot.send_message.assert_called_once()
