from unittest.mock import patch

import httpx
import pytest

from ha_agent import ha_client
from ha_agent.tools import (
    invoke_tool,
)


@pytest.mark.parametrize("key", ["sensor.room", "camera.door?token=x", "camera.a/../b"])
def test_camera_rejects_invalid_target(make_context, key):
    with patch.object(ha_client._http, "stream") as get, pytest.raises(ValueError):
        ha_client.get_camera_image(make_context().settings, key)
    get.assert_not_called()


@pytest.mark.parametrize(
    "status,media_type,data,code",
    [
        (302, "image/jpeg", b"", "home_assistant_http_error"),
        (401, "text/plain", b"", "home_assistant_auth_failed"),
        (200, "text/html", b"login", "camera_format"),
        (200, "image/jpeg", b"login", "camera_format"),
        (200, "image/png", b"\x89PNG\r\n\x1a\nextra", "camera_size"),
    ],
)
def test_camera_rejects_invalid_responses(make_context, status, media_type, data, code):
    with (
        patch.object(ha_client._http, "stream") as get,
        patch.object(ha_client, "MAX_CAMERA_BYTES", 8),
    ):
        get.return_value.__enter__.return_value = httpx.Response(
            status, headers={"Content-Type": media_type}, content=data
        )
        with pytest.raises(ha_client.HomeAssistantError) as error:
            ha_client.get_camera_image(make_context().settings, "camera.door")
    assert error.value.error_code == code


@pytest.mark.parametrize(
    "exception_type",
    [httpx.ConnectError, httpx.ReadTimeout],
)
def test_home_assistant_connection_errors_are_reported_to_the_model(
    make_context,
    exception_type,
):
    with patch.object(
        ha_client._http,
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
    response = httpx.Response(200, content=b'{"message": "API running."}')
    with patch.object(
        ha_client._http,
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
    response = httpx.Response(503)
    with patch.object(
        ha_client._http,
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
    response = httpx.Response(
        status_code, request=httpx.Request("GET", "http://ha.internal/api/states/sensor.room")
    )
    with patch.object(
        ha_client._http,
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
    response = httpx.Response(200, content=content)
    with patch.object(ha_client._http, "get", return_value=response):
        result = invoke_tool("check_ha_connection", {}, make_context())
    assert result["error_code"] == "home_assistant_unavailable"
