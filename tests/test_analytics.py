from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from ha_agent import ha_client
from ha_agent.tools import analytics, invoke_tool

NOW = datetime(2026, 2, 10, 12, tzinfo=UTC)


def state(key, kind, unit=None, **extra):
    attrs = {"device_class": kind, "friendly_name": key, "private": "secret", **extra}
    if unit:
        attrs["unit_of_measurement"] = unit
    return {"entity_id": key, "state": "on", "attributes": attrs}


TEMP = state("sensor.room", "temperature", "°C")
BATH = state("sensor.bathroom", "humidity", "%")
DOOR = state("binary_sensor.front", "door")
ENERGY = state("sensor.meter", "energy", "Wh", state_class="total_increasing")
HEATER = state("climate.room", None, temperature_unit="°C", current_temperature=21)


def sample(hours, value, **attrs):
    return {
        "last_updated": (NOW + timedelta(hours=hours)).isoformat(),
        "state": str(value),
        "attributes": attrs,
    }


@pytest.fixture
def report(make_context, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(analytics, "datetime", Clock)

    def run(states, records, **args):
        with (
            patch.object(ha_client, "get_states", return_value=states) as read,
            patch.object(ha_client, "get_history", return_value=[records]) as history,
            patch.object(ha_client, "call_service") as post,
        ):
            result = invoke_tool("home_report", args, make_context())
        read.assert_called_once()
        post.assert_not_called()
        assert history.call_count == len(result.get("entities", []))
        return result

    return run


def test_supported_devices_only_and_no_attribute_leak(make_context):
    states = [
        TEMP,
        BATH,
        DOOR,
        ENERGY,
        HEATER,
        state("sensor.power", "power", "W", state_class="measurement"),
        state("sensor.phone", "battery", "%"),
        state("binary_sensor.power", "power"),
        state("camera.door", "door"),
        state("sensor.cell", "energy", "kWh", state_class="measurement"),
    ]
    with patch.object(ha_client, "get_states", return_value=states):
        result = invoke_tool("list_analytics_sensors", {}, make_context())
    assert [r["metric"] for r in result["entities"]] == [
        "temperature",
        "humidity",
        "events",
        "energy",
        "temperature",
    ]
    assert "secret" not in str(result)


def test_empty_or_new_house(report):
    assert report([], [])["entities"] == []
    assert "error" in report([TEMP], [])["entities"][0]
    only = report([TEMP], [sample(-3, 19)])["entities"][0]
    assert only["value"] == 19 and only["coverage_pct"] == 12 and only["delta"] is None


def test_temperature_weighted_by_state_duration(report):
    row = report([TEMP], [sample(-6, 24), sample(-48, 18), sample(-24, 20), sample(1, 80)])[
        "entities"
    ][0]
    assert (row["min"], row["max"], row["value"]) == (20, 24, 21)
    assert row["previous"] == 18 and row["delta"] == 3


def test_missing_state_only_skips_one_sensor(make_context):
    context = make_context()
    record = {"state": "42", "last_updated": "2000-01-01T00:00:00Z"}
    with (
        patch.object(ha_client, "get_states", return_value=[TEMP, BATH]),
        patch.object(context, "read_state", side_effect=[None, BATH]),
        patch.object(ha_client, "get_history", return_value=[[record]]) as history,
    ):
        missing, other = invoke_tool("home_report", {}, context)["entities"]
    history.assert_called_once()
    assert "error" in missing and other["value"] == 42


def test_week_coverage_distinguishes_roundoff_from_one_microsecond_gap(monkeypatch):
    # Python 3.11 adds floats sequentially.
    def sequential_sum(values):
        result = 0
        for value in values:
            result += value
        return result

    monkeypatch.setattr(analytics, "sum", sequential_sum, raising=False)
    start = NOW - timedelta(days=7)
    step = timedelta(seconds=1, microseconds=8)
    timeline = [(start, (20, {}))] + [(NOW - i * step, (21, {})) for i in range(12000, 0, -1)]
    item = {"metric": "temperature", "entity_id": "sensor.room"}
    assert analytics._summary(timeline, start, NOW, item)["coverage_pct"] == 100
    timeline[0] = (start + timedelta(microseconds=1), (20, {}))
    assert analytics._summary(timeline, start, NOW, item)["coverage_pct"] == 99


@pytest.mark.parametrize("bad", ["NaN", "unavailable", "unknown", 101, -5, "inf", "bad"])
def test_bathroom_humidity_does_not_fill_invalid_intervals(report, bad):
    row = report([BATH], [sample(-48, 40), sample(-18, bad), sample(-6, 80)])["entities"][0]
    assert row["coverage_pct"] == 50 and row["value"] == 60
    assert row["invalid_or_unavailable"] and row["delta"] is None


def test_energy_wh_kwh_and_boundary_no_double_count(report):
    row = report(
        [ENERGY],
        [
            sample(-48, 1000),
            sample(-24, 2500),
            sample(-10, 3, unit_of_measurement="kWh"),
            sample(0, 4500),
        ],
    )["entities"][0]
    assert (row["previous"], row["value"], row["delta"]) == (1.5, 2, 0.5)
    assert row["unit"] == "кВт·год"


def test_decline_is_a_reset_only_for_increasing_meter(report):
    net = state("sensor.net", "energy", "Wh", state_class="total")
    up, down = report(
        [ENERGY, net], [sample(-48, 5000), sample(-24, 7000), sample(-12, 100), sample(-1, 600)]
    )["entities"]
    assert up["resets"] == 1 and up["value"] == 0.5 and up["delta"] is None
    assert down["metric"] == "net_energy" and down["value"] == -6.4


def test_energy_short_history_and_gap(report):
    assert report([ENERGY], [sample(-12, 1000)])["entities"][0]["value"] is None
    row = report(
        [ENERGY], [sample(-24, 100), sample(-18, "unknown"), sample(-6, 400), sample(-2, 500)]
    )["entities"][0]
    assert row["value"] == 0.1 and row["coverage_pct"] == 50


@pytest.mark.parametrize("device", ["door", "motion", "window", "opening", "occupancy", "tamper"])
def test_security_only_counts_observed_rising_edges(report, device):
    entity = state("binary_sensor.contact", device)
    records = [
        sample(-48, "off"),
        sample(-24, "on"),
        sample(-15, "on"),
        sample(-12, "off"),
        sample(-10, "on"),
        sample(-8, "unavailable"),
        sample(-3, "on"),
        sample(-1, "off"),
        sample(0, "on"),
    ]
    result = report([entity], records)["entities"][0]
    assert result["value"] == 2 and result["coverage_pct"] < 100


def test_heating_time_needs_actual_action_and_weather(report):
    weather = state("weather.home", None, temperature=3, temperature_unit="°C")
    first = sample(-48, "heat", temperature=22, current_temperature=20, hvac_action="idle")
    second = sample(-6, "heat", temperature=22, current_temperature=21, hvac_action="heating")
    result = report([HEATER, weather], [first, second])
    row = result["entities"][0]
    assert row["value"] == 20.25 and row["target_gap"] == 1.75 and row["heating_minutes"] == 360
    assert "3 °C" in result["heating_advice"]
    del first["attributes"]["hvac_action"]
    result = report([HEATER, weather], [first, second])
    assert "heating_minutes" not in result["entities"][0]
    assert not result["heating_advice"]


def test_yesterday_uses_home_timezone_and_dst(monkeypatch, report):
    monkeypatch.setitem(globals(), "NOW", datetime(2025, 3, 31, 12, tzinfo=UTC))
    result = report([TEMP], [sample(-80, 21)], period="yesterday")
    assert result["start"] == "2025-03-30T00:00+02:00"
    assert result["end"] == "2025-03-31T00:00+03:00"
    assert result["entities"][0]["delta"] is None


@pytest.mark.parametrize(
    "args",
    [
        {"entity_ids": []},
        {"period": "year"},
        {"entity_ids": ["sensor.a"] * 2},
        {"entity_ids": [f"sensor.temp{i}" for i in range(7)]},
    ],
)
def test_report_invalid_arguments_do_not_read_ha(make_context, args):
    with patch.object(ha_client, "get_states") as read:
        assert (
            invoke_tool("home_report", args, make_context())["error_code"]
            == "invalid_tool_arguments"
        )
    read.assert_not_called()


def test_non_sensor_ids_and_missing_devices_rejected(report):
    assert "error" in report([TEMP], [], entity_ids=["switch.main"])
    assert "error" in report([TEMP], [], entity_ids=["sensor.missing"])


def test_partial_failure_keeps_other_sensors_and_limits_requests(make_context):
    devices = [state(f"sensor.room{i}", "humidity", "%") for i in range(7)]
    ctx = make_context()
    with (
        patch.object(ha_client, "get_states", return_value=devices),
        patch.object(
            ha_client,
            "get_history",
            side_effect=[ha_client.HomeAssistantUnavailable("offline")]
            + [[[{"state": "30", "last_updated": "2000-01-01T00:00:00Z"}]]] * 5,
        ) as history,
    ):
        result = invoke_tool("home_report", {"period": "week"}, ctx)
    assert result["truncated"] and history.call_count == 6
    assert "error" in result["entities"][0] and result["entities"][1]["value"] == 30
    assert history.call_args.args[-1] - history.call_args.args[-2] == timedelta(days=14)
    assert all(c.args[2:] == history.call_args.args[2:] for c in history.call_args_list)
    with patch.object(ha_client, "call_service") as post:
        action = invoke_tool(
            "call_service",
            {"domain": "light", "entity_id": "light.room", "service": "turn_on"},
            ctx,
        )
    assert action["error_code"] == "report_read_only"
    post.assert_not_called()


@pytest.mark.parametrize("unit,expected", [("°C", 3), ("°F", None)])
def test_compare_rooms_in_matching_units_only(make_context, unit, expected):
    kitchen = state("sensor.kitchen", "temperature", unit)

    def history(_, key, start, end):
        return [
            [
                {
                    "state": "19" if key == "sensor.kitchen" else "22",
                    "last_updated": start.isoformat(),
                }
            ]
        ]

    with (
        patch.object(ha_client, "get_states", return_value=[TEMP, kitchen]),
        patch.object(ha_client, "get_history", side_effect=history),
    ):
        result = invoke_tool(
            "home_report", {"entity_ids": ["sensor.kitchen", "sensor.room"]}, make_context()
        )
    spread = result["temperature_spread"]
    assert (spread["difference"] if spread else None) == expected


def test_no_comparison_for_missing_or_impossible_temperature(report):
    result = report(
        [TEMP, state("sensor.other", "temperature", "°C")],
        [sample(-48, 18), sample(-20, -300), sample(-8, 20)],
    )
    assert result["temperature_spread"] is None
    assert result["entities"][0]["coverage_pct"] == 50


def test_history_is_not_reused_for_unrelated_entities(report):
    record = dict(sample(-24, 25), entity_id="sensor.other")
    result = report([TEMP], [record, {"state": "9", "last_updated": "invalid"}])
    assert "error" in result["entities"][0]


def test_energy_single_day_reset_only_never_reported_as_zero(report):
    row = report([ENERGY], [sample(-48, 400), sample(-24, 500), sample(-12, 0)])["entities"][0]
    assert row["value"] is None and row["resets"] == 1 and row["delta"] is None


def test_cancel_report_stops_remaining_history_reads(make_context):
    context = make_context()

    def cancel(*args):
        context.cancel.set()
        return []

    with (
        patch.object(ha_client, "get_states", return_value=[TEMP, BATH, DOOR]),
        patch.object(ha_client, "get_history", side_effect=cancel) as read,
    ):
        result = invoke_tool("home_report", {}, context)
    read.assert_called_once()
    assert "скасовано" in result["error"]
