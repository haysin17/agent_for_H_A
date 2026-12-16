import math
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from ha_agent import ha_client
from ha_agent.tools import history as history_tools
from ha_agent.tools import invoke_tool


def test_temperature_chart_is_png_with_summary(
    make_context,
):
    end = datetime(2026, 11, 25, 12, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return end if tz is not None else end.replace(tzinfo=None)

    current_state = {
        "state": "21.26",
        "attributes": {
            "friendly_name": "Вітальня",
            "unit_of_measurement": "C",
        },
    }
    history = [
        [
            {"state": "NaN", "last_changed": end.isoformat()},
            {"state": "inf", "last_changed": end.isoformat()},
            {
                "state": "20.04",
                "last_changed": (end - timedelta(hours=3)).isoformat(),
                "attributes": {},
            },
            {
                "state": "21.26",
                "last_changed": (end - timedelta(hours=1)).isoformat(),
                "attributes": {},
            },
        ]
    ]

    with (
        patch.object(history_tools, "datetime", FrozenDateTime),
        patch.object(ha_client, "get_state", return_value=current_state),
        patch.object(ha_client, "get_history", return_value=history),
    ):
        result = invoke_tool(
            "plot_temperature_history",
            {"entity_id": "sensor.living_room", "hours": 4},
            make_context(),
        )

    image = result["_attachment"]
    assert image.media_type == "image/png"
    assert image.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert result["points"] == 2
    assert result["minimum"] == 20.04
    assert result["maximum"] == 21.26
    assert math.isclose(result["average"], 20.65)
    assert "Вітальня" in image.caption


def test_gap_and_thermostat_target_are_separate():
    end = datetime(2026, 11, 25, 12, tzinfo=UTC)
    start = end - timedelta(hours=3)
    states = [
        {
            "state": mode,
            "last_updated": (start + timedelta(hours=i)).isoformat(),
            "attributes": {"current_temperature": 19, "temperature": 22},
        }
        for i, mode in enumerate(["heat", "unavailable", "heat"])
    ]
    actual = history_tools._points(states, "current_temperature", start, end)
    target = history_tools._points(states, "temperature", start, end)
    assert actual[0][1] == 19 and target[0][1] == 22
    assert math.isnan(actual[1][1]) and math.isnan(target[1][1])


def test_comparison_rejects_mixed_units(make_context):
    states = [{"attributes": {"unit_of_measurement": unit}} for unit in ("°C", "°F")]
    with (
        patch.object(ha_client, "get_state", side_effect=states),
        patch.object(
            ha_client,
            "get_history",
            return_value=[[{"state": "20", "last_updated": "2026-01-01T00:00:00Z"}]],
        ),
    ):
        assert "error" in history_tools.chart(["sensor.a", "sensor.b"], 6, make_context())
