from unittest.mock import patch

import pytest

from ha_agent import ha_client
from ha_agent.tools import (
    invoke_tool,
)


@pytest.mark.parametrize(
    "exception_type",
    [ha_client.requests.ConnectionError, ha_client.requests.Timeout],
)
def test_home_assistant_connection_errors_are_reported_to_the_model(
    make_context,
    exception_type,
):
    with patch.object(
        ha_client.requests,
        "get",
        side_effect=exception_type("unreachable"),
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == "home_assistant_unavailable"
    assert "Home Assistant" in result["error"]


def test_health_check_reports_current_home_assistant_connection(
    make_context,
):
    response = ha_client.requests.Response()
    response.status_code = 200
    response._content = b'{"message": "API running."}'
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ) as get:
        result = invoke_tool(
            "check_ha_connection",
            {},
            make_context(),
        )

    assert result == {"connected": True}
    get.assert_called_once_with(
        "http://ha/api/",
        headers={"Authorization": "Bearer test-token"},
        timeout=10,
    )


def test_home_assistant_gateway_errors_are_reported_as_unavailable(
    make_context,
):
    response = ha_client.requests.Response()
    response.status_code = 503
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == "home_assistant_unavailable"


@pytest.mark.parametrize(
    "status_code,error_code",
    [
        (401, "home_assistant_auth_failed"),
        (400, "home_assistant_bad_request"),
        (500, "home_assistant_server_error"),
    ],
)
def test_home_assistant_http_errors_are_structured_without_internal_url(
    make_context,
    status_code,
    error_code,
):
    response = ha_client.requests.Response()
    response.status_code = status_code
    response.url = "http://ha.internal/api/states/sensor.room"
    with patch.object(
        ha_client.requests,
        "get",
        return_value=response,
    ):
        result = invoke_tool(
            "get_state",
            {"entity_id": "sensor.room"},
            make_context(),
        )

    assert result["error_code"] == error_code
    assert "http://" not in result["error"]


@pytest.mark.parametrize("content", [b"<html>Login</html>", b'{"error":"bad gateway"}', b"null"])
def test_health_check_rejects_proxy_page(make_context, content):
    response = ha_client.requests.Response()
    response.status_code = 200
    response._content = content
    with patch.object(ha_client.requests, "get", return_value=response):
        result = invoke_tool("check_ha_connection", {}, make_context())
    assert result["error_code"] == "home_assistant_unavailable"
