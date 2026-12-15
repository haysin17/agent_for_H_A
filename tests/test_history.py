import re
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from ha_agent import ha_client
from ha_agent.tools import history as history_tools
from ha_agent.tools import invoke_tool


def test_temperature_chart_extends_to_end_and_rounds_caption_values(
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

    svg = result["_attachment"].content.decode("utf-8")
    polyline = re.search(r'<polyline points="([^"]+)"', svg)

    assert result["points"] == 2
    assert result["minimum"] == 20.04
    assert result["maximum"] == 21.26
    assert result["_attachment"].caption == ("Графік температури: 2 точок, 20.0–21.3 C.")
    assert polyline is not None
    assert polyline.group(1).split()[-1].startswith("872.0,")
